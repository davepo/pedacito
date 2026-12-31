"""Plan file management, task generation, mode suitability, and split-stage hybrid architect."""

from __future__ import annotations

import copy as _copy
import os
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Any

from .. import events as events_mod
from .. import fileio
from .. import instructions as instructions_mod
from .. import prompts as prompts_mod
from .. import workspace
from ..llm import CancelledError, LLMError, RunCancelledError
from .types import TaskResult, _snapshot_stats, _task_stats, LoopServices


_TASK_LINE = re.compile(
    r"^(\s*(?:[-*]|\d+\.)\s*)\[([ xX])\]\s*(.*)$")

# A terminal failed box (`[!]`). `_TASK_LINE` only matches unchecked/done
# boxes, so reopening a failed task for the final repair pass needs its own.
_FAILED_LINE = re.compile(
    r"^(\s*(?:[-*]|\d+\.)\s*)\[!\]\s*(.*)$")

PLAN_HEADER = "# Plan\n\n"

_INVESTIGATE_START = (
    "reproduce", "investigate", "diagnose", "analyze", "analyse", "inspect",
    "trace", "locate", "find", "confirm", "check", "verify", "review",
    "profile", "explain", "identify", "determine", "observe", "test",
    "run",
    "audit", "assess", "evaluate", "report", "summarize", "summarise",
    "list", "enumerate",
)
# Any of these anywhere in the title keeps it on the edit path ("Reproduce and
# fix the crash", "Run the build and update the docs"). The right-hand bound
# excludes a hyphen on purpose: the first half of a compound NOUN ("add-on",
# "create-react-app", "wire-frame", "patch-notes", "fix-up") names a thing, it
# does not ask for an edit, and a verification title built around one must
# keep its evidence gate instead of being routed to the edit path. A LEADING
# hyphen still counts ("re-add the null check"), so a title that really wants
# an edit is never misrouted the other way.
_EDIT_WORDS_RE = re.compile(r"(?<!\w)(?:" + "|".join((
    "fix", "implement", "add", "remove", "delete", "rename", "move",
    "update", "change", "refactor", "write", "replace", "create", "patch",
    "correct", "repair", "build", "wire", "integrate", "migrate",
)) + r")(?![\w-])")


def _is_investigation_task(task: str) -> bool:
    """True for a task whose deliverable is evidence, not a code change: a
    leading investigation verb and no edit verb anywhere in the title."""
    low = (task or "").strip().lower()
    first = re.match(r"[a-z]+", low)
    if not first or not first.group(0).startswith(_INVESTIGATE_START):
        return False
    return not _EDIT_WORDS_RE.search(low)


def _lint_plan_titles(root: Path, plan_path: Path) -> None:
    """Advisory check at loop start: a title bundling 2+ distinct edit verbs
    usually means several changes in one task, which blurs verification and
    rollback. Warns on stderr and in the run log; never edits the plan.

    Planner-generated plans are exempt: the planner's titles are already the
    split, and warning that its own wording "bundles changes" is noise."""
    try:
        raw = plan_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        raw = ""
    if PLANNER_GENERATED_MARKER in raw:
        return
    for ln in _svc.read_plan(plan_path):
        m = _svc._is_unchecked(ln)
        if not m:
            continue
        title = m.group(3).strip()
        verbs = sorted(set(_EDIT_WORDS_RE.findall(title.lower())))
        if len(verbs) >= 2:
            print(f"  [plan title bundles {len(verbs)} changes "
                  f"({', '.join(verbs)}): \"{title[:70]}\" -- one change per "
                  f"title keeps verification and rollback honest]",
                  file=sys.stderr)
            workspace.log_event(
                root, f"plan title bundles edits ({', '.join(verbs)}): "
                      f"{title[:80]}", "WARN")


# ------------------------------------------- Task-vs-Auto suitability ------
# A deterministic, zero-LLM check that keeps a one-pass edit out of the
# multi-step Auto loop. The CLI/TUI ask before converting; the GUI shows a
# live banner and a pre-run choice. Deliberately conservative: only obvious
# single-pass work is flagged, and an explicit planning/architecture ask
# always keeps Auto.

_MODE_OVERRIDE_PHRASES = ("multi-step plan", "multi step plan",
                          "create a plan", "from scratch")

# Localized edit verbs: a prompt built around these is one cohesive pass,
# not a plan-and-verify loop. Bare "add" is too broad (scaffolding asks use
# it constantly), so only the content-level phrases count.
_MODE_EDIT_VERBS_RE = re.compile(
    r"(?<!\w)(?:remove|delete|change|replace|stack|move|rename|tweak|fix|"
    r"hide|update|restyle|convert)(?![\w-])"
    r"|(?<!\w)add\s+(?:a|an|the\s+)?(?:heading|link)(?![\w-])")

# Words naming a module/subsystem of a NEW application. Two or more next to
# a build verb read as an architecture ask; four or more override the nudge
# outright.
_MODE_MODULE_WORDS = (
    "backend", "frontend", "middleware", "database", "migration", "auth",
    "authentication", "cli", "api", "endpoint", "service", "worker",
    "scheduler", "dashboard", "plugin", "microservice", "module",
    "test suite", "pytest suite", "unittest suite",
)
_MODE_BUILD_VERBS_RE = re.compile(
    r"(?<!\w)(?:build|create|scaffold|implement|develop|architect|design|"
    r"set\s+up|write)(?![\w-])")

# A filename-shaped token: `index.html`, `src/app.py`, `input.css`.
_MODE_FILE_TOKEN_RE = re.compile(r"[A-Za-z0-9_./\\-]+\.[A-Za-z0-9]{1,6}")
_MODE_FILE_EXTS = {
    ".py", ".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx", ".html", ".htm",
    ".css", ".scss", ".sass", ".less", ".vue", ".svelte", ".json", ".toml",
    ".yaml", ".yml", ".md", ".sql", ".sh", ".rb", ".go", ".rs", ".java",
    ".c", ".cpp", ".h", ".txt",
}
# Source files counted for the tiny-project rule (docs/config alone do not
# make a project "big").
_MODE_SOURCE_EXTS = {
    ".py", ".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx", ".html", ".htm",
    ".css", ".scss", ".sass", ".less", ".vue", ".svelte", ".rb", ".go",
    ".rs", ".java", ".c", ".cpp", ".h", ".sh",
}
_MODE_CONTENT_WORDS_RE = re.compile(
    r"(?<!\w)(?:content|styling|style|styles|css|color|colors|colour|"
    r"colours|font|fonts|heading|headings|layout|wording|copy|margin|"
    r"padding|palette|theme|spacing|typography)(?![\w-])")
_MODE_SCAFFOLD_RE = re.compile(
    r"(?<!\w)(?:scaffold|backend|test\s+suite|pytest|unittest|boilerplate|"
    r"new\s+project|api\s+server|database\s+schema|from\s+scratch)(?![\w-])")


