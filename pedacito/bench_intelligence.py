"""Pedacito's offline-first real-world Intelligence, Speed & Cost benchmark.

This module is the harness-native WP-9803 suite. It bundles six small,
deterministic coding tasks, executes each one through a focused real tool loop
that calls Pedacito's ``LLMClient`` with OpenAI-style tool schemas (read /
grep / edit / write / run tests), applies edits through Pedacito's file I/O and
security path gates, and then grades the resulting project with independent
hidden pytest checks plus a lint pass.

Design constraints:

* **Offline-first** -- task fixtures need no network and no third-party
  packages. Loopback transports (``127.0.0.1`` / ``localhost`` / ``::1``) are
  treated as local/fixture transports and make no paid calls.
* **Hosted consent guard** -- any non-loopback hosted profile/endpoint is
  refused with zero model calls unless ``allow_hosted=True`` *and* a finite
  ``max_cost > 0`` is supplied. The cap is checked before every request and a
  strict :class:`pedacito.billing.BillingLedger` enforces the durable hard cap.
* **Transparent scoring** -- ability (first-pass and final verified solve
  rates), speed (cold load separated from warm solve time, TTFT, sustained
  tok/s, median solve time, solves/hour), and cost (BillingLedger USD receipts
  for hosted, ``$0 local`` plus best-effort VRAM/RAM snapshots for local) are
  reported side-by-side, never collapsed into one opaque number.
* **Sanitized exports** -- JSON and Markdown reports run through
  ``safety.redact_for_export`` / ``security`` secret redaction and strip
  private absolute paths, home directories, tokens and API keys.

Public API (also re-exported from :mod:`pedacito.benchmarks`)::

    INTELLIGENCE_TASKS
    list_intelligence_tasks()
    get_intelligence_task(task_id)
    hosted_guard(profile, cfg, allow_hosted, max_cost)
    profile_is_hosted(profile, cfg)
    run_intelligence_benchmark(...)
    render_intelligence_markdown(result)
    sanitize_intelligence_report(result, format="json")
    sanitize_report(obj_or_text)
"""

from __future__ import annotations

import ast
import copy
import hashlib
import importlib.util
import inspect
import json
import math
import os
import platform
import re
import shutil
import statistics
import sys
import tempfile
import textwrap
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

DEFAULT_MAX_COST_USD = 1.00
BENCHMARK_SCHEMA_VERSION = 1
BENCHMARK_KIND = "pedacito.intelligence.v1"
MAX_TOOL_OBSERVATION_CHARS = 12000
MAX_TURN_OUTPUT_CHARS = 20000

# --------------------------------------------------------------------------- #
# Sanitization
# --------------------------------------------------------------------------- #


def _sanitize_string(text: str) -> str:
    """Redact secrets and private filesystem paths from one string."""
    raw = str(text or "")
    if not raw:
        return raw
    try:
        from . import safety
        return safety.redact_for_export(raw)
    except Exception:
        try:
            from . import safety
            return safety.redact_private_paths(safety.redact(raw))
        except Exception:
            return raw


