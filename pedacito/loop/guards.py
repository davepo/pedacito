"""Deterministic 4B edit-safety guards (WP-9801).

Small local models occasionally wander outside the task: they try to rewrite
an unrelated test file to match wrong code, loop on a malformed edit protocol,
or fail a green patch on a stochastic coverage-prose exit-1 flake.  These
helpers are deterministic, offline and side-effect free unless a caller passes
a config to ``refresh_context_window`` (which lives in ``modelcard.py``).
"""
from __future__ import annotations

import os
import posixpath
import re
from pathlib import Path


# ---------------------------------------------------------------------------
# Test-tampering guard
# ---------------------------------------------------------------------------

_TEST_DIR_NAMES = frozenset({"tests", "test", "__tests__"})
_TEST_PY_RE = re.compile(r"^(?:test_.*\.py|.*_test\.py)$", re.IGNORECASE)
_TEST_JS_RE = re.compile(r"\.(?:test|spec)\.[^./]+$", re.IGNORECASE)

# A change verb aimed at tests/test coverage (mirrors prompts.wants_test_changes
# closely enough to stay deterministic without importing a wider surface).
_TEST_CHANGE_VERBS = (
    r"add|write|create|update|fix|repair|correct|modify|edit|change|extend|"
    r"improve|increase|cover|adjust|rewrite|delete|remove|rename|skip|"
    r"unskip|disable|enable|weaken|strengthen|tighten|loosen|mark|xfail|"
    r"parametrize|parameterize|modernize|migrate|port")
_TEST_CHANGE_RE = re.compile(
    r"(?i)\b(?:" + _TEST_CHANGE_VERBS + r")\b"
    r"(?:\s+[\w'`-]+){0,2}\s+"
    r"(?:tests?|pytest|unittest|jest|vitest|rspec|specs?|"
    r"test\s+files?|unit\s+tests?|regression\s+tests?|"
    r"test\s+coverage|coverage)(?=\s|$|[.,;:!?])")
_TEST_CHANGE_COORD_RE = re.compile(
    r"(?i)\b(?:" + _TEST_CHANGE_VERBS + r")\b[^.!?\n]{0,40}?"
    r"\b(?:and|plus|also)\s+(?:the\s+|their\s+|its\s+)?tests?\b")


def _as_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    try:
        return str(value)
    except Exception:
        return ""


def _norm_rel(value) -> str:
    """Normalise a path to a clean project-relative POSIX path (best effort)."""
    raw = _as_text(value).replace("\\", "/").strip()
    if not raw:
        return ""
    while raw.startswith("./"):
        raw = raw[2:]
    try:
        norm = posixpath.normpath(raw)
    except Exception:
        norm = raw
    if norm in ("", "."):
        return ""
    return norm


def _relative_to_root(root, rel: str) -> str:
    if root is None or not rel:
        return rel
    raw = _as_text(rel).replace("\\", "/")
    if not (raw.startswith("/") or re.match(r"^[A-Za-z]:/", raw)):
        return rel
    try:
        root_abs = os.path.abspath(_as_text(root))
        rel_abs = os.path.abspath(raw)
        candidate = os.path.relpath(rel_abs, root_abs).replace("\\", "/")
        if candidate and not candidate.startswith("../") and candidate != "..":
            return _norm_rel(candidate)
    except Exception:
        pass
    return rel


def _is_test_file(rel: str) -> bool:
    if not rel:
        return False
    parts = [p for p in rel.split("/") if p not in ("", ".")]
    if not parts:
        return False
    base = parts[-1]
    low = base.lower()
    if any(seg.lower() in _TEST_DIR_NAMES for seg in parts[:-1]):
        return True
    if low == "conftest.py":
        return True
    if _TEST_PY_RE.match(base):
        return True
    if _TEST_JS_RE.search(base):
        return True
    return False


def _explicit_test_change_request(task: str) -> bool:
    text = _as_text(task)
    if not text:
        return False
    if _TEST_CHANGE_RE.search(text) or _TEST_CHANGE_COORD_RE.search(text):
        return True
    # A test file named by path is handled by the explicit-mention check, but
    # also counts as an explicit test-change request here.
    for tok in re.findall(r"[A-Za-z0-9_./\\-]+\.[A-Za-z0-9]{1,8}", text):
        if _is_test_file(_norm_rel(tok)):
            return True
    return False


def _test_stem(rel: str) -> str:
    base = posixpath.basename(rel).lower()
    if not base:
        return ""
    stem = base
    # Strip the final extension, then a JS/TS .test/.spec infix.
    if "." in stem:
        stem = stem.rsplit(".", 1)[0]
    if stem.endswith((".test", ".spec")):
        stem = stem.rsplit(".", 1)[0]
    if stem.startswith("test_"):
        stem = stem[len("test_"):]
    if stem.endswith(("_test", "_spec")):
        stem = stem.rsplit("_", 1)[0]
    return stem.strip("._-")


