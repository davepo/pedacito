"""Repair helpers, failure identity/diff, repair lesson distiller, and post-edit test loop."""

from __future__ import annotations

import re
import sys
from pathlib import Path

from .. import events as events_mod
from .. import fileio
from .. import index as index_mod
from .. import prompts as prompts_mod
from .. import security as security_mod
from .. import test_classify, testlinks, testsel, workspace
from ..edits import Result, _closest_window, locate, parse_edits
from ..llm import CancelledError, LLMError
from . import guards as guards_mod
from .context import _fold_spans
from .gather import _NEED_HINT
from .phases.repair import (
    ALLOWED_ACTIONS_BY_CLASS as ALLOWED_ACTIONS_BY_CLASS,
    BOUNDED_ACTIONS as BOUNDED_ACTIONS,
    FAILURE_CLASSES as FAILURE_CLASSES,
    FailureClassification as FailureClassification,
    bounded_recovery_note,
    should_attempt_repair,
)
from .types import (
    _SEMANTIC_FAILURE_RE,
    FailureDiff,
    FailureIdentity,
    _RedRun,
    _project_rel,
    _same_rel,
    _suggest_escalation,
    fileio_norm,
    LoopServices,
)
from .verify import (
    _dom_wanted,
    _failure_score,
    _frontend_enabled,
    _lang_gates_enabled,
    _merge_repair_results,
    _new_contract_errors,
    _new_dom_errors,
    _new_frontend_errors,
    _new_lang_errors,
    _new_static_errors,
    _note_tests_not_run,
    _run_shadow_tests,
    _run_tests,
    _shadow_unavailable,
    _static_enabled,
    _test_run_consent,
)


_PATH_LINE_RE = re.compile(
    r"((?:[A-Za-z]:)?[A-Za-z0-9_./\\-]+\.[A-Za-z0-9]{1,8}):\d+")


def _gate_flagged_files(errors) -> set:
    """Files a deterministic gate finding names as broken: its `.file` field
    plus any `path:line` location in the message. Test-FAILURE findings are
    excluded -- a failing assertion is not proof the TEST is wrong, and
    exempting the failing test would defeat the repair test-lock (#46)."""
    out: set = set()
    for f in errors or ():
        if getattr(f, "kind", "") == "tests":
            continue
        path = getattr(f, "file", "") or ""
        if path:
            out.add(fileio.path_key(path))
        msg = getattr(f, "message", "") or str(f)
        for m in _PATH_LINE_RE.finditer(msg):
            out.add(fileio.path_key(m.group(1)))
    return out

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_PYTEST_SUMMARY_RE = re.compile(
    r"(?m)^(?P<kind>FAILED|ERROR)\s+(?P<id>.+?)"
    r"(?:\s+-\s+(?P<reason>.*))?$")
_PYTEST_SECTION_RE = re.compile(r"^=+\s*(?:FAILURES|ERRORS)\s*=+$")
_PYTEST_SHORT_RE = re.compile(r"^=+\s*short test summary info\s*=+$")
_PYTEST_BLOCK_RE = re.compile(r"^_{3,}\s*(?P<name>.+?)\s*_{3,}$")
_PYTEST_LOCATION_RE = re.compile(
    r"^(?P<file>[^\s:][^:]*):(?P<line>\d+):\s*(?P<rest>.*)$")
_PYTEST_FRAME_RE = re.compile(
    r'^\s*File\s+"(?P<file>[^"]+)",\s+line\s+(?P<line>\d+),'
    r'\s+in\s+(?P<func>.*)$', re.M)
_TRACEBACK_EXC_RE = re.compile(
    r"(?m)^(?P<exc>[A-Za-z_][\w.]*(?:Error|Exception|Failure|Exit))\b"
    r"(?::\s*(?P<msg>.*))?$")
# Node `--test` output (BUG-322): the TAP reporter prints `not ok N - name`
# with an indented YAML detail block; the default spec reporter prints a
# `✖ name` line with an indented AssertionError + stack. Neither matches the
# pytest regexes, so without these every Node failure classified as 0/0/0/0.
_NODE_TAP_NOTOK_RE = re.compile(r"^\s*not ok\s+\d+\s+-\s+(?P<name>.+?)\s*$")
_NODE_SPEC_FAIL_RE = re.compile(
    r"^\s*(?:✖|✗|×)\s+(?P<name>.+?)\s*(?:\(\d[\d.]*\s*ms\))?\s*$")

def _normalise_test_id(test_id: str) -> str:
    """Normalise path separators and a leading `./` so the same node id from
    two runs compares equal; keep the class/function/param suffix intact."""
    parts = str(test_id or "").strip().split("::")
    head = parts[0].replace("\\", "/")
    while head.startswith("./"):
        head = head[2:]
    return "::".join([head] + parts[1:])


def _normalise_failure_signature(text: str) -> str:
    """A stable assertion signature: whitespace, ANSI colour, object
    addresses, source paths and line numbers are normalised; the assertion and
    exception wording survives so two different failures stay distinguishable.
    """
    sig = _ANSI_ESCAPE_RE.sub("", str(text or ""))
    sig = re.sub(r"0x[0-9a-fA-F]+", "0x<addr>", sig)
    sig = re.sub(
        r"(?<![\w])(?:[A-Za-z]:)?(?:[/\\][^\s:]+)+"
        r"\.(?:py|pyw|js|jsx|ts|tsx|rb|go|rs|java|c|cc|cpp|h|hpp|cs|php|kt|"
        r"kts|swift|scala|lua)(?::\d+)?", "<path>", sig)
    sig = re.sub(
        r"\b[\w./\\-]+\.(?:py|pyw|js|jsx|ts|tsx|rb|go|rs|java|c|cc|cpp|h|"
        r"hpp|cs|php|kt|kts|swift|scala|lua):\d+\b", "<path>", sig)
    sig = re.sub(r"\bline \d+\b", "line <n>", sig, flags=re.IGNORECASE)
    sig = re.sub(r"\s+", " ", sig).strip()
    return sig[:240] or "(no assertion message)"


def _pytest_summary_rows(text: str) -> list[tuple[str, str, str]]:
    """(kind, node id, reason) rows from pytest's short summary."""
    rows = []
    for m in _PYTEST_SUMMARY_RE.finditer(text or ""):
        node_id = m.group("id").strip()
        if not node_id:
            continue
        rows.append((m.group("kind").lower(), _normalise_test_id(node_id),
                     _normalise_failure_signature(m.group("reason") or "")))
    return rows


def _pytest_failure_blocks(text: str) -> list[tuple[str, str]]:
    """(header name, block text) for each pytest FAILURES/ERRORS section."""
    blocks: list[tuple[str, str]] = []
    in_failures = False
    name = ""
    buf: list[str] = []

    def flush() -> None:
        nonlocal name, buf
        if name:
            body = "\n".join(buf).strip("\n")
            if body.strip():
                blocks.append((name, body))
        name, buf = "", []

    for line in (text or "").splitlines():
        if _PYTEST_SECTION_RE.match(line):
            flush()
            in_failures = True
            continue
        if _PYTEST_SHORT_RE.match(line):
            flush()
            in_failures = False
            continue
        if not in_failures:
            continue
        m = _PYTEST_BLOCK_RE.match(line)
        if m:
            flush()
            name = m.group("name").strip()
            continue
        if name:
            buf.append(line)
    flush()
    return blocks


def _block_failure(name: str, block: str,
                   node_id: str = "") -> FailureIdentity:
    """Build a FailureIdentity from one pytest traceback/assertion block."""
    lines = block.splitlines()
    reason = ""
    for ln in lines:
        stripped = ln.lstrip()
        if stripped.startswith("E ") or stripped == "E":
            reason = stripped[1:].strip()
            if reason:
                break
    loc_file, loc_line, loc_rest = "", 0, ""
    for ln in reversed(lines):
        m = _PYTEST_LOCATION_RE.match(ln.strip())
        if not m:
            continue
        candidate = m.group("file").strip()
        if "." in candidate or "/" in candidate or "\\" in candidate:
            loc_file = candidate
            loc_line = int(m.group("line"))
            loc_rest = m.group("rest").strip()
            break
    if not reason:
        reason = loc_rest
    if not reason:
        m = _TRACEBACK_EXC_RE.search(block)
        if m:
            reason = (m.group("exc")
                      + (": " + m.group("msg") if m.group("msg") else ""))
    frames = [(m.group("file"), int(m.group("line")), m.group("func").strip())
              for m in _PYTEST_FRAME_RE.finditer(block)]
    if not node_id:
        if "::" in name:
            node_id = name
        elif loc_file:
            node_id = f"{loc_file}::{name}"
        else:
            node_id = name
    node_id = _normalise_test_id(node_id)
    return FailureIdentity(
        node_id, _normalise_failure_signature(reason),
        "failed", loc_file, loc_line, block, frames)


def _block_match(node_id: str, blocks: list[tuple[str, str]],
                 used: set[int]) -> int | None:
    """Index of the failure block that belongs to `node_id`, if any."""
    tail = node_id.split("::")[-1]
    bare = tail.split("[", 1)[0]
    for i, (name, _body) in enumerate(blocks):
        if i in used:
            continue
        n_tail = name.split("::")[-1].split("[", 1)[0]
        if (name == node_id or name == tail
                or node_id.endswith("::" + name)
                or n_tail == bare):
            return i
    return None


# A file-level TAP wrapper (`not ok N - tests/foo.test.js`) aggregates the
# file's subtests; the real failing identities are the subtests inside it
# (BUG-221). Recognise the wrapper by its test-file name.
_NODE_TEST_FILE_RE = re.compile(r"\.(?:test|spec)\.[cm]?[jt]s$")
# The spec reporter's `✖ failing tests:` line introduces the summary re-list,
# not a test of its own; counting it inflated every red suite by one and
# invented a spurious new/fixed identity when the baseline used TAP (BUG-221).
_NODE_SPEC_HEADER_RE = re.compile(r"^failing tests:?$", re.IGNORECASE)


def _node_error_message(block: list[str]) -> str:
    """The assertion message from a TAP detail block. A quoted/plain
    `error: '...'` value is taken as-is; a YAML block scalar (`error: |-` /
    `>-`) carries its message on the following lines, so the literal `|-`
    indicator must not become the signature (BUG-221)."""
    for k, bl in enumerate(block):
        em = re.match(r"error:\s*(.*)$", bl)
        if not em:
            continue
        val = em.group(1).strip()
        if re.fullmatch(r"[|>][+-]?", val):
            msg: list[str] = []
            for nxt in block[k + 1:]:
                if re.match(r"^[A-Za-z_][A-Za-z0-9_]*:(?:\s|$)", nxt) \
                        or nxt == "...":
                    break
                if nxt:
                    msg.append(nxt)
            return " ".join(msg).strip()
        return val.strip("'\"")
    return ""


def _node_subtests_from_block(btext: str) -> list[FailureIdentity]:
    """The nested `not ok` subtests inside a file-level wrapper's detail block,
    as identities keyed by the subtest name (BUG-221). The block's lines are
    already de-indented, so each subtest runs from its `not ok` line to the
    next one."""
    lines = btext.splitlines()
    marks = [i for i, ln in enumerate(lines) if _NODE_TAP_NOTOK_RE.match(ln)]
    out: list[FailureIdentity] = []
    for k, i in enumerate(marks):
        m = _NODE_TAP_NOTOK_RE.match(lines[i])
        name = re.sub(r"\s+", " ", m.group("name").strip())
        end = marks[k + 1] if k + 1 < len(marks) else len(lines)
        sub = [ln.strip() for ln in lines[i + 1:end] if ln.strip()]
        stext = "\n".join(sub)
        sig = _node_error_message(sub)
        if not sig:
            for bl in sub:
                if re.search(r"\b\w*(?:Error|Exception)\b", bl):
                    sig = bl
                    break
        file, lineno = "", 0
        lm = re.search(r"location:\s*'?([^':\n]+):(\d+)", stext)
        if lm:
            file, lineno = lm.group(1), int(lm.group(2))
        info = FailureIdentity("node::" + name,
                               _normalise_failure_signature(sig or name),
                               "failed")
        info.file, info.line = file, lineno
        info.block = stext
        out.append(info)
    return out


def _node_failure_identities(text: str) -> dict[str, FailureIdentity]:
    """Failing-test identities from Node `--test` output (TAP or spec reporter,
    BUG-322). Each `not ok N - name` / `✖ name` line plus its indented detail
    block becomes one identity keyed by the test name, with the assertion
    signature and source location parsed out of the block.

    BUG-221: the spec reporter's `✖ failing tests:` summary header is not a
    test, and a file-level TAP wrapper (`not ok N - tests/foo.test.js`) is an
    aggregate of its subtests, not a failure of its own. Counting either
    inflated the totals and invented spurious new/fixed identities when the
    baseline and the current run used different reporter/command shapes."""
    infos: dict[str, FailureIdentity] = {}
    lines = (text or "").splitlines()
    i, n = 0, len(lines)
    while i < n:
        m = (_NODE_TAP_NOTOK_RE.match(lines[i])
             or _NODE_SPEC_FAIL_RE.match(lines[i]))
        if not m:
            i += 1
            continue
        name = re.sub(r"\s+", " ", m.group("name").strip())
        if _NODE_SPEC_HEADER_RE.match(name):
            i += 1
            continue
        j = i + 1
        block: list[str] = []
        while j < n and (lines[j][:1] in (" ", "\t") or not lines[j].strip()):
            if lines[j].strip():
                block.append(lines[j].strip())
            j += 1
        btext = "\n".join(block)
        # A file-level wrapper stands for its subtests: emit those instead so
        # the identity is the actual test, stable across reporter shapes. A
        # wrapper with no subtests (a module-link failure) stays one identity.
        if _NODE_TEST_FILE_RE.search(name):
            subs = _node_subtests_from_block(btext)
            if subs:
                for info in subs:
                    infos[info.test_id] = info
                i = j
                continue
        sig = _node_error_message(block)
        if not sig:
            for bl in block:
                if re.search(r"\b\w*(?:Error|Exception)\b", bl):
                    sig = bl
                    break
        signature = _normalise_failure_signature(sig or name)
        file, lineno = "", 0
        lm = re.search(r"location:\s*'?([^':\n]+):(\d+)", btext)
        if lm:
            file, lineno = lm.group(1), int(lm.group(2))
        else:
            fm = re.search(r"at\s+[^\n(]*\(?([^()\s]+):(\d+):\d+\)?", btext)
            if fm:
                file, lineno = fm.group(1), int(fm.group(2))
        info = FailureIdentity("node::" + name, signature, "failed")
        info.file, info.line = file, lineno
        info.block = btext
        infos[info.test_id] = info
        i = j
    return infos


def failure_identities(output: str) -> dict[str, FailureIdentity]:
    """Stable failing-test identities from a pytest or Node `--test` run, keyed
    by node id / test name.

    The short summary supplies ids and reasons; the FAILURES/ERRORS blocks
    add the source location and project traceback frames. When a run has no
    pytest summary (truncated output, another runner) a bare traceback still
    yields one signature-keyed identity rather than silently losing the
    failure. No model call and no file I/O happen here."""
    text = _ANSI_ESCAPE_RE.sub("", output or "")
    blocks = _pytest_failure_blocks(text)
    infos: dict[str, FailureIdentity] = {}
    used: set[int] = set()
    for kind, node_id, reason in _pytest_summary_rows(text):
        info = FailureIdentity(node_id, reason, kind)
        i = _block_match(node_id, blocks, used)
        if i is not None:
            used.add(i)
            detail = _block_failure(blocks[i][0], blocks[i][1], node_id)
            info.file, info.line = detail.file, detail.line
            info.block, info.frames = detail.block, detail.frames
            if info.signature.startswith("(no assertion"):
                info.signature = detail.signature
        infos[node_id] = info
    for i, (name, block) in enumerate(blocks):
        if i in used:
            continue
        info = _block_failure(name, block)
        if not info.test_id:
            info.test_id = f"signature::{info.signature}"
        if info.test_id in infos:
            old = infos[info.test_id]
            old.file, old.line = info.file, info.line
            old.block, old.frames = info.block, info.frames
            if old.signature.startswith("(no assertion"):
                old.signature = info.signature
        else:
            infos[info.test_id] = info
    if not infos:
        # Node `--test` (TAP / spec) before the bare-traceback fallback, so a
        # red Node suite classifies by identity instead of 0/0/0/0 (BUG-322).
        infos = _node_failure_identities(text)
    if not infos:
        frames = [(m.group("file"), int(m.group("line")),
                   m.group("func").strip())
                  for m in _PYTEST_FRAME_RE.finditer(text)]
        m = None
        for m in _TRACEBACK_EXC_RE.finditer(text):
            pass
        if frames or m:
            reason = ((m.group("exc")
                       + (": " + m.group("msg") if m.group("msg") else ""))
                      if m else "test failed")
            signature = _normalise_failure_signature(reason)
            ident = ("output::" + signature)
            info = FailureIdentity(ident, signature, "error")
            if frames:
                info.frames = frames
                info.file, info.line = frames[-1][0], frames[-1][1]
            infos[ident] = info
    return infos