def _mode_check_files(root: Path | None) -> list[str]:
    """Non-ignored source files under root (relative paths, bounded)."""
    if root is None:
        return []
    root = Path(root)
    if not root.is_dir():
        return []
    from .. import spec as spec_mod      # lazy: shared skip-list, no cycle
    out: list[str] = []
    stack = [root]
    while stack and len(out) < 400:
        d = stack.pop()
        try:
            entries = sorted(d.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue
        for e in entries:
            if e.is_dir():
                if not spec_mod._skip_dir(e.name):
                    stack.append(e)
            elif e.is_file() and e.suffix.lower() in _MODE_SOURCE_EXTS:
                out.append(e.relative_to(root).as_posix())
                if len(out) >= 400:
                    break
    return sorted(out)


def _mode_file_mentions(text: str) -> list[str]:
    """Distinct filename-shaped tokens with a known source/doc extension."""
    seen: list[str] = []
    for m in _MODE_FILE_TOKEN_RE.finditer(text):
        tok = m.group(0).strip("./\\")
        if "." not in tok:
            continue
        ext = "." + tok.rsplit(".", 1)[-1].lower()
        if ext in _MODE_FILE_EXTS and tok not in seen:
            seen.append(tok)
    return seen


def _mode_module_hits(low: str) -> set[str]:
    hits: set[str] = set()
    for word in _MODE_MODULE_WORDS:
        if " " in word:
            if word in low:
                hits.add(word)
        elif re.search(rf"(?<!\w){re.escape(word)}(?![\w-])", low):
            hits.add(word)
    return hits


# Multi-module phrasing: "multi-module", "across four files", "split into
# three modules", "spanning 5 files" -- an architecture ask in words even
# when no filenames are spelled out.
_COMPLEX_COUNT_WORDS = "three|four|five|six|seven|eight|nine|ten"
_COMPLEX_PHRASE_RE = re.compile(
    r"(?<!\w)multi[-\s]?module(?![\w-])"
    rf"|(?<!\w)(?:across|in|into|over|spanning)\s+"
    rf"(?:{_COMPLEX_COUNT_WORDS}|[3-9]|\d{{2,}})\s+(?:files|modules)(?![\w-])"
    rf"|(?<!\w)(?:{_COMPLEX_COUNT_WORDS})\s+(?:files|modules)(?![\w-])",
    re.IGNORECASE)


def detect_complex_scaffold(text: str) -> bool:
    """True when a New/Auto prompt describes a multi-module architecture:
    explicit multi-module phrasing, >=3 distinct source files named, or a
    build verb with >=3 module words. Deterministic, zero LLM calls; used to
    auto-enable Complex scaffolding (an explicit user choice always wins)."""
    low = str(text or "").lower()
    if not low.strip():
        return False
    if _COMPLEX_PHRASE_RE.search(low):
        return True
    names = {t.rsplit("/", 1)[-1] for t in _svc._mode_file_mentions(low)
             if "." + t.rsplit(".", 1)[-1] in _MODE_SOURCE_EXTS}
    if len(names) >= 3:
        return True
    return bool(_MODE_BUILD_VERBS_RE.search(low)) \
        and len(_svc._mode_module_hits(low)) >= 3


def evaluate_mode_suitability(
    task: str,
    root: Path | None,
    requested_mode: str = "auto",
) -> dict[str, Any]:
    """Deterministic Task-vs-Auto suitability check (zero LLM calls).

    Returns ``{"recommended_mode": "ask"|"auto", "mismatch": bool,
    "reason": str}``. ``mismatch`` is True only when Auto was requested but
    the prompt reads as a single-pass Task edit: it targets 1-2 existing
    files or uses localized edit verbs without an architecture ask, or the
    project is tiny (<=5 non-ignored source files) and the prompt modifies
    existing content/styling rather than scaffolding. An explicit planning
    ask ("multi-step plan", "create a plan", "from scratch") or >=4 distinct
    new files/modules always keeps Auto.
    """
    requested = "ask" if str(requested_mode).lower() in ("ask", "task") \
        else "auto"
    verdict: dict[str, Any] = {"recommended_mode": requested,
                               "mismatch": False, "reason": ""}
    text = str(task or "").strip()
    if requested != "auto" or not text:
        return verdict
    low = text.lower()
    files = _svc._mode_check_files(root)
    basenames = {f.rsplit("/", 1)[-1] for f in files}
    mentions = _svc._mode_file_mentions(text)
    existing = [t for t in mentions
                if t in files or t.rsplit("/", 1)[-1] in basenames]
    new_files = [t for t in mentions if t not in existing]
    modules = _svc._mode_module_hits(low)
    builds = bool(_MODE_BUILD_VERBS_RE.search(low))
    # Explicit overrides: the user asked for planning or a big new build.
    if any(p in low for p in _MODE_OVERRIDE_PHRASES):
        return verdict
    # A multi-module architecture ask keeps Auto -- but naming >=3 files
    # that ALL already exist is a multi-file edit, not a new scaffold: the
    # upgrade needs new files, architecture phrasing or a build verb.
    if _svc.detect_complex_scaffold(text) and (
            new_files or not existing
            or _COMPLEX_PHRASE_RE.search(low) or builds):
        return verdict
    if len(new_files) >= 4 or (builds and len(modules) >= 4):
        return verdict
    architecture = builds and len(modules) >= 2
    reason = ""
    if not architecture:
        if 1 <= len(existing) <= 2:
            reason = ("This prompt targets existing files and can be "
                      "applied in one cohesive pass (~20s) in Task mode "
                      "instead of spinning up a multi-step PLAN.md.")
        elif _MODE_EDIT_VERBS_RE.search(low):
            reason = ("This looks like a localized edit that Task mode can "
                      "apply in one cohesive pass (~20s), instead of "
                      "spinning up a multi-step PLAN.md.")
    if not reason and len(files) <= 5 \
            and not _MODE_SCAFFOLD_RE.search(low) \
            and (_MODE_EDIT_VERBS_RE.search(low)
                 or _MODE_CONTENT_WORDS_RE.search(low)):
        reason = (f"This project has only {len(files)} source file(s), so a "
                  "single-pass Task edit (~20s) fits better than a "
                  "multi-step PLAN.md loop.")
    if reason:
        verdict.update(recommended_mode="ask", mismatch=True, reason=reason)
    return verdict


def read_plan(path: Path) -> list[str]:
    """Return the plan file's lines (empty list if it does not exist)."""
    if path.exists():
        return path.read_text(encoding="utf-8").split("\n")
    return []


def _is_unchecked(line: str) -> re.Match[str] | None:
    m = _TASK_LINE.match(line)
    return m if m and m.group(2).strip() == "" else None


def _find_unchecked(lines: list[str], task: str) -> int | None:
    """Index of the first unchecked line whose task text is `task`."""
    for i, ln in enumerate(lines):
        m = _svc._is_unchecked(ln)
        if m and m.group(3).strip() == task:
            return i
    return None


def next_task(lines: list[str]) -> tuple[int, str] | None:
    """Return (line_index, task_text) of the first unchecked task, or None.
    File order is priority order (the plan is written dependencies-first)."""
    for i, ln in enumerate(lines):
        m = _svc._is_unchecked(ln)
        if m:
            return i, m.group(3).strip()
    return None


def _set_box(path: Path, task: str, box: str, notify=None) -> bool:
    """Set the checkbox of the first unchecked task matching `task` to `box`
    ("x" = done, "!" = failed). Matching by text rather than line index means
    a plan file the model edited mid-run still resolves. Returns False if the
    task could not be found. `notify(path, reason)`, when given, fires right
    after the file lands so a live GUI can refresh the checklist."""
    changed = [False]

    def updater(text: str) -> str:
        lines = text.split("\n") if text else []
        i = _svc._find_unchecked(lines, task)
        if i is None:
            return text
        m = _TASK_LINE.match(lines[i])
        lines[i] = f"{m.group(1)}[{box}] {m.group(3)}"
        changed[0] = True
        return "\n".join(lines)

    workspace.atomic_update_text(path, updater)
    if not changed[0]:
        return False
    if notify is not None:
        try:
            notify(path, "done" if box == "x"
                   else "unverified" if box == "?" else "failed")
        except Exception:
            pass
    return True


def mark_done(path: Path, task: str, notify=None) -> bool:
    """Tick the first unchecked task whose text matches `task` as done."""
    return _svc._set_box(path, task, "x", notify=notify)


def mark_failed(path: Path, task: str, notify=None) -> bool:
    """Flag the first unchecked task matching `task` as failed (`[!]`).

    A failed box is neither unchecked (so the loop never re-picks it and
    spins) nor done (so a human can see what to revisit)."""
    return _svc._set_box(path, task, "!", notify=notify)


def mark_unverified(path: Path, task: str, notify=None) -> bool:
    """WP-8104: flag the first unchecked task matching `task` as UNVERIFIED
    (`[?]`) -- its edits landed, but the last gate round was red or the
    tests never ran (infrastructure stop). Like `[!]`, the box is terminal
    (never re-picked) and is NOT a done tick: a human (or a rerun) can see
    exactly which tasks still owe verification."""
    return _svc._set_box(path, task, "?", notify=notify)


def reopen_failed(path: Path, notify=None) -> int:
    """TUI-01/P3-01: reopen every failed (`[!]`) box in a plan to unchecked
    (`[ ]`) so a bounded final repair pass can re-attempt them. Returns the
    number of tasks reopened. A done (`[x]`) or unverified (`[?]`) box is
    terminal and is never reopened."""
    changed = [0]

    def updater(text: str) -> str:
        lines = text.split("\n") if text else []
        for i, ln in enumerate(lines):
            m = _FAILED_LINE.match(ln)
            if m:
                lines[i] = f"{m.group(1)}[ ] {m.group(2)}"
                changed[0] += 1
        return "\n".join(lines)

    workspace.atomic_update_text(path, updater)
    if changed[0] and notify is not None:
        try:
            notify(path, "reopened")
        except Exception:
            pass
    return changed[0]


def insert_task_before(path: Path, task: str, new_title: str,
                       notify=None) -> bool:
    """Insert an unchecked ``- [ ] new_title`` line immediately before the
    first unchecked occurrence of ``task`` (the remediation path: the failed
    check stays unchecked and retries after the repair). Returns False when
    the anchor task is not found."""
    changed = [False]

    def updater(text: str) -> str:
        lines = text.split("\n") if text else []
        i = _svc._find_unchecked(lines, task)
        if i is None:
            return text
        lines.insert(i, f"- [ ] {new_title}")
        changed[0] = True
        return "\n".join(lines)

    workspace.atomic_update_text(path, updater)
    if not changed[0]:
        return False
    if notify is not None:
        try:
            notify(path, "remediation")
        except Exception:
            pass
    return True


def emit_plan_updated(path: Path, root: Path | None = None, cfg=None,
                      reason: str = "updated") -> None:
    """Tell listeners (the GUI's live Plan panel) that the checklist changed.

    Written right after `PLAN.md` is created or a box is ticked, so the page
    can render the checklist while Task 1 is still starting instead of waiting
    for the whole Auto run to finish."""
    try:
        events_mod.get(root, cfg).emit("plan_updated", path=str(path),
                                       reason=reason)
    except Exception:
        pass


# Title of the repair task inserted when a live verification fails its
# evidence gate. It must route to the EDIT branch (no investigation start
# word) and contain no verify/confirm/observe/validate/check words, so the
# evidence gate does not demand browser work from the repair itself. The
# diagnosis travels in the FAILED LIVE TEST context note, never in the title
# (titles are mined for forced file reads). The final clause stops a repair
# from passing the check by breaking behavior the goal freezes.
_REMEDIATION_TITLE = (
    "Repair the defect described in the FAILED LIVE TEST note in your "
    "context: apply the smallest code fix that resolves it, keeping every "
    "other constraint from the goal -- if the fix would change behavior the "
    "goal freezes, do not edit; report the conflict instead")


def _prune_notes(notes: list[str]) -> None:
    """Trim the context-note window IN PLACE: keep the FIRST note (the run's
    reproduce/observe report, whose live-path findings anchor later tasks)
    plus the latest two."""
    if len(notes) > 3:
        del notes[1:-2]


def archive_plan(path: Path, root: Path, reason: str = "superseded") -> Path | None:
    """Copy a superseded plan into `.pedacito/sessions/` before replacing it.

    A finished plan is the record of what the previous Auto run did; starting
    a new goal must not silently erase it. Returns the archive path (or None
    when there was no plan / the copy failed). The live `PLAN.md` is left for
    the caller to overwrite.
    """
    path = Path(path)
    if not path.is_file():
        return None
    dest_dir = Path(root) / ".pedacito" / "sessions"
    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    stem = f"{workspace.stamp()}-plan-{path.name}"
    dest = dest_dir / stem
    n = 1
    while dest.exists():
        dest = dest_dir / f"{stem.removesuffix('.md')}-{n}.md"
        n += 1
    try:
        shutil.copy2(path, dest)
    except OSError:
        return None
    try:
        events_mod.get(Path(root)).emit("plan_archived", path=str(dest),
                                        reason=reason)
    except Exception:
        pass
    return dest


PLANNER_GENERATED_MARKER = "> planner-generated: one title = one intended change"


def write_plan(path: Path, goal: str, titles: list[str],
               generated: bool = False) -> None:
    """Write a fresh plan file: the goal text plus one unchecked task per
    title.

    A multi-line goal is persisted WHOLE: the first line rides the `Goal:`
    line, continuation lines get a `> ` quote prefix so they can never parse
    as task lines. The resume path reads it back with ``read_plan_goal`` --
    workers on a resumed run otherwise see no goal at all.

    ``generated=True`` marks a model-planned list; the bundle lint is skipped
    for those titles because the planner already splits on its own rules and
    a compound-sounding title can still be one cohesive change.
    """
    body = [PLAN_HEADER.rstrip()]
    if generated:
        body.append(PLANNER_GENERATED_MARKER)
    gl = (goal or "").strip()
    if gl:
        first, *rest = gl.splitlines()
        body += ["", f"Goal: {first}"]
        body += [f"> {ln}" if ln else ">" for ln in rest]
    body += ["", *(f"- [ ] {t}" for t in titles)]
    path.parent.mkdir(parents=True, exist_ok=True)
    fileio.write_bytes(path, ("\n".join(body) + "\n").encode("utf-8"))


def read_plan_goal(path: Path) -> str:
    """The full goal text stored in a plan file, or "" when absent/legacy.

    Continuation lines are the `> `-prefixed lines that follow `Goal:`; the
    first task line (or any other content) ends the block. Quote-prefixed
    lines never match `_TASK_LINE`, so ticking boxes is unaffected.
    """
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return ""
    out: list[str] = []
    seen = False
    for ln in lines:
        if not seen:
            if ln.startswith("Goal: "):
                out.append(ln[len("Goal: "):])
                seen = True
            continue
        if ln.startswith("> "):
            out.append(ln[2:])
        elif ln == ">":
            out.append("")
        else:
            break
    return "\n".join(out).strip() if seen else ""


_GOAL_STOPWORDS = frozenset((
    "a", "an", "and", "the", "to", "of", "in", "on", "for", "with", "by",
    "it", "its", "this", "that", "these", "those", "is", "are", "be", "was",
    "were", "i", "we", "you", "my", "our", "your", "please", "make", "then",
    "so", "as", "at", "from", "into", "via", "using", "use", "all", "any",
))


def _goal_tokens(text: str) -> set[str]:
    """Significant lowercase words of a goal/plan, for a content comparison."""
    return {tok for tok in re.findall(r"[a-z0-9_]+", str(text or "").lower())
            if len(tok) > 1 and tok not in _GOAL_STOPWORDS}


def normalize_goal(text: str) -> str:
    """A goal reduced to comparable words: case, punctuation, whitespace and
    markdown punctuation differences must never read as a new goal."""
    return " ".join(re.findall(r"[a-z0-9_]+", str(text or "").lower()))


def _tokens_match(existing: str, goal: str,
                  threshold: float = 0.85) -> bool:
    """True when `goal`'s significant words are (almost) all the existing
    ones: a re-worded summary of the same ask matches, a goal that adds a new
    requirement does not."""
    want = _goal_tokens(goal)
    have = _goal_tokens(existing)
    if not want or not have:
        return False
    return len(want & have) / len(want) >= threshold


def plan_matches_goal(path: Path, goal: str) -> bool:
    """TUI-05: does the plan at `path` belong to `goal`?

    `run_auto` used to reuse whatever plan file was on disk, so `/auto! <new
    goal>` silently ran the previous goal's checklist. A plan records its goal
    on the `Goal:` line, so the comparison is deterministic: the normalized
    texts must be equal, or the goal's significant words must (almost) all
    appear in the recorded goal (a paraphrase of the same ask). When the plan
    is legacy/hand-written and carries no `Goal:` line, its task text is the
    fallback: the goal's words must appear there, so a genuinely new goal
    starts fresh instead of replaying old tasks.

    A missing/empty plan is never a match; the caller writes a fresh one.
    """
    goal_text = str(goal or "").strip()
    if not goal_text:
        return False
    try:
        if not Path(path).is_file():
            return False
    except OSError:
        return False
    recorded = read_plan_goal(Path(path))
    if recorded:
        if normalize_goal(recorded) == normalize_goal(goal_text):
            return True
        return _tokens_match(recorded, goal_text)
    try:
        body = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return _tokens_match(body, goal_text)


TASK_SCHEMA = {
    "type": "object",
    "properties": {
        "goal": {"type": "string", "maxLength": 400},
        "tasks": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    # Grammar-constrained sampling force-closes a string AT
                    # maxLength (valid JSON, no truncation flag), which can cut
                    # a title mid-sentence or derail the planner into ending
                    # the list early; generate_tasks re-asks when a title
                    # arrives at the cap.
                    "title": {"type": "string", "maxLength": 800},
                },
                "required": ["title"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["tasks"],
    "additionalProperties": False,
}

PLAN_SCHEMA = _copy.deepcopy(TASK_SCHEMA)
PLAN_SCHEMA["properties"]["tasks"]["items"]["properties"]["depends_on"] = {
    "type": "array", "items": {"type": "integer"},
    "description": "1-based numbers of EARLIER tasks this one depends on "
                   "(task 1 is the first); omit when none"}

_SIMPLE_WEB_GOAL_RE = re.compile(
    r"\b(?:website|webpage|web page|landing page|personal site|bio|"
    r"portfolio|static site|index\.html|styles?\.css|stylesheet|hero|"
    r"card|theme|layout|css|styling|restyle|redesign)\b", re.IGNORECASE)
_BUILD_STACK_GOAL_RE = re.compile(
    r"\b(?:react|next\.js|nuxt|sveltekit|vite|webpack|rollup|parcel|"
    r"angular|vue cli|django|flask|fastapi|express|backend|database|"
    r"api endpoint)\b", re.IGNORECASE)


def _simple_web_goal(text: str) -> bool:
    """A static page brief: visual polish, not an enterprise feature build."""
    text = text or ""
    return bool(_SIMPLE_WEB_GOAL_RE.search(text)) \
        and not _BUILD_STACK_GOAL_RE.search(text)


WEB_PLAN_NOTE = """\
STATIC WEB PAGE MODE -- the goal is a hand-authored page. Task titles must
preserve the user's exact requested copy, links and section order VERBATIM;
plan only visual craft (typography, spacing, colour, cards, buttons, link
badges, responsive layout). Forbid invented sections and boilerplate: no fake
contact forms, no mobile hamburger toggle on a one-page bio with two links, no
dummy JavaScript, no unrequested README.md deployment manual, no rigid
accessibility-test checklist, and no trailing "Run tests / Verify the page"
item -- the loop already runs webcheck and verification after every edit
task. A no-build site gets complete browser-valid CSS -- never raw
`@tailwind` build directives in a linked stylesheet (write real CSS, or use
the Tailwind CDN script with utility classes)."""


GREENFIELD_PLAN_NOTE = """\
GREENFIELD PROJECT -- the workspace has no source files yet; this goal builds
it from scratch. The one exception to the no-documentation-chores rule: include
exactly one task that writes a real README.md, placed AFTER the code tasks so
it documents what was actually built. That README must contain an Overview &
Architecture section, a Quick Start with exact copy-pasteable commands for
every CLI subcommand (concrete example arguments and the real flags), and a
Running Tests section with the exact test command (e.g. `python -m unittest
-v`). Any command-line entry point must print its help (`parser.print_help()`)
when run with no arguments instead of crashing with a traceback."""


PLAN_SYSTEM = """\
You break a software goal into a small, ordered list of single-focus
implementation tasks for an autonomous coding loop. The loop will implement
them one at a time, each in a fresh context window that sees only the goal,
the current task, and whatever source it looks up.

Rules:
- Order matters: foundations and dependencies first, integration last.
- Each task must be small enough to finish in one focused session and to
  verify by running a command (tests, a linter, an import, a script).
- Each title is a clear, imperative instruction ("Implement the markdown
  parser"), not a wish ("there should be a parser").
- One title, one change: never bundle distinct edits into one task ("Remove
  the old header and update the CSS" is two tasks). A bundled task cannot be
  verified or rolled back selectively when one of its changes breaks
  something.
- A title that hits its length cap is CUT mid-sentence and loses criteria:
  compress the goal's wording instead of copying long passages, and split a
  check with sub-items (a/b/c/d) into one task per sub-item.
- Use as many tasks as the work genuinely needs. Do not cap the count at a
  fixed number; a large repair may need a dozen or more real steps, while a
  small fix may need one. Do not pad the plan with tiny stub tasks.
- Do not include meta-tasks (planning, documentation-only chores, git work).
- Do not end the plan with a standalone re-check item ("Run the tests",
  "Verify the page renders", "Check that everything works"): the loop
  already runs verification (webcheck, the configured verify command,
  impacted tests) after EVERY edit task, so a trailing no-op checklist item
  adds no work. Where the rules above demand a live checkpoint, title it
  with the specific behavior to observe -- never a generic
  "verify everything" closer.
- If the goal is a BUG or a broken program (a traceback, a wrong result), do
  not return an empty list: produce concrete repair steps -- reproduce the
  failure, locate the cause, fix it, then verify. "Fix the bug" is a valid
  task title when that is genuinely all there is to do.
- If the goal describes observable behavior -- a UI, a game, rendering, or a
  complaint like "X was added but is not showing / still looks wrong" -- the
  FIRST task must run the program and observe the actual current behavior,
  and the LAST task must run the program and observe that the change took
  visible effect. Title them with how to observe and, for a size/layout
  claim, the number to measure ("Run the game and verify the canvas is at
  most 480x360 and scrollHeight equals innerHeight"): the loop FAILS a
  verification task that never drove the app.
- If the goal lists several independent visible changes, put a live
  verification checkpoint after EACH one, not a single checkpoint at the
  end: when one big final check fails, the failure cannot be attributed to
  a single change and the loop cannot repair selectively.
- A checkpoint that confirms a DEFECT ("observe the timing to confirm the
  12-second delay") asserts the BEFORE state: once the plan's own change
  lands, it can never pass again, and the loop will keep failing and
  repairing it. Title pre-change observations "Reproduce..." or
  "Investigate..." (they report findings; the loop does not gate them);
  phrase every Verify/Confirm/Observe checkpoint as the AFTER-change
  expectation ("Verify spawning begins 3 seconds into a round").
- If the goal says an earlier change never took effect, treat WHICH FILE the
  program actually runs as unknown: include a task to confirm which code is
  really loaded (who imports or instantiates it) before any edit task --
  dead or duplicated definitions are the usual culprit.
- Carry every concrete constraint from the goal into the titles of the tasks
  that must honour it ("Remove the mid-body head block, KEEPING the doubled
  30-row height and the width unchanged"): a worker's attention goes to its
  title, and a numeric or visible constraint that lives only in the goal
  prose is easily lost mid-edit.
- When the goal explicitly asks to delegate work to specific subagents,
  roles (`explore`, `general`, `verifier`), or model profiles, preserve
  those delegation instructions (role, profile name, and target file scope)
  in the generated task titles rather than stripping them out.
- A task may be investigation-only ("Reproduce...", "Locate the cause...",
  "Check..."). Keep such a title free of edit verbs and put the actual code
  change in a later task; the loop treats it as a checkpoint and does not
  expect edits.
- NEVER return zero tasks. Every goal has at least one concrete step."""


def deps_from(raw, n: int) -> list[list[int]]:
    """Per-task `depends_on` lists (0-based indexes of EARLIER tasks), aligned
    with `_titles_from(raw)`; [] entries where none were given. The plan's
    `depends_on` values are 1-based task numbers, converted to indexes here."""
    entries = raw.get("tasks") if isinstance(raw, dict) else raw
    out: list[list[int]] = []
    for i, entry in enumerate(entries or []):
        deps: list[int] = []
        if isinstance(entry, dict):
            for d in entry.get("depends_on") or []:
                try:
                    k = int(d) - 1
                except (TypeError, ValueError):
                    continue
                if 0 <= k < n and k != i:
                    deps.append(k)
        out.append(deps)
    return out[:n] + [[] for _ in range(max(0, n - len(out)))]


def order_by_dependencies(titles: list[str], deps: list[list[int]]) -> list[str]:
    """Titles in an order that respects `deps` (stable: ties keep the
    planner's order; a cycle is broken by keeping the original order)."""
    n = len(titles)
    placed: list[int] = []
    left = list(range(n))
    while left:
        for i in left:
            if all(d in placed for d in deps[i] if d < n):
                placed.append(i)
                left.remove(i)
                break
        else:                       # a cycle: give up on ordering the rest
            placed.extend(left)
            break
    return [titles[i] for i in placed]


def replace_unchecked(path: Path, titles: list[str]) -> None:
    """Replace every still-unchecked task in a plan file with `titles`, keeping
    done/failed lines and the header (used when the planner revises the rest)."""
    def updater(text: str) -> str:
        lines = text.split("\n") if text else []
        out: list[str] = []
        inserted = False
        for ln in lines:
            if _svc._is_unchecked(ln):
                if not inserted:
                    out += [f"- [ ] {t}" for t in titles]
                    inserted = True
                continue
            out.append(ln)
        if not inserted:
            out += [f"- [ ] {t}" for t in titles]
        return "\n".join(out) + "\n"

    workspace.atomic_update_text(path, updater)


def _titles_from(raw) -> list[str]:
    """Pull task titles out of a planning reply, tolerating a bare list or a
    list of plain strings as well as the schema's [{title: ...}] shape."""
    if isinstance(raw, dict):
        entries = raw.get("tasks") or []
    elif isinstance(raw, list):
        entries = raw
    else:
        return []
    titles = []
    for entry in entries:
        if isinstance(entry, dict):
            title = str(entry.get("title", "")).strip()
            if title:
                titles.append(title)
        elif isinstance(entry, str) and entry.strip():
            titles.append(entry.strip())
    return titles


# TUI-02: a plan item that only re-runs a check the loop already performs after
# every edit task ("verify ...", "run tests to confirm ..."). Pure filler: no
# edit verb, so it never changes code and its evidence gate duplicates the
# per-task verification.
_VERIFY_ONLY_FILLER_RE = re.compile(
    r"^\s*(?:verify\b|run\s+(?:the\s+)?tests?\b|"
    r"check\s+that\b|test\s+that\b|confirm\b)",
    re.IGNORECASE)

# TUI-02: files a fresh plan must NOT re-create when they already exist as real
# (non-stub) files, unless the goal explicitly asks to modify them.
_REDUNDANT_CREATE_FILES = ("package.json", "index.html", "styles.css")
_CREATE_VERB_RE = re.compile(
    r"^\s*(?:create|add|write|scaffold)\b", re.IGNORECASE)


_DELEGATION_WORD_RE = re.compile(
    r"\b(?:delegate|delegated|delegation|subagent|sub-agent|profile|"
    r"verifier|task\s+tool)\b",
    re.IGNORECASE,
)

# Explicit multi-model delegation directive for Auto mode. Kept deliberately
# narrow: a bare mention of a `profile` (e.g. a user-profile UI task) must
# never turn on delegation. A directive word plus available configured
# profiles is required, and the caller must already have allow_subagents on.
_EXPLICIT_DELEGATION_RE = re.compile(
    r"\b(?:delegate|delegated|delegation|delegar|delegue|subagent|sub-agent|"
    r"subagente|multi-model|multi\s+model|multi-profile|separate\s+"
    r"(?:worker|model|profile)|multiple\s+(?:models?|workers?|profiles?)|"
    r"orchestrat\w*|orquest\w*|"
    r"turn[- ]?1\s+(?:multi-model\s+)?delegation|"
    r"spawn\s+(?:the\s+)?(?:assigned\s+)?workers?|"
    r"parallel\s+(?:workers?|models?|subagents?|sub-agents?)|"
    r"delegation\s+instructions?)\b",
    re.IGNORECASE,
)
_PROFILE_TOKEN_STOP = frozenset({
    "model", "models", "profile", "profiles", "worker", "workers", "agent",
    "agents", "local", "hosted", "cloud", "remote", "high", "medium", "low",
    "flash", "pro", "mini", "max", "base", "default", "instance", "server",
})
# Prose that names a profile as a reserve/escalation/fallback option must not
# turn that profile into an automatic Turn-0 worker roster entry.
_RESERVE_PROFILE_CONTEXT_RE = re.compile(
    r"\b(?:reserve|escalat\w*|fallback|hard[- ]bug|only\s+after|if\s+needed|"
    r"stop[- ]and[- ]report|alt(?:ernate)?\s*[:=]|alt\s*:)\b",
    re.IGNORECASE,
)
# A prose fallback mention only counts as an explicit worker assignment when
# it appears in a slice/worker/task/stage clause bound with on/using/with
# (e.g. "slice A on glm-5_3-flash-high", "worker on deepseek-flash").
_ASSIGNMENT_CUE_RE = re.compile(
    r"\b(?:slice|worker|task|stage|run)\b[^.\n]{0,160}?\b(?:on|using|with)\b",
    re.IGNORECASE,
)


def _profile_variants(name: str, body) -> list[str]:
    variants: list[str] = [str(name or "").strip()]
    if isinstance(body, dict):
        variants.extend(str(body.get(k) or "") for k in
                        ("model", "display_name"))
        aliases = body.get("aliases")
        if isinstance(aliases, (list, tuple, set)):
            variants.extend(str(a) for a in aliases)
        elif isinstance(aliases, str):
            variants.append(aliases)
    variants.extend(f"{name}-{lvl}" for lvl in ("high", "medium", "low"))
    return [v.strip() for v in variants if v and len(v.strip()) >= 3]


def _profile_linked_lines(text: str, ref: str, cfg) -> list[str]:
    """Lines of ``text`` that mention ``ref`` (by name/alias/model)."""
    profiles = getattr(cfg, "profiles", None) or {}
    low_text = str(text or "").lower()
    variants = [str(ref or "").strip()]
    for name, body in profiles.items():
        if str(name).strip().lower() == str(ref).strip().lower():
            variants = _profile_variants(str(name), body)
            break
    # Include the base profile name when ``ref`` is an effort alias.
    for name, body in profiles.items():
        if any(str(name).lower() == v.lower() for v in variants):
            variants.extend(_profile_variants(str(name), body))
    lines = str(text or "").splitlines() or [str(text or "")]
    hits: list[str] = []
    for line in lines:
        low = line.lower()
        for variant in variants:
            v = variant.lower().strip()
            if not v:
                continue
            if re.search(rf"(?<![\w.-]){re.escape(v)}(?![\w.-])", low):
                hits.append(line)
                break
    if not hits and ref and ref.lower() in low_text:
        hits = [ln for ln in lines if ref.lower() in ln.lower()]
    return hits


def _is_reserve_profile_ref(text: str, ref: str, cfg) -> bool:
    """True when ``ref`` is named in reserve/escalation/fallback prose or is
    mapped to an escalation/fallback role in config."""
    roles = getattr(cfg, "roles", None)
    if isinstance(roles, dict):
        reserved_roles = {str(roles.get(role) or "").strip().lower()
                          for role in ("escalate", "fallback", "repair")}
        reserved_roles.discard("")
        if str(ref or "").strip().lower() in reserved_roles:
            return True
        profiles = getattr(cfg, "profiles", None) or {}
        if isinstance(profiles, dict):
            for name, body in profiles.items():
                if str(name).strip().lower() == str(ref).strip().lower():
                    if isinstance(body, dict):
                        tags = body.get("labels") or body.get("tags") or ()
                        if isinstance(tags, str):
                            tags = [tags]
                        if any("reserve" in str(t).lower()
                               or "escalat" in str(t).lower() for t in tags):
                            return True
                    break
    for line in _profile_linked_lines(text, ref, cfg):
        if _RESERVE_PROFILE_CONTEXT_RE.search(line):
            return True
    return False


def _ref_explicitly_assigned_in_prose(text: str, ref: str, cfg) -> bool:
    """True when ``ref`` appears in an explicit slice/worker assignment clause."""
    for line in _profile_linked_lines(text, ref, cfg):
        if _ASSIGNMENT_CUE_RE.search(line):
            return True
    return False


def _mentioned_profile_refs(text: str, cfg) -> list[str]:
    """Explicit profile references (base names, aliases, model IDs, effort
    aliases like ``glm-5_3-flash-high``) named in text, in prompt order."""
    profiles = getattr(cfg, "profiles", None)
    if not isinstance(profiles, dict) or not profiles:
        return []
    low = (text or "").lower()
    prompt_tokens = {
        t for t in re.findall(r"[a-z][a-z0-9]{2,}", low)
        if t not in _PROFILE_TOKEN_STOP
    }
    hits: list[tuple[int, str]] = []
    for name, body in profiles.items():
        pname = str(name or "").strip()
        if not pname:
            continue
        variants: list[str] = [pname]
        if isinstance(body, dict):
            variants.extend(str(body.get(k) or "") for k in
                            ("model", "display_name"))
            aliases = body.get("aliases")
            if isinstance(aliases, (list, tuple, set)):
                variants.extend(str(a) for a in aliases)
            elif isinstance(aliases, str):
                variants.append(aliases)
        # Effort aliases resolve to the same configured base profile.
        variants.extend(f"{pname}-{lvl}" for lvl in ("high", "medium", "low"))
        matched_ref = ""
        matched_pos = -1
        for variant in variants:
            v = variant.strip().lower()
            if len(v) < 3:
                continue
            m = re.search(rf"(?<![\w.-]){re.escape(v)}(?![\w.-])", low)
            if m and (matched_pos < 0 or m.start() < matched_pos):
                matched_pos = m.start()
                matched_ref = variant.strip()
        if not matched_ref and prompt_tokens:
            name_tokens = [
                t for t in re.split(r"[^a-z0-9]+", pname.lower())
                if len(t) >= 3 and t not in _PROFILE_TOKEN_STOP
            ]
            if any(pt.startswith(tok) or tok.startswith(pt)
                   for pt in prompt_tokens for tok in name_tokens):
                m = re.search(rf"(?<![\w.-]){re.escape(pname)}(?![\w.-])", low)
                if m:
                    matched_pos = m.start()
                    matched_ref = pname
        if matched_ref:
            hits.append((matched_pos if matched_pos >= 0 else 10**9,
                         matched_ref))
    hits.sort(key=lambda item: item[0])
    out: list[str] = []
    seen: set[str] = set()
    for _pos, ref in hits:
        key = ref.lower()
        if key not in seen:
            seen.add(key)
            out.append(ref)
    return out


_AUTO_DELEGATION_FILE_RE = re.compile(
    r"(?<![\w./-])(?:[\w.-]+/)*[\w.-]+\.(?:py|pyi|js|jsx|ts|tsx|go|rs|java|"
    r"kt|rb|php|cs|c|h|cpp|hpp|css|scss|html|vue|svelte|sql|sh|ps1|toml|yaml|"
    r"yml|json|md|txt)(?![\w.-])",
    re.IGNORECASE,
)


def _auto_delegation_worker_refs(text: str, cfg, mentioned: list[str]) -> list[str]:
    """Deterministic eligible worker profile refs for Auto delegation."""
    profiles = getattr(cfg, "profiles", None)
    if not isinstance(profiles, dict) or not profiles:
        return []
    active = str(getattr(cfg, "active_profile", "") or "").strip().lower()
    seen_lower: set[str] = set()
    refs: list[str] = []

    def _add(ref: str, *, allow_parent: bool = False) -> None:
        name = str(ref or "").strip()
        if not name:
            return
        low = name.lower()
        if low in seen_lower:
            return
        if not allow_parent and active and low == active:
            return
        if _is_reserve_profile_ref(text, name, cfg):
            return
        try:
            from .. import delegation_plan as dp
            body = profiles.get(name)
            if body is None:
                res, _issues = dp.resolve_profile_ref(cfg, name)
                body = profiles.get(str(res.profile_name)) if res is not None else None
                if res is None:
                    return
                name = str(res.profile_name or name)
                low = name.lower()
                if low in seen_lower:
                    return
                if not allow_parent and active and low == active:
                    return
            if not isinstance(body, dict):
                return
            hosted = dp.profile_endpoint_is_hosted(cfg, name, body)
            if hosted and not dp.hosted_delegation_allowed(
                    cfg, local_only=bool(getattr(cfg, "local_only", False))):
                return
        except Exception:
            return
        seen_lower.add(low)
        refs.append(name)

    # Explicitly mentioned non-reserve profiles first (deterministic prompt
    # order), excluding the parent/coordinator profile.
    for ref in mentioned or ():
        _add(ref)
    # Then the configured worker profiles in profile-table order.
    if not refs:
        for name in profiles:
            _add(str(name))
    # A single-profile config whose only profile is the active parent still
    # counts as "no separate worker profiles configured".
    return refs


def _auto_delegation_scopes(text: str, count: int) -> list[tuple[str, ...]]:
    """Partition concrete project files named in the goal into disjoint scopes."""
    files: list[str] = []
    seen: set[str] = set()
    for match in _AUTO_DELEGATION_FILE_RE.finditer(str(text or "")):
        token = match.group(0).strip().strip(".,;:")
        low = token.lower()
        if not token or low in seen:
            continue
        # Never treat plan/state artifacts as implementation slices.
        if token in ("PLAN.md",) or token.startswith((".pedacito/",)):
            continue
        seen.add(low)
        files.append(token)
    # Prefer explicit path-qualified files when the goal also mentions bare
    # names (model ids like llama.cpp or ambiguous settings.js): a wrong
    # narrow scope would block patch-back for the real project path.
    path_like = [f for f in files if "/" in f]
    if path_like:
        files = path_like
    if count <= 0:
        return []
    if not files:
        return [()] * min(count, 1)
    n = min(count, len(files))
    groups: list[list[str]] = [[] for _ in range(n)]
    for i, path in enumerate(files):
        groups[i % n].append(path)
    return [tuple(g) for g in groups if g]


def _mark_auto_inferred_scope(plan):
    """Tag an auto-built DelegationRunPlan's scopes as advisory/inferred.

    ``_auto_delegation_scopes`` extracts filenames mentioned in the goal text;
    they group work for display/validation but are not an explicit disjoint
    partition chosen by the caller. A ``general`` worktree worker must still
    be able to edit any valid in-workspace repo file, so execution treats these
    scopes as non-blocking for edits (explicit parallel scopes stay strict).
    """
    if plan is None:
        return plan
    try:
        object.__setattr__(plan, "_evidence_scope_inferred", True)
    except Exception:
        pass
    return plan


def _build_auto_delegation_plan(text: str, cfg, parsed, mentioned: list[str]):
    """Deterministic Auto-mode delegation roster (implementation -> general)."""
    from .. import delegation_plan as dp
    if bool(getattr(cfg, "safe_mode", False)):
        return None
    perm_mode = str(getattr(cfg, "permission_mode", "ask") or "ask").strip().lower()
    if perm_mode in ("plan", "read_only", "readonly"):
        return None
    role = dp.infer_delegation_role(text, default="general")
    if role == "explore" and not re.search(
            r"(?i)\b(?:research|explore|investigate|inspect|investigar|explorar)\b",
            text):
        role = "general"
    refs = _auto_delegation_worker_refs(text, cfg, mentioned)
    if not refs:
        return None
    try:
        max_parallel = int(getattr(cfg, "subagent_max_parallel", 3) or 3)
    except (TypeError, ValueError):
        max_parallel = 3
    max_parallel = max(1, min(8, max_parallel))
    selected = refs[:max_parallel]
    scopes = _auto_delegation_scopes(text, len(selected))
    if not scopes:
        scopes = [()]
    if len(scopes) < len(selected):
        selected = selected[:len(scopes)]
    raw_workers = []
    for i, ref in enumerate(selected):
        scope = scopes[i] if i < len(scopes) else ()
        raw_workers.append({
            "profile": ref,
            "role": role,
            "evidence_scope": list(scope),
            "brief": f"Delegated {role} stage for {ref}",
        })
    parent_ref = str(getattr(parsed, "parent_ref", "") or "")
    try:
        plan = dp.build_delegation_plan(
            cfg, text, parent_ref=parent_ref, workers=raw_workers)
    except Exception:
        plan = None
    if plan is not None and getattr(plan, "valid", False) \
            and list(getattr(plan, "workers", ()) or ()):
        return _mark_auto_inferred_scope(plan)
    # Fallback: a single write-capable general worker without a narrow scope
    # (empty scope allows the whole project, so it never blocks patch-back).
    if selected and role == "general":
        try:
            plan = dp.build_delegation_plan(
                cfg, text, parent_ref=parent_ref,
                workers=[{"profile": selected[0], "role": "general",
                          "brief": f"Delegated general stage for {selected[0]}"}])
        except Exception:
            plan = None
        if plan is not None and getattr(plan, "valid", False) \
                and list(getattr(plan, "workers", ()) or ()):
            return _mark_auto_inferred_scope(plan)
    return None


def maybe_attach_delegation_plan(spec_text: str, cfg, *, auto: bool = False):
    """Attach an approved DelegationRunPlan for an explicit or Auto prompt.

    Deterministic and zero-LLM: when the goal explicitly asks to delegate to
    configured subagent profiles and ``allow_subagents`` is enabled, resolve
    the requested profiles through the existing ``delegation_plan`` builder
    and store the resulting plan on ``cfg``. The normal gather path then
    executes that approved roster through ``task(role=..., profile=...)`` (so
    real ``subagent_start`` events are emitted) instead of silently running a
    single-model serial PLAN.md loop. Returns the plan when attached, else
    None. Invalid / unauthorized prompts leave existing behavior unchanged.

    With ``auto=True`` (Auto-mode execution), an implementation goal with
    ``allow_subagents`` enabled and configured worker profiles gets a
    deterministic write-capable ``general`` roster even without the literal
    word "delegate"; research-only goals stay read-only ``explore``.
    """
    if cfg is None or not str(spec_text or "").strip():
        return None
    existing = getattr(cfg, "_delegation_plan", None)
    if existing is not None:
        return existing
    if not bool(getattr(cfg, "allow_subagents", False)):
        return None
    if int(getattr(cfg, "_depth", 0) or 0) >= 1:
        return None
    profiles = getattr(cfg, "profiles", None)
    if not isinstance(profiles, dict) or not profiles:
        return None
    text = str(spec_text)
    mentioned_probe = _mentioned_profile_refs(text, cfg)
    explicit_delegation = bool(_EXPLICIT_DELEGATION_RE.search(text))
    auto_mode = bool(auto) or bool(getattr(cfg, "_auto_delegation", False))
    if not explicit_delegation:
        # Also honor an explicit multi-model / Turn-1 / parallel slice prompt
        # that names two or more configured profiles/workers without using
        # the literal word "delegate".
        if not (auto_mode and not bool(getattr(cfg, "safe_mode", False))
                and str(getattr(cfg, "permission_mode", "ask") or "").strip().lower()
                not in ("plan", "read_only", "readonly")):
            if len(mentioned_probe) < 2 or not re.search(
                    r"(?i)\b(?:parallel|workers?|models?|turn[- ]?1|spawn|"
                    r"slices?|multi[- ]profile|profiles?)\b", text):
                return None
    try:
        from .. import delegation_plan as dp
    except Exception:
        return None
    try:
        parsed = dp.parse_delegation_prompt(text)
    except Exception:
        parsed = None
    worker_requests = list(getattr(parsed, "worker_requests", ()) or ()) \
        if parsed is not None else []
    parent_ref = str(getattr(parsed, "parent_ref", "") or "")

    def _build(raw_workers):
        try:
            plan = dp.build_delegation_plan(
                cfg, text, parent_ref=parent_ref, workers=raw_workers)
        except Exception:
            return None
        if not getattr(plan, "valid", False):
            return None
        if not list(getattr(plan, "workers", ()) or ()):
            return None
        return plan

    plan = _build(worker_requests) if worker_requests else None
    if plan is None and auto_mode:
        plan = _build_auto_delegation_plan(
            text, cfg, parsed, mentioned_probe)
    if plan is None:
        mentioned = mentioned_probe or _mentioned_profile_refs(text, cfg)
        # Prose mentions alone are NOT a roster: reserve/escalation models
        # (e.g. ergo-1_0 / qwen4-max) and unassigned profiles mentioned in a
        # model-policy list must never become automatic Turn-0 tasks. Only
        # profiles explicitly assigned to a slice/worker clause are eligible;
        # otherwise the coordinator calls task(...) explicitly for each slice.
        mentioned = [
            ref for ref in mentioned
            if not _is_reserve_profile_ref(text, ref, cfg)
            and _ref_explicitly_assigned_in_prose(text, ref, cfg)
        ]
        if not mentioned:
            return None
        role = dp.infer_delegation_role(text, default="general")
        plan = _build([
            {"profile": ref, "role": role,
             "brief": f"Delegated {role} stage for {ref}"}
            for ref in mentioned
        ])
    if plan is None:
        return None
    try:
        cfg._delegation_plan = plan
        cfg._delegation_plan_executed = False
    except Exception:
        return None
    return plan

def _delegation_plan_note(plan) -> str:
    """Compact planner-prompt note naming the approved profiles/workers."""
    workers = list(getattr(plan, "workers", ()) or ())
    if not workers:
        return ""
    rows = []
    for i, w in enumerate(workers, 1):
        prof = getattr(w, "profile", None)
        pname = str(getattr(prof, "profile_name", "") or "")
        model = str(getattr(prof, "model_id", "") or "")
        role = str(getattr(w, "role", "") or "general")
        rows.append(f"{i}. {role} on {pname} ({model})")
    return (
        "MULTI-PROFILE DELEGATION MODE -- the goal explicitly requested "
        "multi-model subagent delegation and an approved worker roster is "
        "attached to this run:\n" + "\n".join(rows) + "\n"
        "On Turn 1 the harness/coordinator must dispatch these workers in "
        "parallel via task(role=..., profile=..., model=...); use role "
        "`general` for write-capable implementation workers and "
        "`explore`/`verifier` for read-only research/review, with explicit "
        "profile/model arguments and disjoint file scopes. "
        "Return ONE concise coordination task title (do not decompose the "
        "goal into a single-model serial checklist); preserve every worker "
        "role, profile name and target file scope in that title."
    )


def _is_verify_only_filler(task: str) -> bool:
    """True for a verification-only filler task (no edit verb, nothing to
    implement): its deliverable is already covered by the loop's per-task
    verification."""
    low = (task or "").strip().lower()
    if not _VERIFY_ONLY_FILLER_RE.match(low):
        return False
    if _DELEGATION_WORD_RE.search(low):
        return False
    return not _EDIT_WORDS_RE.search(low)


def _file_is_non_stub(root: Path, rel: str) -> bool:
    """True when `rel` exists and carries more than a skeleton header."""
    path = Path(root) / rel
    try:
        text = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return False
    if not text:
        return False
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    code = [ln for ln in lines
            if not ln.lstrip().startswith(("#", "//", "/*", "*", "<!--"))]
    return bool(code)


def _redundant_create_task(title: str, spec_text: str, root: Path) -> bool:
    """TUI-02: a "create package.json/index.html/styles.css" task is redundant
    when the file already exists as a real file and the goal does not name it."""
    low = (title or "").strip().lower()
    if not _CREATE_VERB_RE.match(low):
        return False
    mentions = _svc._mode_file_mentions(low)
    if not mentions:
        return False
    goal = (spec_text or "").lower()
    for rel in mentions:
        base = rel.rsplit("/", 1)[-1].lower()
        if base not in _REDUNDANT_CREATE_FILES:
            continue
        if not _svc._file_is_non_stub(root, rel):
            continue
        if base in goal:
            return False            # the goal explicitly asks to touch it
        return True
    return False


# C5-M9: a trivial single-file documentation/comment append ("Append 'Smoke:
# verified locally.' to docs/GUI-SMOKE.md") is ONE edit. The planner still
# invents redundant verification sub-tasks for it; collapse those to the
# single append so the loop does not run a pointless re-check after the edit
# already landed cleanly.
_TRIVIAL_APPEND_VERB_RE = re.compile(
    r"^\s*(?:please\s+)?(?:append|add)\b", re.IGNORECASE)
_TRIVIAL_APPEND_QUOTE_RE = re.compile(r"[\"'\u2018\u2019\u201c\u201d`]")


def _trivial_append_goal(text: str) -> bool:
    """True for a goal that is a single-file quoted append: it opens with an
    append/add verb, carries one quoted literal, and names exactly one file.
    Such a goal needs exactly one edit task -- any further planner tasks are
    redundant verification the loop already runs after the edit."""
    if not _TRIVIAL_APPEND_VERB_RE.match(text or ""):
        return False
    if _DELEGATION_WORD_RE.search(text or ""):
        return False
    if not _TRIVIAL_APPEND_QUOTE_RE.search(text or ""):
        return False
    files = _svc._mode_file_mentions(text)
    return len(files) == 1


def _filter_fresh_plan_titles(titles: list[str], spec_text: str,
                              root: Path | None) -> list[str]:
    """TUI-02/TUI-05: prune a fresh plan of filler and redundant tasks.

    Drops verification-only filler only when real implementation tasks remain
    (verification already runs after every edit task), and skips "create
    package.json/index.html/styles.css" when those files already exist. Never
    returns an empty list: the caller's fallback fills a genuinely empty plan."""
    if root is not None:
        titles = [t for t in titles
                  if not _svc._redundant_create_task(t, spec_text, root)]
    # C5-M9: a trivial single-file append is one edit -- drop every extra
    # verification sub-task the planner invented after it.
    if _svc._trivial_append_goal(spec_text):
        impl = [t for t in titles
                if not _svc._is_verify_only_filler(t)]
        # The append itself carries the append/add verb; prefer it over any
        # remaining re-check prose the filler filter did not drop.
        verb = next((t for t in impl
                     if re.search(r"\b(?:append|add)\b", t, re.IGNORECASE)),
                    None)
        return [verb] if verb is not None else (impl or titles)[:1]
    implementation = [t for t in titles
                      if not _svc._is_verify_only_filler(t)]
    return implementation or titles


def grant_auto_test_command(root: Path, cfg) -> str:
    """TUI-03/CLI-04: `/auto!` is an explicit user-approved autonomous loop, so
    a declared, safe project test command (package.json ``scripts.test`` ->
    ``npm test``, or a pytest suite) is granted for the run: set
    ``test_command`` and ``verify_tests`` so the per-task impacted tests and
    the final gate actually run. Only when real test files exist; an explicit
    user ``test_command`` already wins and is never overridden."""
    if (getattr(cfg, "test_command", "") or "").strip():
        return ""
    from .. import testsel
    try:
        if not testsel.has_test_files_on_disk(root):
            return ""
        detected = str(testsel.detect_test_command(root, cfg) or "").strip()
    except Exception:
        return ""
    if not detected:
        return ""
    cfg.test_command = detected
    cfg.verify_tests = True
    try:
        cfg.sources["test_command"] = "tui /auto! (granted)"
    except Exception:
        pass
    return detected


_SPEC_PATH_RE = re.compile(
    r"(?<![\w@])(?:[A-Za-z]:[\\/])?[\w@./\\-]*[/\\]?[\w@.-]+\.(?:md|markdown|txt)",
    re.IGNORECASE)

_SPEC_EXCERPT_BYTES = 12_000


def _discover_referenced_spec(root: Path | None, cfg, spec_text: str) -> str:
    """Read a bounded excerpt of an explicitly referenced spec file (E-02).

    Auto used to hallucinate `PLAN.md` from a filename alone. When the goal
    text names a readable `.md`/`.txt`/spec path inside the project or under a
    user `allowed_read_roots` entry, read a bounded excerpt (up to ~12 KB,
    strictly read-only, checking `is_sensitive_path` and containment) so the
    planner grounds its checklist in the real spec. Returns a context block or
    "" (never blocks planning).
    """
    if root is None or not spec_text:
        return ""
    from .. import security

    text = str(spec_text or "")
    candidates: list[str] = []
    for m in _SPEC_PATH_RE.finditer(text):
        raw = m.group(0).strip().strip("`\"'")
        if not raw:
            continue
        lower = raw.lower()
        if not lower.endswith((".md", ".markdown", ".txt")):
            continue
        if raw not in candidates:
            candidates.append(raw)
    if not candidates:
        return ""
    try:
        base = Path(root).expanduser().resolve()
    except OSError:
        base = Path(root).expanduser()
    blocks: list[str] = []
    seen: set[str] = set()
    for raw in candidates[:4]:
        try:
            path = Path(raw).expanduser()
        except (TypeError, ValueError):
            continue
        resolved: Path | None = None
        if path.is_absolute():
            try:
                rr = Path(os.path.realpath(path)).resolve()
            except OSError:
                continue
            if security.is_sensitive_path(str(rr)):
                continue
            # External references require an explicit allowed read root.
            for entry in (getattr(cfg, "allowed_read_roots", ()) or ()):
                try:
                    er = Path(str(entry or "")).expanduser()
                    if not er.is_absolute():
                        er = base / er
                    if rr == er.resolve() or rr.is_relative_to(er.resolve()):
                        resolved = rr
                        break
                except (OSError, ValueError, RuntimeError):
                    continue
        else:
            try:
                rr = (base / path).resolve()
            except OSError:
                continue
            if security.is_sensitive_path(str(rr)):
                continue
            try:
                security.resolve_safe_path(base, str(path))
            except security.SecurityError:
                continue
            resolved = rr
        if resolved is None or not resolved.is_file():
            continue
        key = str(resolved)
        if key in seen:
            continue
        seen.add(key)
        try:
            content = fileio.read_text(resolved, errors="replace")
        except OSError:
            continue
        if not content.strip():
            continue
        content = content[:_SPEC_EXCERPT_BYTES]
        try:
            rel = resolved.relative_to(base).as_posix()
        except ValueError:
            rel = str(resolved)
        blocks.append(f"REFERENCED SPEC EXCERPT ({rel}):\n{content}")
    if not blocks:
        return ""
    return "\n\n".join(blocks)


def _delegation_coordination_title(plan, body: str) -> str:
    """Single Auto-plan title for an attached multi-profile roster."""
    profs = []
    for w in list(getattr(plan, "workers", ()) or ()):
        prof = getattr(w, "profile", None)
        name = str(getattr(prof, "profile_name", "") or "").strip()
        if name and name not in profs:
            profs.append(name)
    first = next((ln.strip() for ln in str(body or "").splitlines()
                  if ln.strip()), "delegated work")
    title = ("Coordinate delegated multi-profile work"
             + (f" ({', '.join(profs)})" if profs else "")
             + f": {first[:420]}")
    return title[:800]


def generate_tasks(spec_text: str, client, cfg,
                   root: Path | None = None, with_deps: bool = False,
                   *, auto_delegation: bool = False):
    """Ask the model to break `spec_text` into an ordered task list.

    Re-asks once when a title arrives at exactly the schema's length cap
    (force-closed mid-sentence), retries once with a "you returned zero
    tasks" nudge on an empty reply, and finally falls back to one task built
    from the goal. When `root` is given, the project's instruction file is
    added to the planner prompt."""
    if cfg is not None and client is not None:
        # Expose the planner client to the execution-boundary plan gate so a
        # generated plan gets the same one-pass self-repair as direct runs.
        try:
            cfg._plan_repair_client = client
        except Exception:
            pass
    schema = PLAN_SCHEMA if with_deps else TASK_SCHEMA
    budget = getattr(cfg, "max_spec_chars", 60_000)
    body = spec_text.strip()[:budget]
    max_tokens = getattr(cfg, "max_tokens_plan", 2000)
    plan_system = PLAN_SYSTEM
    delegation_plan = maybe_attach_delegation_plan(
        spec_text, cfg, auto=bool(auto_delegation))
    if delegation_plan is not None:
        delegation_note = _delegation_plan_note(delegation_plan)
        if delegation_note:
            plan_system += "\n\n" + delegation_note
        if client is None:
            titles = [_delegation_coordination_title(delegation_plan, body)]
            return (titles, [[]]) if with_deps else titles
    if _svc._simple_web_goal(body):
        plan_system += "\n\n" + WEB_PLAN_NOTE
    if root is not None and not _svc._mode_check_files(root):
        plan_system += "\n\n" + GREENFIELD_PLAN_NOTE
    if not (getattr(cfg, "allow_shell", False)
            or getattr(cfg, "allow_browser", False)
            or getattr(cfg, "allow_screenshots", False)):
        plan_system += (
            "\n\nTOOL AVAILABILITY NOTE: No interactive shell (`run`), "
            "headless browser (`browser`), or screenshot tool is enabled in "
            "this run. Do NOT emit live-observation tasks that ask the agent "
            "to launch or visually inspect the running app/game; verify every "
            "change with unit tests (`run_test`) and code/static checks "
            "instead.")
    elif not (getattr(cfg, "allow_browser", False)
              or getattr(cfg, "allow_screenshots", False)):
        plan_system += (
            "\n\nVISUAL TOOL AVAILABILITY NOTE: Neither headless browser "
            "(`browser`) nor `screenshot` is enabled in this run. Do NOT emit "
            "visual, DOM, canvas, viewport, layout, or browser-observation "
            "tasks; verify changes with unit tests (`run_test`), CLI/shell "
            "commands (`run`), and static checks instead.")
    try:
        from ..config import effective_tier
        if effective_tier(cfg) in ("tiny", "small"):
            plan_system += (
                "\n\nSMALL-MODEL PLAN CAP: Keep the plan compact (at most "
                "6-8 concrete, single-file tasks). Do not explode one feature "
                "into dozens of tiny micro-steps.")
    except Exception:
        pass
    notes = instructions_mod.render(root, cfg) if root is not None else ""
    if notes:
        plan_system += "\n\n" + notes
    rules = prompts_mod.project_rules_block(cfg, root=root)
    if rules:
        plan_system += "\n\n" + rules
    # E-02: read a bounded excerpt of an explicitly referenced spec file before
    # planning, so the planner grounds its checklist instead of hallucinating.
    discovered = _discover_referenced_spec(root, cfg, spec_text)
    base_user = (f"GOAL\n\n{body}\n\n"
                 + (f"{discovered}\n\n" if discovered else "")
                 + "Break this into an ordered task list. Each task title must be "
                 "a single imperative sentence a coding agent can implement and "
                 "verify in isolation.")
    from .. import roles as roles_mod
    specialty_note = roles_mod.specialty_planner_note(cfg)
    if specialty_note:
        base_user += "\n\n" + specialty_note
    from .answer import preflight_context_budget

    def _plan_reply(user_text: str):
        # W057: enforce the model's context window before EVERY planner call
        # (initial, cap re-ask and zero-task nudge), so standalone plan
        # generation refuses oversized prompts with zero wire calls.
        messages = [{"role": "system", "content": plan_system},
                    {"role": "user", "content": user_text}]
        call_max_tokens = preflight_context_budget(
            cfg, client, messages, max_tokens,
            phase="planning", task=body,
            min_reply_tokens=min(max(1, int(max_tokens or 0)), 256),
            allow_shrink_reply=True)
        return client.chat_json(
            messages, schema, max_tokens=call_max_tokens,
            disable_thinking=True)

    raw = _plan_reply(base_user)
    titles = _svc._titles_from(raw)
    cap = TASK_SCHEMA["properties"]["tasks"]["items"]["properties"][
        "title"]["maxLength"]
    cut = [t for t in titles if len(t) >= cap]
    if titles and cut:
        # One bounded re-ask; titles still cut afterwards are accepted (the
        # full goal rides along in every task's background context).
        print(f"  [planner returned {len(cut)} title(s) at exactly the "
              f"{cap}-char schema cap (cut mid-sentence); re-asking]",
              file=sys.stderr)
        retry = (base_user + "\n\nYour previous reply was CUT: "
                 f"{len(cut)} task title(s) arrived at exactly the {cap}-"
                 "character schema cap, truncated mid-sentence"
                 + (" -- your reply ended right after this task; the rest "
                    "of the list was lost" if len(titles) == 1 else "")
                 + ". Re-emit the COMPLETE task list now. Compress each "
                   "title well under the cap (paraphrase the goal; never "
                   "copy a long passage), and split any check with "
                   "sub-items into one task per sub-item.")
        raw = _plan_reply(retry)
        retried = _svc._titles_from(raw)
        if retried:
            titles = retried
        if any(len(t) >= cap for t in titles):
            print("  [planner titles still at the cap after the re-ask; "
                  "accepting -- the full goal rides along with every task]",
                  file=sys.stderr)
    if not titles:
        nudge = (base_user + "\n\nYou returned ZERO tasks. Every goal has at "
                 "least one concrete step. For a bug, list the steps to "
                 "reproduce, locate, fix, and verify it. Return the tasks now.")
        raw = _plan_reply(nudge)
        titles = _svc._titles_from(raw)
    if not titles:
        first = next((ln.strip() for ln in body.splitlines() if ln.strip()), "")
        only = [f"Address: {first[:200] or 'the requested change'}"]
        if delegation_plan is not None:
            only = [_delegation_coordination_title(delegation_plan, body)]
        return (only, [[]]) if with_deps else only
    if delegation_plan is not None:
        # One coordination task: the approved roster already carries the
        # multi-profile worker split, so serial per-file tasks would only
        # repeat the same work on the parent model.
        titles = [_delegation_coordination_title(delegation_plan, body)]
        return (titles, [[]]) if with_deps else titles
    if with_deps:
        return titles, _svc.deps_from(raw, len(titles))
    # TUI-02/TUI-05: prune filler and redundant tasks from a fresh plan. The
    # dependency-carrying path (`make_plan`) skips this to keep its 1-based
    # `depends_on` indexes aligned with the returned titles.
    return _svc._filter_fresh_plan_titles(
        titles, body, root)

_HYBRID_SYSTEM = """\
You are the ARCHITECT in a split-stage coding pipeline. A faster editor model
will implement your plan verbatim in the next stage; it cannot ask you
questions, so the plan must be complete and precise. Do not write code edits
and do not use tools -- reason from the task text and the project map.

Reply with exactly one blueprint block in this shape:

HYBRID_BLUEPRINT
1. ROOT CAUSE / GOAL: what is actually wrong (or what must exist), in 1-3
   sentences.
2. TARGET FILES: the exact paths to change or create, and why each.
3. EXACT SIGNATURES & CONTRACTS: function/class signatures, argument and
   return types, and the invariants the edit must preserve.
4. EDGE CASES: failure modes, empty/None inputs, concurrency, encoding,
   backwards compatibility -- anything the editor could get wrong.
END_BLUEPRINT

Name real files and symbols from the map. Be specific enough that an editor
who has never seen this codebase can implement the change correctly."""


def hybrid_active(cfg) -> bool:
    """True when a distinct architect model is armed for split-stage runs:
    the toggle is on AND an architect model is selected that differs from
    the editor's (same-model 'hybrid' would just pay twice for one brain)."""
    model = str(getattr(cfg, "architect_model", "") or "").strip()
    return (bool(getattr(cfg, "hybrid_routing", False)) and bool(model)
            and model != str(getattr(cfg, "model", "") or "").strip())


def _evict_before_architect(cfg, editor, arch_cfg) -> None:
    """Unload the outgoing editor model BEFORE the architect loads (Hybrid
    Stage 1 ordering, LH2 / W096). Same-server: verified unload of the editor;
    cross-server: ``evict_other_local_servers`` when both endpoints are local
    and ``auto_evict_servers`` is on. Never raises, so a dead eviction never
    turns into a failed run."""
    from .. import servers as servers_mod
    from ..llm.diagnostics import verified_unload_model
    try:
        if not getattr(cfg, "auto_evict_servers", True):
            return
        editor_cfg = getattr(editor, "cfg", None)
        if editor_cfg is None:
            return
        editor_url = servers_mod.normalize_url(
            str(getattr(editor_cfg, "base_url", "") or ""))
        arch_url = servers_mod.normalize_url(
            str(getattr(arch_cfg, "base_url", "") or ""))
        if not (servers_mod.is_local_url(editor_url)
                and servers_mod.is_local_url(arch_url)):
            return
        if editor_url == arch_url:
            # Same server: the architect replaces the editor's resident model.
            verified_unload_model(editor, reason="model_swap")
        else:
            servers_mod.evict_other_local_servers(arch_url, cfg)
    except Exception:
        pass


def _architect_client(cfg, editor):
    """The cached Stage-1 architect client for (architect_provider,
    architect_model). Unreachable servers cache None and warn once, exactly
    like the scout: a dead architect degrades to a plain editor run, never a
    failed task. The architect keeps its OWN stats ledger (clean per-stage
    deltas) but reports calls into the editor's sink so run telemetry sees
    both stages."""
    from .. import roles as roles_mod
    provider = str(getattr(cfg, "architect_provider", "") or "").strip()
    model = str(getattr(cfg, "architect_model", "") or "").strip()
    key = (provider, model)
    cache = cfg.__dict__.setdefault("_architect_clients", {})
    if key in cache:
        cached = cache[key]
        if cached is not None:
            # Turn 2+ (cached architect): Stage 2 rewarmed the editor, so the
            # editor is resident again on the single GPU. Evict it before the
            # architect re-runs, exactly like the cache-miss path, and re-warm
            # the architect (LH2 / W096 single-GPU ordering).
            _evict_before_architect(cfg, editor, cached.cfg)
            try:
                cached.warmup()
            except (CancelledError, RunCancelledError, KeyboardInterrupt):
                raise
            except Exception:
                pass
        return cached
    new_cfg = roles_mod.resolve_model_config(cfg, provider, model)
    if new_cfg is None:
        cache[key] = None
        return None
    from ..llm import LLMClient
    try:
        # Hybrid Stage 1 ordering (LH2 / W096): unload/evict the outgoing
        # editor model BEFORE the architect's warmup loads its weights, never
        # after (which would warm up against a still-resident editor).
        _evict_before_architect(cfg, editor, new_cfg)
        client = LLMClient(new_cfg)
        client.check(warn=False)
        client.warmup()
    except (CancelledError, RunCancelledError, KeyboardInterrupt):
        # Pressing Stop must never be read as "the architect is unavailable"
        # and silently start a fallback model run.
        raise
    except LLMError as e:
        print(f"[hybrid] architect '{model}' is unavailable "
              f"({str(e).splitlines()[0][:100]}); the editor runs alone",
              file=sys.stderr)
        cache[key] = None
        return None
    client.active_model_role = {"profile": provider, "model": new_cfg.model,
                                "role": "architect", "specialty": ""}
    if hasattr(editor, "on_call"):
        client.on_call = editor.on_call
    cache[key] = client
    return client


def _hybrid_evict(cfg, from_url: str, to_url: str) -> None:
    """The VRAM handoff between two stages: when BOTH endpoints are local
    servers on different ports and auto_evict_servers is on, unload the
    outgoing server before the incoming model loads. Never raises."""
    from .. import servers as servers_mod
    try:
        if not getattr(cfg, "auto_evict_servers", True):
            return
        if not (servers_mod.is_local_url(from_url)
                and servers_mod.is_local_url(to_url)):
            return
        if servers_mod.normalize_url(from_url) == servers_mod.normalize_url(to_url):
            return
        servers_mod.evict_other_local_servers(to_url, cfg)
    except Exception:
        pass


def _extract_blueprint(reply: str) -> str:
    """The blueprint body between the markers; a reply without markers is
    taken whole (a small architect that forgot the fence still planned)."""
    m = re.search(r"HYBRID_BLUEPRINT\s*\n(.*?)\n\s*END_BLUEPRINT",
                  reply or "", re.DOTALL)
    return (m.group(1) if m else (reply or "")).strip()


def _hybrid_stage1(root, cfg, client, agent, idx, task):
    """Stage 1: the architect writes the blueprint. Returns a dict with the
    blueprint text, the architect client and its per-stage usage, or None
    when the architect is unavailable/empty -- the caller then runs the
    ordinary single-model path."""
    arch = _svc._architect_client(cfg, client)
    if arch is None:
        return None
    # The architect is built and cached raw; wrap only this run's use so its
    # planning exchange enters the transcript without giving a later run a
    # proxy bound to this run's (finished) capture.
    capture = getattr(client, "_capture", None)
    if capture is not None:
        arch = capture.wrap(arch)
    acfg = arch.cfg
    # The editor->architect handoff already ran inside `_architect_client`
    # (BEFORE warmup); nothing to evict here anymore.
    label = f"Hybrid Stage 1 (Architect): {acfg.model}"
    print(f"\n[{label}]", file=sys.stderr)
    workspace.log_event(root, label)
    try:
        events_mod.get(root, cfg).emit(
            "hybrid_stage", stage=1, role="architect", model=acfg.model,
            provider=str(getattr(cfg, "architect_provider", "") or ""),
            label=label)
    except Exception:
        pass
    try:
        if agent is not None:
            map_text, _tier = agent._map(task)
        else:
            map_text, _tier = idx.map_for_prompt(cfg, task=task)
    except Exception:
        map_text = ""
    user = (f"TASK:\n{task}\n\nPROJECT MAP:\n{map_text}\n\n"
            "Write the HYBRID_BLUEPRINT for this task now.")
    arch.site = "plan"
    before = _svc._snapshot_stats(arch)      # after warmup: only the plan counts
    started = time.time()
    try:
        reply = arch.chat(
            [{"role": "system", "content": _HYBRID_SYSTEM},
             {"role": "user", "content": user}],
            max_tokens=int(getattr(cfg, "max_tokens_plan", 2000) or 2000),
            stream=False, cancel_event=getattr(cfg, "_cancel_event", None))
    except (CancelledError, RunCancelledError, KeyboardInterrupt):
        # A Stop must propagate, never degrade into an editor-only fallback.
        raise
    except LLMError as e:
        print(f"[hybrid] architect planning failed "
              f"({str(e).splitlines()[0][:100]}); the editor runs alone",
              file=sys.stderr)
        return None
    blueprint = _svc._extract_blueprint(reply)
    if not blueprint:
        print("[hybrid] architect returned an empty blueprint; the editor "
              "runs alone", file=sys.stderr)
        return None
    return {"blueprint": blueprint, "client": arch,
            "stats": _svc._task_stats(arch, before, started),
            "model": str(acfg.model),
            "provider": str(getattr(cfg, "architect_provider", "") or "")}


def _hybrid_finish(root, cfg, client, hybrid: dict, tr: TaskResult) -> None:
    """Fold the architect's usage into the task's combined telemetry and
    emit the per-stage breakdown (the GUI result card and TUI receipt read
    tr.stats['hybrid'])."""
    a = hybrid.get("stats") or {}
    e = tr.stats or {}
    merged = dict(e)
    for k in ("calls", "prompt_tokens", "completion_tokens", "cached_tokens",
              "cache_write_tokens"):
        merged[k] = int(e.get(k, 0) or 0) + int(a.get(k, 0) or 0)
    merged["cost"] = round(float(e.get("cost", 0.0) or 0.0)
                           + float(a.get("cost", 0.0) or 0.0), 6)
    merged["seconds"] = round(float(e.get("seconds", 0.0) or 0.0)
                              + float(a.get("seconds", 0.0) or 0.0), 2)
    pt = merged.get("prompt_tokens", 0)
    merged["cache_hit"] = (round(merged.get("cached_tokens", 0) / pt, 3)
                           if pt else 0.0)
    merged["hybrid"] = {
        "architect": {"model": hybrid.get("model", ""),
                      "provider": hybrid.get("provider", ""), **a},
        "editor": {"model": str(getattr(cfg, "model", "") or ""),
                   "provider": str(getattr(cfg, "active_profile", "") or ""),
                   **{k: v for k, v in e.items() if k != "hybrid"}},
    }
    tr.stats = merged
    try:
        events_mod.get(root, cfg).emit("hybrid", **merged["hybrid"],
                                       calls=merged.get("calls", 0),
                                       prompt_tokens=merged.get("prompt_tokens", 0),
                                       completion_tokens=merged.get("completion_tokens", 0),
                                       cost=merged.get("cost", 0.0))
    except Exception:
        pass


# ARCH-24: explicit LoopServices DI (replaces the scattered
# _loop_attr/_agent_attr sys.modules lookups).
_svc = LoopServices()
_svc.register("_architect_client", _architect_client)
_svc.register("_extract_blueprint", _extract_blueprint)
_svc.register("_file_is_non_stub", _file_is_non_stub)
_svc.register("_filter_fresh_plan_titles", _filter_fresh_plan_titles)
_svc.register("_find_unchecked", _find_unchecked)
_svc.register("_hybrid_evict", _hybrid_evict)
_svc.register("_is_unchecked", _is_unchecked)
_svc.register("_is_verify_only_filler", _is_verify_only_filler)
_svc.register("_mode_check_files", _mode_check_files)
_svc.register("_mode_file_mentions", _mode_file_mentions)
_svc.register("_mode_module_hits", _mode_module_hits)
_svc.register("_redundant_create_task", _redundant_create_task)
_svc.register("_set_box", _set_box)
_svc.register("_simple_web_goal", _simple_web_goal)
_svc.register("_snapshot_stats", _snapshot_stats)
_svc.register("_task_stats", _task_stats)
_svc.register("_titles_from", _titles_from)
_svc.register("_trivial_append_goal", _trivial_append_goal)
_svc.register("deps_from", deps_from)
_svc.register("detect_complex_scaffold", detect_complex_scaffold)
_svc.register("read_plan", read_plan)