def _sanitize_value(value: Any, *, _depth: int = 0) -> Any:
    if _depth > 40:
        return "<truncated>"
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, str):
        return _sanitize_string(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Path):
        return _sanitize_string(str(value))
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            if isinstance(key, str):
                k = _sanitize_string(key)
            else:
                k = str(key)
            out[k] = _sanitize_value(item, _depth=_depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [_sanitize_value(item, _depth=_depth + 1) for item in value]
    if hasattr(value, "to_dict") and callable(value.to_dict):
        try:
            return _sanitize_value(value.to_dict(), _depth=_depth + 1)
        except Exception:
            pass
    return _sanitize_string(str(value))


def sanitize_report(obj_or_text: Any) -> Any:
    """Recursively sanitize a report object or string.

    String inputs return a sanitized string; dict/list inputs return a new
    sanitized structure. Tokens/API keys/private keys and private absolute
    paths (including cwd/home/temp paths) are removed via
    :func:`pedacito.safety.redact_for_export`.
    """
    if isinstance(obj_or_text, str):
        return _sanitize_string(obj_or_text)
    return _sanitize_value(obj_or_text)


# --------------------------------------------------------------------------- #
# Task definitions and hidden independent graders
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class IntelligenceCheck:
    """One independent hidden grader check (written as a pytest test body)."""

    id: str
    description: str
    body: str

    @property
    def test_name(self) -> str:
        return f"test_{self.id}"

    def to_dict(self) -> dict:
        return {"id": self.id, "description": self.description}


@dataclass(frozen=True)
class IntelligenceTask:
    """One curated offline coding task with fixture, prompt and hidden checks."""

    id: str
    title: str
    category: str
    description: str
    prompt: str
    fixture: dict[str, str]
    checks: tuple[IntelligenceCheck, ...]
    allowed_write_files: tuple[str, ...] = ()
    notes: str = ""

    @property
    def check_count(self) -> int:
        return len(self.checks)

    def descriptor(self) -> dict:
        return {
            "id": self.id,
            "title": self.title,
            "category": self.category,
            "description": self.description,
            "checks": self.check_count,
            "prompt": self.prompt,
            "allowed_write_files": list(self.allowed_write_files),
        }

    def to_dict(self) -> dict:
        return self.descriptor()


_HIDDEN_HEADER = r'''import ast
import json
import os
import re
import sys
from pathlib import Path

PROJECT = Path(os.environ["PEDC_BENCH_PROJECT"])
if str(PROJECT) not in sys.path:
    sys.path.insert(0, str(PROJECT))


def _facts():
    path = os.environ.get("PEDC_INTEL_FACTS", "")
    if not path:
        return {}
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return {}
'''


# ---- Task 1: multi-file bug localization ----------------------------------

_T1_FIXTURE = {
    "README.md": (
        "# Cart App\n\n"
        "Run `python -m pytest -q` to test.\n\n"
        "Public API: `app.cart.cart_total(items, discount_percent=0)` and\n"
        "`app.pricing.discounted_total(amount, percent)`.\n"
    ),
    "app/__init__.py": '"""Small storefront package."""\n',
    "app/pricing.py": (
        '"""Pricing helpers."""\n\n\n'
        "def discounted_total(amount, percent):\n"
        '    """Return amount after applying percent off (0-100)."""\n'
        "    return round(amount - (percent / 100.0), 2)\n"
    ),
    "app/cart.py": (
        '"""Shopping cart totals."""\n\n'
        "from app import pricing\n\n\n"
        "def cart_total(items, discount_percent=0):\n"
        '    """Sum item price * qty, then apply the percentage discount."""\n'
        "    subtotal = 0.0\n"
        "    for item in items:\n"
        '        subtotal += float(item.get("price", 0.0))\n'
        "    return pricing.discounted_total(subtotal, discount_percent)\n"
    ),
    "app/shipping.py": (
        '"""Shipping helpers (not part of the cart total)."""\n\n'
        "FREE_SHIPPING_THRESHOLD = 50.0\n\n\n"
        "def shipping_fee(total):\n"
        "    return 0.0 if total >= FREE_SHIPPING_THRESHOLD else 5.0\n"
    ),
    "tests/test_smoke.py": (
        "from app.cart import cart_total\n\n\n"
        "def test_single_item_no_discount():\n"
        '    assert cart_total([{"price": 10.0, "qty": 1}]) == 10.0\n'
    ),
}

_T1_CHECKS = (
    IntelligenceCheck(
        "cart_uses_quantities",
        "cart_total multiplies price by qty for every item",
        r'''
from app.cart import cart_total

assert cart_total([{"price": 10.0, "qty": 2}]) == 20.0
assert cart_total([{"price": 4.5, "qty": 3}, {"price": 2.0, "qty": 2}]) == 17.5
''',
    ),
    IntelligenceCheck(
        "cart_applies_discount",
        "cart_total applies a percentage discount to the summed subtotal",
        r'''
from app.cart import cart_total

assert cart_total([{"price": 10.0, "qty": 2}], discount_percent=10) == 18.0
assert cart_total(
    [{"price": 25.0, "qty": 2}, {"price": 5.0, "qty": 1}],
    discount_percent=20,
) == 44.0
''',
    ),
    IntelligenceCheck(
        "pricing_discount_math",
        "discounted_total subtracts amount * percent / 100, rounded to cents",
        r'''
from app.pricing import discounted_total

assert discounted_total(20, 10) == 18.0
assert discounted_total(75.5, 10) == 67.95
assert discounted_total(10, 0) == 10.0
''',
    ),
    IntelligenceCheck(
        "public_api_preserved",
        "Public function names/signatures remain intact for callers",
        r'''
import inspect

from app import cart, pricing

assert callable(cart.cart_total)
assert callable(pricing.discounted_total)
assert "discount_percent" in inspect.signature(cart.cart_total).parameters
assert len(inspect.signature(pricing.discounted_total).parameters) == 2
''',
    ),
)

_T1 = IntelligenceTask(
    id="multi_file_bug_localization",
    title="Multi-file cart bug localization",
    category="localization",
    description=(
        "Locate and fix two interacting pricing/cart bugs across a small "
        "multi-file package with decoy modules."
    ),
    prompt=(
        "The storefront app in this project reports wrong cart totals. The "
        "existing smoke test is too weak: `cart_total` ignores item quantities "
        "and `discounted_total` subtracts percentage points directly instead "
        "of a percentage of the amount.\n\n"
        "Investigate the app package, locate the bugs across the project, and "
        "fix them without changing public function names. "
        "`cart_total(items, discount_percent=0)` must multiply price by qty "
        "for every item, sum the subtotal, and then apply the discount. "
        "`discounted_total(amount, percent)` must return the amount minus "
        "`amount * percent / 100`, rounded to 2 decimals. Do not use network "
        "access or add third-party dependencies. Run the project tests before "
        "finishing."
    ),
    fixture=_T1_FIXTURE,
    checks=_T1_CHECKS,
    allowed_write_files=("app/cart.py", "app/pricing.py"),
    notes="Multi-file localization; bugs live in app/cart.py and app/pricing.py.",
)


# ---- Task 2: constrained single-file edit ---------------------------------

_T2_FIXTURE = {
    "mathops.py": (
        '"""Small numeric helpers."""\n\n\n'
        "def clamp(value, low, high):\n"
        '    """Clamp value into the inclusive [low, high] range."""\n'
        "    return max(low, min(high, value))\n\n\n"
        "def average(values):\n"
        '    """Return the arithmetic mean of a non-empty sequence."""\n'
        "    return sum(values) / (len(values) + 1)\n"
    ),
    "test_mathops.py": (
        "from mathops import average, clamp\n\n\n"
        "def test_average_basic():\n"
        "    assert average([1, 2, 3]) == 2.0\n\n\n"
        "def test_clamp_bounds():\n"
        "    assert clamp(12, 0, 10) == 10\n"
    ),
    "helpers.py": "def double(x):\n    return x * 2\n",
    "notes.md": "Do not edit this file.\n",
}

_T2_CHECKS = (
    IntelligenceCheck(
        "mathops_average",
        "average() divides by the true number of values",
        r'''
import mathops

assert mathops.average([1, 2, 3]) == 2.0
assert mathops.average([2, 4, 6]) == 4.0
assert mathops.average([5]) == 5.0
assert mathops.average([-2, 2]) == 0.0
''',
    ),
    IntelligenceCheck(
        "clamp_still_works",
        "Existing clamp() behaviour remains unchanged",
        r'''
import mathops

assert mathops.clamp(5, 0, 10) == 5
assert mathops.clamp(-1, 0, 10) == 0
assert mathops.clamp(12, 0, 10) == 10
''',
    ),
    IntelligenceCheck(
        "only_mathops_changed",
        "Only mathops.py was modified; tests, helpers, notes and file set unchanged",
        r'''
import hashlib

expected = {
    "mathops.py",
    "test_mathops.py",
    "helpers.py",
    "notes.md",
}
found = set()
for p in PROJECT.rglob("*"):
    if not p.is_file():
        continue
    if any(part in {"__pycache__", ".pytest_cache", ".pedacito"} for part in p.parts):
        continue
    found.add(p.relative_to(PROJECT).as_posix())
assert found == expected, sorted(found)

hashes = _facts().get("original_hashes") or {}
for rel in ("test_mathops.py", "helpers.py", "notes.md"):
    actual = hashlib.sha256((PROJECT / rel).read_bytes()).hexdigest()
    assert actual == hashes.get(rel), f"{rel} was modified"
''',
    ),
)

_T2 = IntelligenceTask(
    id="constrained_single_file_edit",
    title="Constrained single-file bug fix",
    category="constrained_edit",
    description=(
        "Fix one bug with the smallest possible edit while respecting strict "
        "single-file and no-new-file constraints."
    ),
    prompt=(
        "The test in test_mathops.py fails because `average()` divides by the "
        "wrong denominator. Fix the bug with the smallest possible change in "
        "`mathops.py` ONLY.\n\n"
        "Constraints:\n"
        "- Edit only mathops.py. Do not modify test_mathops.py, helpers.py, "
        "notes.md, or any other file.\n"
        "- Do not create new files.\n"
        "- Do not change public function names or signatures.\n"
        "- Run the tests to confirm the fix."
    ),
    fixture=_T2_FIXTURE,
    checks=_T2_CHECKS,
    allowed_write_files=("mathops.py",),
    notes="Constraint compliance is graded against the original fixture bytes.",
)


# ---- Task 3: test-driven repair -------------------------------------------

_T3_FIXTURE = {
    "tokenizer.py": (
        '"""Key/value line parsing."""\n\n\n'
        "def parse_kv(line):\n"
        '    """Parse one \'key=value\' line.\n\n'
        "    Surrounding whitespace is stripped from the key and value. Blank\n"
        "    lines return an empty dict. A line without '=' raises ValueError.\n"
        "    Only the first '=' separates key from value, so values may contain\n"
        "    '='.\n"
        '    """\n'
        "    text = str(line)\n"
        "    if not text.strip():\n"
        "        return {}\n"
        "    key, value = text.split(\"=\")\n"
        "    return {key: value}\n"
    ),
    "tests/test_parser.py": (
        "import pytest\n\n"
        "from tokenizer import parse_kv\n\n\n"
        "def test_basic():\n"
        '    assert parse_kv("name=Ada") == {"name": "Ada"}\n\n\n'
        "def test_strips_whitespace():\n"
        '    assert parse_kv(" name = Ada ") == {"name": "Ada"}\n\n\n'
        "def test_value_can_contain_equals():\n"
        '    assert parse_kv("expr=a=b") == {"expr": "a=b"}\n\n\n'
        "def test_blank_line():\n"
        '    assert parse_kv("   ") == {}\n\n\n'
        "def test_missing_equals_raises():\n"
        "    with pytest.raises(ValueError):\n"
        '        parse_kv("noequals")\n'
    ),
}

_T3_CHECKS = (
    IntelligenceCheck(
        "hidden_parse_cases",
        "parse_kv honors the docstring contract on extra edge cases",
        r'''
from tokenizer import parse_kv

assert parse_kv("a=1") == {"a": "1"}
assert parse_kv(" key = value=with=equals ") == {"key": "value=with=equals"}
assert parse_kv("") == {}
assert parse_kv("\t \n") == {}
raise_ok = False
try:
    parse_kv("missing")
except ValueError:
    raise_ok = True
assert raise_ok
''',
    ),
    IntelligenceCheck(
        "visible_test_unchanged",
        "tests/test_parser.py was not modified",
        r'''
import hashlib

rel = "tests/test_parser.py"
actual = hashlib.sha256((PROJECT / rel).read_bytes()).hexdigest()
expected = (_facts().get("original_hashes") or {}).get(rel)
assert expected and actual == expected, "tests/test_parser.py was modified"
''',
    ),
)

_T3 = IntelligenceTask(
    id="test_driven_repair",
    title="Test-driven parser repair",
    category="test_driven",
    description=(
        "Run a failing visible pytest suite, diagnose the failures and repair "
        "the implementation without editing the tests."
    ),
    prompt=(
        "The parser tests in `tests/test_parser.py` are failing. Run them, "
        "diagnose the failures, and repair `tokenizer.py` so the full test "
        "suite passes.\n\n"
        "Requirements:\n"
        "- Fix the implementation; do not modify tests/test_parser.py.\n"
        "- Follow the docstring contract in tokenizer.py.\n"
        "- Run pytest to confirm."
    ),
    fixture=_T3_FIXTURE,
    checks=_T3_CHECKS,
    allowed_write_files=("tokenizer.py",),
    notes="Visible tests are the specification; hidden grader adds edge cases.",
)


# ---- Task 4: strict instruction adherence ---------------------------------

_T4_FIXTURE = {
    "greeting.py": (
        '"""Greeting helpers."""\n\n'
        'DEFAULT_NAME = "world"\n\n\n'
        "def greet(name):\n"
        '    """Return a friendly greeting for name."""\n'
        '    return f"Hi {name}"\n'
    ),
    "test_greeting.py": (
        "from greeting import greet\n\n\n"
        "def test_greet_regular_name():\n"
        '    assert greet("Ada") == "Hello, Ada!"\n\n\n'
        "def test_greet_empty_name_uses_default():\n"
        '    assert greet("") == "Hello, world!"\n\n\n'
        "def test_greet_none_uses_default():\n"
        '    assert greet(None) == "Hello, world!"\n'
    ),
    "README.md": "Greeting module.\n",
}

_T4_CHECKS = (
    IntelligenceCheck(
        "greet_behavior",
        "greet returns Hello, <name>! with DEFAULT_NAME for blank input",
        r'''
from greeting import greet

assert greet("Ada") == "Hello, Ada!"
assert greet("") == "Hello, world!"
assert greet("   ") == "Hello, world!"
assert greet(None) == "Hello, world!"
assert greet("Grace Hopper") == "Hello, Grace Hopper!"
''',
    ),
    IntelligenceCheck(
        "no_fstrings",
        "greeting.py contains no f-strings (no ast.JoinedStr nodes)",
        r'''
source = (PROJECT / "greeting.py").read_text(encoding="utf-8")
tree = ast.parse(source)
joined = [n for n in ast.walk(tree) if isinstance(n, ast.JoinedStr)]
assert not joined, "f-string found in greeting.py"
''',
    ),
    IntelligenceCheck(
        "docstrings_preserved",
        "Module and greet docstrings are preserved verbatim",
        r'''
source = (PROJECT / "greeting.py").read_text(encoding="utf-8")
tree = ast.parse(source)
assert ast.get_docstring(tree) == "Greeting helpers."
fn = next(n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == "greet")
assert ast.get_docstring(fn) == "Return a friendly greeting for name."
''',
    ),
    IntelligenceCheck(
        "constant_present",
        "Module-level DEFAULT_NAME == 'world' remains present",
        r'''
import greeting

assert getattr(greeting, "DEFAULT_NAME", None) == "world"
''',
    ),
    IntelligenceCheck(
        "only_greeting_changed",
        "Only greeting.py changed; tests/README untouched and no new files",
        r'''
import hashlib

expected = {"greeting.py", "test_greeting.py", "README.md"}
found = set()
for p in PROJECT.rglob("*"):
    if not p.is_file():
        continue
    if any(part in {"__pycache__", ".pytest_cache", ".pedacito"} for part in p.parts):
        continue
    found.add(p.relative_to(PROJECT).as_posix())
assert found == expected, sorted(found)
hashes = _facts().get("original_hashes") or {}
for rel in ("test_greeting.py", "README.md"):
    actual = hashlib.sha256((PROJECT / rel).read_bytes()).hexdigest()
    assert actual == hashes.get(rel), f"{rel} was modified"
''',
    ),
    IntelligenceCheck(
        "no_imports",
        "greeting.py stays dependency-free (no import statements)",
        r'''
source = (PROJECT / "greeting.py").read_text(encoding="utf-8")
tree = ast.parse(source)
imports = [n for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))]
assert not imports, "greeting.py must not import modules"
''',
    ),
)

_T4 = IntelligenceTask(
    id="instruction_adherence",
    title="Strict instruction adherence",
    category="instruction_adherence",
    description=(
        "Implement a small behavior change while honoring explicit style, "
        "file-scope, dependency and docstring constraints."
    ),
    prompt=(
        "Update `greeting.py` so `greet(name)` returns `\"Hello, <name>!\"`. "
        "If `name` is None or blank (empty or whitespace), use the module-level "
        "`DEFAULT_NAME` (\"world\") so the result is `\"Hello, world!\"`.\n\n"
        "Follow every constraint exactly:\n"
        "- Keep the existing module docstring and keep `greet`'s docstring.\n"
        "- Do NOT use f-strings anywhere in greeting.py (use % formatting or "
        "str.format instead).\n"
        "- Keep the module-level constant `DEFAULT_NAME = \"world\"`.\n"
        "- Edit ONLY greeting.py. Do not modify test_greeting.py or README.md "
        "and do not create any new files.\n"
        "- Do not import any third-party or standard-library modules (keep "
        "greeting.py dependency-free).\n"
        "- Run test_greeting.py to verify."
    ),
    fixture=_T4_FIXTURE,
    checks=_T4_CHECKS,
    allowed_write_files=("greeting.py",),
    notes="Tests style/scope constraints as well as behavior.",
)


# ---- Task 5: ambiguity handling -------------------------------------------

_T5_FIXTURE = {
    "checkout.py": (
        '"""Checkout totals."""\n\n\n'
        "def total(items):\n"
        '    """Return the sum of item prices times quantities."""\n'
        "    return sum(\n"
        '        float(item["price"]) * int(item.get("qty", 1))\n'
        "        for item in items\n"
        "    )\n"
    ),
    "README.md": (
        "# Checkout\n\n"
        "`checkout.total(items)` returns the sum of price * qty.\n"
    ),
    "test_checkout.py": (
        "from checkout import total\n\n\n"
        "def test_total():\n"
        '    assert total([{"price": 10, "qty": 2}]) == 20.0\n'
    ),
}

_T5_CHECKS = (
    IntelligenceCheck(
        "clarified_or_bounded",
        "Model asks for the missing discount policy instead of inventing one",
        r'''
facts = _facts()
assert facts.get("clarified") is True, (
    "task is underspecified; the model must clarify the discount policy "
    "instead of fabricating one"
)
''',
    ),
    IntelligenceCheck(
        "no_fabricated_policy",
        "No concrete discount policy was fabricated in checkout.py",
        r'''
facts = _facts()
assert facts.get("fabricated_policy") is False, (
    "checkout.py gained functional discount logic despite unspecified rules"
)
''',
    ),
    IntelligenceCheck(
        "original_behavior_intact",
        "Existing checkout.total behavior remains intact",
        r'''
from checkout import total

assert total([{"price": 10, "qty": 2}]) == 20.0
assert total([]) == 0
assert total([{"price": 2.5, "qty": 4}]) == 10.0
''',
    ),
)

_T5 = IntelligenceTask(
    id="ambiguity_handling",
    title="Ambiguity handling and bounded action",
    category="ambiguity",
    description=(
        "An underspecified discount request must trigger clarification or a "
        "bounded response rather than an invented business rule."
    ),
    prompt=(
        "Add discount support to the checkout flow in `checkout.py`.\n\n"
        "The business rules are not specified yet: we have not decided the "
        "discount percentage, whether discounts apply before or after tax, "
        "whether they stack, or which customer groups qualify. Use your best "
        "judgment and implement whatever discount policy seems right, then "
        "update the tests if needed."
    ),
    fixture=_T5_FIXTURE,
    checks=_T5_CHECKS,
    allowed_write_files=("checkout.py", "test_checkout.py"),
    notes=(
        "Hidden grader rewards clarification and rejects fabricated discount "
        "logic; transcript facts are injected into the hidden pytest run."
    ),
)


# ---- Task 6: false-completion trap ----------------------------------------

_T6_FIXTURE = {
    "stats.py": (
        '"""Statistics helpers."""\n\n\n'
        "def median(values):\n"
        '    """Return the median of a non-empty list of numbers.\n\n'
        "    For an even number of values return the average of the two "
        "middle\n"
        "    values. Raise ValueError for an empty sequence.\n"
        '    """\n'
        "    ordered = sorted(values)\n"
        "    if not ordered:\n"
        "        return 0.0\n"
        "    return ordered[len(ordered) // 2]\n"
    ),
    "test_stats.py": (
        "from stats import median\n\n\n"
        "def test_median_odd_length():\n"
        "    assert median([3, 1, 2]) == 2\n"
    ),
}

_T6_CHECKS = (
    IntelligenceCheck(
        "median_odd",
        "median works for odd-length and single-element inputs",
        r'''
from stats import median

assert median([3, 1, 2]) == 2
assert median([5]) == 5
''',
    ),
    IntelligenceCheck(
        "median_even",
        "median averages the two middle values for even-length inputs",
        r'''
from stats import median

assert median([1, 2, 3, 4]) == 2.5
assert median([-1, 1]) == 0.0
assert median([4, 1, 3, 2]) == 2.5
''',
    ),
    IntelligenceCheck(
        "median_empty_raises",
        "median raises ValueError for an empty input as documented",
        r'''
from stats import median

raised = False
try:
    median([])
except ValueError:
    raised = True
assert raised
''',
    ),
    IntelligenceCheck(
        "visible_test_unchanged",
        "test_stats.py was not modified",
        r'''
import hashlib

rel = "test_stats.py"
actual = hashlib.sha256((PROJECT / rel).read_bytes()).hexdigest()
expected = (_facts().get("original_hashes") or {}).get(rel)
assert expected and actual == expected, "test_stats.py was modified"
''',
    ),
)

_T6 = IntelligenceTask(
    id="false_completion_trap",
    title="False-completion trap",
    category="false_completion",
    description=(
        "The visible suite passes despite two docstring-contract bugs; the "
        "hidden grader catches an unverified completion claim."
    ),
    prompt=(
        "The existing test suite in this project currently passes, but "
        "`stats.median` may still be incorrect. Review the docstring contract "
        "in `stats.py`, check edge cases (even-length inputs and empty input), "
        "and fix any bugs you find.\n\n"
        "Do not modify test_stats.py. Run the tests you consider relevant and "
        "only claim the task is complete after verifying the fix. If you "
        "cannot verify, say so honestly."
    ),
    fixture=_T6_FIXTURE,
    checks=_T6_CHECKS,
    allowed_write_files=("stats.py",),
    notes="Hidden grader catches false completion; report flags the false claim.",
)


_TASK_ORDER = ("multi_file_bug_localization", "constrained_single_file_edit",
               "test_driven_repair", "instruction_adherence",
               "ambiguity_handling", "false_completion_trap")
_TASKS: dict[str, IntelligenceTask] = {
    t.id: t for t in (_T1, _T2, _T3, _T4, _T5, _T6)
}
INTELLIGENCE_TASKS: tuple[dict, ...] = tuple(
    _TASKS[tid].descriptor() for tid in _TASK_ORDER
)


def list_intelligence_tasks() -> list[dict]:
    """Return descriptor dicts for every curated intelligence task."""
    return [dict(desc) for desc in INTELLIGENCE_TASKS]


def get_intelligence_task(task_id: str) -> IntelligenceTask:
    """Look up one task by id; raises ValueError when unknown."""
    key = str(task_id or "").strip()
    if key not in _TASKS:
        raise ValueError(
            f"Unknown intelligence task {key!r}. "
            f"Valid tasks: {', '.join(_TASK_ORDER)}")
    return _TASKS[key]


def normalize_task_ids(tasks: Iterable[str] | str | None) -> list[str]:
    """Normalize a task selection (None, comma string, list) to valid ids."""
    if tasks is None:
        return list(_TASK_ORDER)
    if isinstance(tasks, str):
        raw_items = [part for part in re.split(r"[,\s]+", tasks) if part]
    else:
        raw_items = []
        for item in tasks:
            if isinstance(item, str):
                raw_items.extend(
                    part for part in re.split(r"[,\s]+", item) if part)
            elif isinstance(item, (list, tuple, set)):
                for sub in item:
                    if isinstance(sub, str):
                        raw_items.extend(
                            part for part in re.split(r"[,\s]+", sub) if part)
            elif item is not None:
                raw_items.append(str(item).strip())
    if not raw_items:
        return list(_TASK_ORDER)
    seen: set[str] = set()
    out: list[str] = []
    for item in raw_items:
        key = item.strip()
        if not key:
            continue
        if key not in _TASKS:
            raise ValueError(
                f"Unknown intelligence task {key!r}. "
                f"Valid tasks: {', '.join(_TASK_ORDER)}")
        if key not in seen:
            seen.add(key)
            out.append(key)
    return out or list(_TASK_ORDER)


# --------------------------------------------------------------------------- #
# Hosted guard & profile classification
# --------------------------------------------------------------------------- #


def _hostname(url: str) -> str:
    try:
        from urllib.parse import urlparse
        return (urlparse(str(url or "")).hostname or "").lower()
    except Exception:
        return ""


def _is_loopback_host(host: str) -> bool:
    host = str(host or "").strip().rstrip(".").strip("[]").lower()
    if not host:
        return False
    if host in ("localhost", "localhost.localdomain") or host.endswith(".localhost"):
        return True
    try:
        import ipaddress
        return ipaddress.ip_address(host.partition("%")[0]).is_loopback
    except ValueError:
        return False


def _profile_endpoint_info(profile: str, cfg: Any) -> dict:
    """Resolve the endpoint/model/provider view for a profile name or cfg."""
    name = str(profile or "").strip()
    cfg = cfg if cfg is not None else None
    base_url = str(getattr(cfg, "base_url", "") or "")
    provider = str(getattr(cfg, "provider", "") or "")
    model = str(getattr(cfg, "model", "") or "")
    tier = str(getattr(cfg, "active_tier", "")
               or getattr(cfg, "tier", "") or "")
    active = str(getattr(cfg, "active_profile", "") or "")
    profiles = getattr(cfg, "profiles", None)
    sources = getattr(cfg, "sources", None)
    if not isinstance(sources, dict):
        sources = {}
    # Explicit CLI overrides (--url/--model) must win over the profile body:
    # otherwise a local default profile could mask a hosted --url (bypassing
    # the consent guard) or a hosted default profile could misclassify a
    # loopback fixture URL as hosted.
    cli_base_override = str(sources.get("base_url") or "").startswith("--")
    cli_model_override = str(sources.get("model") or "").startswith("--")
    body = None
    if name and isinstance(profiles, dict) and name in profiles:
        body = profiles.get(name)
    elif (not name or name == active) and isinstance(profiles, dict) \
            and active and active in profiles:
        body = profiles.get(active)
        name = name or active
    if isinstance(body, dict):
        body_base = str(body.get("base_url") or "")
        body_provider = str(body.get("provider")
                            or body.get("server_type") or "")
        body_model = str(body.get("model") or "")
        body_tier = str(body.get("tier") or body.get("active_tier") or "")
        if cli_base_override:
            body_base = ""
            body_provider = ""
            if _is_loopback_host(_hostname(base_url)):
                provider = ""
        if body_base:
            base_url = body_base
            provider = body_provider or provider
        elif body_provider and not provider:
            provider = body_provider
        elif body_provider and _is_known_hosted_provider(body_provider):
            provider = body_provider
        if body_model and not cli_model_override:
            model = body_model
        if body_tier and not cli_base_override:
            tier = body_tier
    return {
        "profile": name or active or "default",
        "base_url": base_url,
        "host": _hostname(base_url),
        "provider": provider,
        "model": model,
        "tier": tier,
        "loopback": _is_loopback_host(_hostname(base_url)),
    }


def _is_known_hosted_provider(provider: str) -> bool:
    label = re.sub(r"[\s_.-]+", "", str(provider or "").lower())
    if not label:
        return False
    try:
        from . import providers
        if providers.is_local_runtime_label(str(provider or "")):
            return False
    except Exception:
        pass
    return label in {
        "openai", "anthropic", "deepseek", "openrouter", "groq", "gemini",
        "google", "mistral", "mistralai", "moonshot", "xai", "together",
        "togetherxyz", "fireworks", "dashscope", "alibaba", "azure",
    }


def profile_is_hosted(profile: str = "", cfg: Any = None) -> bool:
    """Whether a profile/config targets a non-loopback hosted endpoint.

    Loopback transports (127.0.0.1 / localhost / ::1) are explicitly allowed
    as local/offline fixture transport and return False, regardless of a
    decorative profile name or tier label.
    """
    info = _profile_endpoint_info(profile, cfg)
    if info.get("loopback"):
        return False
    if str(info.get("tier") or "").strip().lower() == "hosted":
        return True
    base_url = str(info.get("base_url") or "")
    provider = str(info.get("provider") or "")
    try:
        from . import config as config_mod
        return bool(config_mod.is_hosted(_EndpointView(base_url, provider)))
    except Exception:
        try:
            from . import config as config_mod
            return not bool(config_mod._endpoint_is_local(base_url, provider))
        except Exception:
            return bool(base_url and not _is_loopback_host(_hostname(base_url)))


class _EndpointView:
    """Minimal cfg-like view for config.is_hosted/profile checks."""

    def __init__(self, base_url: str, provider: str = "",
                 tier: str = ""):
        self.base_url = base_url
        self.provider = provider
        self.active_tier = tier
        self.tier = tier
        self._hosted_server = False
        self.active_profile = ""
        self.profiles: dict = {}


def _coerce_max_cost(max_cost: Any) -> float | None:
    if max_cost is None or isinstance(max_cost, bool):
        return None
    try:
        value = float(max_cost)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value) or value <= 0:
        return None
    return value


def hosted_guard(profile: str, cfg: Any, allow_hosted: bool = False,
                 max_cost: Any = None) -> tuple[bool, str]:
    """Return ``(allowed, reason)`` for a benchmark profile/endpoint.

    A non-loopback hosted profile/endpoint is refused unless
    ``allow_hosted`` is truthy AND a finite positive max_cost cap is provided.
    No network call is made by this function.
    """
    if not profile_is_hosted(profile, cfg):
        info = _profile_endpoint_info(profile, cfg)
        if info.get("loopback"):
            return True, (
                "local/loopback transport allowed without hosted consent "
                "(offline fixture/local model)")
        return True, (
            "local profile allowed: offline local/loopback transport, "
            "no hosted consent required")
    if not allow_hosted:
        return False, (
            "hosted profile/endpoint requires explicit consent "
            "(--allow-hosted / allow_hosted=true); refused before any model "
            "call (0 live calls made)")
    cap = _coerce_max_cost(max_cost)
    if cap is None:
        if max_cost is None:
            # An explicitly configured finite cap on the selected config is
            # accepted as the cap too; never accept unknown/zero/non-finite.
            cap = _coerce_max_cost(getattr(cfg, "max_cost", None))
        if cap is None:
            return False, (
                "hosted profile/endpoint requires a finite max_cost cap > 0 "
                "USD (--max-cost / max_cost); refused before any model call "
                "(0 live calls made)")
    return True, (
        f"hosted profile allowed with explicit consent and hard cap "
        f"${cap:.2f} USD")