# Aliases used by callers that describe the parse step rather than the result.
parse_failure_identities = failure_identities
_failure_identities = failure_identities


def classify_failures(baseline_output: str,
                      current_output: str) -> FailureDiff:
    """Diff post-edit failures against the pre-edit baseline by identity.

    `new` is a current node id that was not failing before (or a signature
    when ids are unavailable); `fixed` is a baseline id that is gone;
    `still_failing` is the baseline intersection. A new failure is a repair
    trigger even when the total failure count is unchanged."""
    before = _svc.failure_identities(baseline_output)
    after = _svc.failure_identities(current_output)
    diff = FailureDiff(pre_existing=list(before.values()))
    for key, failure in after.items():
        if key in before:
            diff.still_failing.append(failure)
        else:
            diff.new.append(failure)
    diff.fixed = [failure for key, failure in before.items()
                  if key not in after]
    return diff


_classify_failures = classify_failures

def _source_window(root: Path, rel: str, line: int,
                   max_lines: int = 15) -> tuple[str, int, int, str]:
    """(numbered window, first line, last line, rel) around `line`; 15 lines
    by default, with the implicated line marked `>>`."""
    project_rel = _project_rel(root, rel)
    if not project_rel:
        return "", 0, 0, ""
    try:
        text = (Path(root) / project_rel).read_text(
            encoding="utf-8", errors="replace")
    except OSError:
        return "", 0, 0, project_rel
    lines = text.split("\n")
    if lines and lines[-1] == "" and len(lines) > 1:
        lines.pop()
    if not lines:
        return "", 0, 0, project_rel
    hit = max(1, min(int(line or 1), len(lines)))
    before = max(1, max_lines // 2)
    start = max(1, hit - before)
    end = min(len(lines), start + max_lines - 1)
    start = max(1, end - max_lines + 1)
    shown = []
    for i in range(start, end + 1):
        mark = ">>" if i == hit else "  "
        shown.append(f"{mark}{i:>4}| {lines[i - 1]}")
    return "\n".join(shown), start, end, project_rel


def _test_def_line(root: Path, test_id: str) -> int:
    """Line of the test function named by a node id, when the traceback did
    not record one (used to anchor the assertion window)."""
    if "::" not in (test_id or ""):
        return 0
    file_part, _, tail = test_id.partition("::")
    func = tail.split("::")[-1].split("[", 1)[0].strip()
    rel = _project_rel(root, file_part)
    if not rel or not func:
        return 0
    try:
        lines = (Path(root) / rel).read_text(
            encoding="utf-8", errors="replace").split("\n")
    except OSError:
        return 0
    rx = re.compile(r"^\s*(?:async\s+)?def\s+" + re.escape(func) + r"\s*\(")
    for i, line in enumerate(lines, 1):
        if rx.match(line):
            return i
    return 0


def _assertion_anchor(root: Path, failure: FailureIdentity) -> tuple[str, int]:
    """(project file, line) of the failing assertion window."""
    test_file = (failure.test_id.split("::", 1)[0]
                 if "::" in (failure.test_id or "") else "")
    if failure.file and failure.line:
        if not test_file or _same_rel(failure.file, test_file):
            return failure.file, failure.line
    line = _test_def_line(root, failure.test_id)
    if line:
        return test_file, line
    return (failure.file or test_file), failure.line


def _project_frame(root: Path, failure: FailureIdentity,
                   test_rel: str = "") -> tuple[str, int, str] | None:
    """The innermost project-owned traceback frame outside the test file."""
    for file, line, func in reversed(failure.frames or ()):
        rel = _project_rel(root, file)
        if not rel:
            continue
        if test_rel and _same_rel(rel, test_rel):
            continue
        return rel, int(line or 0), func
    return None


def traceback_repair_packet(root: Path, diff: FailureDiff,
                            current=None) -> str:
    """A compact, structured repair payload for a failed post-edit test run.

    Only project-owned frames are quoted (`.venv`/site-packages are dropped).
    Each new failure gets its normalized signature, a ~15-line failing-test
    assertion window, and a ~15-line window around the innermost implicated
    project traceback frame. Fixed and pre-existing ids are listed so the
    model neither re-fixes old red tests nor chases unrelated ones."""
    current = current or {}
    focus = list(diff.new) or list(diff.still_failing) or list(current.values())
    out = ["TRACEBACK REPAIR PACKET",
           f"Failure identity diff: {len(diff.new)} new, {len(diff.fixed)} "
           f"fixed, {len(diff.still_failing)} still failing, "
           f"{len(diff.pre_existing)} pre-existing."]
    if diff.fixed:
        out.append("Fixed since the pre-edit baseline: "
                   + ", ".join(f.test_id for f in diff.fixed[:5]))
    if diff.still_failing:
        out.append("Pre-existing failures still red (NOT caused by this edit): "
                   + ", ".join(f.test_id for f in diff.still_failing[:5]))
    if not focus:
        out.append("No structured pytest node ids were parsed from the output.")
        return "\n".join(out)
    for failure in focus[:3]:
        out.append("")
        out.append(f"FAILING TEST: {failure.test_id}")
        out.append(f"NORMALIZED FAILURE SIGNATURE: {failure.signature}")
        anchor, line = _assertion_anchor(root, failure)
        window, start, end, rel = _source_window(root, anchor, line)
        if window:
            out.append(f"ASSERTION WINDOW ({rel}:{start}-{end}):")
            out.append(window)
        test_rel = (_project_rel(root, failure.test_id.split("::", 1)[0])
                    if "::" in (failure.test_id or "") else rel)
        frame = _project_frame(root, failure, test_rel)
        if frame:
            frame_rel, frame_line, func = frame
            fwindow, fs, fe, frel = _source_window(
                root, frame_rel, frame_line)
            if fwindow:
                out.append(
                    f"PROJECT TRACEBACK FRAME ({frel}:{frame_line}, in "
                    f"{func or '?'}) window {fs}-{fe}:")
                out.append(fwindow)
    text = "\n".join(out)
    return text[:9000]


# Internal names kept short where the call sites read better.
_traceback_packet = traceback_repair_packet

def _emit_test_category(root, cfg, round_: int, c, quarantined=False) -> None:
    events_mod.emit_test_category(
        events_mod.get(root, cfg), round_=round_, category=c.kind,
        node_id=c.node_id, baseline=c.baseline, rerun=c.rerun,
        reason=c.reason, quarantined=quarantined)


def _classify_new_failures(root, cfg, idx, changed, out, base_out, diff,
                           reruns: dict, skip: set) -> dict:
    """{node id: TestClassification} for each new failure of a red run.

    A failing node is rerun at most once per verify run (`reruns` remembers
    every verdict across repair rounds) and at most `MAX_RERUN_NODES` nodes are
    rerun. Nodes without a stable pytest id, a file inside the project, or
    budget are classified `unknown` and are not rerun. `skip` holds quarantined
    ids, which are reported but never rerun or repaired."""
    base = testsel.impacted_base(root, cfg, changed)
    verdicts: dict = {}
    for fail in diff.new:
        nid = fail.test_id
        if nid in skip:
            continue
        if nid in reruns:
            verdicts[nid] = reruns[nid]
            continue
        bstatus = test_classify.baseline_status(
            base_out, _svc.failure_identities(base_out or ""), nid)
        cmd = test_classify.rerun_command(base, nid)
        if not cmd or not test_classify.node_file_inside(root, nid):
            verdicts[nid] = test_classify.TestClassification(
                "unknown", nid, bstatus, "not_run",
                "no stable node id to rerun; the failure is unverified")
            continue
        if len(reruns) >= test_classify.MAX_RERUN_NODES:
            verdicts[nid] = test_classify.TestClassification(
                "unknown", nid, bstatus, "not_run",
                "rerun budget for this verify run is spent")
            continue
        passed, rerun_out = testsel.run_command(root, cfg, cmd)
        verdict = test_classify.classify_test_failure(
            out, test_classify.NodeRerun(nid, bool(passed), rerun_out or ""),
            base_out)
        reruns[nid] = verdict
        verdicts[nid] = verdict
    return verdicts


def _triage_red_run(root, cfg, idx, changed, out, base_out, desc, diff,
                    current, reruns: dict, quarantine: dict,
                    round_: int) -> _RedRun:
    """Decide which failures of a red run may enter model repair (WP-4105D).

    Infrastructure stops (timeout, collection error, missing dependency,
    infrastructure) consume no rerun. A recorded-history pre-existing failure and
    an all-pre-existing red suite keep their legacy handling. Otherwise each new
    failure is classified and only `real_failure` is repairable."""
    infra = test_classify.classify_output_kind(
        out, has_node_failures=test_classify.has_test_node(current))
    if infra:
        note = test_classify.TestClassification(
            infra, "", "absent" if not base_out else "not_failing", "not_run",
            f"{infra}: the run stopped before a test verdict; not repaired")
        _svc._emit_test_category(root, cfg, round_, note)
        return _RedRun((), True, infra, note.reason)
    if not diff.new:
        if not current:
            return _RedRun((), True, "unknown",
                           "no failing test could be identified")
        return _RedRun((), False, "", "")
    if not base_out and testsel.PRE_EXISTING_LABEL in desc:
        return _RedRun((), False, "", "")

    quarantined = {f.test_id for f in diff.new if f.test_id in quarantine}
    verdicts = _svc._classify_new_failures(root, cfg, idx, changed, out, base_out,
                                      diff, reruns, quarantined)
    real: list[FailureIdentity] = []
    unverified: list[str] = []
    category = ""
    for fail in diff.new:
        nid = fail.test_id
        if nid in quarantined:
            q = quarantine[nid]
            events_mod.emit_test_category(
                events_mod.get(root, cfg), round_=round_,
                category="quarantined", node_id=nid, baseline="failed",
                rerun="not_run", reason=f"{q.reason} (until {q.expires})",
                quarantined=True)
            unverified.append(f"quarantined: {nid}")
            category = category or "quarantined"
            continue
        verdict = verdicts[nid]
        _svc._emit_test_category(root, cfg, round_, verdict)
        if verdict.kind in test_classify.REPAIRABLE_KINDS:
            real.append(fail)
        else:
            unverified.append(f"{verdict.kind}: {nid}")
            category = category or verdict.kind
    if real:
        return _RedRun(tuple(real), False, "real_failure",
                       f"{len(real)} attributable failure(s)")
    return _RedRun((), True, category or "unknown",
                   "; ".join(unverified)[:300])


# ---------------------------------------------------------------------------
# WP-9312: 7-Class Failure Taxonomy & Bounded Recovery Classifier
# ---------------------------------------------------------------------------
_ENV_RESTORE_RE = re.compile(
    r"corrupt|partial\s+write|atomic(?:_edits)?|i/o\s+error|disk\s+full|"
    r"restore\s+required|rollback\s+required|oserror",
    re.IGNORECASE,
)
_ENV_ASK_RE = re.compile(
    r"command\s+not\s+found|executable\s+not\s+found|Executable\s+doesn['\u2019]t\s+exist|"
    r"permission|EACCES|EPERM|denied\s+by\s+policy|safe\s+mode|"
    r"allow_shell|allow_browser|allow_screenshots|disabled|missing\s+tool|"
    r"not\s+installed|connection|server|timed?\s*out|TimeoutExpired",
    re.IGNORECASE,
)
_ENV_FAULT_RE = re.compile(
    r"command\s+not\s+found|executable\s+not\s+found|Executable\s+doesn['\u2019]t\s+exist|"
    r"is\s+not\s+recognized\s+as\s+an\s+internal\s+or\s+external\s+command|"
    r"winerror\s*2|pytest\s+is\s+not\s+installed|could\s+not\s+run|"
    r"PermissionError|permission\s+denied|EACCES|EPERM|read-only\s+file\s+system|"
    r"SandboxRefused|denied\s+by\s+policy|safe\s+mode|"
    r"allow_browser\s+is\s+off|allow_shell\s+is\s+off|allow_screenshots\s+is\s+off|"
    r"tool\s+is\s+disabled|ConnectionError|ConnectionRefusedError|"
    r"could\s+not\s+connect|connection\s+refused|server\s+unavailable|"
    r"TimeoutExpired|timed\s+out|was\s+stopped\s+\((?:timeout|idle)|"
    r"no\s+test\s+runner|runner\s+(?:failed|error|missing|unavailable)",
    re.IGNORECASE,
)
_EDIT_ENV_FAULT_RE = re.compile(
    r"PermissionError|permission\s+denied|EACCES|EPERM|read-only\s+file\s+system|"
    r"denied\s+by\s+policy|safe\s+mode|SandboxRefused|outside\s+project\s+root|"
    r"i/o\s+error|disk\s+full|device\s+error",
    re.IGNORECASE,
)
_RUNNER_FAULT_RE = re.compile(
    r"could\s+not\s+run\s+verification|command\s+not\s+found|"
    r"executable\s+not\s+found|Executable\s+doesn['\u2019]t\s+exist|"
    r"pytest:\s*error:|usage:\s*pytest\b|unrecognized\s+arguments|"
    r"file\s+or\s+directory\s+not\s+found|exited\s+(?:126|127)|"
    r"runner\s+(?:failed|error|missing|unavailable)|no\s+test\s+runner|"
    r"PermissionError|ConnectionRefusedError|timed\s+out",
    re.IGNORECASE,
)
_MODEL_LIMIT_RE = re.compile(
    r"context_overflow|context\s+(?:limit|window)|maximum\s+context\s+length|"
    r"token\s+limit|max_tokens|stream_truncated|prose_collapse|"
    r"model_limitation|capability\s+limit|context_budget|budget_hit|"
    r"max_task_seconds|max_task_completion_tokens|max_total_model_calls|"
    r"escalation_suggested|too\s+complex\s+for\s+(?:local\s+)?model|"
    r"tool_calls_only|empty\s+report",
    re.IGNORECASE,
)
_MODEL_ASK_RE = re.compile(
    r"budget_hit|capability\s+limit|escalation_suggested|max_task_|"
    r"max_total_model_calls|too\s+complex|cannot\s+fit",
    re.IGNORECASE,
)
_EDIT_FORMAT_RE = re.compile(
    r"no\s+match|did\s+not\s+match|did\s+not\s+apply|not\s+found\s+in|"
    r"ambiguous|multiple\s+matches|stale\s+preimage|changed\s+on\s+disk|"
    r"invalid\s+edit|malformed|schema_rejection|search/replace|no-?op\s+edit|"
    r"null\s+edit|identical|fabricated|does\s+not\s+exist\s+yet|fuzzy|"
    r"empty\s+search|cannot\s+parse|parse_edits",
    re.IGNORECASE,
)
_EDIT_NARROW_RE = re.compile(
    r"ambiguous|multiple\s+matches|partial|narrow|shrink|wipe",
    re.IGNORECASE,
)
_MISSING_EVIDENCE_RE = re.compile(
    r"\bunread\b|never\s+read|not\s+read|without\s+reading|"
    r"missing\s+(?:file|symbol|read)?\s*evidence|no\s+read\s+evidence|"
    r"no\s+live\s+evidence|never\s+observed|did\s+not\s+drive|"
    r"lacked\s+requirement\s+evidence|ungrounded|self-?certification|"
    r"self_certified|missing\s+symbol|re-?read\s+before\s+editing",
    re.IGNORECASE,
)
_WRONG_ASSUMPTION_RE = re.compile(
    r"wrong\s+assumption|false\s+(?:assumption|premise)|patch_oscillation|"
    r"unchanged_test_failure|oscillat|CROSS-FILE\s+INTERFACE\s+CONTRACT|"
    r"FRONTEND\s+DOM\s+CONTRACT|queries\s+DOM\s+element|"
    r"missing\s+(?:script|stylesheet)\s+asset|cannot\s+import\s+name|"
    r"has\s+no\s+attribute|unexpected\s+keyword\s+argument|"
    r"(?:takes|accepts)\s+\d+\s+positional\s+arguments?|"
    r"arity\s+mismatch|signature\s+(?:mismatch|contract)|"
    r"contradict|needs?\s+reproduction|not\s+reproduced",
    re.IGNORECASE,
)
_REPRODUCE_HINT_RE = re.compile(
    r"reproduc|flak|changed\s+on\s+rerun|intermittent|cannot\s+confirm",
    re.IGNORECASE,
)

_ENV_FINDING_KINDS = frozenset({
    "environment", "environment_fault", "env", "infra", "timeout",
    "missing_dependency", "permission", "policy", "tool_error", "runner_error",
})
_MODEL_FINDING_KINDS = frozenset({
    "model_limitation", "context_overflow", "budget_hit",
    "capability_limit", "token_limit", "prose_collapse", "truncation",
})
_EDIT_FORMAT_KINDS = frozenset({
    "invalid_edit_format", "edit_format", "fuzzy", "schema_rejection",
    "stale_preimage",
})
_EVIDENCE_FINDING_KINDS = frozenset({
    "missing_evidence", "unread", "stale", "citation", "evidence",
    "unverified", "self_certification",
})
_PREEXISTING_KINDS = frozenset({
    "pre_existing", "pre_existing_failure", "baseline_failure",
})
_ASSUMPTION_KINDS = frozenset({
    "wrong_assumption", "contract", "frontend", "coverage",
    "assumption", "oscillation", "rejected",
})
_IMPL_KINDS = frozenset({
    "implementation_failure", "syntax", "static", "lang gate", "lsp",
    "dom", "tests", "lint", "placeholder", "lost_wiring", "gui_hazard",
    "empty_tests",
})


def _extract_findings_rows(findings) -> list[tuple[str, str, str]]:
    rows: list[tuple[str, str, str]] = []
    if not findings:
        return rows
    items = [findings] if isinstance(findings, (str, dict)) or hasattr(findings, "kind") else findings
    for item in items:
        if isinstance(item, dict):
            rows.append((
                str(item.get("kind") or "").strip().lower(),
                str(item.get("message") or ""),
                str(item.get("file") or ""),
            ))
        elif hasattr(item, "kind") or hasattr(item, "message"):
            rows.append((
                str(getattr(item, "kind", "") or "").strip().lower(),
                str(getattr(item, "message", "") or ""),
                str(getattr(item, "file", "") or ""),
            ))
        elif item is not None:
            rows.append(("", str(item), ""))
    return rows


def _extract_edit_error_rows(edit_errors) -> list[tuple[str, str]]:
    rows: list[tuple[str, str]] = []
    if not edit_errors:
        return rows
    items = [edit_errors] if isinstance(edit_errors, (str, dict)) or hasattr(edit_errors, "ok") else edit_errors
    for item in items:
        if hasattr(item, "ok"):
            if getattr(item, "ok", False):
                continue
            rows.append((
                str(getattr(item, "file", "") or ""),
                str(getattr(item, "message", "") or ""),
            ))
        elif isinstance(item, dict):
            if item.get("ok") is True:
                continue
            rows.append((
                str(item.get("file") or ""),
                str(item.get("message") or item.get("error") or ""),
            ))
        elif item is not None:
            text = str(item).strip()
            if text:
                rows.append(("", text))
    return rows


def _extract_baseline_failure_ids(baseline_failures) -> tuple[set[str], bool]:
    if not baseline_failures:
        return set(), False
    if isinstance(baseline_failures, str):
        ids = set(_svc.failure_identities(baseline_failures).keys())
        return ids, bool(baseline_failures.strip())
    if isinstance(baseline_failures, dict):
        return {str(k) for k in baseline_failures.keys() if k}, True
    out: set[str] = set()
    has_any = False
    for item in baseline_failures:
        if hasattr(item, "test_id"):
            out.add(str(item.test_id))
            has_any = True
        elif item:
            s = str(item).strip()
            if s:
                has_any = True
                out.add(_normalise_test_id(s) if "::" in s else s)
    return out, has_any


def classify_failure_v2(
    findings=None,
    test_output: str = "",
    baseline_failures=None,
    env_error="",
    edit_errors=None,
    cfg=None,
) -> FailureClassification:
    """Classify a failure into the 7 canonical classes and pick a bounded action.

    Returns :class:`FailureClassification` with fields
    ``{failure_class, bounded_action, reason, preserve_partial, external_edits_safe}``.
    """
    del cfg  # reserved for threshold/policy extensions without altering signature
    finding_rows = _extract_findings_rows(findings)
    edit_rows = _extract_edit_error_rows(edit_errors)
    test_text = str(test_output or "")
    if env_error is None or env_error is False:
        env_text = ""
    elif env_error is True:
        env_text = "environment fault"
    else:
        env_text = str(env_error).strip()

    finding_text = "\n".join(msg for _, msg, _ in finding_rows if msg)
    edit_text = "\n".join(msg for _, msg in edit_rows if msg)
    combined_non_test = "\n".join(p for p in (env_text, finding_text, edit_text) if p)

    # 1. environment_fault (missing tool / permission / server / infra fault -> fail closed)
    if env_text:
        if _ENV_RESTORE_RE.search(env_text) and not _ENV_ASK_RE.search(env_text):
            return FailureClassification(
                failure_class="environment_fault",
                bounded_action="restore",
                reason=f"environment I/O fault requires clean restore: {env_text[:160]}",
                preserve_partial=False,
                external_edits_safe=False,
            )
        return FailureClassification(
            failure_class="environment_fault",
            bounded_action="ask",
            reason=f"environment fault blocked execution: {env_text[:160]}",
            preserve_partial=True,
            external_edits_safe=True,
        )

    for kind, msg, _ in finding_rows:
        if kind in _ENV_FINDING_KINDS or _ENV_FAULT_RE.search(msg):
            if _ENV_RESTORE_RE.search(msg) and not _ENV_ASK_RE.search(msg):
                return FailureClassification(
                    failure_class="environment_fault",
                    bounded_action="restore",
                    reason=f"environment fault ({kind or 'infra'}): {msg[:160]}",
                    preserve_partial=False,
                    external_edits_safe=False,
                )
            return FailureClassification(
                failure_class="environment_fault",
                bounded_action="ask",
                reason=f"environment fault ({kind or 'infra'}): {msg[:160]}",
                preserve_partial=True,
                external_edits_safe=True,
            )

    for _, msg in edit_rows:
        if _EDIT_ENV_FAULT_RE.search(msg):
            if _ENV_RESTORE_RE.search(msg) and not _ENV_ASK_RE.search(msg):
                return FailureClassification(
                    failure_class="environment_fault",
                    bounded_action="restore",
                    reason=f"filesystem/environment fault during edit: {msg[:160]}",
                    preserve_partial=False,
                    external_edits_safe=False,
                )
            return FailureClassification(
                failure_class="environment_fault",
                bounded_action="ask",
                reason=f"permission/policy fault during edit: {msg[:160]}",
                preserve_partial=True,
                external_edits_safe=True,
            )

    current_ids = _svc.failure_identities(test_text) if test_text.strip() else {}
    has_nodes = test_classify.has_test_node(current_ids)
    if test_text.strip():
        infra_kind = test_classify.classify_output_kind(
            test_text, has_node_failures=has_nodes
        )
        if infra_kind in {"timeout", "missing_dependency", "infra"}:
            return FailureClassification(
                failure_class="environment_fault",
                bounded_action="ask",
                reason=f"test runner stopped on {infra_kind} before test verdicts",
                preserve_partial=True,
                external_edits_safe=True,
            )
        if infra_kind == "collection_error" and _RUNNER_FAULT_RE.search(test_text):
            return FailureClassification(
                failure_class="environment_fault",
                bounded_action="ask",
                reason="test runner failed to collect/launch tests",
                preserve_partial=True,
                external_edits_safe=True,
            )
        if not has_nodes and _RUNNER_FAULT_RE.search(test_text):
            return FailureClassification(
                failure_class="environment_fault",
                bounded_action="ask",
                reason="test runner failure detected in output",
                preserve_partial=True,
                external_edits_safe=True,
            )

    # 2. model_limitation (capability / context / budget limit)
    for kind, msg, _ in finding_rows:
        if kind in _MODEL_FINDING_KINDS or _MODEL_LIMIT_RE.search(msg):
            action = "ask" if (kind in {"budget_hit", "capability_limit"} or _MODEL_ASK_RE.search(msg)) else "change_strategy"
            return FailureClassification(
                failure_class="model_limitation",
                bounded_action=action,
                reason=f"model/context limitation ({kind or 'limit'}): {msg[:160]}",
                preserve_partial=True,
                external_edits_safe=True,
            )
    if _MODEL_LIMIT_RE.search(edit_text):
        action = "ask" if _MODEL_ASK_RE.search(edit_text) else "change_strategy"
        return FailureClassification(
            failure_class="model_limitation",
            bounded_action=action,
            reason=f"model/context limitation during edit: {edit_text[:160]}",
            preserve_partial=True,
            external_edits_safe=True,
        )

    # 3. invalid_edit_format (malformed hunk, failed match, stale preimage -> re_read / narrow)
    for kind, msg, _ in finding_rows:
        if kind in _EDIT_FORMAT_KINDS or (
            kind not in _EVIDENCE_FINDING_KINDS and _EDIT_FORMAT_RE.search(msg)
        ):
            action = "narrow" if _EDIT_NARROW_RE.search(msg) else "re_read"
            return FailureClassification(
                failure_class="invalid_edit_format",
                bounded_action=action,
                reason=f"edit format/anchor mismatch ({kind or 'edit'}): {msg[:160]}",
                preserve_partial=True,
                external_edits_safe=True,
            )

    if edit_rows:
        # An edit error specifically flagging unread source without a search/preimage
        # mismatch routes to missing_evidence; everything else in edit_rows is an
        # invalid_edit_format (never blind retry).
        all_unread = all(
            _MISSING_EVIDENCE_RE.search(m) and not _EDIT_FORMAT_RE.search(m)
            for _, m in edit_rows
        )
        if not all_unread:
            action = "narrow" if _EDIT_NARROW_RE.search(edit_text) else "re_read"
            return FailureClassification(
                failure_class="invalid_edit_format",
                bounded_action=action,
                reason=f"edit application failed ({edit_rows[0][0] or 'target'}): {edit_text[:160]}",
                preserve_partial=True,
                external_edits_safe=True,
            )

    # 4. missing_evidence (unread file/symbol, unverified claim -> re_read)
    for kind, msg, _ in finding_rows:
        if kind in _EVIDENCE_FINDING_KINDS or _MISSING_EVIDENCE_RE.search(msg):
            return FailureClassification(
                failure_class="missing_evidence",
                bounded_action="re_read",
                reason=f"missing evidence ({kind or 'evidence'}): {msg[:160]}",
                preserve_partial=True,
                external_edits_safe=True,
            )
    if edit_rows and _MISSING_EVIDENCE_RE.search(edit_text):
        return FailureClassification(
            failure_class="missing_evidence",
            bounded_action="re_read",
            reason=f"missing file/symbol evidence: {edit_text[:160]}",
            preserve_partial=True,
            external_edits_safe=True,
        )

    # 5. pre_existing_failure (baseline red tests isolated, never misattributed)
    base_ids, has_baseline = _extract_baseline_failure_ids(baseline_failures)
    for kind, msg, _ in finding_rows:
        if kind in _PREEXISTING_KINDS:
            return FailureClassification(
                failure_class="pre_existing_failure",
                bounded_action="preserve",
                reason=f"pre-existing baseline failure: {msg[:160]}",
                preserve_partial=True,
                external_edits_safe=True,
            )
    if current_ids and base_ids:
        new_ids = [k for k in current_ids if k not in base_ids]
        if not new_ids:
            return FailureClassification(
                failure_class="pre_existing_failure",
                bounded_action="preserve",
                reason=(
                    f"all {len(current_ids)} failing test(s) match pre-edit "
                    "baseline failures"
                ),
                preserve_partial=True,
                external_edits_safe=True,
            )
    elif has_baseline and any(
        "pre-existing" in msg.lower() or "preexisting" in msg.lower() or "predate" in msg.lower()
        for _, msg, _ in finding_rows
    ):
        return FailureClassification(
            failure_class="pre_existing_failure",
            bounded_action="reproduce",
            reason="failures appear pre-existing; reproduce baseline to isolate",
            preserve_partial=True,
            external_edits_safe=True,
        )

    # 6. wrong_assumption (interface/DOM contract, oscillation, or unreproduced hypothesis)
    for kind, msg, _ in finding_rows:
        if kind in _ASSUMPTION_KINDS or _WRONG_ASSUMPTION_RE.search(msg):
            action = "reproduce" if _REPRODUCE_HINT_RE.search(msg) else "change_strategy"
            return FailureClassification(
                failure_class="wrong_assumption",
                bounded_action=action,
                reason=f"wrong assumption ({kind or 'contract'}): {msg[:160]}",
                preserve_partial=False,
                external_edits_safe=True,
            )
    if _WRONG_ASSUMPTION_RE.search(test_text):
        action = "reproduce" if _REPRODUCE_HINT_RE.search(test_text) else "change_strategy"
        return FailureClassification(
            failure_class="wrong_assumption",
            bounded_action=action,
            reason="contract/interface assumption failed in test output",
            preserve_partial=False,
            external_edits_safe=True,
        )

    # 7. implementation_failure (localized code/gate/test failure -> narrow)
    for kind, msg, _ in finding_rows:
        if kind in _IMPL_KINDS:
            return FailureClassification(
                failure_class="implementation_failure",
                bounded_action="narrow",
                reason=f"implementation failure ({kind}): {msg[:160]}",
                preserve_partial=True,
                external_edits_safe=True,
            )
    if current_ids or test_text.strip():
        return FailureClassification(
            failure_class="implementation_failure",
            bounded_action="narrow",
            reason=(
                f"targeted implementation repair for {len(current_ids)} failing test(s)"
                if current_ids
                else "targeted implementation repair for failing check output"
            ),
            preserve_partial=True,
            external_edits_safe=True,
        )
    if combined_non_test:
        return FailureClassification(
            failure_class="implementation_failure",
            bounded_action="narrow",
            reason=f"targeted implementation repair: {combined_non_test[:160]}",
            preserve_partial=True,
            external_edits_safe=True,
        )
    return FailureClassification(
        failure_class="implementation_failure",
        bounded_action="narrow",
        reason="default bounded targeted repair",
        preserve_partial=True,
        external_edits_safe=True,
    )

_LESSON_FILE_RE = re.compile(
    r"[\w./\\-]+\.(?:py|js|mjs|cjs|jsx|ts|tsx|html|htm|css)\b")


def _lesson_file(name: str) -> str:
    """A lesson's file path: forward slashes and leading `./` segments removed,
    case preserved (the ledger retires a lesson only when its file is gone, so
    the name must still match the file on disk). `str.lstrip("./")` would strip
    the leading dot of `.eslintrc.js` and lose the file."""
    p = fileio.normalise_rel(name)
    while p.startswith("./"):
        p = p[2:]
    return p


def distill_repair_lesson(failure_text: str, check_label: str = ""):
    """Reduce one gate/test failure blob to (kind, one-line lesson, files),
    or None when no known pattern explains it. `check_label` is the gate
    name the loop uses ("frontend contract", "static gate", "tests", ...);
    the first recognizable pattern wins, so findings text should put the
    root failure first. Deterministic: same text, same lesson, forever."""
    text = str(failure_text or "")
    if not text.strip():
        return None
    files = sorted({_lesson_file(m.group(0))
                    for m in _LESSON_FILE_RE.finditer(text)})[:6]

    def row(kind, msg):
        return (kind, " ".join(str(msg).split())[:200], files)

    m = re.search(r"queries DOM element '([^']+)'", text)
    if m:
        return row("dom_id_mismatch",
                   f"{m.group(1)} was queried by JS but no rendered element "
                   f"carried that id -- add the id to the template or query "
                   f"what exists ({', '.join(files[:3]) or 'see finding'})")
    m = re.search(r"references missing (?:script|stylesheet) asset "
                  r"'([^']+)'", text)
    if m:
        return row("asset_404",
                   f"HTML linked '{m.group(1)}' which did not exist -- "
                   f"create the file or fix the path before linking it")
    if re.search(r"does not parse|syntax error near", text):
        return row("js_syntax",
                   "an edit left a JS file unparsable -- a browser aborts "
                   "the whole file on one syntax error; re-check the parse "
                   "before calling a JS edit done")
    if re.search(r"SyntaxError", text):
        return row("syntax_error",
                   "an edit left a Python file unparsable -- the traceback "
                   "points at the line; fix the exact spot, not the outline")
    m = re.search(r"undefined name '([^']+)'|NameError: name '([^']+)'",
                  text)
    if m:
        name = m.group(1) or m.group(2)
        return row("avoid_missing_import",
                   f"'{name}' was used without being imported or defined at "
                   f"that point -- import it where it is used, do not patch "
                   f"around the name later")
    m = re.search(r"cannot import name '?([^'\s]+)'?"
                  r"|No module named '?([\w.\-]+)'?", text)
    if m:
        name = m.group(1) or m.group(2)
        return row("missing_export",
                   f"'{name}' could not be imported from the module that was "
                   f"expected to provide it -- check the exporter's real "
                   f"names (and the installed packages) before importing")
    m = re.search(r"unexpected keyword argument '?([^'\s]+)'?"
                  r"|(?:takes|accepts) \d+ positional arguments?", text)
    if m:
        detail = (f"keyword {m.group(1)}" if m.group(1)
                  else "the positional count")
        return row("signature_contract",
                   "a call site did not match the function's real signature "
                   f"(the caller disagreed on {detail}) -- reconcile caller "
                   f"and callee in one step, never by renaming around it")
    m = re.search(r"has no attribute '?([^'\s:]+)'?", text)
    if m:
        return row("missing_symbol",
                   f"the module had no attribute '{m.group(1)}' at runtime "
                   f"-- grep the exporter for the real name before calling it")
    m = re.search(r"(?:FAILED|ERROR) ([\w./]+\.py::[\w.\[\]\-:]+)", text)
    if m:
        return row("broke_a_test",
                   f"the last change made {m.group(1)} fail -- read what it "
                   f"pins before editing the code it guards")
    if re.search(r"^FAILED |^E +assert", text, re.M):
        return row("failing_assertion",
                   "an assertion the task was supposed to satisfy still "
                   "failed -- run the test after the edit, not just before")
    return None


def _note_repair_failure(pending: list, kind: str, text: str,
                         seen: set | None = None,
                         recordable: bool = True) -> None:
    """Remember a gate/test failure for later lesson distillation; the first
    entry per kind wins (root causes precede follow-on noise). `seen`, when
    given, collects the distilled failure kind even when no repair can follow
    (`recordable` false): the lesson-effectiveness counters (R5) count every
    failure a run observed, not only the ones it could mend."""
    if seen is not None:
        lesson = _svc.distill_repair_lesson(text, kind)
        if lesson is not None:
            seen.add(lesson[0])
    if not recordable:
        return
    if any(k == kind for k, _ in pending):
        return
    pending.append((kind, str(text or "")[:6000]))


def _note_lesson_run(root, cfg, kinds, injected=None) -> None:
    """One observed check run against the lesson ledger's effectiveness
    counters (R5); a retirement is surfaced as an event, and nothing here may
    raise into the loop."""
    try:
        from .. import memory
        out = memory.note_lesson_run(root, kinds, cfg, injected=injected)
        if out.get("retired"):
            events_mod.get(root, cfg).emit(
                "lesson_retired", lessons=out["retired"],
                reason="no avoided failure in "
                       f"{memory._LESSON_RETIRE_RUNS} observed runs")
    except Exception:
        pass


def _note_baseline_lesson_run(root, cfg, baseline) -> None:
    """The pre-edit baseline is an observed check run too (BUG-213): count it
    against the lesson ledger even when the task later applies nothing and
    the post-edit path never runs. Kinds come from the same distillation the
    post-edit gates use; `injected` is the ledger as it stood before the run,
    so a lesson distilled mid-run is not counted against its own baseline."""
    if baseline is None:
        return
    ok, out, _desc = baseline
    kinds: set = set()
    if not ok:
        lesson = _svc.distill_repair_lesson(out, "tests")
        if lesson is not None:
            kinds.add(lesson[0])
    _svc._note_lesson_run(root, cfg, kinds, _svc._injected_lessons(root))


def _injected_lessons(root) -> set | None:
    """The lesson ids a run's prompt carries: the live ledger at run start.
    None when the ledger cannot be read (count every live lesson then)."""
    try:
        from .. import memory
        return {r.get("lesson_id") for r in memory.load_anti_patterns(root)}
    except Exception:
        return None


def _record_repair_lesson(root, cfg, pending: list,
                          only_kinds=None, skip_kinds=None) -> int:
    """Distill each remembered failure whose kind is in scope into the
    ledger and remove it from `pending`. Gate findings are in scope once the
    deterministic re-check passes; test findings need a green test run.
    Returns the number of lessons recorded."""
    n = 0
    keep = []
    for kind, text in pending:
        k = str(kind).strip().lower()
        if (only_kinds is not None and k not in only_kinds
                or skip_kinds is not None and k in skip_kinds):
            keep.append((kind, text))
            continue
        lesson = _svc.distill_repair_lesson(text, k)
        if lesson is not None:
            try:
                from .. import memory
                if memory.record_anti_pattern(root, lesson[0], lesson[1],
                                              lesson[2], cfg) is not None:
                    n += 1
            except Exception:
                pass
    pending[:] = keep
    return n


def _restore_rejected_files(root, backup_dir, rels, idx, cfg):
    """BUG-218: put the files a failed gate rejected back to their pre-task
    bytes, so an unrepairable violation is not left sitting in the tree.

    A file the task MODIFIED is restored from the snapshot (first copy wins,
    so these are the pre-task bytes); a file the task CREATED has no snapshot
    copy and is removed instead. Returns (restored, deleted, idx). A None
    backup_dir (review/dry runs, or a caller with no snapshot) is a graceful
    no-op. Never raises: a rollback that cannot run must not sink the report
    of the failure that triggered it."""
    restored: list[str] = []
    deleted: list[str] = []
    if backup_dir is None:
        return restored, deleted, idx
    from .. import security
    backup_dir = Path(backup_dir)
    root = Path(root).resolve()
    try:
        created = set(fileio.created_manifest(backup_dir).read_text(
            encoding="utf-8").splitlines())
    except OSError:
        created = set()
    for rel in dict.fromkeys(rels):
        rel = fileio.normalise_rel(rel)
        if not rel:
            continue
        try:
            dest = security.resolve_safe_path(root, rel)
        except Exception:
            continue
        src = backup_dir / rel
        if src.is_file():
            try:
                fileio.copy_file_atomic(src, dest)
                restored.append(rel)
            except OSError:
                continue
        elif rel in created and dest.is_file():
            try:
                dest.unlink()
                deleted.append(rel)
            except OSError:
                continue
            parent = dest.parent
            while parent != root:
                try:
                    parent.relative_to(root)
                    parent.rmdir()
                except (OSError, ValueError):
                    break
                parent = parent.parent
            # Remove deleted creations from the live index directly; trying to
            # re-index a missing path only logs a stale-index warning.
            try:
                idx.forget(rel)
            except Exception:
                pass
            continue
        else:
            continue
        try:
            idx = index_mod.reindex_file(idx, rel, cfg)
        except Exception:
            pass
    return restored, deleted, idx


def _run_autofix_pass(root, cfg, results, reply, changed):
    """Run the opt-in §3.4 autofix ladder before the model repair rounds.

    A retained candidate is already committed to disk by `run_autofix`; here we
    only refresh the in-memory `Result.after` buffers for the kept files so the
    syntax gate and any later review diff see the fixed content, and note the
    outcome in the reply. A discarded candidate (or any exception) leaves
    `results`/`reply` untouched so the ordinary model repair proceeds.
    """
    try:
        from .. import autofix as autofix_mod
        from .. import env_resolve as env_resolve_mod
        env = env_resolve_mod.resolve_environment(root)
        deadline = getattr(cfg, "_task_deadline", 0) or None
        result = autofix_mod.run_autofix(root, changed, cfg=cfg, env=env,
                                         deadline=deadline)
    except Exception as exc:
        try:
            workspace.log_event(root, f"autofix skipped: {exc}", "WARN")
        except Exception:
            pass
        return results, reply
    if not result.verified:
        return results, reply
    kept = set(result.kept)
    refreshed: list = []
    for r in results:
        rel = fileio_norm(getattr(r, "file", ""))
        if getattr(r, "ok", False) and rel and rel in kept:
            try:
                path = security_mod.resolve_safe_path(root, rel)
                text, _style = fileio.read(path)
                r.after = text
                r.message = (str(getattr(r, "message", "") or "").rstrip()
                             + f" [autofix: {result.reason}]")
            except Exception:
                pass
        refreshed.append(r)
    note = (f"\n\n[Pedacito autofixed {len(kept)} file(s) before repair: "
            f"{result.reason}.]")
    return refreshed, (reply.rstrip() + note if reply.strip() else reply)


def _apply_once_hooked(agent, root, cfg, task, fixed, backup_dir):
    """Re-apply one repair reply with ``pre_edit``/``post_edit`` hooks fired
    exactly like the primary answer path (ARCH-19). Agents without a ``_hook``
    (test doubles) fall back to the plain apply."""
    hook = getattr(agent, "_hook", None)
    if not callable(hook):
        return agent._apply_once(fixed, False, backup_dir)
    edit_files = sorted({e.file for e in parse_edits(fixed)})
    pre = hook("pre_edit", files=edit_files, task=(task or "")[:300])
    if pre.denied:
        reason = f"blocked by a pre_edit hook: {pre.message}"
        return ([Result(False, f, reason) for f in edit_files]
                or [Result(False, "*", reason)])
    new = agent._apply_once(fixed, False, backup_dir)
    hook("post_edit", files=sorted({r.file for r in new if r.ok}))
    return new


def _is_target_test_failure(
    failure: FailureIdentity,
    *,
    root: Path,
    idx,
    task: str,
    changed: list[str] | tuple[str, ...],
    edit_files: list[str] | tuple[str, ...],
    cfg,
) -> bool:
    """True when `failure` belongs to a test targeted or impacted by this task.

    Used by failure_recovery_v2 so a bug-fix task whose target test was already
    red at baseline is NOT dismissed as an unrelated `pre_existing_failure`.
    """
    test_id = str(getattr(failure, "test_id", "") or "")
    test_file = test_id.split("::", 1)[0] if "::" in test_id else str(getattr(failure, "file", "") or "")
    norm_test = fileio_norm(test_file).lower() if test_file else ""
    test_base = Path(norm_test).name if norm_test else ""
    test_fn = (
        test_id.split("::")[-1].split("[", 1)[0].strip().lower()
        if "::" in test_id else ""
    )

    touched_norms = {
        fileio_norm(p).lower()
        for p in (*(changed or ()), *(edit_files or ()))
        if p
    }
    if norm_test and norm_test in touched_norms:
        return True

    # 1. Task text or explicit test_command names the test file or test node.
    task_low = str(task or "").lower()
    cmd_low = str(getattr(cfg, "test_command", "") or "").lower()
    for haystack in (task_low, cmd_low):
        if not haystack:
            continue
        if norm_test and re.search(r"(?<![\w/.-])" + re.escape(norm_test) + r"(?![\w.-])", haystack):
            return True
        if test_base and re.search(r"(?<![\w/.-])" + re.escape(test_base) + r"(?![\w.-])", haystack):
            return True
        if test_fn and len(test_fn) > 3 and re.search(r"\b" + re.escape(test_fn) + r"\b", haystack):
            return True

    # 2. Traceback frames implicate one of the task's changed/target files.
    for frame_file, _line, _func in getattr(failure, "frames", ()) or ():
        rel = _project_rel(root, frame_file) or fileio_norm(frame_file)
        if rel and rel.lower() in touched_norms:
            return True

    # 3. Stem/family link via testlinks or index.related_files.
    task_tokens = {
        fileio_norm(m.group(0)).lower()
        for m in re.finditer(r"[\w./-]+\.[A-Za-z0-9]{1,8}", str(task or ""))
    }
    candidate_sources = touched_norms | task_tokens
    if norm_test:
        is_t, t_stem, t_fam = testlinks.classify(norm_test)
        if is_t and t_stem and t_fam:
            for src in candidate_sources:
                s_is_t, s_stem, s_fam = testlinks.classify(src)
                if not s_is_t and s_stem == t_stem and s_fam == t_fam:
                    return True
        related_fn = getattr(idx, "related_files", None)
        if callable(related_fn):
            for src in sorted(candidate_sources):
                try:
                    for item in related_fn(src, max_results=12) or ():
                        rel_f = fileio_norm(str(item.get("file") or "")).lower()
                        if rel_f == norm_test and item.get("relation") in ("test", "importer", "caller"):
                            return True
                except Exception:
                    continue

    return False


def _is_external_effect_target(root, rel: str) -> bool:
    """True when `rel` is an external edit target outside the project root."""
    try:
        from ..edits.validate_targets import is_external_edit_target
        return bool(is_external_edit_target(Path(root).resolve(), rel))
    except Exception:
        return False


def _workspace_results(root, results) -> list:
    """Edit Results whose targets belong to the workspace (not external)."""
    return [r for r in (results or ())
            if not _is_external_effect_target(
                root, getattr(r, "file", "") or "")]


def _workspace_files(root, files) -> list[str]:
    """Workspace-relative paths from `files`, excluding external targets."""
    out: list[str] = []
    for name in files or ():
        if not name or _is_external_effect_target(root, str(name)):
            continue
        norm = fileio_norm(str(name))
        if norm and norm not in out:
            out.append(norm)
    return out


def _workspace_changed(root, results) -> list[str]:
    """Sorted workspace-relative changed files from successful Results."""
    return sorted({
        fileio_norm(getattr(r, "file", "") or "")
        for r in _workspace_results(root, results)
        if getattr(r, "ok", False) and getattr(r, "file", "")
    })


def _post_edit_tests(root, cfg, agent, idx, task, results, reply, backup_dir,
                     baseline, edit_files, collect=None, lsp=()):
    """After edits were written, run the impacted tests (`verify_tests`).

    Before every subprocess run the dry-applied buffers are parsed in-process:
    a NEW syntax error rejects the hunk immediately and only the parser
    diagnostic + 10-line window goes to repair. Once the patch parses, the
    fast static gate (TECHNIQUES.md #19) scans the changed files on disk for
    NEW undefined names / bad `__all__` entries / misplaced imports -- also
    zero subprocess, zero tokens. Then failures are diffed by stable test
    identity against the pre-edit baseline (`new` / `fixed` / `pre-existing` /
    `still_failing`), and any `new` failure repairs even when the total count
    did not rise. Repair receives a structured
    Traceback Repair Packet, not the raw output tail.

    Returns (results, reply, tests_ok); tests_ok is None when the tests did
    not run (verification off, or no test command), else the last run's
    pass/fail -- surfaced as TaskResult.tests_ok for `ask --strict` and the
    eval scorer. `collect`, when given, receives every gate finding the run
    could NOT repair: the edits still landed, so `applied` stays true, and a
    caller that reports the task finished has to be told the last gate verdict
    was red (one RPC `ask` answered `applied: true` for a module graph that
    could not link).

    The in-process gates are NOT gated on `allow_shell`: they parse and
    scan files in this process (TECHNIQUES.md #19/#23), and the only
    subprocess they would have protected -- pytest -- already declines to
    run without the flags. A config that disabled the shell used to disable
    every check too, so an `ask` build could report "applied and verified"
    while its ES module graph could not even link; now the gates always
    vet, and only the test subprocess honours the flags. BUG-1006 amended
    that last sentence: a test command the USER granted (`--verify` naming
    one, or `test_command`) carries its own consent -- the final gate and
    the ledger already run and record exactly that command every task, so
    the ladder may too.
    """
    tests_wanted = bool(getattr(cfg, "verify_tests", False)) \
        and (bool(getattr(cfg, "allow_shell", False))
             or _svc._test_run_consent(cfg))
    gates_wanted = (_svc._static_enabled(cfg) or _svc._frontend_enabled(cfg)
                    or bool(getattr(cfg, "interface_lock", True))
                    or _svc._dom_wanted(cfg) or bool(lsp)
                    or _svc._lang_gates_enabled(cfg))
    if not (tests_wanted or gates_wanted):
        _svc._note_tests_not_run(root, cfg, task)
        # WP06 (R05): still ground the closing status in the tracker's
        # accepted requirements -- verification being off means "no evidence
        # either way", never "green".
        _emit_two_phase_close(root, cfg, agent, results, None, collect)
        return results, reply, None, False
    tests_required = False
    try:
        from .phases.verify import _task_requires_passing_tests
        tests_required = _task_requires_passing_tests(
            task, getattr(agent, "requirements", None)
            if agent is not None else None)
    except Exception:
        tests_required = False
    from .. import verify as verify_mod

    def unresolved(kind: str, errors) -> None:
        """Hand the caller the gate errors this run ended on."""
        if collect is None:
            return
        for e in list(errors)[:20]:
            text = getattr(e, "message", None) or str(e)
            collect.append(verify_mod.Finding(kind, "error", "", str(text)))

    def unresolved_tests(severity, diff, score, out, triage=None) -> None:
        """Record a red suite as a finding so task.findings / RPC blockers name
        it even without --strict (BUG-323). A purely pre-existing failure is a
        warning (R2: it predates this task); a new failure is an error. A red
        run that could not be attributed (WP-4105D) stays an error and says so."""
        if collect is None:
            return
        if (triage is not None
                and triage.category == "collection_error"):
            msg = ("the test run ended with a collection error before any "
                   "test verdict was collected")
        elif (triage is not None
                and triage.category in test_classify.INFRA_KINDS):
            # WP-8104: infrastructure stop = tests NOT RUN, not a failed
            # test verdict; the change is UNVERIFIED, not blamed on code.
            msg = (f"the test run stopped on infrastructure "
                   f"({triage.category}) before any test verdict: tests "
                   "NOT RUN, the change is UNVERIFIED -- "
                   + (test_classify.format_reason(
                       triage.category, triage.summary)
                      or "no attributable failure"))
        elif triage is not None and triage.unverified:
            msg = (f"the test run is red and NOT verified "
                   f"({triage.category}): "
                   f"{test_classify.format_reason(triage.category, triage.summary) or 'no attributable failure'}")
        elif diff.new:
            msg = (f"{len(diff.new)} new test failure(s) introduced by this "
                   f"task; {len(diff.still_failing)} still failing")
        elif score > 0:
            msg = (f"the test suite is still red: {score} failure(s), "
                   f"{len(diff.pre_existing)} pre-existing")
        else:
            msg = "the test suite is still failing after this task"
        tail = [ln for ln in (out or "").strip().splitlines() if ln.strip()][-6:]
        if tail:
            msg += "\n" + "\n".join(tail)
        collect.append(verify_mod.Finding("tests", severity, "", msg))

    def _v2_on() -> bool:
        return bool(getattr(cfg, "failure_recovery_v2", False))

    def _emit_v2_classification(cls: FailureClassification, round_: int = 0) -> None:
        try:
            events_mod.get(root, cfg).emit(
                "failure_classified",
                failure_class=cls.failure_class,
                bounded_action=cls.bounded_action,
                preserve_partial=cls.preserve_partial,
                external_edits_safe=cls.external_edits_safe,
                reason=str(cls.reason or "")[:200],
                round=round_,
            )
        except Exception:
            pass

    def _gate_allows_repair_v2(kind: str, raw_errors, round_: int) -> bool:
        if not _v2_on():
            return True
        if isinstance(raw_errors, list) and raw_errors and hasattr(raw_errors[0], "kind"):
            f_list = raw_errors
        else:
            f_list = [verify_mod.Finding(kind, "error", "", str(e)) for e in (raw_errors or ())]
        cls = _svc.classify_failure_v2(
            findings=f_list,
            cfg=cfg,
        )
        _emit_v2_classification(cls, round_)
        return should_attempt_repair(cls)

    def _note_failed_apply_v2(new_results, round_: int) -> None:
        if not _v2_on():
            return
        cls = _svc.classify_failure_v2(edit_errors=new_results, cfg=cfg)
        _emit_v2_classification(cls, round_)

    def rollback_frontend(errors) -> None:
        """Restore every path touched by this task after an unresolved
        frontend failure, not only the file named in the contract diagnostic.
        This keeps related assets and their references atomic.
        """
        nonlocal idx, results
        from .. import spec as spec_mod
        rels = [r.file for r in results if getattr(r, "ok", False)
                and getattr(r, "file", "")]
        rels.extend(edit_files or ())
        if backup_dir is not None:
            snapshot = Path(backup_dir)
            try:
                rels.extend(
                    p.relative_to(snapshot).as_posix()
                    for p in snapshot.rglob("*")
                    if p.is_file() and not p.is_symlink())
            except OSError:
                pass
            try:
                rels.extend(fileio.created_manifest(snapshot).read_text(
                    encoding="utf-8").splitlines())
            except OSError:
                pass
        # Keep the contract paths as a fallback for callers whose result list
        # or snapshot is incomplete.
        rels.extend(spec_mod.contract_error_file(e) for e in errors)
        rels = [fileio_norm(r) for r in rels if fileio_norm(r)
                and not _is_external_effect_target(root, r)]
        if _v2_on():
            # Preserve external edits on disk (N0-C3 / WP-9312): never roll
            # back a file whose current disk contents differ from our recorded
            # `Result.after` or that had a stale-preimage refusal.
            after_by_file = {
                fileio_norm(getattr(r, "file", "")): getattr(r, "after", None)
                for r in results
                if getattr(r, "ok", False) and getattr(r, "file", "")
            }
            stale_files = {
                fileio_norm(getattr(r, "file", ""))
                for r in results
                if not getattr(r, "ok", True)
                and "stale preimage" in str(getattr(r, "message", "") or "").lower()
            }
            safe_rels: list[str] = []
            for rel in dict.fromkeys(rels):
                if rel in stale_files:
                    continue
                try:
                    disk_path = security_mod.resolve_safe_path(root, rel)
                except Exception:
                    continue
                recorded_after = after_by_file.get(rel)
                if recorded_after is not None:
                    try:
                        if disk_path.is_file():
                            disk_text, _ = fileio.read(disk_path)
                            if disk_text != recorded_after:
                                continue
                    except Exception:
                        continue
                elif backup_dir is not None:
                    backup_file = Path(backup_dir) / rel
                    if backup_file.is_file():
                        try:
                            if not disk_path.is_file():
                                continue
                            if disk_path.read_bytes() != backup_file.read_bytes():
                                continue
                        except Exception:
                            continue
                safe_rels.append(rel)
            rels = safe_rels
        if not rels:
            return
        # WP-8104: preserve the rejected candidate content OUTSIDE the
        # ratchet before the rollback, so the failed edit stays inspectable
        # under .pedacito/failed_candidates/ without polluting the tree.
        try:
            saved = verify_mod.save_failed_candidates(
                root, results, label="frontend-contract",
                reason="; ".join(str(e) for e in errors[:5]))
            if saved is not None:
                print(f"  [frontend gate: failed candidate edits saved to "
                      f"{saved.relative_to(Path(root)).as_posix()}]",
                      file=sys.stderr)
        except Exception:
            pass
        restored, deleted, idx = _svc._restore_rejected_files(
            root, backup_dir, rels, idx, cfg)
        rolled_back = {fileio_norm(r) for r in (*restored, *deleted)}
        if rolled_back:
            for result in results:
                if (getattr(result, "ok", False)
                        and fileio_norm(getattr(result, "file", "")) in rolled_back):
                    result.ok = False
                    result.message = ("rolled back after unresolved frontend "
                                      f"contract failure: {result.message}")
        if restored or deleted:
            workspace.log_event(
                root, "frontend gate unresolved: restored "
                      f"{len(restored)} rejected file(s) to their pre-task "
                      f"bytes and removed {len(deleted)} created file(s) so "
                      "the broken contract is not left in the tree", "WARN")
            print(f"  [frontend gate: could not repair; rolled back "
                  f"{len(restored)} modified and removed {len(deleted)} "
                  "created file(s) to the pre-task state]", file=sys.stderr)

    changed = (_workspace_changed(root, results)
               or _workspace_files(root, edit_files))
    if getattr(cfg, "autofix_enabled", False) and changed:
        # §3.4 autofix ladder: try the project's own deterministic fixers on an
        # independent shadow copy BEFORE the model repair rounds. A retained
        # candidate is committed to disk here, so the gates below re-check the
        # fixed content and the model is only asked to repair what remains.
        results, reply = _svc._run_autofix_pass(root, cfg, results, reply, changed)
        changed = (_workspace_changed(root, results)
                   or _workspace_files(root, edit_files))
    base_out = (baseline[1] if baseline is not None and not baseline[0]
                else "")
    base_failures = _svc.failure_identities(base_out)
    base_score = _svc._failure_score(base_out) if base_out else 0
    reruns: dict = {}              # node id -> verdict, one rerun per node (WP-4105D)
    quarantine, q_warnings = test_classify.load_quarantine(root)
    for warning in q_warnings:
        workspace.log_event(root, f"flakes: {warning}", "WARN")
    max_rounds = max(0, int(getattr(cfg, "repair_rounds", 2) or 0))
    tests_ok = None
    # WP-8104: the infrastructure kind when a test run stopped before any
    # verdict (missing binary, timeout, runner setup error). '' = real test
    # evidence. Surfaced on TaskResult.tests_infra so 'not_run' is never
    # reported as a 'failed' test verdict.
    try:
        cfg._tests_infra_kind = ""
    except Exception:
        pass
    preexisting_only = False       # the red suite is entirely pre-existing (R2)
    last_out = ""                  # the final test subprocess output, if any
    last_worse = False             # ...and whether THIS task made it worse
    pending_lesson: list = []      # (kind, text) this task broke and can mend
    lesson_kinds: set = set()      # every distilled failure kind this run saw
    injected = _svc._injected_lessons(root)   # lessons this run's prompt carried
    lsp_pending = list(lsp or ())  # LSP gate findings for this batch (once)
    if collect is not None:
        collect.extend(f for f in lsp_pending if f.severity != "error")
    for round_ in range(max_rounds + 1):
        syntax = verify_mod.check_syntax(_workspace_results(root, results))
        if syntax:
            tests_ok = False
            _svc._note_repair_failure(pending_lesson, "syntax",
                                 "\n".join(str(f.message) for f in syntax),
                                 seen=lesson_kinds,
                                 recordable=round_ < max_rounds)
            print(f"  [syntax: {len(syntax)} new syntax error(s) -- "
                  f"test/lint subprocess skipped until the patch parses]",
                  file=sys.stderr)
            workspace.log_event(
                root, "syntax gate rejected the patch; subprocess checks "
                      "skipped", "ERROR")
            events_mod.get(root, cfg).emit(
                "tests", ok=False, score=len(syntax), baseline=base_score,
                round=round_, syntax=True, new=len(syntax), fixed=0,
                still_failing=0, pre_existing=len(base_failures),
                violations=[str(f.message)[:200] for f in syntax[:10]])
            if round_ >= max_rounds:
                unresolved('syntax', syntax)
                break
            if not _gate_allows_repair_v2('syntax', syntax, round_):
                unresolved('syntax', syntax)
                break
            fixed = agent._repair_from_findings(task, reply, syntax, results)
            if not fixed:
                unresolved('syntax', syntax)   # BUG-311: keep the blocker
                break
            new = _apply_once_hooked(agent, root, cfg, task, fixed, backup_dir)
            if not any(r.ok for r in new):
                _note_failed_apply_v2(new, round_)
                unresolved('syntax', syntax)
                break
            results = _svc._merge_repair_results(results, new)
            reply = (reply.rstrip() + "\n\n" + fixed)
            changed = _workspace_changed(root, results)
            continue

        # Static gate (TECHNIQUES.md #19): a NEW undefined name / bad
        # `__all__` / import-placement error costs a micro-repair round here
        # instead of seconds of test subprocess -- and the subprocess never
        # starts while the patch cannot even resolve its own names.
        static = _svc._new_static_errors(root, cfg, changed)
        if static:
            tests_ok = False
            _svc._note_repair_failure(pending_lesson, "static",
                                 "\n".join(static), seen=lesson_kinds,
                                 recordable=round_ < max_rounds)
            print(f"  [static gate: {len(static)} new undefined-name/import "
                  f"error(s) -- tests/lint subprocess skipped until they "
                  f"are fixed]", file=sys.stderr)
            workspace.log_event(
                root, "static gate rejected the patch; test/lint "
                      "subprocess skipped", "ERROR")
            events_mod.get(root, cfg).emit(
                "tests", ok=False, score=len(static), baseline=base_score,
                round=round_, static=True, new=len(static), fixed=0,
                still_failing=0, pre_existing=len(base_failures))
            if round_ >= max_rounds:
                unresolved('static', static)
                break
            if not _gate_allows_repair_v2('static', static, round_):
                unresolved('static', static)
                break
            finding = verify_mod.Finding(
                "static", "error", "",
                "after your edits the changed files fail the fast static "
                "gate: these names do not exist at the point they are used "
                "(a missing import, a typo, or a bad `__all__` entry). No "
                "test or lint process was run. Fix these first:\n"
                + "\n".join(f"- {e}" for e in static[:20]))
            fixed = agent._repair_from_findings(task, reply, [finding],
                                                results)
            if not fixed:
                unresolved('static', static)    # BUG-311: keep the blocker
                break
            new = _apply_once_hooked(agent, root, cfg, task, fixed, backup_dir)
            if not any(r.ok for r in new):
                _note_failed_apply_v2(new, round_)
                unresolved('static', static)
                break
            results = _svc._merge_repair_results(results, new)
            reply = (reply.rstrip() + "\n\n" + fixed)
            changed = _workspace_changed(root, results)
            continue

        # DOM contract gate (TECHNIQUES.md #23): a broken <script src>, a
        # query for an id no template defines, or a JS file that does not
        # parse never raises here -- the browser is the only thing that
        # notices, and it is not watching. The verifier checks exactly what
        # the browser would enforce at load, for free, before the
        # subprocess: an asset that 404s or an id typo costs a micro-repair
        # round now instead of an invisible runtime `null` later.
        fe = _svc._new_frontend_errors(root, cfg, changed)
        if fe:
            # WP-8104: creation-order awareness -- a missing import of a
            # sibling queued in the same plan is pending, and a parse error
            # the verified pre-edit buffer already had is pre-existing.
            fe, fe_pending = verify_mod.creation_aware_frontend_errors(
                root, fe, results=results,
                pending_files=getattr(cfg, "_plan_pending_files", ()))
            for note in fe_pending[:5]:
                workspace.log_event(root, f"frontend gate: {note[:200]}",
                                    "INFO")
        if fe:
            tests_ok = False
            # a lesson only when a repair can follow; the kind still counts
            _svc._note_repair_failure(pending_lesson, "frontend contract",
                                 "\n".join(fe), seen=lesson_kinds,
                                 recordable=round_ < max_rounds)
            # WP-8104: name the concrete file:line violations, not just a
            # count, in the CLI/GUI-visible line.
            detail = "; ".join(verify_mod.format_frontend_violations(fe, 3))
            print(f"  [frontend gate: {len(fe)} new DOM contract violation(s)"
                  f" -- {detail} -- tests/lint subprocess skipped until they "
                  "are fixed]", file=sys.stderr)
            # BUG-218: this gate runs AFTER the write (post-write gate +
            # repair, BUG-323): "rejected the patch" read as if nothing had
            # landed while the violating file sat on disk. Say what is true.
            workspace.log_event(
                root, "frontend contract gate found violations in the "
                      "applied edits; test/lint subprocess skipped (the "
                      "files stay written pending repair)", "ERROR")
            # BUG-318: name the violations, not just their count, so the run
            # log and event stream record what was rejected even when the
            # repair produces nothing.
            for v in fe[:10]:
                workspace.log_event(
                    root, f"frontend contract: {str(v)[:200]}", "ERROR")
            events_mod.get(root, cfg).emit(
                "tests", ok=False, score=len(fe), baseline=base_score,
                round=round_, frontend=True, new=len(fe), fixed=0,
                still_failing=0, pre_existing=len(base_failures),
                violations=[str(e)[:200] for e in fe[:10]])
            if round_ >= max_rounds:
                unresolved('frontend', fe)
                rollback_frontend(fe)
                break
            if not _gate_allows_repair_v2('frontend', fe, round_):
                unresolved('frontend', fe)
                rollback_frontend(fe)
                break
            finding = verify_mod.Finding(
                "frontend", "error", "",
                "after your edits the HTML/JS breaks a DOM contract the "
                "browser enforces at page load (a missing asset, a query "
                "for an element id that is never rendered, or JS that does "
                "not parse). No test or lint process was run. Fix these "
                "first:\n"
                + "\n".join(f"- {e}" for e in fe[:20]))
            fixed = agent._repair_from_findings(task, reply, [finding],
                                                results)
            if not fixed:
                unresolved('frontend', fe)      # BUG-311: keep the blocker
                rollback_frontend(fe)
                break
            new = _apply_once_hooked(agent, root, cfg, task, fixed, backup_dir)
            if not any(r.ok for r in new):
                _note_failed_apply_v2(new, round_)
                unresolved('frontend', fe)
                rollback_frontend(fe)
                break
            results = _svc._merge_repair_results(results, new)
            reply = (reply.rstrip() + "\n\n" + fixed)
            changed = _workspace_changed(root, results)
            continue

        # Cross-file contract gate: a changed signature plus a
        # test caller that still passes the old arity is proven broken here,
        # statically -- running pytest only to watch it TypeError wastes the
        # whole subprocess, so the gate vetoes the spawn like the frontend
        # gate above does.
        ce = _svc._new_contract_errors(root, cfg, changed)
        if ce:
            tests_ok = False
            # a lesson only when a repair can follow; the kind still counts
            _svc._note_repair_failure(pending_lesson, "contract", "\n".join(ce),
                                 seen=lesson_kinds,
                                 recordable=round_ < max_rounds)
            print(f"  [contract gate: {len(ce)} new cross-file contract "
                  f"violation(s) -- tests/lint subprocess skipped until they "
                  f"are fixed]", file=sys.stderr)
            workspace.log_event(
                root, "interface contract gate rejected the patch; "
                      "test/lint subprocess skipped", "ERROR")
            events_mod.get(root, cfg).emit(
                "tests", ok=False, score=len(ce), baseline=base_score,
                round=round_, contract=True, new=len(ce), fixed=0,
                still_failing=0, pre_existing=len(base_failures),
                violations=[str(e)[:200] for e in ce[:10]])
            if round_ >= max_rounds:
                unresolved('contract', ce)
                break
            if not _gate_allows_repair_v2('contract', ce, round_):
                unresolved('contract', ce)
                break
            finding = verify_mod.Finding(
                "contract", "error", "",
                "after your edits a call site cannot satisfy the real "
                "signature in the module it imports from (a renamed, "
                "missing or arity-changed interface; test callers included). "
                "No test or lint process was run. Fix these first:\n"
                + "\n".join(f"- {e}" for e in ce[:20]))
            fixed = agent._repair_from_findings(task, reply, [finding],
                                                results)
            if not fixed:
                unresolved('contract', ce)      # BUG-311: keep the blocker
                break
            new = _apply_once_hooked(agent, root, cfg, task, fixed, backup_dir)
            if not any(r.ok for r in new):
                _note_failed_apply_v2(new, round_)
                unresolved('contract', ce)
                break
            results = _svc._merge_repair_results(results, new)
            reply = (reply.rstrip() + "\n\n" + fixed)
            changed = _workspace_changed(root, results)
            continue

        # Non-Python deterministic gates (WP-5105): NEW tsc/biome/eslint,
        # cargo check or go vet diagnostics on the changed TS/JS/Rust/Go files
        # are repaired like any gate finding. Only diagnostics absent from the
        # pre-edit baseline reach here, so pre-existing rot is not blamed on
        # the task; a missing toolchain is unavailable, never a blocker.
        le = _svc._new_lang_errors(root, cfg, changed)
        if le:
            tests_ok = False
            _svc._note_repair_failure(pending_lesson, "lang gate",
                                 "\n".join(le), seen=lesson_kinds,
                                 recordable=round_ < max_rounds)
            print(f"  [lang gate: {len(le)} new non-Python diagnostic(s) -- "
                  f"tests/lint subprocess skipped until they are fixed]",
                  file=sys.stderr)
            workspace.log_event(
                root, "non-Python gate found new diagnostics in the applied "
                      "edits; test/lint subprocess skipped", "ERROR")
            events_mod.get(root, cfg).emit(
                "tests", ok=False, score=len(le), baseline=base_score,
                round=round_, lang_gate=True, new=len(le), fixed=0,
                still_failing=0, pre_existing=len(base_failures),
                violations=[str(e)[:200] for e in le[:10]])
            if round_ >= max_rounds:
                unresolved('lang gate', le)
                break
            if not _gate_allows_repair_v2('lang gate', le, round_):
                unresolved('lang gate', le)
                break
            finding = verify_mod.Finding(
                "lang gate", "error", "",
                "after your edits the changed TS/JS/Rust/Go files fail the "
                "project's own deterministic checker (tsc/biome/eslint, cargo "
                "check or go vet). These are NEW problems the edits "
                "introduced. Fix these first:\n"
                + "\n".join(f"- {e}" for e in le[:20]))
            fixed = agent._repair_from_findings(task, reply, [finding],
                                                results)
            if not fixed:
                unresolved('lang gate', le)     # BUG-311: keep the blocker
                break
            new = _apply_once_hooked(agent, root, cfg, task, fixed, backup_dir)
            if not any(r.ok for r in new):
                _note_failed_apply_v2(new, round_)
                unresolved('lang gate', le)
                break
            results = _svc._merge_repair_results(results, new)
            reply = (reply.rstrip() + "\n\n" + fixed)
            changed = _workspace_changed(root, results)
            continue

        # LSP diagnostics gate (WP-4103C, opt-in): NEW error-level diagnostics
        # on lines this batch changed are repaired like any gate finding. The
        # batch's diagnostics are collected once, so the list is consumed here.
        if lsp_pending:
            blockers = [f for f in lsp_pending if f.severity == "error"]
            lsp_pending = []
            if blockers:
                tests_ok = False
                lines = [f"- {f.file}:{f.line}: {f.message}" for f in blockers[:20]]
                print(f"  [lsp gate: {len(blockers)} new diagnostic(s) on "
                      "changed lines -- tests/lint subprocess skipped until they "
                      "are fixed]", file=sys.stderr)
                workspace.log_event(
                    root, "LSP diagnostics gate found new diagnostics on the "
                          "changed lines; test/lint subprocess skipped", "ERROR")
                if round_ >= max_rounds:
                    unresolved('lsp', blockers)
                    break
                if not _gate_allows_repair_v2('lsp', blockers, round_):
                    unresolved('lsp', blockers)
                    break
                finding = verify_mod.Finding(
                    "lsp", "error", "",
                    "after your edits the language server reports NEW "
                    "diagnostics on lines you changed. No test or lint process "
                    "was run. Fix these first:\n" + "\n".join(lines))
                fixed = agent._repair_from_findings(task, reply, [finding],
                                                    results)
                if not fixed:
                    unresolved('lsp', blockers)     # BUG-311: keep the blocker
                    break
                new = _apply_once_hooked(agent, root, cfg, task, fixed, backup_dir)
                if not any(r.ok for r in new):
                    _note_failed_apply_v2(new, round_)
                    unresolved('lsp', blockers)
                    break
                results = _svc._merge_repair_results(results, new)
                reply = (reply.rstrip() + "\n\n" + fixed)
                changed = _workspace_changed(root, results)
                continue

        # Headless DOM smoke gate (TECHNIQUES.md #45, opt-in): the static
        # gates above prove the contracts the browser enforces at LOAD;
        # this one proves the page actually MOUNTS. It runs the entry page
        # in headless Chromium and diffs the mounted surface against the
        # pre-edit snapshot, so a replaced entry module that silently stops
        # rendering (BUG-216) costs a micro-repair round here instead of
        # shipping an empty page. Behind verify_dom AND allow_shell.
        de = _svc._new_dom_errors(root, cfg, changed)
        if de:
            tests_ok = False
            _svc._note_repair_failure(pending_lesson, "dom", "\n".join(de),
                                 seen=lesson_kinds,
                                 recordable=round_ < max_rounds)
            print(f"  [dom gate: {len(de)} headless DOM error(s) -- "
                  f"tests/lint subprocess skipped until they are fixed]",
                  file=sys.stderr)
            workspace.log_event(
                root, "headless DOM gate rejected the patch; test/lint "
                      "subprocess skipped", "ERROR")
            events_mod.get(root, cfg).emit(
                "tests", ok=False, score=len(de), baseline=base_score,
                round=round_, dom=True, new=len(de), fixed=0,
                still_failing=0, pre_existing=len(base_failures),
                violations=[str(e)[:200] for e in de[:10]])
            if round_ >= max_rounds:
                unresolved('dom', de)
                break
            if not _gate_allows_repair_v2('dom', de, round_):
                unresolved('dom', de)
                break
            finding = verify_mod.Finding(
                "dom", "error", "",
                "after your edits the entry page fails the headless DOM "
                "smoke check (an uncaught page error, an asset/module that "
                "no longer loads, or UI that was mounted before the edit "
                "is now gone). No test or lint process was run. Fix these "
                "first:\n"
                + "\n".join(f"- {e}" for e in de[:20]))
            fixed = agent._repair_from_findings(task, reply, [finding],
                                                results)
            if not fixed:
                unresolved('dom', de)           # BUG-311: keep the blocker
                break
            new = _apply_once_hooked(agent, root, cfg, task, fixed, backup_dir)
            if not any(r.ok for r in new):
                _note_failed_apply_v2(new, round_)
                unresolved('dom', de)
                break
            results = _svc._merge_repair_results(results, new)
            reply = (reply.rstrip() + "\n\n" + fixed)
            changed = _workspace_changed(root, results)
            continue

        if pending_lesson:
            # Every gate this task tripped is green again (the deterministic
            # re-check above just passed): distill what the failure was into
            # the lesson ledger while the evidence is fresh. Test failures
            # are deferred until a green test run proves the fix.
            _svc._record_repair_lesson(root, cfg, pending_lesson,
                                  skip_kinds={"tests"})
        if not tests_wanted:
            # Every in-process gate is green; the test subprocess is not
            # configured to run (verify_tests/allow_shell off). Report
            # honestly that no tests executed rather than pretending the
            # green gates are tests.
            _svc._note_lesson_run(root, cfg, lesson_kinds, injected)
            _svc._note_tests_not_run(root, cfg, task)
            return results, reply, tests_ok, False
        if getattr(cfg, "shadow_tests", False):
            from .. import sandbox
            if not sandbox.shadow_network_isolation(cfg):
                _svc._shadow_unavailable(
                    root, cfg, changed, collect,
                    f"the `{sandbox.backend_name() or 'no'}` sandbox cannot "
                    "enforce network isolation on this platform")
                tests_ok = False
                break
            try:
                got = _svc._run_shadow_tests(root, idx, cfg, changed)
            except Exception as exc:
                _svc._shadow_unavailable(
                    root, cfg, changed, collect,
                    f"the isolated copy could not be built "
                    f"({type(exc).__name__}: {exc})")
                tests_ok = False
                break
        else:
            got = _svc._run_tests(idx, cfg, changed)
        if got is None:
            # Boundary open (tests_wanted), nothing to run: say so honestly.
            _svc._note_lesson_run(root, cfg, lesson_kinds, injected)
            _svc._note_tests_not_run(root, cfg, task, granted=True)
            return results, reply, tests_ok, False
        ok, out, desc = got
        last_out = out
        # WP-9801: a stochastic pytest exit-1 coverage-prose-only flake is not
        # a real test failure when the patch landed and the output carries no
        # genuine failure evidence (no traceback/assertion/FAILED node/infra).
        if not ok and guards_mod.is_coverage_prose_flake(out):
            patch_landed = bool(changed) or any(
                getattr(r, "ok", False) for r in (results or ()))
            if patch_landed:
                ok = True
                print("  [tests: coverage-prose exit-1 flake ignored -- the "
                      "patch landed and no test failure was reported]",
                      file=sys.stderr)
                workspace.log_event(
                    root, "coverage-prose exit-1 flake ignored: patch landed "
                          "and output had no test failure evidence", "WARN")
                try:
                    events_mod.get(root, cfg).emit(
                        "coverage_prose_flake_ignored", check=desc[:120])
                except Exception:
                    pass
        # WP-8104: an infrastructure stop (missing binary, timeout, runner
        # setup error) produced NO test verdict: it is not_run, never a
        # 'failed' test. The run stays red/unverified (tests_ok False), but
        # the status, events and findings say NOT RUN, and no repair round
        # is spent on it (triage routes infra away from model repair).
        infra_kind = ""
        if not ok:
            infra_kind = test_classify.classify_output_kind(
                out, has_node_failures=test_classify.has_test_node(
                    _svc.failure_identities(out)))
            if infra_kind:
                try:
                    cfg._tests_infra_kind = infra_kind
                except Exception:
                    pass
                workspace.log_event(
                    root, f"tests NOT RUN (infrastructure: {infra_kind}); "
                          "the runner stopped before any test verdict -- "
                          "the change stays unverified", "WARN")
                events_mod.get(root, cfg).emit(
                    "tests_not_run", named=desc[:120], reason=infra_kind)
        if not ok:
            _svc._note_repair_failure(pending_lesson, "tests", out,
                                 seen=lesson_kinds,
                                 recordable=round_ < max_rounds)
        elif pending_lesson:
            # fail -> pass, proven by this green run: distill what it was,
            # including any gate finding that preceded the passing tests
            _svc._record_repair_lesson(root, cfg, pending_lesson)
        tests_ok = ok
        score = 0 if ok else _svc._failure_score(out)
        current = _svc.failure_identities(out)
        diff = _svc.classify_failures(base_out, out)
        no_test_verdict = bool(test_classify.classify_output_kind(
            out, has_node_failures=test_classify.has_test_node(current)))
        detail = ""
        if not no_test_verdict and (
                diff.new or diff.fixed or diff.still_failing):
            detail = (f"; {len(diff.new)} new, {len(diff.fixed)} fixed, "
                      f"{len(diff.still_failing)} still failing")
        verdict_word = ("passed" if ok else
                        f"NOT RUN (infrastructure: {infra_kind})"
                        if infra_kind else "FAILED")
        print(f"  [tests: {verdict_word} -- {desc}{detail}]",
              file=sys.stderr)
        workspace.log_event(root, f"tests {'passed' if ok else 'failed'}: "
                                  f"{desc}", "INFO" if ok else "ERROR")
        events_mod.get(root, cfg).emit(
            "tests", ok=ok, score=0 if no_test_verdict else score,
            baseline=base_score, round=round_,
            new=0 if no_test_verdict else len(diff.new),
            fixed=0 if no_test_verdict else len(diff.fixed),
            still_failing=0 if no_test_verdict else len(diff.still_failing),
            pre_existing=0 if no_test_verdict else len(diff.pre_existing))
        if ok:
            break
        target_still_failing: list[FailureIdentity] = []
        if _v2_on():
            target_still_failing = [
                f for f in current.values()
                if f.test_id in base_failures
                and _is_target_test_failure(
                    f, root=root, idx=idx, task=task,
                    changed=changed, edit_files=edit_files, cfg=cfg,
                )
            ]
            target_ids = {f.test_id for f in target_still_failing}
            effective_baseline = (
                {k: v for k, v in base_failures.items() if k not in target_ids}
                if target_ids else base_failures
            )
            test_cls = _svc.classify_failure_v2(
                test_output=out,
                baseline_failures=effective_baseline,
                cfg=cfg,
            )
            _emit_v2_classification(test_cls, round_)
            if test_cls.failure_class == "environment_fault":
                if not getattr(cfg, "_tests_infra_kind", ""):
                    try:
                        cfg._tests_infra_kind = "infra"
                    except Exception:
                        pass
                workspace.log_event(
                    root,
                    f"failure_recovery_v2: environment_fault ({test_cls.bounded_action}): "
                    f"{test_cls.reason[:160]}",
                    "WARN",
                )
                unresolved_tests("error", diff, score, last_out)
                break
            if test_cls.failure_class == "pre_existing_failure":
                if tests_required:
                    # The task itself requires tests to pass; a baseline-red
                    # required suite is still an unsatisfied obligation.
                    workspace.log_event(
                        root,
                        "failure_recovery_v2: required tests still red "
                        f"({test_cls.reason[:120]}) -- baseline failure is "
                        "not an exemption",
                        "ERROR",
                    )
                    unresolved_tests("error", diff, score, last_out)
                    break
                preexisting_only = True
                workspace.log_event(
                    root,
                    f"failure_recovery_v2: pre_existing_failure ({test_cls.bounded_action}): "
                    f"{test_cls.reason[:160]}",
                    "INFO",
                )
                unresolved_tests("warn", diff, score, last_out)
                break
            if not should_attempt_repair(test_cls):
                if test_cls.failure_class == "model_limitation":
                    _svc._suggest_escalation(root, cfg, test_cls.reason[:200])
                unresolved_tests("error", diff, score, last_out)
                break
        # Only a failing test that a rerun showed to be a real, attributable
        # failure of this change reaches repair (WP-4105D). Flakes, infra and
        # anything unattributable stop here as unverified: the run stays red.
        triage = _svc._triage_red_run(root, cfg, idx, changed, out, base_out, desc,
                                 diff, current, reruns, quarantine, round_)
        real_failures = list(triage.real)
        if _v2_on() and target_still_failing and not triage.unverified and not infra_kind:
            seen_real = {f.test_id for f in real_failures}
            for tf in target_still_failing:
                if tf.test_id not in seen_real:
                    real_failures.append(tf)
                    seen_real.add(tf.test_id)
        repair_diff = FailureDiff(
            new=real_failures, fixed=list(diff.fixed),
            still_failing=list(diff.still_failing),
            pre_existing=list(diff.pre_existing))
        should_repair = bool(real_failures)
        last_worse = should_repair
        # Baseline-aware verdict (R2): with no in-run baseline to diff
        # against, the cross-run command history is the only baseline there
        # is. When it recorded this exact command failing before the run,
        # the failure pre-dates the edit -- do not spend a repair round on
        # it. An in-run baseline stays authoritative: classify_failures then
        # separates new from pre-existing identities precisely.
        if should_repair and not base_out \
                and not (_v2_on() and target_still_failing) \
                and testsel.PRE_EXISTING_LABEL in desc:
            should_repair = False
            print("  [tests: failure pre-dates this run (recorded command "
                  "history); not auto-repaired]", file=sys.stderr)
        if not should_repair:
            if tests_required and not ok and not triage.unverified:
                # The task/plan explicitly requires tests to pass, so a red
                # final suite cannot be dismissed as unrelated baseline rot.
                preexisting_only = False
                print("  [tests: required tests remain RED after this task; "
                      "a pre-existing baseline is not an exemption]",
                      file=sys.stderr)
                workspace.log_event(
                    root,
                    "required tests remain red after this task; baseline "
                    "failure is not an exemption",
                    "ERROR",
                )
                unresolved_tests("error", diff, score, last_out, triage)
                break
            preexisting_only = not ok and not triage.unverified
            if triage.unverified:
                print(f"  [tests: not repaired -- {triage.category}: "
                      f"{test_classify.format_reason(triage.category, triage.summary) or 'no attributable failure'}; the run "
                      "stays red and unverified]", file=sys.stderr)
            elif not ok and score > 0:
                # Honest exit: the suite is still red, but every remaining
                # failure predates this task. Say so instead of ending on a
                # silent FAILED line.
                print(f"  [tests: {score} failure(s) remain; the suite "
                      f"already had {base_score} before this task, so they "
                      "predate it and were not auto-repaired]", file=sys.stderr)
            unresolved_tests("error" if triage.unverified else "warn",
                             diff, score, last_out, triage)   # BUG-323
            break
        if round_ >= max_rounds:
            unresolved_tests("error", diff, score, last_out)  # BUG-323
            break
        packet = _svc.traceback_repair_packet(root, repair_diff, current=current)
        intro = (
            "after your edits these tests fail (they did not before):\n"
            if triage.real
            else "after your edits these target tests still fail:\n"
        )
        finding = verify_mod.Finding("tests", "error", "", intro + packet)
        fixed = agent._repair_from_findings(task, reply, [finding], results)
        if not fixed:
            unresolved_tests("error", diff, score, last_out)  # BUG-323
            break
        new = _apply_once_hooked(agent, root, cfg, task, fixed, backup_dir)
        if not any(r.ok for r in new):
            _note_failed_apply_v2(new, round_)
            unresolved_tests("error", diff, score, last_out)  # BUG-323
            break
        results = _svc._merge_repair_results(results, new)
        reply = (reply.rstrip() + "\n\n" + fixed)
        changed = _workspace_changed(root, results)
    if tests_ok is False and last_worse and last_out \
            and _SEMANTIC_FAILURE_RE.search(last_out):
        # The patch parses but does not WORK, and the repair rounds could not
        # mend it: a stronger model is the next rung, not a third local retry.
        _svc._suggest_escalation(
            root, cfg,
            "tests still fail with runtime/semantic errors (a TypeError, a "
            "failed assertion, or a loop that never ends) after the repair "
            "rounds; the edits apply but the code does not work")
    if tests_ok is True:
        # A green impacted-test run covering a clause that asks to run/confirm
        # tests (e.g. "Use run_test to run test_mathops.py and confirm it
        # passes") satisfies that clause. Without this the tracker kept the
        # verification clause outstanding forever and the two-phase close
        # reported `outstanding` even though the final files/tests were green.
        try:
            from .phases.verify import _credit_verification_clauses
            _credit_verification_clauses(
                root, task, getattr(agent, "requirements", None),
                tests_ok=True, check_cmd=desc, runner_output=last_out)
        except Exception:
            pass
    _svc._note_lesson_run(root, cfg, lesson_kinds, injected)
    # WP06 (R05): the ladder's closing status is grounded in the tracker's
    # accepted requirements and the verification verdict -- never in the
    # reply's own claim of completion. The per-attempt necessary-vs-no-op
    # distinction is emitted by repair_from_findings as `repair_status`.
    _emit_two_phase_close(root, cfg, agent, results, tests_ok, collect)
    return results, reply, tests_ok, preexisting_only

# ---------------------------------------------------------------------------
# WP06 (R05): two-phase result truth -- the completion/repair status of a
# two-phase run is derived from what actually landed (accepted effects) and
# what was actually verified (the tracker's accepted requirements and their
# verification verdict), never from a reply that merely claims the work is
# done. A repair attempt that produced nothing is judged against the same
# obligations: a NECESSARY repair that failed is a real failure; an
# UNNECESSARY no-op after completion is not -- the run stays complete.
# ---------------------------------------------------------------------------

TWO_PHASE_STATUS_COMPLETE = "complete"
TWO_PHASE_STATUS_VERIFICATION_FAILED = "verification_failed"
TWO_PHASE_STATUS_OUTSTANDING = "outstanding"
TWO_PHASE_STATUS_REPAIR_FAILED = "repair_failed"
TWO_PHASE_STATUS_NOOP_AFTER_COMPLETION = "no_op_after_completion"

TWO_PHASE_STATUSES = (
    TWO_PHASE_STATUS_COMPLETE,
    TWO_PHASE_STATUS_VERIFICATION_FAILED,
    TWO_PHASE_STATUS_OUTSTANDING,
    TWO_PHASE_STATUS_REPAIR_FAILED,
    TWO_PHASE_STATUS_NOOP_AFTER_COMPLETION,
)


def _external_effect_paths(external_effects) -> list[str]:
    """Normalise external-effect receipts to their intended target paths."""
    out: list[str] = []
    for item in external_effects or ():
        if isinstance(item, str):
            path = item
        elif isinstance(item, dict):
            path = (item.get("path") or item.get("resolved")
                    or item.get("target") or item.get("file") or "")
        else:
            path = (getattr(item, "path", "")
                    or getattr(item, "file", "") or "")
        path = str(path or "").strip()
        if path and path not in out:
            out.append(path)
    return out


def _accepted_effect_files(results, external_effects=()) -> list[str]:
    """The files an edit Result or external-effect receipt actually landed."""
    out: list[str] = []
    for r in results or ():
        if not getattr(r, "ok", False):
            continue
        rel = fileio_norm(getattr(r, "file", "") or "")
        if rel and rel not in out:
            out.append(rel)
    for path in _external_effect_paths(external_effects):
        if path not in out:
            out.append(path)
    return out


def _obligation_matches_external_effect(ob, external_paths: list[str]) -> bool:
    """Whether one outstanding obligation is scoped to an accepted external
    target (its named file token(s) all match an accepted external effect)."""
    if not external_paths:
        return False
    if isinstance(ob, dict):
        text = str(ob.get("text") or "")
    else:
        text = str(getattr(ob, "text", "") or ob)
    if not text:
        return False
    try:
        from .. import verify as verify_mod
        tokens = [fileio.normalise_rel(m.group(0))
                  for m in verify_mod._FILE_TOKEN_RE.finditer(text)]
        if not tokens:
            return False
        return all(
            any(verify_mod._same_file(tok, path) for path in external_paths)
            for tok in tokens)
    except Exception:
        return False


def two_phase_result_truth(*, tracker=None, results=(), obligations=None,
                           repair_attempted: bool = False,
                           repair_succeeded: bool = False,
                           tests_ok: bool | None = None,
                           error_findings=(),
                           external_effects=()) -> dict:
    """Ground one two-phase run's completion/repair status (WP06 / R05).

    Success is derived from what actually landed and what was actually
    verified: the tracker's outstanding obligations (every current-task
    requirement that has not reached its final verified state, plus any
    recorded prior-context obligation still open) and the verification
    verdict -- never from a reply that claims the work is done.

    A repair attempt that produced nothing is judged against those same
    obligations:

    - obligations outstanding -> the repair was NECESSARY and it FAILED
      (``repair_failed``, not ok);
    - nothing outstanding -> the attempt was an UNNECESSARY no-op after
      completion (``no_op_after_completion``, ok): the run stays complete
      and the failed attempt is not a task failure.

    ``obligations`` overrides the tracker's ``outstanding_obligations()``
    (e.g. a carried-over checkpoint list). ``tests_ok`` / ``error_findings``
    supply the verification dimension: ``None`` / empty means "no
    verification evidence either way", never "green". The returned dict is
    JSON-safe for the event stream."""
    if obligations is None:
        getter = getattr(tracker, "outstanding_obligations", None)
        outstanding = list(getter()) if callable(getter) else []
    else:
        outstanding = [o for o in (obligations or ()) if o]
    external_paths = _external_effect_paths(external_effects)
    if external_paths:
        outstanding = [
            ob for ob in outstanding
            if not _obligation_matches_external_effect(ob, external_paths)
        ]
    accepted = _accepted_effect_files(results, external_effects)
    error_messages = [
        str(getattr(f, "message", "") or f)
        for f in (error_findings or ())
        if getattr(f, "severity", "") == "error"]
    coverage_flake_errors = [
        m for m in error_messages if guards_mod.is_coverage_prose_flake(m)]
    real_error_messages = [
        m for m in error_messages if not guards_mod.is_coverage_prose_flake(m)]
    coverage_flake_ignored = False
    # WP-9801: a coverage-prose-only exit-1 report (or flake error finding) is
    # not a red verification verdict when the patch actually landed and no
    # genuine failure evidence remains. Genuine test failures stay red.
    if accepted and coverage_flake_errors and not real_error_messages:
        if tests_ok is False:
            tests_ok = True
            coverage_flake_ignored = True
        elif tests_ok is True:
            coverage_flake_ignored = True
    verification_red = (bool(tests_ok is False)
                        or bool(real_error_messages))
    necessary = bool(outstanding)
    rows: list[dict] = []
    for ob in outstanding:
        if isinstance(ob, dict):
            rows.append({
                "obligation_id": str(ob.get("obligation_id") or ""),
                "text": str(ob.get("text") or ""),
                "source": str(ob.get("source") or ""),
                "state": str(ob.get("state") or ""),
            })
        else:
            rows.append({"obligation_id": "", "text": str(ob),
                         "source": "", "state": ""})
    if repair_attempted and not repair_succeeded:
        if necessary:
            status = TWO_PHASE_STATUS_REPAIR_FAILED
            ok = False
            reason = (f"necessary repair failed: {len(outstanding)} "
                      "obligation(s) remain outstanding and the repair "
                      "attempt produced no accepted fix")
        else:
            status = TWO_PHASE_STATUS_NOOP_AFTER_COMPLETION
            ok = True
            reason = ("unnecessary no-op after completion: every obligation "
                      "is already accepted and verified; the failed attempt "
                      "changed nothing and the run stays complete")
    elif necessary:
        status = TWO_PHASE_STATUS_OUTSTANDING
        ok = False
        reason = (f"{len(outstanding)} obligation(s) not yet accepted and "
                  "verified")
    elif verification_red:
        status = TWO_PHASE_STATUS_VERIFICATION_FAILED
        ok = False
        reason = ("obligations accepted, but verification is red: success "
                  "requires accepted requirements AND verification")
    else:
        status = TWO_PHASE_STATUS_COMPLETE
        ok = True
        reason = ("success: every obligation accepted and verified, "
                  "verification not red")
    return {
        "status": status,
        "ok": ok,
        "necessary": necessary,
        "verification_red": verification_red,
        "accepted_effects": accepted,
        "external_effects": external_paths,
        "outstanding_count": len(outstanding),
        "outstanding_obligations": rows,
        "coverage_prose_flake_ignored": coverage_flake_ignored,
        "reason": reason,
    }


def _emit_repair_status(agent, truth: dict, *,
                        event: str = "repair_status") -> None:
    """Best-effort grounded-status event (WP06): telemetry must never sink a
    run, and an agent without an emit hook simply skips it."""
    emit = getattr(agent, "_emit", None)
    if not callable(emit):
        return
    try:
        emit(event, **truth)
    except Exception:
        pass


def _emit_two_phase_close(root, cfg, agent, results, tests_ok,
                          collect) -> None:
    """The two-phase ladder's closing status (WP06 / R05), grounded in the
    tracker's accepted requirements and the verification verdict -- never in
    the reply's own claim of completion. Best-effort: telemetry never sinks
    a run."""
    try:
        external_effects = []
        try:
            from ..tools import write as write_mod
            external_effects = write_mod._surviving_external_effects(
                cfg, root=root)
        except Exception:
            external_effects = []
        truth = two_phase_result_truth(
            tracker=getattr(agent, "requirements", None),
            results=results,
            tests_ok=tests_ok,
            error_findings=list(collect or ()),
            external_effects=external_effects,
        )
        events_mod.get(root, cfg).emit(
            "two_phase_status",
            status=truth["status"], ok=truth["ok"],
            necessary=truth["necessary"],
            verification_red=truth["verification_red"],
            accepted_effects=truth["accepted_effects"],
            external_effects=truth.get("external_effects", []),
            outstanding_count=truth["outstanding_count"],
            reason=truth["reason"])
    except Exception:
        pass


def _repair_truth(agent, results, *, repair_attempted: bool,
                  repair_succeeded: bool) -> dict:
    """The grounded status of one repair attempt against the run's tracker."""
    external_effects = []
    try:
        from ..tools import write as write_mod
        root = getattr(getattr(agent, "index", None), "root", None)
        external_effects = write_mod._surviving_external_effects(
            getattr(agent, "cfg", None), root=root)
    except Exception:
        external_effects = []
    return two_phase_result_truth(
        tracker=getattr(agent, "requirements", None),
        results=results, repair_attempted=repair_attempted,
        repair_succeeded=repair_succeeded,
        external_effects=external_effects)


def collapse_repair_turns(agent, messages: list[dict], prefix_index: int,
                           *, receipt: str = "",
                           clean_reply: str = "",
                           reason: str = "") -> int:
    """Pop failed drafts/diagnostics back to snapshot `prefix_index`.

    The snapshot is taken immediately before asking for a hunk or entering
    a repair loop. A successful repair leaves a clean state in the same
    list -- a compact receipt (incremental mode) or the accepted reply --
    so earlier cached bytes are reused instead of re-prefilling a broken
    draft. An exhausted repair never calls this helper, keeping its final
    failure visible to telemetry and shallow failure memory.

    `reason` names what was wrong with the drafts being dropped. A run
    that collapsed ten times in 137 seconds told its caller nothing: the
    event carried a message count, and the failed block text lived only
    in the transcript the collapse had just deleted. One line makes the
    churn readable afterwards."""
    if not bool(getattr(agent.cfg, "collapse_repair_turns", True)):
        return 0
    try:
        prefix_index = int(prefix_index)
    except (TypeError, ValueError):
        return 0
    if prefix_index < 0 or prefix_index > len(messages):
        return 0
    removed = len(messages) - prefix_index
    if removed <= 0:
        return 0
    del messages[prefix_index:]
    if receipt:
        messages.append({"role": "user", "content": receipt})
    elif clean_reply:
        messages.append({"role": "assistant", "content": clean_reply})
    agent._emit("repair_collapse", messages=removed, prefix=prefix_index,
               reason=(reason or "").replace("\n", " ")[:160])
    return removed

def repair_from_findings(agent, task: str, reply: str, errors,
                          results, findings=None, *, test_lock=True) -> str:
    """One re-ask that shows the model its own edits plus the check's
    findings; '' when it produced no usable blocks -- said out loud, so
    a give-up mid-repair never reads as a clean run. `findings` (all
    severities) additionally enables the implicit rehydration for fuzzy
    WARNINGS; `errors` alone still drives the repair. `test_lock` arms
    the repair test-lock (#46) on the corrected reply: post-edit gate
    repairs may not rewrite pre-existing tests; preflight (which repairs
    the task's own DRAFT, before any test ran) passes False."""
    from .. import verify as verify_mod
    if agent._task_budget_exceeded("gate repair"):
        # WP06 (R05): the budget skipped the repair; the status is still
        # grounded in the obligations that remain outstanding.
        _emit_repair_status(agent, _repair_truth(
            agent, results, repair_attempted=False, repair_succeeded=False))
        return ""

    v2_on = bool(getattr(getattr(agent, "cfg", None), "failure_recovery_v2", False))
    v2_note = ""
    if v2_on:
        cls = _svc.classify_failure_v2(
            findings=errors,
            edit_errors=(
                None
                if errors
                else [r for r in (results or ()) if not getattr(r, "ok", True)]
            ),
            cfg=agent.cfg,
        )
        attempt = should_attempt_repair(cls)
        if not attempt:
            # WP06 (R05): ground the fail-closed verdict FIRST -- the repair
            # status says whether a repair was even necessary -- so
            # failure_classified stays the last event of the verdict.
            _emit_repair_status(agent, _repair_truth(
                agent, results, repair_attempted=False,
                repair_succeeded=False))
        if hasattr(agent, "_emit"):
            try:
                agent._emit(
                    "failure_classified",
                    failure_class=cls.failure_class,
                    bounded_action=cls.bounded_action,
                    preserve_partial=cls.preserve_partial,
                    external_edits_safe=cls.external_edits_safe,
                    reason=str(cls.reason or "")[:160],
                )
            except Exception:
                pass
        if not attempt:
            print(
                f"  [repair: fail closed ({cls.failure_class} -> "
                f"{cls.bounded_action}); {cls.reason}]",
                file=sys.stderr,
            )
            return ""
        v2_note = bounded_recovery_note(cls)

    class _F:
        def __init__(agent, file):
            agent.file = file
            agent.message = "check failed"

    steer_notes = (agent._take_steering(phase="repair")
                   if hasattr(agent, "_take_steering") else [])
    if steer_notes:
        task = (f"{task or ''}\n\n" + "\n\n".join(
            f"[The USER says, mid-task: {note}  -- follow this over your "
            "earlier plan.]" for note in steer_notes))
    files = [fileio.normalise_rel(f.file) for f in errors if f.file]
    src = agent._repair_source([_F(f) for f in dict.fromkeys(files)],
                              "") if files else ""
    blocks = agent._failed_block_texts(
        reply, [_F(e.file) for e in parse_edits(reply)])
    client = agent._role_client("repair")
    system = agent._answer_sys(task)
    if any(getattr(f, "kind", "") == "tests" for f in errors):
        # The repair IS about failing tests; the value-bound rules ride
        # along even when the task text never says "test" ("fix the cart
        # total") -- the classic move there is weakening the red
        # assertion instead of fixing the code.
        rules = prompts_mod.test_rules(agent.cfg)
        if rules not in system:
            system += "\n\n" + rules
    for err in errors:
        agent._record_failed_hypothesis(
            getattr(err, "file", "") or getattr(err, "kind", "check"),
            getattr(err, "message", str(err)))
    ledger = agent._format_hypothesis_ledger()
    # Implicit rehydration: flagged regions the model WAS
    # shown get their fresh exact bytes appended at the TAIL of this
    # repair prompt, and the read ledger is credited -- the corrected
    # quote can then land without re-flagging as an unread edit.
    rehyd = agent._auto_rehydrate(findings if findings is not None
                                 else errors)
    msgs = [{"role": "system", "content": system},
            {"role": "user", "content":
                (f"SOURCE (current contents of the files involved)\n\n{src}\n\n"
                 if src else "")
                + f"TASK\n{task}\n\n"
                + f"YOUR PROPOSED EDIT BLOCKS:\n{blocks}\n\n"
                + "An automatic check of these edits found problems:\n"
                + verify_mod.render(errors) + "\n\n"
                + (f"{ledger}\n\n" if ledger else "")
                + "Output the COMPLETE corrected set of search/replace blocks "
                "for the whole task (not only the changed ones). Fix each "
                "problem, or -- if a problem means you are editing code you "
                "never read -- drop that edit and say what you could not "
                "verify. Copy SEARCH text exactly from the SOURCE above. "
                "Blocks only after a one-line explanation."
                + (_NEED_HINT if agent._rehydration_rounds_left() else "")
                + rehyd
                + v2_note}]
    # Snapshot P before the repair generation. A usable corrected reply
    # collapses any NEED/rehydration turns _chat_needs appended, leaving
    # one clean accepted reply; an exhausted repair keeps its failure.
    repair_prefix = len(msgs)
    try:
        new = agent._chat_needs(
            lambda m: agent._chat_at("temperature_repair", m, client=client,
                                    max_tokens=agent.cfg.max_tokens_answer,
                                    stream=False),
            msgs)
    except CancelledError:
        raise
    except LLMError as e:
        print("  [repair: re-ask failed (%s); failing checks remain]"
              % type(e).__name__, file=sys.stderr)
        # WP06 (R05): a re-ask that died is a FAILED attempt -- the status
        # says whether it was necessary (obligations outstanding) or an
        # unnecessary no-op after completion.
        _emit_repair_status(agent, _repair_truth(
            agent, results, repair_attempted=True, repair_succeeded=False))
        return ""
    if not parse_edits(new):
        print("  [repair: re-ask produced no usable fix; failing checks "
              "remain]", file=sys.stderr)
        _emit_repair_status(agent, _repair_truth(
            agent, results, repair_attempted=True, repair_succeeded=False))
        return ""
    agent._collapse_repair_turns(msgs, repair_prefix, clean_reply=new,
                                reason="repair accepted after "
                                       f"{len(msgs) - repair_prefix} "
                                       "diagnostic turn(s)")
    if test_lock:
        # The corrected reply is a gate REPAIR: lock pre-existing test
        # files against assertion-weakening (#46). One-shot -- the next
        # real _apply_once consumes it. Files the gate itself flagged as
        # broken are exempt: that is deterministic proof the file
        # contradicts the current code, not a red assertion to game.
        agent._arm_repair_test_lock(task, _svc._gate_flagged_files(errors))
    _emit_repair_status(agent, _repair_truth(
        agent, results, repair_attempted=True, repair_succeeded=True))
    return new

def arm_repair_test_lock(agent, task: str, exempt=()) -> None:
    """Arm the one-shot repair test-lock (TECHNIQUES.md #46): the next
    REAL apply of a repair reply vets writes to pre-existing test files.
    `exempt` names files the deterministic gate proved broken."""
    agent._repair_lock_task = task
    agent._repair_lock_exempt = {fileio.path_key(f) for f in exempt}

def filter_repair_test_edits(agent, edits: list, task: str):
    """(kept edits, refused Results) for a repair reply. A pre-existing
    test file is locked against assertion-weakening during gate repair
    (TECHNIQUES.md #46); the prose TEST_RULES alone did not stop small
    models from turning a red test green by deleting the assertion.
    Exempt: the task (or one of its edit requirements) explicitly asks
    for test changes; test files this task itself created; files a
    deterministic gate flagged as broken."""
    from .. import testlinks
    if prompts_mod.wants_test_changes(task):
        return edits, []
    from .. import verify as verify_mod
    tracker = getattr(agent, "requirements", None)
    if verify_mod.tracker_matches_task(tracker, task):
        if any(r.is_edit and prompts_mod.wants_test_changes(r.text)
               for r in tracker):
            return edits, []
    preexisting = getattr(agent.cfg, "_task_preexisting", None)
    root = getattr(getattr(agent, "index", None), "root", None)
    if preexisting is None:
        preexisting = {fileio.path_key(f, root=root)
                       for f in agent.index.files}
    kept, refused = [], []
    for e in edits:
        rel = fileio.normalise_rel(e.file)
        key = fileio.path_key(e.file, root=root)
        if not testlinks.classify(rel)[0] or key not in preexisting \
                or key in agent._repair_lock_exempt:
            kept.append(e)
            continue
        # WP-9801: the shared scoped test-tampering guard gives a deterministic
        # out_of_scope_test_edit refusal for unrequested edits to unrelated
        # test files, while the old lock phrasing stays as a fallback for the
        # remaining pre-existing test-file cases.
        guard_reason = guards_mod.test_tampering_guard(
            root, rel, task,
            allowed_files=getattr(agent.cfg, "_task_allowed_files", None))
        if guard_reason:
            msg = (
                f"{guard_reason} -- a pre-existing test file; fix the CODE "
                "the test exercises, not the test. Weakening or deleting "
                "an assertion to turn a red test green is not a fix. Change "
                "a test only when the task explicitly asks for test changes.")
        else:
            msg = (
                "refused: a repair may not change a pre-existing test file "
                "-- fix the CODE the test exercises, not the test. Weakening "
                "or deleting an assertion to turn a red test green is not a "
                "fix. Change a test only when the task explicitly asks for "
                "test changes.")
        refused.append(Result(False, e.file, msg))
    if refused:
        files = ", ".join(dict.fromkeys(r.file for r in refused))
        print(f"  [repair: refused {len(refused)} edit block(s) to "
               f"pre-existing test file(s) ({files}); the task does not "
               "ask for test changes]", file=sys.stderr)
    return kept, refused

def diagnostics_source(agent, found: dict) -> str:
    """Numbered source windows around each finding, read fresh from disk,
    so the fix prompt quotes the files as they are right now."""
    chunks = []
    for rel in sorted(found)[:6]:
        path = agent.index.root / rel
        try:
            text, _style = fileio.read(path, errors="strict")
        except (OSError, UnicodeDecodeError):
            continue
        lines = text.split("\n")
        spans: list[tuple[int, int]] = []
        for it in (found[rel] or [])[:12]:
            m = re.search(r":(\d+)(?::\d+)?[:\s]", it) \
                or re.search(r"line (\d+)", it)
            if not m:
                continue
            ln = int(m.group(1))
            if 1 <= ln <= len(lines):
                spans.append((max(0, ln - 5),
                              min(len(lines), ln + 4)))  # ±4, 0-based
        if not spans:
            spans = [(0, min(len(lines), 20))]
        shown: list[str] = []
        for s, e in _fold_spans(spans):
            shown.append(f"... lines {s + 1}-{e} ...")
            shown.extend(f"{i + 1:>5}| {lines[i]}" for i in range(s, e))
        chunks.append(f"FILE: {rel}\n" + "\n".join(shown))
    return "\n\n".join(chunks)[:8000] or "(source unavailable)"

def repair_source(agent, failures, prev_blocks: str = "") -> str:
    """Current source of the failed files, read fresh from disk: the lines
    around the fuzzy-located previous SEARCH text, else the file head up
    to max_read_lines, else what gather captured."""
    chunks = []
    seen: set[str] = set()
    unknown = False
    for r in failures:
        rel = fileio.normalise_rel(r.file or "")
        low = rel.lower()
        if not rel or rel == "(unknown file)":
            unknown = True
            continue
        if low in seen:
            continue
        seen.add(low)
        path = agent.index.root / rel
        text = None
        if path.is_file():
            try:
                text, _style = fileio.read(path, errors="strict")
            except (OSError, UnicodeDecodeError):
                text = None
        if text is None:
            # Not on disk: fall back to the gathered buffer.
            for item in (agent.gathered_source or "").split("\n\n"):
                m = re.match(r"--- \w+ (\S+)", item)
                g = fileio.path_key(m.group(1)) if m else ""
                if g and (g == low or g.endswith("/" + low) or
                          low.endswith("/" + g)):
                    chunks.append(item[:8000])
                    break
            continue
        lines = text.split("\n")
        start, end = 0, min(len(lines), int(getattr(agent.cfg, "max_read_lines", 400)))
        span = None
        closest = None
        for blk in prev_blocks.split("--- FILE:")[1:]:
            m = re.search(r"<<<<<<< SEARCH\n(.*?)\n=======", blk, re.DOTALL)
            if not m:
                continue
            needle = m.group(1)
            if rel.lower() not in blk.lower().split("<<<<<<<")[0]:
                continue
            span = locate(text, needle, agent.cfg)
            if span:
                break
            # C5-H6: remember the closest region for THIS file's failed SEARCH.
            if closest is None:
                win = _closest_window(
                    text, needle,
                    int(getattr(agent.cfg, "max_read_lines", 200) or 200) * 200)
                if win:
                    closest = win
        if span:
            hit_line = text.count("\n", 0, span.start)
            start = max(0, hit_line - 30)
            end = min(len(lines), hit_line + 60)
            end = max(end, min(start + 60, len(lines)))
        elif closest:
            # C5-H6: the SEARCH failed to match even fuzzily. Instead of the
            # file head (which may sit far from the edit), show the closest
            # region with surrounding context so a local model can re-anchor
            # on the real bytes, not re-guess from the top of the file.
            a, b, _ratio = closest       # 1-based inclusive lines
            start = max(0, a - 1 - 30)
            end = min(len(lines), b + 60)
            end = max(end, min(start + 90, len(lines)))
        numbered = "\n".join(f"{i:>5}| {lines[i]}"
                             for i in range(start, end))
        header = f"FILE: {rel} ({len(lines)} lines total; showing {start + 1}-{end})"
        chunks.append(header + "\n" + numbered[:8000])
    joined = "\n\n".join(chunks)
    if joined:
        return joined[:8000]
    gathered = str(getattr(agent, "gathered_source", "") or "").strip()
    if gathered:
        return ("SOURCE YOU ALREADY READ (use the exact FILE path shown in "
                "the source below; do not create a new file unless the task "
                "asks for one)\n\n" + gathered[:8000])
    if unknown:
        return ("(source unavailable -- the failed block had no valid "
                "`--- FILE: relative/path.py` header; re-emit the edit with "
                "the exact existing path from the project map and do not "
                "create a new file unless the task asks for one)")
    return "(source unavailable -- the failed files are new; " \
           "output the FULL intended file contents in one block)"


# ARCH-24: explicit LoopServices DI (replaces the scattered
# _loop_attr/_agent_attr sys.modules lookups).
_svc = LoopServices()
_svc.register("_classify_new_failures", _classify_new_failures)
_svc.register("_dom_wanted", _dom_wanted)
_svc.register("_emit_test_category", _emit_test_category)
_svc.register("_failure_score", _failure_score)
_svc.register("_frontend_enabled", _frontend_enabled)
_svc.register("_gate_flagged_files", _gate_flagged_files)
_svc.register("_injected_lessons", _injected_lessons)
_svc.register("_lang_gates_enabled", _lang_gates_enabled)
_svc.register("_merge_repair_results", _merge_repair_results)
_svc.register("_new_contract_errors", _new_contract_errors)
_svc.register("_new_dom_errors", _new_dom_errors)
_svc.register("_new_frontend_errors", _new_frontend_errors)
_svc.register("_new_lang_errors", _new_lang_errors)
_svc.register("_new_static_errors", _new_static_errors)
_svc.register("_note_lesson_run", _note_lesson_run)
_svc.register("_note_repair_failure", _note_repair_failure)
_svc.register("_note_tests_not_run", _note_tests_not_run)
_svc.register("_record_repair_lesson", _record_repair_lesson)
_svc.register("_restore_rejected_files", _restore_rejected_files)
_svc.register("_run_autofix_pass", _run_autofix_pass)
_svc.register("_run_shadow_tests", _run_shadow_tests)
_svc.register("_run_tests", _run_tests)
_svc.register("_shadow_unavailable", _shadow_unavailable)
_svc.register("_static_enabled", _static_enabled)
_svc.register("_suggest_escalation", _suggest_escalation)
_svc.register("_test_run_consent", _test_run_consent)
_svc.register("_triage_red_run", _triage_red_run)
_svc.register("classify_failure_v2", classify_failure_v2)
_svc.register("classify_failures", classify_failures)
_svc.register("distill_repair_lesson", distill_repair_lesson)
_svc.register("failure_identities", failure_identities)
_svc.register("traceback_repair_packet", traceback_repair_packet)
