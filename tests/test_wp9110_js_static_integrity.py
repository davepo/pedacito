"""Static ES-module import/export and syntax integrity check for pedacito/gui/static/**/*.js."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

STATIC_ROOT = Path(__file__).resolve().parent.parent / "pedacito" / "gui" / "static"

_IMPORT_RE = re.compile(
    r"""import\s*\{([^}]+)\}\s*from\s*['"]([^'"]+)['"]\s*;?""",
    re.MULTILINE,
)
_EXPORT_DECL_RE = re.compile(
    r"""export\s+(?:async\s+)?(?:function\*?|class|const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)""",
    re.MULTILINE,
)
_EXPORT_LIST_RE = re.compile(
    r"""export\s*\{([^}]+)\}""",
    re.MULTILINE,
)

# Known shared helpers whose bare usage without import/local definition indicates a missing import.
_CRITICAL_EXPORTED_HELPERS = ("hcVisible",)


def _all_js_files() -> list[Path]:
    return sorted(STATIC_ROOT.rglob("*.js"))


def _exported_symbols(js_path: Path) -> set[str]:
    text = js_path.read_text(encoding="utf-8")
    exports: set[str] = set()
    for match in _EXPORT_DECL_RE.finditer(text):
        exports.add(match.group(1))
    for match in _EXPORT_LIST_RE.finditer(text):
        for part in match.group(1).split(","):
            item = part.strip()
            if not item:
                continue
            if " as " in item:
                _, alias = item.split(" as ", 1)
                exports.add(alias.strip())
            else:
                exports.add(item)
    return exports


def test_js_files_present() -> None:
    files = _all_js_files()
    assert files, f"No JS files found under {STATIC_ROOT}"


@pytest.mark.skipif(shutil.which("node") is None, reason="node not available on PATH")
def test_js_node_syntax_check() -> None:
    failures: list[str] = []
    for js_file in _all_js_files():
        proc = subprocess.run(
            ["node", "--check", str(js_file)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        if proc.returncode != 0:
            failures.append(f"{js_file.relative_to(STATIC_ROOT)}: {proc.stderr.strip()}")
    assert not failures, "node --check failed:\n" + "\n".join(failures)


def test_js_es_module_imports_resolve() -> None:
    export_cache: dict[Path, set[str]] = {
        js_file.resolve(): _exported_symbols(js_file) for js_file in _all_js_files()
    }
    errors: list[str] = []

    for js_file in _all_js_files():
        text = js_file.read_text(encoding="utf-8")
        for match in _IMPORT_RE.finditer(text):
            raw_names, spec = match.group(1), match.group(2)
            if not spec.startswith("."):
                continue
            target = (js_file.parent / spec).resolve()
            if not target.exists():
                errors.append(
                    f"{js_file.relative_to(STATIC_ROOT)}: import target '{spec}' does not exist"
                )
                continue
            target_exports = export_cache.get(target)
            if target_exports is None:
                target_exports = _exported_symbols(target)
                export_cache[target] = target_exports
            for part in raw_names.split(","):
                item = part.strip()
                if not item:
                    continue
                orig = item.split(" as ", 1)[0].strip() if " as " in item else item
                if orig not in target_exports:
                    errors.append(
                        f"{js_file.relative_to(STATIC_ROOT)}: '{orig}' not exported by '{spec}'"
                    )

    assert not errors, "ES-module import resolution errors:\n" + "\n".join(errors)


def test_js_no_undefined_critical_helper_refs() -> None:
    errors: list[str] = []
    for js_file in _all_js_files():
        text = js_file.read_text(encoding="utf-8")
        for helper in _CRITICAL_EXPORTED_HELPERS:
            call_re = re.compile(rf"(?<![.\w$]){re.escape(helper)}\s*\(")
            if not call_re.search(text):
                continue
            defined_or_imported = (
                re.search(
                    rf"\b(?:function\s+{re.escape(helper)}|const\s+{re.escape(helper)}|let\s+{re.escape(helper)}|var\s+{re.escape(helper)})\b",
                    text,
                )
                is not None
                or re.search(
                    rf"import\s*\{{[^}}]*\b{re.escape(helper)}\b[^}}]*\}}\s*from",
                    text,
                )
                is not None
            )
            if not defined_or_imported:
                errors.append(
                    f"{js_file.relative_to(STATIC_ROOT)}: calls '{helper}(...)' without importing or defining it"
                )
    assert not errors, "Undefined helper references:\n" + "\n".join(errors)