def _source_file_stems(task: str) -> set[str]:
    stems: set[str] = set()
    for tok in re.findall(r"[A-Za-z0-9_][A-Za-z0-9_./\\-]*\.[A-Za-z0-9]{1,8}",
                          _as_text(task)):
        norm = _norm_rel(tok)
        if not norm or _is_test_file(norm):
            continue
        base = posixpath.basename(norm)
        stem = base.rsplit(".", 1)[0] if "." in base else base
        if stem:
            stems.add(stem.casefold())
    return stems


def _test_corresponds_to_task(rel: str, task: str) -> bool:
    stem = _test_stem(rel)
    if not stem or len(stem) < 2:
        return False
    source_stems = _source_file_stems(task)
    if stem in source_stems:
        return True
    if any(stem.replace("_", "") == s.replace("_", "")
           for s in source_stems):
        return True
    # "add tests for the parser" / "fix test coverage for calculator": the
    # module name appears as a word in the task.
    words = {w.casefold() for w in re.findall(r"[A-Za-z_][A-Za-z0-9_]*",
                                              _as_text(task))}
    return stem in words


def _allowed_match(rel: str, allowed_files, root=None) -> bool:
    if allowed_files is None:
        return False
    items = allowed_files
    if isinstance(items, (str, bytes, Path)):
        items = [items]
    try:
        iterator = iter(items)
    except TypeError:
        return False
    rel_cf = rel.casefold()
    base_cf = posixpath.basename(rel).casefold()
    for item in iterator:
        try:
            cand = _norm_rel(item)
            if root is not None:
                cand = _relative_to_root(root, cand)
            cand_cf = cand.casefold()
            if not cand_cf:
                continue
            if cand_cf == rel_cf:
                return True
            if "/" not in cand_cf and cand_cf == base_cf:
                return True
        except Exception:
            continue
    return False


def test_tampering_guard(root, rel_path, task, *, allowed_files=None) -> str | None:
    """Return a clean refusal reason when ``rel_path`` is an out-of-scope test
    edit, or ``None`` when the edit is allowed (or is not a test file).

    Allowed when:
    * the path is not a test file;
    * the normalised path or its basename is named in the task;
    * the path is in ``allowed_files``;
    * the task explicitly requests test creation/update and the test file
      corresponds to a source file/module named in the task.

    Never raises on malformed input or a missing root; deterministic/offline.
    """
    try:
        rel = _norm_rel(rel_path)
        if root is not None:
            rel = _relative_to_root(root, rel)
        if not rel or not _is_test_file(rel):
            return None
        task_text = _as_text(task)
        task_low = task_text.casefold()
        base_low = posixpath.basename(rel).casefold()
        if rel.casefold() in task_low:
            return None
        if base_low and base_low in task_low:
            return None
        if _allowed_match(rel, allowed_files, root=root):
            return None
        if _explicit_test_change_request(task_text) \
                and _test_corresponds_to_task(rel, task_text):
            return None
        return (f"out_of_scope_test_edit: refused unrequested edit to "
                f"{rel}")
    except Exception:
        # A guard must never break a run because of malformed bookkeeping.
        rel = _norm_rel(rel_path)
        if rel and _is_test_file(rel):
            return (f"out_of_scope_test_edit: refused unrequested edit to "
                    f"{rel}")
        return None


# This guard API is named test_* by contract; it is not a pytest test when a
# test module imports it into its own namespace.
test_tampering_guard.__test__ = False


# ---------------------------------------------------------------------------
# Bounded edit-protocol retries
# ---------------------------------------------------------------------------

class MicroStepRetryLimiter:
    """Tiny counter bounding repetitive edit-protocol reminders.

    Default is one crisp protocol reminder: a small model gets one chance to
    fix the edit format, never a three-times re-ask loop.
    """

    def __init__(self, max_protocol_reminders: int = 1):
        try:
            limit = int(max_protocol_reminders)
        except (TypeError, ValueError):
            limit = 1
        self.max_protocol_reminders = max(0, limit)
        self._count = 0

    def allow_protocol_reminder(self) -> bool:
        """True for the first ``max_protocol_reminders`` calls, then False."""
        if self._count < self.max_protocol_reminders:
            self._count += 1
            return True
        return False

    def note_protocol_reminder(self) -> int:
        """Record a reminder (if issued directly) and return the new count."""
        self._count += 1
        return self._count

    @property
    def count(self) -> int:
        return self._count

    @property
    def exhausted(self) -> bool:
        return self._count >= self.max_protocol_reminders

    def reset(self) -> None:
        self._count = 0


# ---------------------------------------------------------------------------
# Stochastic T02 coverage-prose exit-1 flake detector
# ---------------------------------------------------------------------------

_REAL_FAILURE_RE = re.compile(
    r"traceback \(most recent call last\)|"
    r"\bassertionerror\b|"
    r"^\s*=+\s*failures\s*=+\s*$|"
    r"^\s*failed\s+\S+::|"
    r"\b[1-9]\d*\s+failed\b|"
    r"\berror collecting\b|"
    r"\bcollected\s+0\s+items\b|"
    r"^\s*E\s{2,}\S|"
    r"^\s*>\s{3,}\s*assert\b|"
    r"\b(?:syntaxerror|modulenotfounderror|importerror)\b",
    re.IGNORECASE | re.MULTILINE)