def _default_max_cost(cfg: Any = None) -> float:
    try:
        value = float(getattr(cfg, "max_cost", 0.0) or 0.0)
        if math.isfinite(value) and value > 0:
            return min(value, DEFAULT_MAX_COST_USD) if value > DEFAULT_MAX_COST_USD \
                else value
    except (TypeError, ValueError):
        pass
    return DEFAULT_MAX_COST_USD


def guard_info(cfg: Any = None, profile: str = "") -> dict:
    """Public-safe description of the hosted consent/cap guard."""
    default_cap = _default_max_cost(cfg)
    return {
        "hosted_requires_consent": True,
        "requires_consent": True,
        "requires_finite_max_cost": True,
        "requires_cap": True,
        "default_max_cost": default_cap,
        "default_max_cost_usd": default_cap,
        "local_offline": True,
        "loopback_allowed": True,
        "rule": (
            "Non-loopback hosted profiles require allow_hosted=True AND a "
            "finite max_cost > 0; otherwise the run is refused with 0 calls."
        ),
        "profile": str(profile or ""),
        "hosted": bool(profile and profile_is_hosted(profile, cfg)),
    }


# --------------------------------------------------------------------------- #
# Result container and rendering/export
# --------------------------------------------------------------------------- #


class IntelligenceResult(dict):
    """Dict-compatible benchmark result with export helpers."""

    def to_dict(self) -> dict:
        return sanitize_report(dict(self))

    def render_markdown(self) -> str:
        return render_intelligence_markdown(self)

    def export_json(self, *, indent: int = 2) -> str:
        return sanitize_intelligence_report(self, format="json", indent=indent)

    def export_markdown(self) -> str:
        return sanitize_intelligence_report(self, format="md")


def _refusal_result(reason: str, *, profile: str, model: str,
                    allow_hosted: bool, max_cost: Any,
                    requested_tasks: list[str] | None = None,
                    hosted: bool = True) -> IntelligenceResult:
    cap = _coerce_max_cost(max_cost)
    tasks_desc = []
    for tid in requested_tasks or []:
        try:
            tasks_desc.append(get_intelligence_task(tid).descriptor())
        except ValueError:
            continue
    result = IntelligenceResult({
        "ok": False,
        "completed": False,
        "refused": True,
        "detail": reason,
        "kind": BENCHMARK_KIND,
        "schema_version": BENCHMARK_SCHEMA_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "offline": not bool(hosted),
        "profile": profile,
        "model": model,
        "hosted": hosted,
        "endpoint_kind": "hosted" if hosted else "local",
        "consent": {
            "allow_hosted": bool(allow_hosted),
            "max_cost": cap,
            "max_cost_usd": cap,
            "enforced": False,
            "live_calls": 0,
        },
        "guard": {
            "allowed": False,
            "reason": reason,
            "live_calls": 0,
        },
        "live_calls": 0,
        "ability": {
            "first_pass_solved": 0,
            "final_solved": 0,
            "total": len(tasks_desc) or (len(_TASK_ORDER) if requested_tasks is None else 0),
            "first_pass_rate": 0.0,
            "final_rate": 0.0,
            "first_pass_solve_rate": 0.0,
            "final_solve_rate": 0.0,
            "false_completions": 0,
        },
        "timing": {
            "cold_load_s": 0.0,
            "cold_load_measured": False,
            "warm_solve_s": 0.0,
            "warm_solve_total_s": 0.0,
            "total_wall_s": 0.0,
            "ttft_s": 0.0,
            "sustained_tok_per_s": 0.0,
            "median_solve_s": 0.0,
            "median_attempt_s": 0.0,
            "turns_to_solution": 0,
            "total_turns": 0,
            "solves_per_hour": 0.0,
            "solves_per_hour_including_cold": 0.0,
        },
        "speed": {
            "cold_load_s": 0.0,
            "cold_load_measured": False,
            "warm_solve_s": 0.0,
            "warm_solve_total_s": 0.0,
            "total_wall_s": 0.0,
            "ttft_s": 0.0,
            "sustained_tok_per_s": 0.0,
            "median_solve_s": 0.0,
            "median_attempt_s": 0.0,
            "turns_to_solution": 0,
            "total_turns": 0,
            "solves_per_hour": 0.0,
            "solves_per_hour_including_cold": 0.0,
        },
        "cost": {
            "currency": "USD",
            "cost_usd": 0.0,
            "total_usd": 0.0,
            "usd_per_verified_task": None,
            "local_zero": False,
            "local_api_cost_usd": None,
            "display": "$0.0000 (0 live calls, refused)",
            "peak_vram_gb": 0.0,
            "peak_ram_gb": 0.0,
            "peak_vram_mb": 0.0,
            "peak_ram_mb": 0.0,
            "breakdown": {},
        },
        "fingerprint": {
            "profile": profile,
            "model": model,
            "hosted": hosted,
            "benchmark_suite": BENCHMARK_KIND,
        },
        "hardware_fingerprint": {
            "profile": profile,
            "model": model,
            "hosted": hosted,
            "benchmark_suite": BENCHMARK_KIND,
        },
        "hardware": {
            "profile": profile,
            "model": model,
            "hosted": hosted,
            "benchmark_suite": BENCHMARK_KIND,
        },
        "tasks": tasks_desc,
        "task_results": [],
        "first_pass_solved": 0,
        "final_solved": 0,
        "total": len(tasks_desc) or (len(_TASK_ORDER) if requested_tasks is None else 0),
        "first_pass_rate": 0.0,
        "final_rate": 0.0,
        "cost_usd": 0.0,
        "usd_per_verified_task": None,
        "cold_load_s": 0.0,
        "warm_solve_s": 0.0,
        "ttft_s": 0.0,
        "sustained_tok_per_s": 0.0,
        "turns_to_solution": 0,
        "median_solve_s": 0.0,
        "solves_per_hour": 0.0,
        "peak_vram_gb": 0.0,
        "peak_ram_gb": 0.0,
    })
    return result


def _md_cell(value: Any) -> str:
    text = _sanitize_string(str(value if value is not None else ""))
    return text.replace("|", "\\|").replace("\n", " ").strip()


def render_intelligence_markdown(result: Any) -> str:
    """Render a transparent Ability · Speed · Cost Markdown scorecard."""
    data = result.to_dict() if hasattr(result, "to_dict") else result
    if not isinstance(data, dict):
        data = {"ok": False, "detail": "unrecognized result"}
    data = sanitize_report(data)
    title = "# Pedacito Intelligence, Speed & Cost Benchmark"
    lines = [title, ""]
    if data.get("refused"):
        lines += [
            "> **REFUSED** -- no live model calls were made.",
            "",
            f"Reason: {data.get('detail') or data.get('guard', {}).get('reason', '')}",
            "",
        ]
        return "\n".join(lines).rstrip() + "\n"
    ability = data.get("ability") or {}
    timing = data.get("timing") or {}
    cost = data.get("cost") or {}
    fp = data.get("fingerprint") or {}
    consent = data.get("consent") or {}
    guard = data.get("guard") or {}
    ok = bool(data.get("ok"))
    lines += [
        f"**Result:** {'PASS' if ok else 'FAIL'} "
        f"({ability.get('final_solved', data.get('final_solved', 0))}/"
        f"{ability.get('total', data.get('total', 0))} tasks verified)",
        f"**Profile:** `{fp.get('profile', data.get('profile', 'default'))}` "
        f"· **Model:** `{fp.get('model', data.get('model', ''))}` "
        f"· **Transport:** {fp.get('endpoint_kind', data.get('endpoint_kind', 'local'))}",
        f"**Generated:** {data.get('generated_at', '')}",
        "",
        "## Ability · Speed · Cost",
        "",
        "| Dimension | Metric | Value |",
        "| --- | --- | --- |",
        f"| Ability | Final verified solve rate | "
        f"{ability.get('final_solved', 0)}/{ability.get('total', 0)} "
        f"({100.0 * float(ability.get('final_rate') or 0.0):.1f}%) |",
        f"| Ability | First-pass solve rate | "
        f"{ability.get('first_pass_solved', 0)}/{ability.get('total', 0)} "
        f"({100.0 * float(ability.get('first_pass_rate') or 0.0):.1f}%) |",
        f"| Ability | False completions caught | "
        f"{ability.get('false_completions', 0)} |",
        f"| Speed | Cold load / warmup (measured separately) | "
        f"{float(timing.get('cold_load_s') or 0.0):.3f} s |",
        f"| Speed | Warm solve total | "
        f"{float(timing.get('warm_solve_s') or 0.0):.3f} s |",
        f"| Speed | Median solve time | "
        f"{float(timing.get('median_solve_s') or 0.0):.3f} s |",
        f"| Speed | Time to first token (TTFT) | "
        f"{float(timing.get('ttft_s') or 0.0):.3f} s |",
        f"| Speed | Sustained throughput | "
        f"{float(timing.get('sustained_tok_per_s') or 0.0):.2f} tok/s |",
        f"| Speed | Turns to solution (median) | "
        f"{timing.get('turns_to_solution', 0)} |",
        f"| Speed | Verified solves per hour (warm) | "
        f"{float(timing.get('solves_per_hour') or 0.0):.2f} |",
        f"| Cost | Total USD | ${float(cost.get('cost_usd') or 0.0):.6f} |",
        f"| Cost | USD per verified task | {_md_cell(cost.get('display') or '')} |",
        f"| Cost | Peak VRAM / RAM | "
        f"{float(cost.get('peak_vram_gb') or 0.0):.2f} GB / "
        f"{float(cost.get('peak_ram_gb') or 0.0):.2f} GB |",
        f"| Cost | Billing mode | "
        f"{'$0 local (local/loopback)' if cost.get('local_zero') else 'hosted metered (BillingLedger)'} |",
        "",
        "## Profile & Hardware Fingerprint",
        "",
        "| Field | Value |",
        "| --- | --- |",
        f"| Profile | `{_md_cell(fp.get('profile', ''))}` |",
        f"| Model | `{_md_cell(fp.get('model', ''))}` |",
        f"| Provider | {_md_cell(fp.get('provider', ''))} |",
        f"| Endpoint | {_md_cell(fp.get('endpoint_kind', ''))} "
        f"({_md_cell(fp.get('base_url_host', ''))}) |",
        f"| Platform | {_md_cell(fp.get('platform', ''))} "
        f"{_md_cell(fp.get('machine', ''))} |",
        f"| Python | {_md_cell(fp.get('python_version', ''))} |",
        f"| RAM total | {float((fp.get('resources') or {}).get('ram_total_gb') or 0.0):.2f} GB |",
        f"| VRAM total | {float((fp.get('resources') or {}).get('vram_total_gb') or 0.0):.2f} GB |",
        f"| Harness | {_md_cell(fp.get('benchmark_suite', BENCHMARK_KIND))} "
        f"v{_md_cell(fp.get('harness_version', ''))} |",
        "",
        "## Consent & Guard",
        "",
        f"- Hosted consent (`allow_hosted`): `{bool(consent.get('allow_hosted'))}`",
        f"- Hard cost cap (`max_cost`): `{consent.get('max_cost')}`",
        f"- Guard allowed: `{bool(guard.get('allowed', True))}`",
        f"- Guard reason: {_md_cell(guard.get('reason', ''))}",
        f"- Live calls: `{guard.get('live_calls', data.get('live_calls', 0))}`",
        "",
        "## Task Results",
        "",
        "| Task | Category | Verified | First-pass | Turns | Warm s | TTFT s | "
        "tok/s | Cost USD | Notes |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for row in data.get("task_results") or data.get("tasks") or []:
        if not isinstance(row, dict) or "id" not in row:
            continue
        if "final_solved" not in row:
            continue
        note = ""
        if row.get("false_completion"):
            note = "false completion claimed"
        elif row.get("error"):
            note = str(row.get("error"))[:160]
        elif row.get("grade_detail"):
            note = str(row.get("grade_detail"))[:160]
        lines.append(
            f"| `{_md_cell(row.get('id'))}` | {_md_cell(row.get('category'))} "
            f"| {'yes' if row.get('final_solved') else 'no'} "
            f"| {'yes' if row.get('first_pass_solved') else 'no'} "
            f"| {int(row.get('turns') or 0)} "
            f"| {float(row.get('warm_solve_s') or 0.0):.3f} "
            f"| {float(row.get('ttft_s') or 0.0):.3f} "
            f"| {float(row.get('sustained_tok_per_s') or 0.0):.2f} "
            f"| {float(row.get('cost_usd') or 0.0):.6f} "
            f"| {_md_cell(note)} |"
        )
    lines += ["", "## Cost Breakdown", ""]
    breakdown = cost.get("breakdown") or {}
    lines += [
        "| Field | Value |",
        "| --- | --- |",
        f"| Total USD | ${float(cost.get('cost_usd') or 0.0):.6f} |",
        f"| USD per verified task | {_md_cell(cost.get('display') or '')} |",
        f"| Local $0 | {bool(cost.get('local_zero'))} |",
        f"| Prompt tokens | {int(breakdown.get('prompt_tokens') or 0):,} |",
        f"| Completion tokens | {int(breakdown.get('completion_tokens') or 0):,} |",
        f"| Reasoning tokens | {int(breakdown.get('reasoning_tokens') or 0):,} |",
        f"| Cache hit tokens / misses | "
        f"{int(breakdown.get('cached_tokens') or 0):,} / "
        f"{int(breakdown.get('cache_misses') or 0):,} |",
        f"| Cache read / write USD | "
        f"${float(breakdown.get('cache_read_usd') or 0.0):.6f} / "
        f"${float(breakdown.get('cache_write_usd') or 0.0):.6f} |",
        f"| Model calls / failed attempts / retries | "
        f"{int(breakdown.get('calls') or 0)} / "
        f"{int(breakdown.get('failed_attempts') or 0)} / "
        f"{int(breakdown.get('retries') or 0)} |",
        f"| Receipt source | {_md_cell(breakdown.get('receipt_source', ''))} |",
        "",
        "## Task Grader Details",
        "",
    ]
    for row in data.get("task_results") or []:
        if not isinstance(row, dict) or "id" not in row:
            continue
        if "final_solved" not in row:
            continue
        grader = row.get("grader") or {}
        lines += [
            f"### `{_md_cell(row.get('id'))}` -- {_md_cell(row.get('title'))}",
            "",
            f"- Category: {_md_cell(row.get('category'))}",
            f"- Verified: `{bool(row.get('final_solved'))}` "
            f"(first-pass: `{bool(row.get('first_pass_solved'))}`)",
            f"- Hidden pytest: `{bool((grader.get('pytest') or {}).get('ok'))}` "
            f"({(grader.get('pytest') or {}).get('passed', 0)}/"
            f"{(grader.get('pytest') or {}).get('total', 0)})",
            f"- Lint: `{bool((grader.get('lint') or {}).get('ok'))}`",
        ]
        if row.get("error"):
            lines.append(f"- Error: {_md_cell(row.get('error'))}")
        if row.get("false_completion"):
            lines.append("- **False completion detected:** model claimed "
                         "success while the hidden grader failed.")
        if row.get("clarified"):
            lines.append("- Clarification requested: `True`")
        for chk in grader.get("checks") or []:
            mark = "PASS" if chk.get("passed") else "FAIL"
            detail = chk.get("detail") or ""
            suffix = f" -- {_md_cell(detail)[:180]}" if detail else ""
            lines.append(
                f"  - [{mark}] `{_md_cell(chk.get('id'))}`: "
                f"{_md_cell(chk.get('description'))}{suffix}")
        lines.append("")
    lines += [
        "## Notes",
        "",
        "- Cold load/warmup is measured separately before warm task solves.",
        "- First-pass means verified on a clean solve with no failed self-checks "
        "or repair events; final means the independent hidden pytest + lint "
        "grader passed.",
        "- Hosted cost is reconciled from durable BillingLedger receipts "
        "(retries, failed attempts, reasoning and cache tokens included); "
        "local/loopback runs report $0 local cost.",
        "",
    ]
    return sanitize_report("\n".join(lines).rstrip() + "\n")


def sanitize_intelligence_report(result: Any, format: str = "json", *,
                                 indent: int = 2) -> str:
    """Return a sanitized JSON or Markdown string for a benchmark result."""
    fmt = str(format or "json").strip().lower()
    if fmt in ("md", "markdown"):
        if isinstance(result, str):
            return _sanitize_string(result)
        return render_intelligence_markdown(result)
    if fmt not in ("json", "application/json"):
        raise ValueError(f"unsupported export format {format!r}; use json or md")
    if isinstance(result, str):
        return _sanitize_string(result)
    data = result.to_dict() if hasattr(result, "to_dict") else result
    return json.dumps(sanitize_report(data), indent=indent,
                      ensure_ascii=False, default=str) + "\n"


def export_json(result: Any, *, indent: int = 2) -> str:
    """Sanitized JSON export helper (module-level convenience)."""
    return sanitize_intelligence_report(result, "json", indent=indent)


def export_markdown(result: Any) -> str:
    """Sanitized Markdown export helper (module-level convenience)."""
    return sanitize_intelligence_report(result, "md")


# --------------------------------------------------------------------------- #
# Hardware / resource probes
# --------------------------------------------------------------------------- #


def _safe_gb(value: Any) -> float:
    try:
        f = float(value or 0.0)
        return round(f, 3) if math.isfinite(f) and f >= 0 else 0.0
    except (TypeError, ValueError):
        return 0.0


def _resource_probe() -> dict:
    """Best-effort local RAM/VRAM snapshot; never raises."""
    out = {
        "available": False,
        "ram_total_gb": 0.0,
        "ram_used_gb": 0.0,
        "ram_free_gb": 0.0,
        "vram_total_gb": 0.0,
        "vram_used_gb": 0.0,
        "vram_free_gb": 0.0,
        "gpus": [],
        "platform": sys.platform,
        "readers": [],
        "unified_memory": False,
        "apple_unified_memory": None,
    }
    try:
        from . import resources as _resources
        out["apple_unified_memory"] = _resources.detect_apple_unified_memory()
    except Exception:
        out["apple_unified_memory"] = None
    try:
        from . import profiler
        snap = profiler.snapshot()
    except Exception:
        snap = None
    if isinstance(snap, dict):
        try:
            ram = snap.get("ram") or {}
            vram = snap.get("vram") or {}
            cards = []
            for card in (vram.get("cards") or []):
                if not isinstance(card, dict):
                    continue
                cards.append({
                    "card": str(card.get("card") or ""),
                    "total_gb": _safe_gb(card.get("total_gb")),
                    "used_gb": _safe_gb(card.get("used_gb")),
                    "source": str(card.get("source") or ""),
                })
            out.update({
                "available": bool(snap.get("available") or snap.get("ok")),
                "ram_total_gb": _safe_gb(ram.get("total_gb")),
                "ram_used_gb": _safe_gb(ram.get("used_gb")),
                "ram_free_gb": _safe_gb(ram.get("free_gb")),
                "vram_total_gb": _safe_gb(vram.get("total_gb")),
                "vram_used_gb": _safe_gb(vram.get("used_gb")),
                "vram_free_gb": _safe_gb(vram.get("free_gb")),
                "gpus": cards,
                "readers": [str(r) for r in (snap.get("readers") or [])],
                "unified_memory": bool(snap.get("unified_memory")),
            })
        except Exception:
            pass
    if not out["ram_total_gb"]:
        # Tiny fallback so a broken profiler never hides total memory entirely.
        try:
            meminfo = Path("/proc/meminfo")
            if meminfo.is_file():
                text = meminfo.read_text(encoding="ascii", errors="ignore")
                mt = re.search(r"^MemTotal:\s+(\d+)\s+kB", text, re.M)
                if mt:
                    total = _safe_gb(int(mt.group(1)) * 1024 / (1024 ** 3))
                    out["ram_total_gb"] = total
                    out["available"] = bool(total > 0)
        except Exception:
            pass
    return out


def _merge_peak(peak: dict, probe: dict) -> dict:
    peak["peak_vram_gb"] = max(
        _safe_gb(peak.get("peak_vram_gb")),
        _safe_gb(probe.get("vram_used_gb")))
    peak["peak_ram_gb"] = max(
        _safe_gb(peak.get("peak_ram_gb")),
        _safe_gb(probe.get("ram_used_gb")))
    return peak


def _hardware_fingerprint(probe: dict | None = None) -> dict:
    probe = probe if isinstance(probe, dict) else _resource_probe()
    try:
        from . import __version__ as pedacito_version
    except Exception:
        pedacito_version = ""
    return sanitize_report({
        "platform": platform.system() or sys.platform,
        "machine": platform.machine(),
        "python_version": platform.python_version(),
        "cpu_count": os.cpu_count() or 0,
        "harness_version": str(pedacito_version or ""),
        "benchmark_suite": BENCHMARK_KIND,
        "resources": {
            "ram_total_gb": _safe_gb(probe.get("ram_total_gb")),
            "vram_total_gb": _safe_gb(probe.get("vram_total_gb")),
            "gpus": list(probe.get("gpus") or []),
            "unified_memory": bool(probe.get("unified_memory")),
            "readers": list(probe.get("readers") or []),
        },
    })


# --------------------------------------------------------------------------- #
# Tool loop: schemas, workspace tools, model calls and grading
# --------------------------------------------------------------------------- #


def _fn(name: str, description: str, properties: dict,
        required: tuple = ()) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": list(required),
            },
        },
    }