_EXIT_ONE_RE = re.compile(
    r"(?i)(?:"
    r"\bexit(?:\s+code)?\s*[:=#]?\s*1\b|"
    r"\bexited(?:\s+with)?(?:\s+code)?\s*[:=#]?\s*1\b|"
    r"\breturn(?:ed)?(?:\s+code)?\s*[:=#]?\s*1\b|"
    r"\bexit\s+status\s*[:=#]?\s*1\b|"
    r"\bexit-1\b"
    r")")


def is_coverage_prose_flake(text: str) -> bool:
    """Detect a coverage-prose-only pytest exit-1 flake.

    Conservative: any genuine test-failure evidence (traceback, assertion,
    FAILED node, failed count, collection error, import error) returns False.
    """
    try:
        if not isinstance(text, str):
            text = _as_text(text)
        if not text.strip():
            return False
        low = text.casefold()
        if "coverage" not in low:
            return False
        if _REAL_FAILURE_RE.search(text):
            return False
        if "coverage prose" in low:
            return True
        if "missing coverage" in low or "coverage summary missing" in low \
                or "coverage report missing" in low \
                or "coverage summary is missing" in low:
            return True
        if "coverage threshold" in low or "threshold not met" in low:
            return True
        if re.search(r"coverage[^\n]{0,80}(?:below|under)\b[^\n]{0,40}"
                     r"(?:required|minimum|threshold|target)", low):
            return True
        if "t02" in low:
            return True
        if _EXIT_ONE_RE.search(text):
            return True
        # "pytest exit 1" prose can spell it differently; require an explicit
        # exit status token plus coverage-only output.
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        if lines and all(
                "coverage" in ln.casefold()
                or ln.casefold() in ("pytest", "pytest -q")
                or re.match(r"(?i)^(?:exit|exited|return|status)", ln)
                for ln in lines):
            if re.search(r"(?i)\b(?:pytest|exit)\b", text) \
                    and re.search(r"(?i)\b1\b", text):
                return True
        return False
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Deterministic completion verdict
# ---------------------------------------------------------------------------

def _has_changed(changed) -> bool:
    if changed is None:
        return False
    if isinstance(changed, (str, bytes, Path)):
        return bool(_as_text(changed).strip())
    try:
        return any(bool(item) for item in changed)
    except TypeError:
        return bool(changed)
    except Exception:
        return False


def _clean_error(error: str) -> str:
    try:
        text = _as_text(error).strip()
    except Exception:
        return "unknown error"
    if not text:
        return "unknown error"
    line = " ".join(text.splitlines()[0].split())
    if len(line) > 200:
        line = line[:197].rstrip() + "..."
    return line or "unknown error"


def deterministic_completion_verdict(*, tests_ok: bool | None,
                                     changed=(),
                                     patch_applied: bool = False,
                                     reply: str = "",
                                     error: str = "") -> dict:
    """Return a deterministic completion verdict ``{ok, reason, verdict}``.

    The patch/tests evidence is authoritative; prose in ``reply``/``error``
    cannot turn a green patch+suite into a failure, including the stochastic
    T02 coverage-prose exit-1 prose flake.  Never raises.
    """
    try:
        patched = bool(patch_applied) or _has_changed(changed)
        ok_test = tests_ok is True
        fail_test = tests_ok is False
        reply_text = _as_text(reply)
        error_text = _as_text(error)
        flake = is_coverage_prose_flake(error_text or reply_text)

        if patched and ok_test:
            reason = ("coverage_prose_flake_ignored"
                      if (flake and (reply_text or error_text))
                      else "patch_and_tests_green")
            return {"ok": True, "reason": reason, "verdict": "passed"}
        if patched and fail_test:
            return {"ok": False, "reason": "tests_failed",
                    "verdict": "failed"}
        if patched:
            if error_text.strip() and not flake:
                return {"ok": False, "reason": _clean_error(error_text),
                        "verdict": "failed"}
            if flake:
                # A coverage-prose flake is only ignorable when tests were
                # actually verified green. tests_ok=None is unverified.
                if ok_test:
                    return {"ok": True,
                            "reason": "coverage_prose_flake_ignored",
                            "verdict": "passed"}
                return {"ok": False, "reason": "tests_unverified",
                        "verdict": "failed"}
            return {"ok": False, "reason": "tests_unverified",
                    "verdict": "failed"}
        # No patch/changed files landed: never passed, even with green tests
        # or a coverage-prose flake.
        if error_text.strip():
            return {"ok": False, "reason": _clean_error(error_text),
                    "verdict": "failed"}
        return {"ok": False, "reason": "no_patch_applied",
                "verdict": "failed"}
    except Exception:
        return {"ok": False, "reason": "completion_verdict_error",
                "verdict": "failed"}