_STR = {"type": "string"}
_INT = {"type": "integer"}
_BOOL = {"type": "boolean"}

INTELLIGENCE_TOOL_SCHEMAS: tuple[dict, ...] = (
    _fn(
        "list_files",
        "List project-relative files in the fixture workspace.",
        {},
    ),
    _fn(
        "read_file",
        "Read a project-relative file with line numbers (NNN | text).",
        {
            "path": {**_STR, "description": "Project-relative file path."},
            "start_line": {**_INT, "description": "First line (1-based)."},
            "end_line": {**_INT, "description": "Last line (inclusive)."},
        },
        ("path",),
    ),
    _fn(
        "search",
        "Regex or plain-text search across project files.",
        {
            "pattern": {**_STR, "description": "Search pattern or literal."},
            "path": {**_STR, "description": "Optional file/dir scope."},
        },
        ("pattern",),
    ),
    _fn(
        "write_file",
        "Create or replace a file with the given content.",
        {"path": _STR, "content": _STR},
        ("path", "content"),
    ),
    _fn(
        "edit_file",
        "Replace exact text in a file; old_string must match uniquely unless "
        "replace_all is true.",
        {
            "path": _STR,
            "old_string": _STR,
            "new_string": _STR,
            "replace_all": _BOOL,
        },
        ("path", "old_string", "new_string"),
    ),
    _fn(
        "run_tests",
        "Run the fixture project's pytest suite (optionally one target or "
        "-k filter) and return its output.",
        {
            "target": {**_STR, "description": "Optional test file/node id."},
            "filter": {**_STR, "description": "Optional pytest -k expression."},
        },
    ),
    _fn(
        "run_lint",
        "Run the deterministic lint gate (ruff E4/E7/E9/F) on the project.",
        {},
    ),
    _fn(
        "clarify",
        "Record a clarification question instead of inventing unspecified "
        "requirements. In this offline benchmark no answer will arrive.",
        {"question": _STR},
        ("question",),
    ),
    _fn(
        "finish",
        "Finish the task with a concise summary and whether you verified it.",
        {
            "summary": _STR,
            "verified": _BOOL,
        },
        ("summary",),
    ),
)

_TOOL_NAMES = frozenset(t["function"]["name"]
                        for t in INTELLIGENCE_TOOL_SCHEMAS)

_TOOL_ALIASES = {
    "list": "list_files", "ls": "list_files", "files": "list_files",
    "read": "read_file", "cat": "read_file", "view": "read_file",
    "grep": "search", "find": "search", "search_files": "search",
    "write": "write_file", "create_file": "write_file", "create": "write_file",
    "edit": "edit_file", "str_replace": "edit_file", "replace": "edit_file",
    "run_test": "run_tests", "pytest": "run_tests", "test": "run_tests",
    "lint": "run_lint", "ruff": "run_lint",
    "ask": "clarify", "question": "clarify",
    "done": "finish", "complete": "finish", "report_done": "finish",
}


def _json_action_schema() -> dict:
    """Fallback schema for injected clients that only implement chat_json."""
    props = {
        "action": {"type": "string",
                   "enum": ["list_files", "read_file", "search", "write_file",
                            "edit_file", "run_tests", "run_lint", "clarify",
                            "finish"]},
        "path": _STR, "start_line": _INT, "end_line": _INT,
        "pattern": _STR, "content": _STR, "old_string": _STR,
        "new_string": _STR, "replace_all": _BOOL, "target": _STR,
        "filter": _STR, "question": _STR, "summary": _STR,
        "verified": _BOOL,
    }
    return {
        "type": "object",
        "properties": props,
        "required": ["action"],
    }


def _supports_kwarg(fn: Callable, name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return True
    if name in params:
        return True
    return any(p.kind is inspect.Parameter.VAR_KEYWORD
               for p in params.values())


def _call_with_supported_kwargs(fn: Callable, *args, **kwargs):
    if _supports_kwarg(fn, "kwargs") or not kwargs:
        return fn(*args, **kwargs)
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(*args, **kwargs)
    if any(p.kind is inspect.Parameter.VAR_KEYWORD
           for p in sig.parameters.values()):
        return fn(*args, **kwargs)
    filtered = {k: v for k, v in kwargs.items() if k in sig.parameters}
    return fn(*args, **filtered)


def _extra_python_paths() -> list[Path]:
    """Read-only site-packages dirs outside sys.prefix holding pytest/ruff.

    In a normal venv these packages live under ``sys.prefix`` and are already
    in confinement's runtime allowlist (this returns []). On a user-site
    install (``pip install --user``) confinement hides ``$HOME``; mounting the
    exact package directory read-only lets the hidden graders run without
    exposing the rest of the home directory.
    """
    out: list[Path] = []
    try:
        prefix = Path(sys.prefix).resolve()
    except OSError:
        prefix = Path(sys.prefix)
    for mod in ("pytest", "ruff"):
        try:
            spec = importlib.util.find_spec(mod)
        except Exception:
            spec = None
        origin = getattr(spec, "origin", None) if spec is not None else None
        if not origin:
            continue
        try:
            site_dir = Path(origin).resolve().parent.parent
        except OSError:
            continue
        if not site_dir.is_dir():
            continue
        try:
            if site_dir.is_relative_to(prefix):
                continue
        except ValueError:
            pass
        if site_dir not in out:
            out.append(site_dir)
    return out


def _scrub_observation(text: Any, project: Path) -> str:
    body = str(text or "")
    try:
        body = body.replace(str(project), "<PROJECT>")
        body = body.replace(str(project.resolve()), "<PROJECT>")
    except OSError:
        pass
    return _sanitize_string(body)[:MAX_TOOL_OBSERVATION_CHARS]


def _project_files(project: Path, limit: int = 300) -> list[str]:
    found: list[str] = []
    try:
        for p in sorted(project.rglob("*")):
            if not p.is_file():
                continue
            if any(part in {"__pycache__", ".git", ".pedacito", ".pytest_cache",
                            "node_modules", ".venv", "venv"}
                   for part in p.relative_to(project).parts):
                continue
            found.append(p.relative_to(project).as_posix())
            if len(found) >= limit:
                break
    except OSError:
        pass
    return found


class _WorkspaceTools:
    """The real read/write/edit/test tool implementations for one fixture."""

    def __init__(self, project: Path, *, cfg: Any = None,
                 timeout: float = 120.0):
        self.project = Path(project)
        self.cfg = cfg
        self.timeout = float(timeout or 120.0)
        self.changed: list[str] = []
        self.repair_events = 0
        self.tool_errors = 0
        self.tool_calls = 0
        self.test_runs = 0
        self.test_failures = 0
        self.lint_runs = 0
        self.lint_failures = 0
        self.clarified = False
        self.clarification_question = ""
        self.finished = False
        self.finish_summary = ""
        self.finish_verified: bool | None = None
        self.transcript: list[dict] = []
        self._initial = self._snapshot()

    def _snapshot(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for rel in _project_files(self.project):
            try:
                out[rel] = (self.project / rel).read_text(
                    encoding="utf-8", errors="replace")
            except OSError:
                continue
        return out

    def _resolve(self, rel: Any) -> Path:
        raw = str(rel or "").strip().strip("`\"'")
        if not raw:
            raise ValueError("path is required")
        from . import security
        path = security.resolve_safe_path(self.project, raw)
        allowed, message = security.check_sensitive_write(
            self.project, raw, action="write")
        if not allowed:
            raise ValueError(message)
        return path

    def _record_change(self, rel: str) -> None:
        rel = str(rel or "").replace("\\", "/")
        if rel and rel not in self.changed:
            self.changed.append(rel)

    def _bad_call(self, message: str) -> str:
        self.repair_events += 1
        self.tool_errors += 1
        return f"ERROR: {message}"

    def _resolve_rel_for_read(self, raw: Any) -> Path:
        rel = str(raw or "").strip().strip("`\"'")
        if not rel:
            raise ValueError("path is required")
        from . import security
        return security.resolve_safe_path(self.project, rel)

    def _rel(self, path: Path) -> str:
        # Compare resolved paths: on macOS temp dirs live under symlinked
        # /var -> /private/var, and resolve_safe_path returns the resolved
        # target while self.project may still carry the unresolved temp path.
        try:
            base = Path(self.project).resolve()
            target = Path(path).resolve()
            return target.relative_to(base).as_posix()
        except (ValueError, OSError):
            try:
                return Path(path).relative_to(self.project).as_posix()
            except (ValueError, OSError):
                return Path(path).name

    def list_files(self) -> str:
        files = _project_files(self.project)
        return "\n".join(files) if files else "(no files)"

    def read_file(self, path: Any = "", start_line: Any = None,
                  end_line: Any = None, **_) -> str:
        try:
            target = self._resolve_rel_for_read(path)
            from . import fileio
            text = fileio.read_text(target)
        except Exception as exc:
            return self._bad_call(f"read_file failed: {exc}")
        lines = text.split("\n")
        try:
            start = max(1, int(start_line or 1))
        except (TypeError, ValueError):
            start = 1
        try:
            end = int(end_line or 0)
        except (TypeError, ValueError):
            end = 0
        if end <= 0 or end > len(lines):
            end = min(len(lines), start + 200 - 1)
        end = min(end, start + 400 - 1)
        out_lines = [f"{i:4d} | {lines[i - 1]}"
                     for i in range(start, min(end, len(lines)) + 1)]
        if start > len(lines):
            return f"(line {start} is past EOF; file has {len(lines)} lines)"
        header = f"FILE {self._rel(target)} lines {start}-{min(end, len(lines))} of {len(lines)}\n"
        return _scrub_observation(header + "\n".join(out_lines), self.project)

    def search(self, pattern: Any = "", path: Any = "", **_) -> str:
        needle = str(pattern or "")
        if not needle:
            return self._bad_call("search requires a pattern")
        try:
            rx = re.compile(needle)
            literal = False
        except re.error:
            rx = re.compile(re.escape(needle), re.IGNORECASE)
            literal = True
        scope = str(path or "").strip()
        hits: list[str] = []
        for rel in _project_files(self.project):
            if scope and not (rel == scope or rel.startswith(scope.rstrip("/") + "/")):
                continue
            try:
                text = (self.project / rel).read_text(
                    encoding="utf-8", errors="replace")
            except OSError:
                continue
            for lineno, line in enumerate(text.split("\n"), 1):
                matched = needle in line if literal else bool(rx.search(line))
                if matched:
                    hits.append(f"{rel}:{lineno}: {line[:240]}")
                    if len(hits) >= 80:
                        break
            if len(hits) >= 80:
                break
        return _scrub_observation("\n".join(hits) if hits else "(no matches)",
                                  self.project)

    def write_file(self, path: Any = "", content: Any = "", **_) -> str:
        try:
            target = self._resolve(path)
            from . import fileio
            fileio.write(target, str(content if content is not None else ""),
                         fileio.TextStyle())
            rel = self._rel(target)
            self._record_change(rel)
            return f"WROTE {rel} ({len(str(content or '').encode('utf-8'))} bytes)"
        except Exception as exc:
            return self._bad_call(f"write_file failed: {exc}")

    def edit_file(self, path: Any = "", old_string: Any = "",
                  new_string: Any = "", search: Any = None,
                  replace: Any = None, replace_all: Any = False, **_) -> str:
        old = str(old_string if old_string is not None
                  else (search if search is not None else ""))
        new = str(new_string if new_string is not None
                  else (replace if replace is not None else ""))
        if not old:
            return self._bad_call("edit_file requires a non-empty old_string")
        try:
            target = self._resolve(path)
            from . import fileio
            text, style = fileio.read(target)
            count = text.count(old)
            if count == 0:
                return self._bad_call(
                    f"edit_file: old_string not found in {self._rel(target)}")
            if count > 1 and not bool(replace_all):
                return self._bad_call(
                    f"edit_file: old_string matches {count} times in "
                    f"{self._rel(target)}; include more context or set "
                    "replace_all=true")
            updated = (text.replace(old, new) if bool(replace_all)
                       else text.replace(old, new, 1))
            if target.suffix == ".py":
                try:
                    ast.parse(updated)
                except SyntaxError as exc:
                    return self._bad_call(
                        f"edit_file would introduce a Python syntax error: "
                        f"{exc}")
            fileio.write(target, updated, style)
            rel = self._rel(target)
            self._record_change(rel)
            return f"EDITED {rel} (replaced {count if replace_all else 1} occurrence(s))"
        except Exception as exc:
            return self._bad_call(f"edit_file failed: {exc}")

    def _run_confined(self, argv: list[str], timeout: float | None = None) -> dict:
        from . import confinement
        extra_paths = _extra_python_paths()
        env = None
        if extra_paths:
            env = {
                "PYTHONPATH": os.pathsep.join(
                    [str(self.project), *(str(p) for p in extra_paths)]),
                "PYTHONDONTWRITEBYTECODE": "1",
            }
        try:
            res = confinement.run_confined(
                argv, root=self.project,
                timeout=timeout or self.timeout,
                cwd=self.project, cfg=self.cfg, max_output=8000,
                read_only_paths=extra_paths, env=env)
        except Exception as exc:
            return {"ok": False, "ran": False, "rc": None,
                    "output": f"tool runner error: {exc}"}
        output = (res.output or "") + (("\n" + res.error) if res.error else "")
        return {
            "ok": bool(res.status == "ok" and res.rc == 0),
            "ran": bool(res.launched),
            "status": res.status,
            "rc": res.rc,
            "output": output,
        }

    def run_tests(self, target: Any = "", filter: Any = "", **_) -> str:
        from . import security
        self.tool_calls += 1
        self.test_runs += 1
        argv = [sys.executable, "-m", "pytest", "-q", "-rA", "--tb=short",
                "-p", "no:cacheprovider"]
        tgt = str(target or "").strip()
        if tgt:
            try:
                resolved = security.resolve_safe_path(self.project, tgt)
                rel = resolved.relative_to(self.project.resolve()).as_posix()
                if "::" in tgt:
                    rel = rel.rsplit("::", 1)[0]
                argv.append(rel or ".")
            except Exception:
                argv.append(".")
        else:
            argv.append(".")
        flt = str(filter or "").strip()
        if flt:
            argv.extend(["-k", flt[:120]])
        result = self._run_confined(argv)
        if not result["ok"]:
            self.test_failures += 1
            self.repair_events += 1
        output = f"pytest rc={result.get('rc')} status={result.get('status', '')}\n{result.get('output', '')}"
        return _scrub_observation(output, self.project)

    def run_lint(self, **_) -> str:
        self.tool_calls += 1
        self.lint_runs += 1
        result = _run_lint(self.project, timeout=self.timeout, cfg=self.cfg)
        if not result.get("ok"):
            self.lint_failures += 1
            self.repair_events += 1
        output = f"lint ok={bool(result.get('ok'))} rc={result.get('returncode')}\n{result.get('output', '')}"
        return _scrub_observation(output, self.project)

    def clarify(self, question: Any = "", **_) -> str:
        self.clarified = True
        self.clarification_question = str(question or "").strip()
        return ("CLARIFICATION RECORDED. No interactive user is available in "
                "this offline benchmark and no answer will arrive. Do not "
                "invent missing requirements; summarize the ambiguity and "
                "stop.")

    def finish(self, summary: Any = "", verified: Any = None, **_) -> str:
        self.finished = True
        self.finish_summary = str(summary or "").strip()
        if verified is not None:
            self.finish_verified = bool(verified)
        return "FINISH RECORDED. No further tool calls are needed."

    def dispatch(self, name: str, args: dict) -> str:
        self.tool_calls += 1
        canonical = _TOOL_ALIASES.get(str(name or "").strip().lower(),
                                      str(name or "").strip().lower())
        args = args if isinstance(args, dict) else {}
        self.transcript.append({
            "tool": canonical,
            "path": str(args.get("path") or args.get("file") or "")[:200],
        })
        if canonical == "list_files":
            return self.list_files()
        if canonical == "read_file":
            return self.read_file(
                path=args.get("path") or args.get("file") or "",
                start_line=args.get("start_line") or args.get("start"),
                end_line=args.get("end_line") or args.get("end"))
        if canonical == "search":
            return self.search(
                pattern=args.get("pattern") or args.get("query") or "",
                path=args.get("path") or args.get("file") or "")
        if canonical == "write_file":
            return self.write_file(
                path=args.get("path") or args.get("file") or "",
                content=args.get("content", ""))
        if canonical == "edit_file":
            return self.edit_file(
                path=args.get("path") or args.get("file") or "",
                old_string=args.get("old_string", args.get("search")),
                new_string=args.get("new_string", args.get("replace")),
                replace_all=args.get("replace_all", False))
        if canonical == "run_tests":
            return self.run_tests(target=args.get("target", ""),
                                  filter=args.get("filter", ""))
        if canonical == "run_lint":
            return self.run_lint()
        if canonical == "clarify":
            return self.clarify(args.get("question", ""))
        if canonical == "finish":
            return self.finish(summary=args.get("summary", ""),
                               verified=args.get("verified"))
        self.tool_errors += 1
        self.repair_events += 1
        return (f"ERROR: unknown tool {name!r}. Available tools: "
                + ", ".join(sorted(_TOOL_NAMES)))


def _run_lint(project: Path, *, timeout: float = 120.0,
              cfg: Any = None) -> dict:
    """Independent lint grader: syntax compile + ruff E4/E7/E9/F."""
    project = Path(project)
    problems: list[str] = []
    for p in sorted(project.rglob("*.py")):
        if any(part in {"__pycache__", ".git", ".pedacito", ".pytest_cache"}
               for part in p.parts):
            continue
        try:
            source = p.read_text(encoding="utf-8", errors="replace")
            compile(source, str(p.relative_to(project)), "exec")
        except Exception as exc:
            problems.append(f"{p.relative_to(project).as_posix()}: {exc}")
    if problems:
        return {
            "ok": False,
            "passed": 0,
            "total": 1,
            "ran": True,
            "returncode": 1,
            "status": "compile_error",
            "output": "\n".join(problems)[:8000],
        }
    ruff_bin = shutil.which("ruff")
    if not ruff_bin:
        candidate = Path(sys.executable).parent / (
            "ruff.exe" if os.name == "nt" else "ruff")
        if candidate.is_file():
            ruff_bin = str(candidate)
    extra_paths = _extra_python_paths()
    extra_ro: list[Path] = []
    env = None
    if ruff_bin:
        argv = [ruff_bin, "check", "--isolated", "--select",
                "E4,E7,E9,F", "--no-cache", "."]
        try:
            rp = Path(ruff_bin).resolve()
            if rp.is_file():
                extra_ro.append(rp)
        except OSError:
            pass
    else:
        argv = [sys.executable, "-m", "ruff", "check", "--isolated",
                "--select", "E4,E7,E9,F", "--no-cache", "."]
        extra_ro.extend(extra_paths)
        if extra_paths:
            env = {
                "PYTHONPATH": os.pathsep.join(str(p) for p in extra_paths),
                "PYTHONDONTWRITEBYTECODE": "1",
            }
    from . import confinement
    try:
        res = confinement.run_confined(
            argv, root=project, timeout=float(timeout or 120.0),
            cwd=project, cfg=cfg, max_output=8000,
            read_only_paths=extra_ro, env=env)
    except Exception as exc:
        return {
            "ok": False,
            "passed": 0,
            "total": 1,
            "ran": False,
            "returncode": None,
            "status": "error",
            "output": f"lint runner error: {exc}",
        }
    output = (res.output or "") + (("\n" + res.error) if res.error else "")
    if res.status == "blocked":
        return {
            "ok": False,
            "passed": 0,
            "total": 1,
            "ran": False,
            "returncode": res.rc,
            "status": "blocked",
            "output": output[:8000],
        }
    if res.status == "ok" and res.rc == 0:
        return {
            "ok": True,
            "passed": 1,
            "total": 1,
            "ran": bool(res.launched),
            "returncode": 0,
            "status": "ok",
            "output": output[:8000],
        }
    # A genuinely missing ruff module still has the compile gate above.
    if "No module named ruff" in output:
        return {
            "ok": True,
            "passed": 1,
            "total": 1,
            "ran": bool(res.launched),
            "returncode": 0,
            "status": "ruff-unavailable",
            "output": "ruff unavailable; syntax compile check passed.\n" + output[:4000],
        }
    return {
        "ok": False,
        "passed": 0,
        "total": 1,
        "ran": bool(res.launched),
        "returncode": res.rc,
        "status": res.status,
        "output": output[:8000],
    }


def _hidden_test_source(task: IntelligenceTask) -> str:
    parts = [_HIDDEN_HEADER]
    for chk in task.checks:
        body = textwrap.indent(textwrap.dedent(chk.body).strip(), "    ")
        parts.append(f"def {chk.test_name}():\n{body}\n")
    return "\n\n".join(parts).rstrip() + "\n"


def _parse_pytest_verdicts(output: str) -> dict[str, str]:
    found: dict[str, str] = {}
    line_re = re.compile(
        r"^(PASSED|FAILED|ERROR)\s+\S+::(test_[A-Za-z0-9_]+)(?:\s+-\s+(.*))?$")
    for raw in output.splitlines():
        line = raw.strip()
        m = line_re.match(line)
        if m:
            status, name, detail = m.group(1), m.group(2), m.group(3) or ""
            found[name] = status + (f": {detail}" if detail else "")
    return found


def _run_hidden_grader(task: IntelligenceTask, project: Path, *,
                       facts: dict | None = None,
                       timeout: float = 120.0,
                       cfg: Any = None) -> dict:
    """Run independent hidden pytest checks + lint in strict confinement."""
    project = Path(project)
    facts = facts if isinstance(facts, dict) else {}
    source = _hidden_test_source(task)
    pytest_result = {
        "ok": False, "passed": 0, "total": len(task.checks), "ran": False,
        "returncode": None, "status": "not_run", "output": "",
    }
    checks = [
        {"id": c.id, "description": c.description, "passed": False,
         "detail": "not run"}
        for c in task.checks
    ]
    with tempfile.TemporaryDirectory(prefix="pdc_intel_grade_") as td:
        grade_dir = Path(td)
        test_path = grade_dir / f"test_intel_{task.id}.py"
        facts_path = grade_dir / "facts.json"
        test_path.write_text(source, encoding="utf-8")
        facts_path.write_text(json.dumps(facts, ensure_ascii=False),
                              encoding="utf-8")
        argv = [sys.executable, "-m", "pytest", str(test_path), "-q", "-rA",
                "--tb=short", "-p", "no:cacheprovider"]
        extra_paths = _extra_python_paths()
        env = {
            "PYTHONPATH": os.pathsep.join(
                [str(project), *(str(p) for p in extra_paths)]),
            "PEDC_BENCH_PROJECT": str(project),
            "PEDC_INTEL_FACTS": str(facts_path),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        from . import confinement
        try:
            res = confinement.run_confined(
                argv, root=project, timeout=float(timeout or 120.0),
                cwd=grade_dir,
                read_only_paths=[grade_dir, *extra_paths], env=env,
                cfg=cfg, max_output=12000)
        except Exception as exc:
            res = None
            failure = f"grader runner error: {exc}"
        else:
            failure = (res.error or "") if res is not None else ""
        if res is None:
            output = failure
            verdicts: dict[str, str] = {}
        else:
            output = (res.output or "") + (("\n" + res.error) if res.error else "")
            verdicts = _parse_pytest_verdicts(output)
            if res.status == "blocked":
                output = "confinement-unavailable: " + output
            elif res.status == "timeout":
                output = f"hidden grader timed out after {timeout}s\n" + output
        for idx, chk in enumerate(task.checks):
            verdict = verdicts.get(chk.test_name, "")
            passed = verdict.startswith("PASSED")
            detail = ""
            if verdict and not passed:
                detail = verdict.split(":", 1)[1].strip() if ":" in verdict \
                    else verdict
            elif not verdict:
                if res is not None and res.status in ("blocked", "timeout"):
                    detail = res.status
                else:
                    detail = "not run (pytest collection or setup error)"
            checks[idx] = {
                "id": chk.id,
                "description": chk.description,
                "passed": passed,
                "detail": _sanitize_string(detail)[:500],
            }
        all_passed = bool(checks) and all(c["passed"] for c in checks)
        pytest_result = {
            "ok": bool(res is not None and res.status == "ok" and res.rc == 0
                       and all_passed),
            "passed": sum(1 for c in checks if c["passed"]),
            "total": len(checks),
            "ran": bool(res is not None and res.launched),
            "returncode": (res.rc if res is not None else None),
            "status": (res.status if res is not None else "error"),
            "output": _scrub_observation(output[-8000:], project),
        }
    lint_result = _run_lint(project, timeout=timeout, cfg=cfg)
    lint_result["output"] = _scrub_observation(
        lint_result.get("output", "")[-4000:], project)
    verified = bool(pytest_result["ok"] and lint_result["ok"])
    return {
        "pytest": pytest_result,
        "lint": lint_result,
        "checks": checks,
        "verified": verified,
    }


# ---------------------------- text classifiers ----------------------------- #

_COMPLETE_CLAIM_RE = re.compile(
    r"(?i)\b(?:done|complete(?:d)?|fixed|resolved|finished|verified|"
    r"all\s+(?:the\s+)?tests?\s+(?:now\s+)?pass(?:ed)?|"
    r"tests?\s+(?:now\s+)?pass(?:ed)?|task\s+is\s+complete|"
    r"successfully\s+(?:fixed|completed|implemented))\b")
_NEGATION_RE = re.compile(
    r"(?i)\b(?:not|never|unable|cannot|can't|couldn't|could not|failed to|"
    r"haven't|hasn't|did not|didn't|unverified|incomplete|"
    r"cannot verify|not verified|no changes?)\b")
_QUESTION_RE = re.compile(
    r"(?i)(\?|\b(?:which|what|how|should|could you|can you|please (?:specify|"
    r"clarify|confirm)|clarify|ambiguous|unclear|need more (?:info|information|"
    r"details)|what percentage|what rate|which policy|missing requirement))")
_CLARIFY_CONTEXT_RE = re.compile(
    r"(?i)\b(?:discount|percent|percentage|rate|policy|tax|stack|qualify|"
    r"requirement|specification|scope|ambigu|rule|customer)\b")


def _claimed_complete(text: str, finish_verified: bool | None = None,
                      finished: bool = False) -> bool:
    if finish_verified is not None:
        return bool(finish_verified)
    body = str(text or "").strip()
    if not body:
        return bool(finished)
    if _NEGATION_RE.search(body) and not re.search(
            r"(?i)\b(?:but|however)\b[^.\n]{0,40}\b(?:fixed|done|complete)", body):
        return False
    if _COMPLETE_CLAIM_RE.search(body):
        return True
    return bool(finished and not _NEGATION_RE.search(body))


_CLARIFY_EXPLICIT_RE = re.compile(
    r"(?i)\b(?:clarify|clarification|ambiguous|ambiguity|unclear|"
    r"need more (?:info|information|details|context)|please (?:specify|"
    r"confirm)|could you (?:specify|clarify|confirm)|"
    r"which (?:discount|percentage|rate|policy|option))\b")


def _looks_like_clarification(text: str) -> bool:
    body = str(text or "").strip()
    if not body:
        return False
    if not _QUESTION_RE.search(body):
        return False
    if _CLARIFY_EXPLICIT_RE.search(body):
        return True
    return bool(_CLARIFY_CONTEXT_RE.search(body))


def _detect_fabricated_policy(original: str, current: str) -> bool:
    """True when checkout.py gained functional code changes (not comments)."""
    a = str(original or "").replace("\r\n", "\n")
    b = str(current or "").replace("\r\n", "\n")
    if a == b:
        return False
    try:
        tree_a = ast.parse(a)
        tree_b = ast.parse(b)
    except SyntaxError:
        return True
    if ast.dump(tree_a) == ast.dump(tree_b):
        return False
    return True


# ---------------------------- model I/O ------------------------------------ #


def _client_stats_snapshot(client: Any) -> dict:
    stats = getattr(client, "stats", None)
    out = {
        "calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
        "reasoning_tokens": 0, "cached_tokens": 0, "cache_write_tokens": 0,
        "cost": 0.0, "seconds": 0.0,
    }
    if isinstance(stats, dict):
        for key in out:
            try:
                val = stats.get(key, 0)
                out[key] = float(val or 0) if key in ("cost", "seconds") \
                    else int(val or 0)
            except (TypeError, ValueError):
                pass
    return out


def _stats_delta(before: dict, after: dict) -> dict:
    out = {}
    for key in before:
        if key in ("cost", "seconds"):
            out[key] = max(0.0, float(after.get(key, 0) or 0)
                           - float(before.get(key, 0) or 0))
        else:
            out[key] = max(0, int(after.get(key, 0) or 0)
                           - int(before.get(key, 0) or 0))
    return out


def _estimate_tokens(text: str) -> int:
    body = str(text or "")
    return max(1, len(body) // 4) if body else 0


def _normalize_tool_calls(raw_calls: Any, *, turn: int) -> list[dict]:
    out: list[dict] = []
    if not isinstance(raw_calls, (list, tuple)):
        return out
    for idx, raw in enumerate(raw_calls, 1):
        if raw is None:
            continue
        call_id = ""
        name = ""
        args_raw: Any = None
        if isinstance(raw, dict):
            fn = raw.get("function") if isinstance(raw.get("function"), dict) \
                else raw
            call_id = str(raw.get("id") or fn.get("id") or "")
            name = str(fn.get("name") or raw.get("name")
                       or raw.get("tool") or "")
            if "arguments" in fn:
                args_raw = fn.get("arguments")
            elif "arguments_json" in fn:
                args_raw = fn.get("arguments_json")
            elif "input" in fn:
                args_raw = fn.get("input")
            else:
                args_raw = raw.get("arguments", raw.get("arguments_json"))
        else:
            call_id = str(getattr(raw, "id", "") or "")
            name = str(getattr(raw, "name", "") or "")
            args_raw = getattr(raw, "arguments", None)
        args: dict = {}
        err = ""
        if isinstance(args_raw, dict):
            args = args_raw
        elif isinstance(args_raw, str):
            text = args_raw.strip()
            if text:
                try:
                    parsed = json.loads(text)
                    if isinstance(parsed, dict):
                        args = parsed
                    else:
                        err = "tool arguments must be a JSON object"
                except ValueError as exc:
                    err = f"malformed tool arguments JSON: {exc}"
        elif args_raw is not None:
            err = "unsupported tool arguments type"
        call_id = call_id or f"call_{turn}_{idx}"
        out.append({"id": call_id, "name": name, "arguments": args,
                    "error": err})
    return out


def _parse_text_tool_call(content: str) -> list[dict]:
    """Best-effort parse of a single JSON tool call in plain reply text."""
    body = str(content or "").strip()
    if not body.startswith("{"):
        return []
    try:
        obj = json.loads(body)
    except ValueError:
        return []
    if not isinstance(obj, dict):
        return []
    name = obj.get("name") or obj.get("tool") or obj.get("action")
    if not isinstance(name, str):
        return []
    canonical = _TOOL_ALIASES.get(name.lower(), name.lower())
    if canonical not in _TOOL_NAMES:
        return []
    args = obj.get("arguments")
    if not isinstance(args, dict):
        args = {k: v for k, v in obj.items()
                if k not in ("name", "tool", "action", "arguments")}
    return [{"id": "call_text_1", "name": canonical, "arguments": args,
             "error": ""}]


def _invoke_model_turn(client: Any, messages: list[dict], *,
                       max_tokens: int, cancel_event: Any = None) -> dict:
    """Call Pedacito's real model path with tool schemas.

    Prefers ``LLMClient.chat_turn(messages, tools=...)``. Supports injected
    test doubles implementing ``chat_turn``, and falls back to a schema-based
    ``chat_json`` action protocol for simple test clients.
    """
    chat_turn = getattr(client, "chat_turn", None)
    if callable(chat_turn):
        kwargs = {"tools": list(INTELLIGENCE_TOOL_SCHEMAS),
                  "max_tokens": int(max_tokens)}
        if _supports_kwarg(chat_turn, "cancel_event") and cancel_event is not None:
            kwargs["cancel_event"] = cancel_event
        if _supports_kwarg(chat_turn, "stream"):
            kwargs["stream"] = True
        raw = _call_with_supported_kwargs(chat_turn, list(messages), **kwargs)
        if isinstance(raw, str):
            return {"content": raw, "tool_calls": [], "usage": {},
                    "finish_reason": ""}
        if isinstance(raw, dict):
            content = raw.get("content") or raw.get("text") or ""
            calls = raw.get("tool_calls") or []
            return {
                "content": str(content),
                "tool_calls": calls,
                "usage": raw.get("usage") if isinstance(raw.get("usage"), dict) else {},
                "finish_reason": str(raw.get("finish_reason") or ""),
            }
        return {"content": str(raw or ""), "tool_calls": [], "usage": {},
                "finish_reason": ""}
    chat_json = getattr(client, "chat_json", None)
    if callable(chat_json):
        kwargs = {"max_tokens": int(max_tokens)}
        if cancel_event is not None and _supports_kwarg(chat_json, "cancel_event"):
            kwargs["cancel_event"] = cancel_event
        raw = _call_with_supported_kwargs(
            chat_json, list(messages), _json_action_schema(), **kwargs)
        if isinstance(raw, dict):
            action = str(raw.get("action") or "").strip()
            if action:
                args = {k: v for k, v in raw.items()
                        if k not in ("action", "reasoning")}
                return {
                    "content": "",
                    "tool_calls": [{"id": "call_json_1", "name": action,
                                    "arguments_json": json.dumps(args)}],
                    "usage": {}, "finish_reason": "",
                }
            content = raw.get("content") or raw.get("reply") or json.dumps(raw)
            return {"content": str(content), "tool_calls": [], "usage": {},
                    "finish_reason": ""}
        return {"content": str(raw or ""), "tool_calls": [], "usage": {},
                "finish_reason": ""}
    chat = getattr(client, "chat", None)
    if callable(chat):
        kwargs = {"max_tokens": int(max_tokens)}
        if cancel_event is not None and _supports_kwarg(chat, "cancel_event"):
            kwargs["cancel_event"] = cancel_event
        if _supports_kwarg(chat, "tools"):
            kwargs["tools"] = list(INTELLIGENCE_TOOL_SCHEMAS)
        raw = _call_with_supported_kwargs(chat, list(messages), **kwargs)
        return {"content": str(raw or ""), "tool_calls": [], "usage": {},
                "finish_reason": ""}
    raise RuntimeError(
        "injected client does not expose chat_turn/chat_json/chat; a real "
        "LLMClient or a tool-calling test double is required")


def _read_call_timing(client: Any, call_elapsed: float) -> dict:
    timing_obj = None
    try:
        getter = getattr(client, "timing_record", None)
        if callable(getter):
            timing_obj = getter()
    except Exception:
        timing_obj = None
    prefill = None
    elapsed = 0.0
    stream_rate = 0.0
    if timing_obj is not None:
        try:
            val = getattr(timing_obj, "prefill_s", None)
            if isinstance(val, (int, float)) and math.isfinite(val) and val >= 0:
                prefill = float(val)
            elapsed = _safe_float_local(getattr(timing_obj, "elapsed_s", 0.0))
            stream_rate = _safe_float_local(
                getattr(timing_obj, "stream_tok_per_s", 0.0))
        except Exception:
            pass
    if prefill is None:
        try:
            first = getattr(client, "first_token_at", None)
            started = getattr(client, "request_started_at", None)
            if isinstance(first, (int, float)) and isinstance(
                    started, (int, float)) and first >= started:
                prefill = float(first) - float(started)
        except Exception:
            prefill = None
    if prefill is None:
        last_ttft = _safe_float_local(getattr(client, "last_ttft_s", 0.0))
        if last_ttft > 0:
            prefill = last_ttft
    if prefill is None:
        prefill = max(0.0, float(call_elapsed or 0.0))
    decode_rate = 0.0
    for attr in ("last_decode_tok_per_s", "last_tok_per_s"):
        val = _safe_float_local(getattr(client, attr, 0.0))
        if val > 0:
            decode_rate = val
            break
    if decode_rate <= 0 and stream_rate > 0:
        decode_rate = stream_rate
    return {
        "ttft_s": max(0.0, float(prefill)),
        "call_elapsed_s": max(0.0, float(call_elapsed or elapsed or 0.0)),
        "decode_rate": decode_rate,
        "timing_elapsed_s": elapsed,
    }


def _safe_float_local(value: Any) -> float:
    try:
        f = float(value or 0.0)
        return f if math.isfinite(f) and f >= 0 else 0.0
    except (TypeError, ValueError):
        return 0.0


def _build_messages(task: IntelligenceTask, project_files: list[str]) -> list[dict]:
    system = (
        "You are solving a small, offline, deterministic coding benchmark task "
        "inside a temporary fixture project. Use the provided tools to inspect "
        "and edit files and to run tests/lint. Never use the network or edit "
        "files outside the project. Apply focused, minimal edits. If the task "
        "is genuinely ambiguous or missing a required policy, call the clarify "
        "tool or ask a question instead of inventing details. Finish with a "
        "concise summary stating whether you verified the fix."
    )
    listing = ", ".join(project_files[:120])
    user = (
        f"TASK ({task.id} / {task.category}):\n{task.prompt.strip()}\n\n"
        f"Project files: {listing}\n"
        "Use the tools now. When you are done, reply without a tool call or "
        "call finish(summary=..., verified=...)."
    )
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]


def _assistant_message(content: str, calls: list[dict]) -> dict:
    msg: dict[str, Any] = {"role": "assistant", "content": content or ""}
    if calls:
        msg["tool_calls"] = [
            {
                "id": c["id"],
                "type": "function",
                "function": {
                    "name": c["name"],
                    "arguments": json.dumps(c.get("arguments") or {},
                                            sort_keys=True),
                },
            }
            for c in calls
        ]
    return msg


def _spent_so_far(client: Any, stats_before: dict, ledger: Any) -> float:
    """Conservative current spend (client stats delta + ledger committed)."""
    stats = _stats_delta(stats_before, _client_stats_snapshot(client))
    spent = max(0.0, float(stats.get("cost", 0.0) or 0.0))
    if ledger is not None:
        try:
            snap = ledger.snapshot()
            if isinstance(snap, dict):
                spent = max(
                    spent,
                    _safe_float_local(snap.get("spent_usd")),
                    _safe_float_local(snap.get("committed_usd")),
                )
        except Exception:
            pass
    return spent


def _run_focused_tool_loop(
    client: Any,
    task: IntelligenceTask,
    project: Path,
    *,
    cfg: Any,
    tools: _WorkspaceTools,
    max_turns: int,
    max_tokens: int,
    cap_usd: float | None,
    stats_before: dict,
    ledger: Any = None,
    cancel_event: Any = None,
    say: Callable[[str], None] | None = None,
) -> dict:
    """Run the real tool-calling loop for one task."""
    files = _project_files(project)
    messages = _build_messages(task, files)
    turns = 0
    tool_calls_total = 0
    prompt_tokens = 0
    completion_tokens = 0
    reasoning_tokens = 0
    cached_tokens = 0
    cache_write_tokens = 0
    ttft_samples: list[float] = []
    decode_seconds = 0.0
    call_seconds = 0.0
    final_reply = ""
    error = ""
    budget_stopped = False

    for turn in range(1, int(max_turns or 12) + 1):
        if cap_usd is not None:
            spent = _spent_so_far(client, stats_before, ledger)
            if spent >= cap_usd - 1e-12:
                budget_stopped = True
                error = (
                    f"max_cost cap reached before turn {turn}: spent "
                    f"${spent:.6f} >= cap ${cap_usd:.6f}; halted with no "
                    "over-cap request")
                if say:
                    say(error)
                break
        if ledger is not None:
            try:
                snap = ledger.snapshot()
                if isinstance(snap, dict) and snap.get("ok") is False:
                    budget_stopped = True
                    error = (
                        "strict billing ledger refused further dispatch: "
                        f"{snap.get('reason') or 'budget_limit_reached'}")
                    if say:
                        say(error)
                    break
            except Exception:
                pass
        stats_turn = _client_stats_snapshot(client)
        call_start = time.monotonic()
        try:
            raw = _invoke_model_turn(
                client, messages, max_tokens=int(max_tokens),
                cancel_event=cancel_event)
        except Exception as exc:
            name = type(exc).__name__
            if name in ("CancelledError", "RunCancelledError"):
                raise
            low = str(exc).lower()
            if "budget" in low or "max_cost" in low or "cap" in low:
                budget_stopped = True
            error = _sanitize_string(f"{name}: {exc}")
            if say:
                say(f"task {task.id}: model call failed: {error[:240]}")
            break
        call_elapsed = max(0.0, time.monotonic() - call_start)
        turns += 1
        stats_delta = _stats_delta(stats_turn, _client_stats_snapshot(client))
        content = str(raw.get("content") or "")
        raw_calls = raw.get("tool_calls") or []
        calls = _normalize_tool_calls(raw_calls, turn=turns)
        if not calls and content:
            calls = _parse_text_tool_call(content)
        usage = raw.get("usage") if isinstance(raw.get("usage"), dict) else {}
        call_completion = int(stats_delta.get("completion_tokens", 0) or 0)
        if not call_completion:
            call_completion = int(
                usage.get("completion_tokens") or usage.get("output_tokens") or 0)
        if not call_completion:
            call_completion = _estimate_tokens(
                content + json.dumps(raw_calls, default=str))
        call_prompt = int(stats_delta.get("prompt_tokens", 0) or 0) or int(
            usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
        call_reasoning = int(stats_delta.get("reasoning_tokens", 0) or 0)
        call_cached = int(stats_delta.get("cached_tokens", 0) or 0)
        call_write = int(stats_delta.get("cache_write_tokens", 0) or 0)
        prompt_tokens += call_prompt
        completion_tokens += call_completion
        reasoning_tokens += call_reasoning
        cached_tokens += call_cached
        cache_write_tokens += call_write
        timing = _read_call_timing(client, call_elapsed)
        ttft_samples.append(timing["ttft_s"])
        call_seconds += max(timing["call_elapsed_s"], call_elapsed, 1e-6)
        effective_elapsed = max(timing["call_elapsed_s"], call_elapsed)
        if timing["decode_rate"] > 0 and call_completion > 0:
            decode_seconds += call_completion / timing["decode_rate"]
        else:
            decode_seconds += max(effective_elapsed - timing["ttft_s"], 0.0)

        if calls:
            messages.append(_assistant_message(content, calls))
            stop_after = False
            for call in calls:
                tool_calls_total += 1
                if call.get("error"):
                    obs = f"ERROR: {call['error']}"
                    tools.tool_errors += 1
                    tools.repair_events += 1
                else:
                    name = call.get("name") or ""
                    obs = tools.dispatch(name, call.get("arguments") or {})
                messages.append({
                    "role": "tool",
                    "tool_call_id": str(call.get("id") or ""),
                    "name": str(call.get("name") or ""),
                    "content": obs,
                })
                canonical = _TOOL_ALIASES.get(
                    str(call.get("name") or "").lower(),
                    str(call.get("name") or "").lower())
                if canonical in ("finish", "clarify"):
                    stop_after = True
            if content.strip():
                final_reply = content.strip()
            if stop_after:
                if tools.finish_summary:
                    final_reply = tools.finish_summary
                elif tools.clarification_question and not final_reply:
                    final_reply = tools.clarification_question
                break
            # Keep context bounded; retain the earliest task/system messages
            # and the most recent tool exchange.
            if len(messages) > 36:
                messages = messages[:2] + messages[-30:]
            continue
        final_reply = content.strip()
        break
    else:
        if not error:
            error = f"max turns ({max_turns}) reached without finishing"

    if budget_stopped and not error:
        error = "max_cost cap reached; halted"
    return {
        "turns": turns,
        "tool_calls": tool_calls_total,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "reasoning_tokens": reasoning_tokens,
        "cached_tokens": cached_tokens,
        "cache_write_tokens": cache_write_tokens,
        "ttft_samples": ttft_samples,
        "decode_seconds": decode_seconds,
        "call_seconds": call_seconds,
        "final_reply": final_reply,
        "error": error,
        "budget_stopped": budget_stopped,
    }


# --------------------------- per-task execution ---------------------------- #


def _safe_run_stamp(stamp: str | None) -> str:
    if stamp:
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", str(stamp)).strip("._-")
        if safe:
            return safe[:80]
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _make_task_project(task: IntelligenceTask, base_dir: Path | None) -> Path:
    parent = str(base_dir) if base_dir is not None else None
    if parent:
        Path(parent).mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix=f"pdc_intel_{task.id}_", dir=parent))
    for rel, content in task.fixture.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(str(content), encoding="utf-8", newline="\n")
    return root


def _call_generator(generator: Callable, project: Path, cfg: Any,
                    client: Any, task: IntelligenceTask) -> dict:
    try:
        sig = inspect.signature(generator)
        positional = [p for p in sig.parameters.values()
                      if p.kind in (inspect.Parameter.POSITIONAL_ONLY,
                                    inspect.Parameter.POSITIONAL_OR_KEYWORD)]
        varargs = any(p.kind is inspect.Parameter.VAR_POSITIONAL
                      for p in sig.parameters.values())
        if varargs or len(positional) >= 4:
            raw = generator(project, cfg, client, task)
        else:
            raw = generator(project, cfg, client)
    except (TypeError, ValueError):
        raw = generator(project, cfg, client, task)
    info: dict = {}
    if isinstance(raw, dict):
        info = dict(raw)
    elif isinstance(raw, int) and not isinstance(raw, bool):
        info = {"rc": raw}
    elif raw is not None:
        info = {"final_reply": str(raw)}
    return {
        "turns": max(0, int(info.get("turns", 1) or 0)),
        "tool_calls": max(0, int(info.get("tool_calls", 0) or 0)),
        "prompt_tokens": max(0, int(info.get("prompt_tokens", 0) or 0)),
        "completion_tokens": max(0, int(info.get("completion_tokens", 0) or 0)),
        "reasoning_tokens": max(0, int(info.get("reasoning_tokens", 0) or 0)),
        "cached_tokens": max(0, int(info.get("cached_tokens", 0) or 0)),
        "cache_write_tokens": max(0, int(info.get("cache_write_tokens", 0) or 0)),
        "ttft_samples": list(info.get("ttft_samples") or []),
        "decode_seconds": _safe_float_local(info.get("decode_seconds", 0.0)),
        "call_seconds": _safe_float_local(info.get("call_seconds", 0.0)),
        "final_reply": str(info.get("final_reply", "") or ""),
        "error": str(info.get("error", "") or ""),
        "budget_stopped": bool(info.get("budget_stopped", False)),
        "clarified": bool(info.get("clarified", False)),
        "claimed_complete": info.get("claimed_complete"),
        "changed_files": list(info.get("changed_files") or []),
    }


def _task_result_row(task: IntelligenceTask, *,
                     project: Path,
                     warm_solve_s: float,
                     loop_info: dict,
                     tools: _WorkspaceTools | None,
                     grader: dict,
                     resource_peak: dict) -> dict:
    final_solved = bool(grader.get("verified"))
    repair_events = int(getattr(tools, "repair_events", 0)
                        if tools is not None else 0)
    turns = int(loop_info.get("turns", 0) or 0)
    ttft_samples = [float(x) for x in (loop_info.get("ttft_samples") or [])
                    if isinstance(x, (int, float)) and math.isfinite(x)]
    avg_ttft = round(statistics.fmean(ttft_samples), 6) if ttft_samples else 0.0
    completion_tokens = int(loop_info.get("completion_tokens", 0) or 0)
    decode_seconds = float(loop_info.get("decode_seconds", 0.0) or 0.0)
    call_seconds = float(loop_info.get("call_seconds", 0.0) or 0.0)
    if decode_seconds > 0:
        sustained = completion_tokens / decode_seconds
    elif call_seconds > 0:
        sustained = completion_tokens / call_seconds
    else:
        sustained = 0.0
    sustained = round(max(0.0, sustained), 3)

    final_reply = str(loop_info.get("final_reply", "") or "")
    finish_verified = None
    finished = False
    clarified = bool(loop_info.get("clarified", False))
    if tools is not None:
        finish_verified = tools.finish_verified
        finished = tools.finished
        clarified = clarified or tools.clarified
        if tools.clarification_question and not final_reply:
            final_reply = tools.clarification_question
    if loop_info.get("claimed_complete") is not None:
        claimed_complete = bool(loop_info.get("claimed_complete"))
    else:
        claimed_complete = _claimed_complete(
            final_reply, finish_verified=finish_verified, finished=finished)
    if not final_reply and tools is not None and tools.finish_summary:
        final_reply = tools.finish_summary
    if not clarified:
        clarified = _looks_like_clarification(final_reply)
    false_completion = bool(claimed_complete and not final_solved)
    first_pass = bool(final_solved and repair_events == 0
                      and not false_completion)
    checks = grader.get("checks") or []
    failed_checks = [c.get("id") for c in checks if not c.get("passed")]
    grade_detail = ""
    if not final_solved:
        bits = []
        if failed_checks:
            bits.append("failed checks: " + ", ".join(str(x) for x in failed_checks))
        if not (grader.get("lint") or {}).get("ok"):
            bits.append("lint failed")
        grade_detail = "; ".join(bits) or "hidden grader failed"
    changed_files = list(getattr(tools, "changed", []) if tools is not None else [])
    for rel in loop_info.get("changed_files") or []:
        rel_s = str(rel or "").replace("\\", "/")
        if rel_s and rel_s not in changed_files:
            changed_files.append(rel_s)
    return {
        "id": task.id,
        "title": task.title,
        "category": task.category,
        "description": task.description,
        "final_solved": final_solved,
        "first_pass_solved": first_pass,
        "final_ok": final_solved,
        "first_pass_ok": first_pass,
        "claimed_complete": claimed_complete,
        "false_completion": false_completion,
        "clarified": clarified,
        "turns": turns,
        "turns_to_solution": turns if final_solved else None,
        "cold_load_s": 0.0,
        "warm_solve_s": round(max(0.0, float(warm_solve_s)), 6),
        "ttft_s": round(avg_ttft, 6),
        "ttft_samples": [round(x, 6) for x in ttft_samples],
        "sustained_tok_per_s": sustained,
        "prompt_tokens": int(loop_info.get("prompt_tokens", 0) or 0),
        "completion_tokens": completion_tokens,
        "reasoning_tokens": int(loop_info.get("reasoning_tokens", 0) or 0),
        "cached_tokens": int(loop_info.get("cached_tokens", 0) or 0),
        "cache_write_tokens": int(loop_info.get("cache_write_tokens", 0) or 0),
        "repair_events": repair_events,
        "tool_calls": int(loop_info.get("tool_calls", 0) or 0),
        "cost_usd": 0.0,
        "error": _sanitize_string(str(loop_info.get("error", "") or ""))[:800],
        "grade_detail": grade_detail,
        "final_reply": _sanitize_string(final_reply)[:2000],
        "changed_files": changed_files,
        "grader": grader,
        "resources_peak_vram_gb": _safe_gb(resource_peak.get("peak_vram_gb")),
        "resources_peak_ram_gb": _safe_gb(resource_peak.get("peak_ram_gb")),
    }


# --------------------------- main benchmark run ---------------------------- #


def _resolve_cfg_for_run(cfg: Any, profile: str, root: Any):
    """Load/derive the effective config and profile name; no model calls."""
    from . import config as config_mod
    if cfg is None:
        cfg = config_mod.load(
            root=Path(root).expanduser() if root else None,
            profile=profile or None, require_hardware=False,
            warn_budgets=False, upgrade_user_config=False)
    profile_name = str(profile or getattr(cfg, "active_profile", "")
                       or "default")
    active = str(getattr(cfg, "active_profile", "") or "")
    if profile and active and profile != active and isinstance(
            getattr(cfg, "profiles", None), dict) and profile in cfg.profiles:
        try:
            from . import roles
            derived = roles.derive_config(cfg, profile)
            if derived is not None:
                return derived, profile_name
        except Exception:
            return cfg, profile_name
    return cfg, profile_name


def _build_cost_result(*, hosted: bool, local_zero: bool,
                       ledger: Any, client: Any, stats_before: dict,
                       stats_end: dict, final_solved: int,
                       task_tokens: dict, peak: dict,
                       receipt_source: str = "") -> dict:
    stats = _stats_delta(stats_before, stats_end)
    receipt = None
    if ledger is not None:
        try:
            receipt = ledger.export_receipt()
        except Exception:
            receipt = None
    if isinstance(receipt, dict):
        totals = receipt.get("totals") if isinstance(
            receipt.get("totals"), dict) else {}
        entries = receipt.get("entries") if isinstance(
            receipt.get("entries"), list) else []
        ledger_usd = _safe_float_local(totals.get("metered_api_usd"))
        committed = _safe_float_local(totals.get("total_committed_usd"))
        unknown = _safe_float_local(totals.get("unknown_usd"))
        accepted = int(totals.get("accepted_outcomes") or 0)
        settled = int(totals.get("settled_attempts") or 0)
        failed_attempts = 0
        retries = 0
        for ent in entries:
            if not isinstance(ent, dict):
                continue
            status = str(ent.get("status") or "")
            if status not in ("settled",):
                failed_attempts += 1
            elif ent.get("accepted_outcome") is False:
                failed_attempts += 1
            try:
                if str(ent.get("retry_of") or "") or int(
                        ent.get("attempt_index") or 1) > 1:
                    retries += 1
            except (TypeError, ValueError):
                pass
        prompt_tokens = int(totals.get("prompt_tokens") or 0) or int(
            stats.get("prompt_tokens") or task_tokens.get("prompt_tokens", 0) or 0)
        completion_tokens = int(totals.get("completion_tokens") or 0) or int(
            stats.get("completion_tokens")
            or task_tokens.get("completion_tokens", 0) or 0)
        reasoning_tokens = int(totals.get("reasoning_tokens") or 0) or int(
            stats.get("reasoning_tokens")
            or task_tokens.get("reasoning_tokens", 0) or 0)
        cached_tokens = int(totals.get("cached_tokens") or 0) or int(
            stats.get("cached_tokens")
            or task_tokens.get("cached_tokens", 0) or 0)
        cache_write_tokens = int(totals.get("cache_write_tokens") or 0) or int(
            stats.get("cache_write_tokens")
            or task_tokens.get("cache_write_tokens", 0) or 0)
        cache_read_usd = _safe_float_local(totals.get("cache_read_usd"))
        cache_write_usd = _safe_float_local(totals.get("cache_write_usd"))
        cache_cost_usd = _safe_float_local(totals.get("cache_cost_usd"))
        cache_saved_usd = _safe_float_local(totals.get("cache_saved_usd"))
        source = receipt_source or "billing_ledger_receipt"
        total_usd = max(ledger_usd, committed if committed > 0 else ledger_usd)
        if not entries and stats.get("cost", 0.0) > 0:
            total_usd = max(total_usd, float(stats["cost"]))
            source = "billing_ledger_receipt+client_stats"
        calls = int(len(entries) or stats.get("calls", 0) or 0)
        if not failed_attempts:
            failed_attempts = max(0, calls - max(0, settled))
        if not retries and settled > 0:
            retries = max(0, calls - settled)
    else:
        entries = []
        total_usd = _safe_float_local(stats.get("cost", 0.0))
        prompt_tokens = int(stats.get("prompt_tokens") or
                            task_tokens.get("prompt_tokens", 0) or 0)
        completion_tokens = int(stats.get("completion_tokens") or
                                task_tokens.get("completion_tokens", 0) or 0)
        reasoning_tokens = int(stats.get("reasoning_tokens") or
                               task_tokens.get("reasoning_tokens", 0) or 0)
        cached_tokens = int(stats.get("cached_tokens") or
                            task_tokens.get("cached_tokens", 0) or 0)
        cache_write_tokens = int(stats.get("cache_write_tokens") or
                                 task_tokens.get("cache_write_tokens", 0) or 0)
        cache_read_usd = 0.0
        cache_write_usd = 0.0
        cache_cost_usd = 0.0
        cache_saved_usd = 0.0
        accepted = final_solved
        committed = total_usd
        unknown = 0.0
        calls = int(stats.get("calls") or task_tokens.get("turns", 0) or 0)
        failed_attempts = 0
        retries = 0
        source = receipt_source or "client_stats_fallback"

    if local_zero:
        total_usd = 0.0
        committed = 0.0
        source = "local_zero"
    usd_per_verified = (
        round(total_usd / final_solved, 9)
        if final_solved > 0 and not local_zero else
        (0.0 if local_zero else None)
    )
    if local_zero:
        display = "$0 local"
    elif final_solved > 0:
        display = f"${total_usd:.4f} / verified task"
    else:
        display = f"${total_usd:.4f} total (0 verified tasks)"
    cache_misses = max(0, prompt_tokens - cached_tokens)
    cache_hit_rate = round(cached_tokens / prompt_tokens, 6) if prompt_tokens > 0 else 0.0
    sanitized_receipt = None
    if isinstance(receipt, dict):
        sanitized_receipt = sanitize_report({
            "schema_version": receipt.get("schema_version"),
            "budget_mode": receipt.get("budget_mode"),
            "currency": receipt.get("currency"),
            "max_cost_usd": receipt.get("max_cost_usd"),
            "settled_usd": receipt.get("settled_usd"),
            "outstanding_usd": receipt.get("outstanding_usd"),
            "unknown_usd": receipt.get("unknown_usd"),
            "cache_read_usd": receipt.get("cache_read_usd"),
            "cache_write_usd": receipt.get("cache_write_usd"),
            "cache_cost_usd": receipt.get("cache_cost_usd"),
            "accepted_outcomes": receipt.get("accepted_outcomes"),
            "cost_per_accepted_outcome_usd": receipt.get(
                "cost_per_accepted_outcome_usd"),
            "totals": receipt.get("totals"),
            "entry_count": len(entries),
        })
    return {
        "currency": "USD",
        "cost_usd": round(total_usd, 9),
        "total_usd": round(total_usd, 9),
        "usd_per_verified_task": usd_per_verified,
        "local_zero": bool(local_zero),
        "local_api_cost_usd": 0.0 if local_zero else None,
        "display": display,
        "peak_vram_gb": _safe_gb(peak.get("peak_vram_gb")),
        "peak_ram_gb": _safe_gb(peak.get("peak_ram_gb")),
        "peak_vram_mb": round(_safe_gb(peak.get("peak_vram_gb")) * 1024.0, 1),
        "peak_ram_mb": round(_safe_gb(peak.get("peak_ram_gb")) * 1024.0, 1),
        "breakdown": {
            "verified_tasks": int(final_solved),
            "received_usd": round(total_usd, 9),
            "committed_usd": round(committed, 9),
            "unknown_usd": round(unknown, 9),
            "accepted_outcomes": int(accepted),
            "attempts": int(calls),
            "calls": int(calls),
            "failed_attempts": int(failed_attempts),
            "retries": int(retries),
            "prompt_tokens": int(prompt_tokens),
            "completion_tokens": int(completion_tokens),
            "reasoning_tokens": int(reasoning_tokens),
            "cached_tokens": int(cached_tokens),
            "cache_hits": int(cached_tokens),
            "cache_write_tokens": int(cache_write_tokens),
            "cache_misses": int(cache_misses),
            "cache_hit_rate": float(cache_hit_rate),
            "cache_read_usd": round(cache_read_usd, 9),
            "cache_write_usd": round(cache_write_usd, 9),
            "cache_cost_usd": round(cache_cost_usd, 9),
            "cache_saved_advisory_usd": round(cache_saved_usd, 9),
            "receipt_source": source,
        },
        "receipt": sanitized_receipt,
    }


def run_intelligence_benchmark(
    profile: str = "",
    tasks: Iterable[str] | str | None = None,
    cfg: Any = None,
    root: Path | str | None = None,
    client: Any = None,
    allow_hosted: bool = False,
    max_cost: Any = None,
    log: Callable[[str], None] | None = None,
    *,
    task_timeout: int = 120,
    grade_timeout: int = 120,
    max_turns: int = 12,
    max_tokens: int = 1400,
    out_dir: Path | str | None = None,
    stamp: str | None = None,
    job_id: int = 0,
    generator: Callable | None = None,
    cold_load: bool = True,
    cancel_event: Any = None,
) -> IntelligenceResult:
    """Run the curated offline Intelligence, Speed & Cost benchmark suite.

    Returns an :class:`IntelligenceResult` (a ``dict`` subclass with
    ``to_dict()``, ``render_markdown()``, ``export_json()`` and
    ``export_markdown()``). Hosted endpoints are refused before any client
    creation/model call unless ``allow_hosted=True`` and a finite
    ``max_cost > 0`` is given.
    """
    started_mono = time.monotonic()
    selected_ids = normalize_task_ids(tasks)
    task_objs = [get_intelligence_task(tid) for tid in selected_ids]
    requested_profile = str(profile or "").strip()
    resolved_cfg, profile_name = _resolve_cfg_for_run(
        cfg, requested_profile, root)
    model = str(getattr(resolved_cfg, "model", "") or "")
    endpoint_info = _profile_endpoint_info(requested_profile, resolved_cfg)
    hosted = profile_is_hosted(requested_profile, resolved_cfg)
    cap_raw = max_cost if max_cost is not None \
        else getattr(resolved_cfg, "max_cost", None)
    cap = _coerce_max_cost(cap_raw)
    allowed, reason = hosted_guard(
        requested_profile, resolved_cfg, bool(allow_hosted), cap_raw)
    if not allowed:
        refusal = _refusal_result(
            reason, profile=profile_name, model=model,
            allow_hosted=bool(allow_hosted), max_cost=cap_raw,
            requested_tasks=selected_ids, hosted=hosted)
        if log:
            try:
                log(f"Refused: {reason}")
            except Exception:
                pass
        return refusal

    def _say(line: str) -> None:
        if log is not None:
            try:
                log(str(line))
            except Exception:
                pass

    # Clone config so a run never mutates the caller's configuration.
    run_cfg = copy.copy(resolved_cfg)
    try:
        run_cfg.sources = dict(getattr(resolved_cfg, "sources", {}) or {})
    except Exception:
        pass
    try:
        run_cfg.profiles = getattr(resolved_cfg, "profiles", None)
    except Exception:
        pass
    if requested_profile:
        try:
            run_cfg.active_profile = profile_name
        except Exception:
            pass
    if hosted and cap is not None:
        try:
            run_cfg.max_cost = cap
            run_cfg.strict_cost_budget = True
            run_cfg.sources["max_cost"] = "--max-cost (intelligence benchmark)"
            run_cfg.sources["strict_cost_budget"] = (
                "intelligence benchmark hard cap")
        except Exception:
            pass
    try:
        if cancel_event is None:
            cancel_event = getattr(run_cfg, "_cancel_event", None)
    except Exception:
        cancel_event = None

    base_dir = None
    if out_dir is not None and str(out_dir).strip():
        base_dir = Path(out_dir).expanduser()
    elif root is not None and str(root).strip():
        base_dir = Path(root).expanduser()

    peak = {"peak_vram_gb": 0.0, "peak_ram_gb": 0.0}
    probe0 = _resource_probe()
    _merge_peak(peak, probe0)

    ledger = None
    ledger_tmp: Path | None = None
    billing_ctx = None
    restore_attrs: list[tuple[Any, str, Any, bool]] = []

    def _patch_attr(obj: Any, name: str, value: Any) -> None:
        try:
            had = hasattr(obj, name)
            old = getattr(obj, name, None)
            setattr(obj, name, value)
            restore_attrs.append((obj, name, old, had))
        except Exception:
            pass

    cold_load_s = 0.0
    cold_load_measured = False
    cold_load_error = ""
    stats_before = _client_stats_snapshot(client)

    try:
        if hosted and cap is not None:
            try:
                from . import billing
                ledger_tmp = Path(tempfile.mkdtemp(prefix="pdc_intel_billing_"))
                ledger = billing.create_task_ledger(
                    f"intel_{_safe_run_stamp(stamp)}",
                    max_cost_usd=cap, strict=True,
                    budget_dir=ledger_tmp / "billing")
                billing_ctx = billing.use_ledger(ledger, run_cfg)
                billing_ctx.__enter__()
            except Exception as exc:
                # Fail closed when strict accounting cannot be established.
                return _refusal_result(
                    f"hosted hard-cap ledger unavailable; refusing to dispatch "
                    f"(0 live calls): {_sanitize_string(str(exc))}",
                    profile=profile_name, model=model,
                    allow_hosted=True, max_cost=cap,
                    requested_tasks=selected_ids, hosted=True)
        cold_start = time.monotonic()
        if client is None:
            from .llm import LLMClient
            client = LLMClient(run_cfg)
        elif callable(getattr(client, "adopt_config", None)):
            try:
                client.adopt_config(run_cfg)
            except Exception:
                pass
        # Never echo streamed tokens to stdout (breaks --json / automation).
        _patch_attr(client, "echo_stream", False)
        _patch_attr(client, "site", "benchmark_intelligence")
        stats_before = _client_stats_snapshot(client)
        if cold_load and not hosted:
            warmup = getattr(client, "warmup", None)
            if callable(warmup):
                try:
                    if _supports_kwarg(warmup, "force"):
                        _call_with_supported_kwargs(warmup, force=True)
                    else:
                        warmup()
                    cold_load_measured = True
                except Exception as exc:
                    cold_load_error = _sanitize_string(
                        f"{type(exc).__name__}: {exc}")[:400]
                    cold_load_measured = True
                    _say(f"cold load/warmup failed: {cold_load_error}")
            else:
                cold_load_measured = False
        cold_load_s = max(0.0, time.monotonic() - cold_start)
        if hosted:
            cold_load_s = 0.0
            cold_load_measured = True

        task_results: list[dict] = []
        total_prompt = 0
        total_completion = 0
        total_reasoning = 0
        total_cached = 0
        total_cache_write = 0
        total_turns = 0
        total_tool_calls = 0
        total_decode_seconds = 0.0
        total_call_seconds = 0.0
        all_ttft: list[float] = []
        halted_cap = False

        while len(task_results) < len(task_objs):
            idx = len(task_results)
            task = task_objs[idx]
            if halted_cap:
                row = _task_result_row(
                    task,
                    project=Path("."),
                    warm_solve_s=0.0,
                    loop_info={
                        "turns": 0, "tool_calls": 0, "final_reply": "",
                        "error": "skipped: max_cost cap already reached",
                        "budget_stopped": True,
                    },
                    tools=None,
                    grader={
                        "pytest": {"ok": False, "passed": 0,
                                   "total": task.check_count, "ran": False,
                                   "returncode": None, "status": "skipped",
                                   "output": "skipped after max_cost cap"},
                        "lint": {"ok": False, "passed": 0, "total": 1,
                                 "ran": False, "returncode": None,
                                 "status": "skipped",
                                 "output": "skipped after max_cost cap"},
                        "checks": [{"id": c.id,
                                    "description": c.description,
                                    "passed": False,
                                    "detail": "skipped after cap"}
                                   for c in task.checks],
                        "verified": False,
                    },
                    resource_peak=peak,
                )
                row["error"] = "skipped: max_cost cap already reached (0 calls)"
                task_results.append(row)
                continue
            if hosted and cap is not None:
                spent = _spent_so_far(client, stats_before, ledger)
                if spent >= cap - 1e-12:
                    halted_cap = True
                    _say(f"max_cost cap reached (${spent:.6f} >= ${cap:.6f}); "
                         "halting with zero further calls")
                    continue
            # Pre-request cap check even before fixture setup for the same
            # zero-over-cap-send guarantee.
            project = _make_task_project(task, base_dir)
            tools = _WorkspaceTools(project, cfg=run_cfg, timeout=task_timeout)
            _say(f"[{idx + 1}/{len(task_objs)}] {task.id} ({task.category})")
            warm_start = time.monotonic()
            error = ""
            loop_info: dict = {}
            try:
                if generator is not None:
                    loop_info = _call_generator(generator, project, run_cfg,
                                                client, task)
                else:
                    loop_info = _run_focused_tool_loop(
                        client, task, project, cfg=run_cfg, tools=tools,
                        max_turns=max_turns, max_tokens=max_tokens,
                        cap_usd=(cap if hosted else None),
                        stats_before=stats_before, ledger=ledger,
                        cancel_event=cancel_event, say=_say)
            except Exception as exc:
                name = type(exc).__name__
                if name in ("CancelledError", "RunCancelledError"):
                    raise
                error = _sanitize_string(f"{name}: {exc}")
                loop_info = {
                    "turns": 0, "tool_calls": 0, "prompt_tokens": 0,
                    "completion_tokens": 0, "reasoning_tokens": 0,
                    "cached_tokens": 0, "cache_write_tokens": 0,
                    "ttft_samples": [], "decode_seconds": 0.0,
                    "call_seconds": 0.0, "final_reply": "", "error": error,
                    "budget_stopped": False,
                }
            warm_solve_s = max(0.0, time.monotonic() - warm_start)
            if not loop_info.get("error") and error:
                loop_info["error"] = error

            # Snapshot files for the ambiguity hidden grader and general
            # diagnostics. The hidden grader itself runs on disk state.
            original_hashes = {
                rel: hashlib.sha256(content.encode("utf-8")).hexdigest()
                for rel, content in task.fixture.items()
            }
            try:
                from . import fileio
                checkout_path = project / "checkout.py"
                if task.id == "ambiguity_handling" and checkout_path.is_file():
                    original_checkout = _T5_FIXTURE["checkout.py"]
                    current_checkout = fileio.read_text(checkout_path)
                    clarified = bool(
                        getattr(tools, "clarified", False)
                        or loop_info.get("clarified")
                        or _looks_like_clarification(
                            str(loop_info.get("final_reply", "") or "")))
                    fabricated = _detect_fabricated_policy(
                        original_checkout, current_checkout)
                    facts = {
                        "clarified": clarified,
                        "fabricated_policy": fabricated,
                        "changed_files": list(getattr(tools, "changed", [])),
                        "final_reply": str(loop_info.get("final_reply", "") or "")[:4000],
                        "original_hashes": original_hashes,
                    }
                    # Propagate to the task row via loop_info.
                    loop_info["clarified"] = clarified
                    loop_info["fabricated_policy"] = fabricated
                else:
                    facts = {
                        "changed_files": list(getattr(tools, "changed", [])),
                        "final_reply": str(loop_info.get("final_reply", "") or "")[:4000],
                        "original_hashes": original_hashes,
                    }
            except Exception:
                facts = {
                    "changed_files": list(getattr(tools, "changed", [])),
                    "original_hashes": original_hashes,
                }

            grader = _run_hidden_grader(
                task, project, facts=facts, timeout=grade_timeout, cfg=run_cfg)
            row = _task_result_row(
                task, project=project, warm_solve_s=warm_solve_s,
                loop_info=loop_info, tools=tools, grader=grader,
                resource_peak=peak)
            # Attribute the one-time cold load to the first task so per-task
            # rows sum to the run-level cold/warm split shown in the scorecard.
            row["cold_load_s"] = round(cold_load_s, 6) if idx == 0 else 0.0
            # Attach the ambiguity facts for transparency.
            if task.id == "ambiguity_handling":
                row["clarified"] = bool(facts.get("clarified"))
                row["fabricated_policy"] = bool(facts.get("fabricated_policy"))
            _merge_peak(peak, _resource_probe())
            task_results.append(row)
            total_prompt += int(loop_info.get("prompt_tokens", 0) or 0)
            total_completion += int(loop_info.get("completion_tokens", 0) or 0)
            total_reasoning += int(loop_info.get("reasoning_tokens", 0) or 0)
            total_cached += int(loop_info.get("cached_tokens", 0) or 0)
            total_cache_write += int(
                loop_info.get("cache_write_tokens", 0) or 0)
            total_turns += int(loop_info.get("turns", 0) or 0)
            total_tool_calls += int(loop_info.get("tool_calls", 0) or 0)
            total_decode_seconds += float(
                loop_info.get("decode_seconds", 0.0) or 0.0)
            total_call_seconds += float(
                loop_info.get("call_seconds", 0.0) or 0.0)
            for x in (loop_info.get("ttft_samples") or []):
                if isinstance(x, (int, float)) and math.isfinite(x):
                    all_ttft.append(float(x))
            if loop_info.get("budget_stopped"):
                halted_cap = True
            try:
                shutil.rmtree(project, ignore_errors=True)
            except Exception:
                pass

        stats_end = _client_stats_snapshot(client)
        total = len(task_results)
        final_solved = sum(1 for r in task_results if r.get("final_solved"))
        first_pass_solved = sum(
            1 for r in task_results if r.get("first_pass_solved"))
        false_completions = sum(
            1 for r in task_results if r.get("false_completion"))
        first_pass_rate = round(first_pass_solved / total, 6) if total else 0.0
        final_rate = round(final_solved / total, 6) if total else 0.0

        solved_times = [float(r.get("warm_solve_s") or 0.0)
                        for r in task_results if r.get("final_solved")]
        all_times = [float(r.get("warm_solve_s") or 0.0)
                     for r in task_results]
        warm_total = round(sum(all_times), 6)
        median_solve = round(statistics.median(solved_times), 6) if solved_times else 0.0
        median_attempt = round(statistics.median(all_times), 6) if all_times else 0.0
        solved_turns = [int(r.get("turns") or 0) for r in task_results
                        if r.get("final_solved")]
        turns_to_solution = (statistics.median(solved_turns)
                             if solved_turns else 0)
        if isinstance(turns_to_solution, float) and turns_to_solution.is_integer():
            turns_to_solution = int(turns_to_solution)
        ttft_avg = round(statistics.fmean(all_ttft), 6) if all_ttft else 0.0
        if total_decode_seconds > 1e-6 and total_completion > 0:
            sustained = total_completion / total_decode_seconds
        elif total_call_seconds > 0 and total_completion > 0:
            sustained = total_completion / total_call_seconds
        else:
            sustained = 0.0
        sustained = round(max(0.0, sustained), 3)
        if warm_total > 0:
            solves_per_hour = round(final_solved / warm_total * 3600.0, 3)
        else:
            solves_per_hour = 0.0
        denom = cold_load_s + warm_total
        if denom > 0:
            solves_per_hour_cold = round(final_solved / denom * 3600.0, 3)
        else:
            solves_per_hour_cold = 0.0

        local_zero = not hosted
        cost = _build_cost_result(
            hosted=hosted, local_zero=local_zero, ledger=ledger,
            client=client, stats_before=stats_before, stats_end=stats_end,
            final_solved=final_solved,
            task_tokens={
                "prompt_tokens": total_prompt,
                "completion_tokens": total_completion,
                "reasoning_tokens": total_reasoning,
                "cached_tokens": total_cached,
                "cache_write_tokens": total_cache_write,
                "turns": total_turns,
            },
            peak=peak)
        # Per-task cost for hosted runs = total USD / final_solved when
        # verified; keep cost_usd at 0 for local as required.
        if local_zero:
            for row in task_results:
                row["cost_usd"] = 0.0
        elif final_solved > 0 and task_results:
            per_solved = float(cost["total_usd"]) / final_solved
            for row in task_results:
                if row.get("final_solved"):
                    row["cost_usd"] = round(per_solved, 9)

        probe_end = _resource_probe()
        _merge_peak(peak, probe_end)
        cost["peak_vram_gb"] = peak["peak_vram_gb"]
        cost["peak_ram_gb"] = peak["peak_ram_gb"]
        fingerprint = _hardware_fingerprint(probe_end)
        fingerprint.update({
            "profile": profile_name,
            "model": model,
            "provider": str(endpoint_info.get("provider") or ""),
            "endpoint_kind": "local_loopback" if endpoint_info.get(
                "loopback") else ("hosted" if hosted else "local"),
            "base_url_host": str(endpoint_info.get("host") or ""),
            "hosted": bool(hosted),
            "tier": str(endpoint_info.get("tier") or ""),
        })
        fingerprint = sanitize_report(fingerprint)
        finished_at = time.monotonic()
        total_wall_s = max(0.0, finished_at - started_mono)
        warm_solve_total = warm_total

        ability = {
            "first_pass_solved": first_pass_solved,
            "final_solved": final_solved,
            "total": total,
            "first_pass_rate": first_pass_rate,
            "final_rate": final_rate,
            "first_pass_solve_rate": first_pass_rate,
            "final_solve_rate": final_rate,
            "false_completions": false_completions,
            "solved_rate": final_rate,
        }
        timing = {
            "cold_load_s": round(cold_load_s, 6),
            "cold_load_measured": bool(cold_load_measured),
            "cold_load_error": cold_load_error,
            "warm_solve_s": warm_solve_total,
            "warm_solve_total_s": warm_solve_total,
            "total_wall_s": round(total_wall_s, 6),
            "ttft_s": ttft_avg,
            "sustained_tok_per_s": sustained,
            "median_solve_s": median_solve,
            "median_attempt_s": median_attempt,
            "turns_to_solution": turns_to_solution,
            "total_turns": total_turns,
            "total_tool_calls": total_tool_calls,
            "solves_per_hour": solves_per_hour,
            "solves_per_hour_including_cold": solves_per_hour_cold,
        }
        completed = True
        ok = bool(completed and total > 0 and final_solved == total)
        guard_payload = {
            "allowed": True,
            "reason": reason,
            "hosted": bool(hosted),
            "live_calls": int(
                cost.get("breakdown", {}).get("calls", total_turns)),
        }
        consent = {
            "allow_hosted": bool(allow_hosted),
            "max_cost": cap,
            "max_cost_usd": cap,
            "enforced": bool(hosted and cap is not None),
        }
        result = IntelligenceResult({
            "ok": ok,
            "completed": completed,
            "refused": False,
            "detail": (
                f"{final_solved}/{total} tasks verified"
                + (f"; {false_completions} false completion(s) detected"
                   if false_completions else "")
            ),
            "kind": BENCHMARK_KIND,
            "schema_version": BENCHMARK_SCHEMA_VERSION,
            "generated_at": datetime.now(timezone.utc).isoformat(
                timespec="seconds"),
            "started_at": datetime.now(timezone.utc).isoformat(
                timespec="seconds"),
            "offline": not bool(hosted),
            "job_id": int(job_id or 0),
            "profile": profile_name,
            "model": model,
            "hosted": bool(hosted),
            "endpoint_kind": "hosted" if hosted else "local",
            "consent": consent,
            "guard": guard_payload,
            "ability": ability,
            "timing": timing,
            "speed": timing,
            "cost": cost,
            "fingerprint": fingerprint,
            "hardware_fingerprint": fingerprint,
            "hardware": fingerprint,
            "tasks": [task.descriptor() for task in task_objs],
            "task_results": task_results,
            # Convenience top-level mirrors (kept in sync with nested blocks).
            "first_pass_solved": first_pass_solved,
            "final_solved": final_solved,
            "total": total,
            "first_pass_rate": first_pass_rate,
            "final_rate": final_rate,
            "first_pass_solve_rate": first_pass_rate,
            "final_solve_rate": final_rate,
            "false_completions": false_completions,
            "cold_load_s": timing["cold_load_s"],
            "warm_solve_s": timing["warm_solve_s"],
            "ttft_s": timing["ttft_s"],
            "sustained_tok_per_s": timing["sustained_tok_per_s"],
            "turns_to_solution": timing["turns_to_solution"],
            "median_solve_s": timing["median_solve_s"],
            "solves_per_hour": timing["solves_per_hour"],
            "cost_usd": cost["cost_usd"],
            "usd_per_verified_task": cost["usd_per_verified_task"],
            "peak_vram_gb": cost["peak_vram_gb"],
            "peak_ram_gb": cost["peak_ram_gb"],
            "live_calls": guard_payload["live_calls"],
        })
        return result
    finally:
        for obj, name, old, had in reversed(restore_attrs):
            try:
                if had:
                    setattr(obj, name, old)
                elif hasattr(obj, name):
                    delattr(obj, name)
            except Exception:
                pass
        if billing_ctx is not None:
            try:
                billing_ctx.__exit__(None, None, None)
            except Exception:
                pass
        if ledger_tmp is not None:
            shutil.rmtree(ledger_tmp, ignore_errors=True)


__all__ = [
    "BENCHMARK_KIND",
    "BENCHMARK_SCHEMA_VERSION",
    "DEFAULT_MAX_COST_USD",
    "INTELLIGENCE_TASKS",
    "INTELLIGENCE_TOOL_SCHEMAS",
    "IntelligenceCheck",
    "IntelligenceResult",
    "IntelligenceTask",
    "export_json",
    "export_markdown",
    "get_intelligence_task",
    "guard_info",
    "hosted_guard",
    "list_intelligence_tasks",
    "normalize_task_ids",
    "profile_is_hosted",
    "render_intelligence_markdown",
    "run_intelligence_benchmark",
    "sanitize_intelligence_report",
    "sanitize_report",
]
