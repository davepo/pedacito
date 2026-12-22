"""Mutating tools: write/append/chunking, move, delete, undo, codemod and
image generation, plus the snapshot and policy helpers they share.
"""

from __future__ import annotations

import ast
import difflib
import hashlib
import os
import re
import shutil
import sys
from pathlib import Path, PurePosixPath
from typing import Any

from .. import (fileio, safety, security)
from .. import edits as edits_mod

from ._common import (
    _as_int as _as_int,
    _as_text as _as_text,
    _pkg_call as _pkg_call,
    _rel_or_abs as _rel_or_abs,
    _root_rel as _root_rel,
)
from .schema import BINARY_ASSET_EXTS as BINARY_ASSET_EXTS


def _snapshot(index, cfg, rel: str, path: Path) -> str | None:
    """Byte-exact copy of `path` into the run's backup dir before a mutating
    action. Returns an error string if the copy failed; None on success or
    when backups are off. An existing copy is kept: the first one is the
    original that `pedacito restore` brings back."""
    if not getattr(cfg, "backup", False):
        return None
    bdir = getattr(cfg, "_backup_dir", None)
    try:
        if bdir is None:
            from .. import workspace
            bdir = workspace.new_backup_dir(index.root)
        fileio.backup_copy(path, Path(bdir) / rel)
        return None
    except OSError as e:
        return f"ERROR: could not back up {rel}: {e}"


def _note_created(index, cfg, rel: str) -> None:
    """Remember that this run creates `rel` (for `restore --delete-created`)."""
    if not getattr(cfg, "backup", False):
        return
    try:
        bdir = getattr(cfg, "_backup_dir", None)
        if bdir is None:
            from .. import workspace
            bdir = workspace.new_backup_dir(index.root)
        fileio.note_created(bdir, rel)
    except OSError:
        pass


def _note_mutation(cfg, *rels: str) -> None:
    """Record that a gather-phase action changed `rels` on disk. The task loop
    reads the ledger (cfg._task_mutations, reset per task) and runs post-edit
    verification (hooks, impacted tests, lint) even when the answer phase
    produces no edit blocks at all -- a worker that finishes the job with
    write/move/delete/rename actions used to land its changes with no
    verification of any kind."""
    if cfg is None or not rels:
        return
    seen = getattr(cfg, "_task_mutations", None)
    if seen is None:
        seen = []
        try:
            cfg._task_mutations = seen
        except AttributeError:
            return
    for rel in rels:
        if rel and rel not in seen:
            seen.append(rel)


def _normalised_append_content(content: str) -> str:
    text = str(content or "").replace("\r\n", "\n").replace("\r", "\n")
    if text and not text.endswith("\n"):
        text += "\n"
    return text


def _trimmed_content_lines(content: str) -> list[str]:
    lines = edits_mod._content_lines(content)
    while lines and not lines[0].strip():
        lines = lines[1:]
    while lines and not lines[-1].strip():
        lines = lines[:-1]
    return lines


def _append_receipt_key(rel: str, content: str) -> tuple[str, str]:
    norm = _normalised_append_content(content)
    return (fileio.path_key(rel),
            hashlib.sha256(norm.encode("utf-8")).hexdigest())


def _append_receipts(cfg) -> list:
    receipts = getattr(cfg, "_task_append_receipts", None)
    if receipts is None:
        receipts = []
        try:
            cfg._task_append_receipts = receipts
        except Exception:
            return []
    return receipts


def _note_append_applied(cfg, rel: str, content: str) -> None:
    """Record one successful task-scoped append for replay suppression."""
    if cfg is None or not rel:
        return
    key = _append_receipt_key(rel, content)
    receipts = _append_receipts(cfg)
    if key not in receipts:
        receipts.append(key)


def _content_present_anywhere(text: str, content: str) -> bool:
    want = _trimmed_content_lines(content)
    if not want:
        return False
    hay = edits_mod._content_lines(text)
    for i in range(len(hay) - len(want) + 1):
        if hay[i:i + len(want)] == want:
            return True
    return False


def _append_is_replay(cfg, rel: str, original: str, new_text: str) -> bool:
    """True when this append operation already landed and must not be replayed.

    Covers both a repeated operation in the same task (tracked receipt while
    its content is still in the file) and the same content already sitting at
    the file tail (e.g. a retry after the task ledger was reset). Distinct
    append content never matches either check and is still appended.
    """
    if edits_mod.duplicate_tail_refusal(rel, original, new_text) is not None:
        return True
    if cfg is None:
        return False
    key = _append_receipt_key(rel, new_text)
    if key in _append_receipts(cfg) \
            and _content_present_anywhere(original, new_text):
        return True
    return False


def _append_replay_message(rel: str, original: str) -> str:
    n = len((original or "").splitlines())
    return (f"ALREADY APPENDED to {rel}: this exact content is already present "
            f"in the file (now {n} lines total); skipped the duplicate append.\n"
            "[No change was made -- the same append already landed this task.]")


def _note_refusal(cfg, *rels: str) -> None:
    """Record that a gather-phase mutation of `rels` was refused by a
    protected-path, sensitive-path or policy guard. The task loop reads the
    ledger (cfg._task_refusals, reset per attempt): a refused write must not
    leave the task reported as a clean success."""
    if cfg is None or not rels:
        return
    seen = getattr(cfg, "_task_refusals", None)
    if seen is None:
        seen = []
        try:
            cfg._task_refusals = seen
        except AttributeError:
            return
    for rel in rels:
        if rel and rel not in seen:
            seen.append(rel)


def _note_external_effect(cfg, *,
                          target: str = "",
                          resolved: Path | str = "",
                          operation: str = "write",
                          content: str = "",
                          sha256: str = "",
                          existed: bool = False,
                          backup_id: str = "") -> dict | None:
    """Record a task-scoped receipt for an APPROVED external write.

    The workspace mutation ledger (`_task_mutations`) stores project-relative
    paths, so external targets must stay out of it: adding one would feed an
    absolute host path into changed-file collection, linting and repository
    diff operations.  This separate ledger records the successful commit with
    the intended target, the verified resulting content/digest and the task
    identity so execute_step can settle obligations from effects that
    actually landed (and still survive on disk)."""
    if cfg is None:
        return None
    path = str(resolved or target or "").strip()
    if not path or not sha256:
        return None
    seen = getattr(cfg, "_task_external_effects", None)
    if seen is None:
        seen = []
        try:
            cfg._task_external_effects = seen
        except AttributeError:
            return None
    try:
        from ..loop.types import task_context
        ctx = task_context(cfg)
        task_id = str(getattr(ctx, "task_id", "") or "")
        root_task_id = str(getattr(ctx, "root_task_id", "") or "")
        attempt_id = int(getattr(ctx, "attempt_id", 1) or 1)
    except Exception:
        task_id = str(getattr(cfg, "_task_id", "") or "")
        root_task_id = str(getattr(cfg, "_root_task_id", "") or "")
        attempt_id = int(getattr(cfg, "_attempt_id", 1) or 1)
    receipt = {
        "ok": True,
        "status": "accepted",
        "kind": "external_write",
        "target": str(target or path),
        "path": path,
        "resolved": path,
        "operation": str(operation or "write"),
        "existed": bool(existed),
        "content": str(content or ""),
        "after": str(content or ""),
        "sha256": str(sha256),
        "after_sha": str(sha256),
        "size": len(str(content or "").encode("utf-8")),
        "verified": True,
        "backup_id": str(backup_id or ""),
        "task_id": task_id,
        "root_task_id": root_task_id,
        "attempt_id": attempt_id,
    }
    seen.append(receipt)
    return receipt


def _external_effect_survives(effect) -> bool:
    """True when an external-effect receipt still matches disk content.

    A write is only an accepted effect while the target still carries the
    exact resulting content that was verified after the commit.  A later
    overwrite, deletion or failed write leaves the receipt stale and it must
    not settle a task obligation."""
    if not isinstance(effect, dict):
        return False
    path = str(effect.get("path") or effect.get("resolved")
               or effect.get("target") or "").strip()
    expected = str(effect.get("sha256") or effect.get("after_sha") or "")
    if not path or not expected:
        return False
    try:
        p = Path(path)
        if not p.is_file():
            return False
        return hashlib.sha256(p.read_bytes()).hexdigest() == expected
    except OSError:
        return False


def _surviving_external_effects(cfg, root=None) -> list[dict]:
    """The task's external-effect receipts whose target content still matches.

    Returns one latest surviving receipt per resolved target in ledger order,
    so callers can use them for obligation settlement and truthful events.
    `root`, when given, restricts results to targets outside that workspace."""
    ledger = list(getattr(cfg, "_task_external_effects", None) or ())
    latest: dict[str, dict] = {}
    order: list[str] = []
    root_resolved = None
    if root is not None:
        try:
            root_resolved = Path(root).resolve()
        except (OSError, TypeError, ValueError):
            root_resolved = None
    for effect in ledger:
        if not _external_effect_survives(effect):
            continue
        path = str(effect.get("path") or effect.get("resolved")
                   or effect.get("target") or "").strip()
        if not path:
            continue
        if root_resolved is not None:
            try:
                Path(path).resolve().relative_to(root_resolved)
                continue
            except (OSError, ValueError):
                pass
        key = fileio.path_key(path)
        if key not in latest:
            order.append(key)
        latest[key] = effect
    return [dict(latest[k]) for k in order]


def _parse_error(path: Path, text: str) -> str:
    """'' when `text` parses as this file's language (or the language is
    unknown), else a short description of the syntax error."""
    suffix = path.suffix.lower()
    if suffix == ".py":
        try:
            ast.parse(text)
        except SyntaxError as e:
            return f"a syntax error at line {e.lineno}: {e.msg}"
        except ValueError:
            return ""
        return ""
    try:
        from ..chunker_ts import LANG_BY_EXT, TS_AVAILABLE, has_syntax_error
        if suffix in LANG_BY_EXT and TS_AVAILABLE:
            bad, lineno = has_syntax_error(text, LANG_BY_EXT[suffix])
            if bad:
                return f"a syntax error near line {lineno}"
    except Exception:
        return ""
    return ""


def _syntax_note(path: Path, text: str) -> str:
    """Advisory parse check on freshly written content: '' when it parses (or
    the language is unknown), else a WARNING. It cannot refuse like the edit
    path: a chunked file is unparseable until its last `append`."""
    err = _parse_error(path, text)
    if not err:
        return ""
    return ("\n[WARNING: the file does not parse (" + err + "). Expected only "
            "if more `append` chunks are coming; otherwise fix it before "
            "`done` -- code that does not parse cannot run or be edited "
            "reliably.]")


def _protected_error(cfg, rel: str, verb: str) -> str:
    """ERROR observation when `rel` is a path the model may never write
    (.git/, .pedacito/, the plan file, protected_paths), else ''."""
    why = safety.is_protected(rel, cfg)
    if not why:
        return ""
    _note_refusal(cfg, rel)
    return f"ERROR: {verb} refused: {why}."


def _task_allowlist_error(index, cfg, rel: str, verb: str) -> str:
    """ERROR observation when the opt-in task write allowlist (cfg.auto_
    allowlist) refuses modifying an EXISTING file, else ''. A file is allowed
    when the task title names it or the gather phase read it (cfg._task_reads
    is the live read ledger); creating new files is always allowed."""
    if not getattr(cfg, "auto_allowlist", False):
        return ""
    reads = getattr(cfg, "_task_reads", None)
    if reads is None:
        return ""                  # no gather ever armed the ledger
    # WP-8103: a hard-deny path ("do not modify <path>") outranks the
    # allowlist: even a read/title-named file may not be written.
    deny = {fileio.path_key(p)
            for p in (getattr(cfg, "_task_deny", None) or ())}
    if fileio.path_key(rel) in deny:
        return (f"ERROR: {verb} of {rel} blocked: the task forbids modifying "
                "this file (\"do not modify\"). It may not be written even "
                "though it was read or named.")
    allowed = {fileio.path_key(p)
               for p in (getattr(cfg, "_task_allowlist", None) or ())}
    allowed |= {fileio.path_key(p) for p in reads}
    if fileio.path_key(rel) in allowed:
        return ""
    if not (Path(index.root).resolve() / rel).is_file():
        return ""                  # creation: always allowed
    return (f"ERROR: {verb} of {rel} blocked by the task write allowlist "
            "(auto_allowlist): this task never read the file and its title "
            "does not name it. `read` it first if the task really needs to "
            "change it; creating new files is always allowed.")


# Broker category for a taint-quarantined mutating capability (the policy
# capability taxonomy maps onto the broker's category labels for the prompt).
# Retained for `pedacito.tools` export compatibility; the live escalation now
# goes through `security.resolve_quarantine_ask` (WP-9001a).
_TAINT_CATEGORY = {
    "run": security.CAT_SHELL,
    "hook": security.CAT_SHELL,
    "mcp": security.CAT_MCP_TOOL,
    "network": security.CAT_WEB_ACCESS,
    "sensitive_write": security.CAT_SENSITIVE_FILE,
    "external_write": security.CAT_EXTERNAL_WRITE,
    "local_service": security.CAT_LOCAL_SERVICE,
}


def _policy_denied(cfg, capability: str, target: str, root=None) -> str:
    """The refusal text when the unified policy engine hard-denies this
    capability, or "" when it is allowed/asked (legacy flow) or inactive."""
    try:
        from .. import policy as policy_mod
        d = policy_mod.enforce(cfg, capability, target, root=root)
    except Exception as exc:
        # FAIL CLOSED: a policy evaluation error is a denial, never "".
        return (f"ERROR: denied by policy: policy evaluation error: {exc}")
    if d is not None and d.decision == "deny":
        if capability in ("write", "delete"):
            _note_refusal(cfg, target)
        return (f"ERROR: denied by policy ({d.matched_rule}): {d.reason}")
    if d is not None and d.decision == "ask" \
            and d.matched_rule == "taint:quarantined":
        # A quarantined turn may not auto-approve a mutating capability. Route
        # through the shared helper: prompt the live broker, else fail closed.
        refusal = security.resolve_quarantine_ask(d, capability, target)
        if refusal:
            return refusal if refusal.startswith("ERROR:") \
                else "ERROR: " + refusal
        return ""
    return ""


def _strip_leading_self_path(rel_path: str, content: str) -> str:
    """Drop line 1 when it is the file's own relative path (or basename) and
    the real file content begins on the next line (TUI-01).

    A model echoing a whole file often writes its own path first --
    ``package.json\n{...}``, ``index.html\n<!DOCTYPE ...``,
    ``src/main.js\nimport ...`` -- which corrupts the file (and, for a JS
    module, parses as a stray expression). Only an EXACT match is stripped
    (ignoring whitespace, backticks/quotes and a trailing colon), and only
    when the following line begins real file content, so a legitimate file
    that genuinely opens with its own name is left untouched."""
    text = str(content or "")
    if not text:
        return text
    nl = text.find("\n")
    if nl < 0:
        return text
    first = text[:nl].strip().strip("`'\"：:;").strip()
    if not first:
        return text
    rel = str(rel_path or "").replace("\\", "/").lstrip("./")
    base = PurePosixPath(rel).name if rel else ""
    if first != rel and first != base:
        return text
    rest = text[nl + 1:]
    body = rest.lstrip("\n")
    if not body:
        return text
    head = body.split("\n", 1)[0]
    if not _SELF_PATH_CONTENT_HEAD_RE.match(head):
        return text
    return rest


# The first non-empty line after a stripped self-path must look like file
# content -- a JSON/HTML/JS/Python/Go/Rust/Ruby/PHP... opening, or a comment
# -- so stripping never fires on a file that legitimately opens with its name.
_SELF_PATH_CONTENT_HEAD_RE = re.compile(
    r"(?i)^\s*(?:\{|\<|<!doctype\b|<\?|//|/\*|\#|@import\b|@media\b|"
    r"import\b|export\b|const\b|let\b|var\b|function\b|async\b|class\b|"
    r"def\b|package\b|from\b|use\b|fn\b|func\b|pub\b|mod\b|require\b|"
    r"module\.exports\b|'use strict'|\"use strict\"|set\b|return\b|if\b|"
    r"for\b|while\b|try\b|begin\b|#!)")


def trim_to_complete_lines(content: str) -> tuple[str, int]:
    """The complete-line prefix of `content` and how many lines it holds.

    A truncated write/append payload is salvaged at its last whole line so the
    first chunk is syntactically useful and a continuation `append` resumes on
    a line boundary (CLI-09 / TUI-04). Any text after the last newline is a
    partial line and is dropped; a prefix with no newline at all is treated as
    incomplete. Returns (prefix, nlines); an unusable prefix is ("", 0). The
    prefix ends with its newline so it can be written as a file and joined to a
    continuation suffix byte-for-byte."""
    text = str(content or "")
    if not text.strip():
        return "", 0
    nl = text.rfind("\n")
    if nl < 0:
        return "", 0
    text = text[:nl + 1]
    return text, text.count("\n")


def chunk_write_content(content: str, max_lines: int,
                        max_chars: int = 0) -> list[str]:
    """Split file text into deterministic write/append chunks.

    Line boundaries are preferred so every chunk stays syntactically useful;
    a chunk also breaks before the char budget would be exceeded. Empty
    trailing lines are preserved once, so concatenating the chunks reproduces
    the payload byte-for-byte (aside from the final newline tool_write adds)."""
    text = str(content or "")
    budget = max(1, int(max_lines or 1))
    char_budget = max(0, int(max_chars or 0))
    lines = text.splitlines(keepends=True)
    if not lines:
        return []
    chunks: list[str] = []
    cur: list[str] = []
    cur_lines = 0
    cur_chars = 0
    for line in lines:
        if cur and (cur_lines >= budget
                    or (char_budget and cur_chars + len(line) > char_budget
                        and cur_lines > 0)):
            chunks.append("".join(cur))
            cur, cur_lines, cur_chars = [], 0, 0
        cur.append(line)
        cur_lines += 1
        cur_chars += len(line)
    if cur:
        chunks.append("".join(cur))
    return chunks


def tool_write_chunked(index, cfg, file: str, content: str,
                       append: bool = False) -> str:
    """Apply an oversized write/append payload as deterministic chunks.

    This replaces the old hard refusal: a model that composed a complete file
    should not lose the work (or be told to minify it) because one step's
    budget is smaller than the file. The first chunk uses the requested verb
    (replace for ``write``, append for ``append``) and every later chunk is an
    append. Chunk failures are reported with the lines already written."""
    budget = max(1, _as_int(getattr(cfg, "max_write_lines", 0), 0))
    max_chars = max(1, _as_int(getattr(cfg, "max_write_chars", 200_000),
                               200_000))
    if len(content) > max_chars:
        return (f"ERROR: this payload is {len(content):,} chars, over the "
                f"{max_chars:,}-char file limit (max_write_chars). Split the "
                "file into smaller files or raise max_write_chars; do not "
                "minify the code.")
    rel_for_receipt = None
    if append and not _is_external_write_candidate(file):
        try:
            rel_for_receipt = _root_rel(index, file)
            if rel_for_receipt:
                root = Path(index.root).resolve()
                p = (root / rel_for_receipt).resolve()
                p.relative_to(root)
                if p.is_file():
                    original, _sty = fileio.read(p, errors="strict")
                    full = _normalised_append_content(content)
                    if _append_is_replay(cfg, rel_for_receipt, original, full):
                        return _append_replay_message(rel_for_receipt, original)
        except Exception:
            pass
    # Reserve a little room for the existing file when appending.
    chunks = chunk_write_content(content, budget, max_chars)
    if len(chunks) <= 1:
        return tool_write(index, cfg, file, content, append=append)
    verb = "append" if append else "write"
    done = 0
    note = ""
    for i, chunk in enumerate(chunks):
        use_append = append or i > 0
        note = tool_write(index, cfg, file, chunk, append=use_append,
                          chunked=True)
        if note.startswith("ERROR"):
            return (f"{note}\n[Chunked {verb}: {done}/{len(chunks)} chunk(s) "
                    f"landed before the failure. Fix the error, then continue "
                    f"with `append` -- do not re-write the whole file.]")
        done += 1
    if append and rel_for_receipt:
        _note_append_applied(cfg, rel_for_receipt,
                             _normalised_append_content(content))
    return (note + f"\n[Chunked {verb}: applied {len(chunks)} chunks of at "
                   f"most {budget} line(s)/{max_chars:,} chars each. Never "
                   "minify code to fit a budget.]")


# --- external file writes (CAT_EXTERNAL_WRITE, WP-8501) ----------------------

def _is_external_write_candidate(target: str) -> bool:
    """True when `target` is an explicit external path -- an absolute path or
    one carrying a `..` component -- which is the only spelling that routes to
    the external-write authorization path (mirrors `_is_external_read_candidate`
    in navigation.py)."""
    raw = str(target or "").strip().strip("`\"'")
    if not raw:
        return False
    try:
        cand = Path(raw)
    except (TypeError, ValueError):
        return False
    return cand.is_absolute() or any(
        part == ".." for part in raw.replace("\\", "/").split("/"))


def _collect_approved_external_write_roots(index, cfg) -> tuple[Path, ...]:
    """Approved external write roots: `cfg.allowed_write_roots` plus the
    persisted Always-Allow roots for this project root. Empty entries, overly
    broad roots and host-denylisted paths are dropped; a non-absolute entry is
    anchored to the project root."""
    roots: list[Path] = []
    base = Path(index.root).resolve()
    for entry in (getattr(cfg, "allowed_write_roots", ()) or ()):
        text = str(entry or "").strip()
        if not text:
            continue
        try:
            p = Path(text).expanduser()
        except (TypeError, ValueError):
            continue
        # Reject a denylisted or overly broad raw spelling before resolving it:
        # on Windows `Path("/usr").resolve()` becomes `C:\usr`, which no longer
        # matches the POSIX `/usr` denylist entry, so the raw `/usr` must be
        # judged on every OS.
        if security.is_external_always_allow_blocked(text)[0]:
            continue
        if not p.is_absolute():
            p = base / p
        try:
            p = p.resolve()
        except OSError:
            continue
        if security.is_overly_broad_root(p) or security.is_host_denylisted(p)[0]:
            continue
        if p not in roots:
            roots.append(p)
    roots.extend(security.load_trusted_external_write_roots(index.root))
    return tuple(roots)


def _external_write_diff(before: str, after: str, label: str) -> str:
    """A unified before/after diff for an external write, scrubbed of secrets."""
    before_lines = (before or "").splitlines(keepends=True)
    after_lines = (after or "").splitlines(keepends=True)
    label = str(label or "").lstrip("/") or "file"
    try:
        diff = "".join(difflib.unified_diff(
            before_lines, after_lines, fromfile=f"a/{label}",
            tofile=f"b/{label}", n=3))
    except (TypeError, ValueError):
        diff = ""
    # Secrets must never leak into a diff preview, log or event payload.
    return security.scrub(diff or "")


def _external_write(index, cfg, file: str, content: str,
                    append: bool = False, verb: str = "write",
                    dry_run: bool = False) -> str:
    """Authorize and perform a write to a path OUTSIDE the project root.

    Thin string wrapper over `_external_write_run` (returns the observation
    text). The strict flow (WP-8501): resolve via `resolve_external_write_path`
    (realpath + junction checks on target AND parent), refuse hard-blocked
    protected host paths outright BEFORE any prompt or grant, scan the proposed
    content with the union secret scrubber, compute a scrubbed before/after
    diff, authorize (approved root / session grant / diff-gated broker
    approval), then capture a preimage backup and write atomically. External
    files are never added to the index.
    """
    return _external_write_run(index, cfg, file, content, append=append,
                               verb=verb, dry_run=dry_run)["message"]


def _external_write_run(index, cfg, file: str, content: str,
                        append: bool = False, verb: str = "write",
                        dry_run: bool = False) -> dict:
    """The full CAT_EXTERNAL_WRITE pipeline, returning a Result-shaped dict.

    Returns ``{ok, message, diff, before, after, sha}`` so the `write` tool
    (via `_external_write`) and the edit path (via `apply_external_edit`)
    share one implementation. ``dry_run=True`` performs every validation
    (resolve, host denylist, secret scan, scrubbed diff, taint) but NEVER
    prompts the broker and NEVER writes -- the "would write" message carries
    the computed diff for a preflight/preview (BUG-015).
    """
    from .. import taint as taint_mod

    def _result(ok: bool, message: str, before: str = "", after: str = "",
                diff: str = "") -> dict:
        sha = hashlib.sha256(before.encode("utf-8")).hexdigest() \
            if before else ""
        return {"ok": ok, "message": message, "diff": diff,
                "before": before, "after": after, "sha": sha}

    raw = str(file or "").strip().strip("`\"'")
    if not raw:
        return _result(False, f"ERROR: {verb} needs a `file` path.")
    denial = security.permission_denial_for(
        cfg, action=verb, target=raw, root=index.root)
    if denial:
        _note_refusal(cfg, raw)
        return _result(False, denial)
    if not isinstance(content, str):
        return _result(False, (f"ERROR: {verb} needs `content` to be a string "
                               f"of file text, not "
                               f"{type(content).__name__}."))
    content = str(content)
    if not content.strip():
        if append:
            return _result(False, ("ERROR: append needs non-empty `content` "
                                   "(the next lines to add to the end of the "
                                   "file)."))
        return _result(False, ("ERROR: write needs non-empty `content` (the "
                               "complete new file text)."))

    # 0. Route through the unified PolicyEngine BEFORE any external write: a
    # `plan`/`read-only` permission mode, a `[paths].deny` rule, a persona
    # `denied_tools`, or an exhausted budget ledger must refuse the write here
    # (fail closed), never bypass the engine (ARCH-05).
    policy_err = _pkg_call("_policy_denied", cfg, "external_write", raw,
                           root=index.root)
    if policy_err:
        _note_refusal(cfg, raw)
        return _result(False, policy_err)

    # 1. Resolve strictly (realpath + junction checks on target and parents).
    approved = _collect_approved_external_write_roots(index, cfg)
    try:
        resolved, matched = security.resolve_external_write_path(
            index.root, raw, approved_roots=approved)
    except security.SecurityError as exc:
        _note_refusal(cfg, raw)
        return _result(False, f"ERROR: {exc}")

    # Central protected-host policy: decided BEFORE reading the preimage,
    # dry-run preview, interactive prompt, cached grant or Always-Allow. A
    # protected target (e.g. ~/.bashrc, shell startup profile, credential or
    # critical system path) is refused outright for every approval tier.
    protected_refusal = security.protected_host_write_refusal(
        resolved, raw, verb=verb)
    if protected_refusal:
        _note_refusal(cfg, raw)
        return _result(False, protected_refusal)

    if resolved.is_dir():
        return _result(False, f"ERROR: {raw} is a directory, not a file.")

    # Host denylist + always-allow block (defense in depth for the request
    # payload; protected targets already returned above).
    host_denied = security.protected_host_target(resolved)[0]
    always_blocked, always_reason = security.is_external_always_allow_blocked(
        resolved)

    # 2. Read existing content (for append, diff and preimage).
    existed = False
    original = ""
    try:
        if resolved.is_file() and not resolved.is_symlink() \
                and not security.is_junction_or_reparse(resolved):
            existed = True
            original = fileio.read_text(resolved)
    except (OSError, UnicodeDecodeError) as exc:
        return _result(False, f"ERROR: could not read {raw} before writing: {exc}")

    new_text = content.replace("\r\n", "\n").replace("\r", "\n")
    if append and existed:
        base = original
        if base and not base.endswith("\n"):
            base += "\n"
        text = base + new_text
    else:
        text = new_text
    if not text.endswith("\n"):
        text += "\n"

    # 3. Union secret scan on the proposed external write content BEFORE writing.
    scrubbed = security.scrub(new_text)
    if scrubbed != new_text:
        _note_refusal(cfg, raw)
        return _result(False, (f"ERROR: refusing external {verb} to {raw}: "
                               "the content contains a detected secret. "
                               "Redact it before writing; secrets are never "
                               "written outside the project or shown in a "
                               "diff."))

    # 4. Before/after unified diff (already scrubbed: no secret can leak).
    scrubbed_diff = _external_write_diff(original, text, raw)

    # 5. Taint gate: a quarantined turn never auto-approves via roots/grants.
    tainted = False
    taint_reason = ""
    try:
        tainted, taint_reason = taint_mod.quarantine_gate(
            "external_write", str(resolved))
    except Exception:
        tainted = False

    # 6. Dry run: every validation above ran; nothing is prompted or written.
    if dry_run:
        note = (f"would write external file {raw} "
                f"({len(text.splitlines())} line(s)) (dry run)")
        return _result(True, note, original, text, scrubbed_diff)

    # 7. Authorization (R-401). `allowed_write_roots` (and a persisted
    # Always-Allow root) never silently pre-approves a `CAT_EXTERNAL_WRITE` in
    # an unattended run, and never bypasses a live interactive broker:
    #   * protected host target: already refused outright above.
    #   * unattended (`/goal`, Campaign, headless/daemon/subagent, or
    #     `approval_policy == "never"`): REFUSE, even when `matched` is set.
    #   * interactive broker active (GUI/TUI/RPC/ACP): emit the diff-gated
    #     CAT_EXTERNAL_WRITE modal (exact target path + before/after diff).
    #   * plain CLI (no broker, not unattended): the documented pre-approval.
    broker_active = security.permission_broker_active()
    if security.is_external_write_unattended(cfg):
        _note_refusal(cfg, raw)
        return _result(False, (
            f"ERROR: refusing external {verb} to {raw}: this run is "
            "unattended (`/goal`, Campaign, or headless/non-interactive), so "
            "writing outside the project root is refused even when "
            "`allowed_write_roots` would match. Approve the write "
            "interactively instead."))

    if broker_active:
        # An interactive approval channel is live: always go through the
        # diff-gated broker (never auto-approve via `matched`). A broad or
        # denylisted parent is granted file-exact.
        grant_dir = resolved.parent
        if security.is_external_always_allow_blocked(grant_dir)[0]:
            grant_dir = resolved
        allowed, msg = security.request_permission(
            category=security.CAT_EXTERNAL_WRITE,
            action_summary=f"Approve external {verb} to `{raw}`",
            detail=f"{resolved}\n\n{scrubbed_diff}",
            risk_level="high",
            reason="writing outside the project root requires approval",
            key=str(grant_dir),
            project_root=str(index.root),
            diff_preview=scrubbed_diff,
            target_path=str(resolved),
            always_allow_blocked=always_blocked,
            always_allow_block_reason=always_reason)
        if not allowed:
            refusal = msg or security.EXTERNAL_WRITE_DENIED_MESSAGE
            security.record_permission_denial(
                cfg, action=verb, target=raw, root=index.root,
                category=security.CAT_EXTERNAL_WRITE, key=str(grant_dir),
                message=refusal)
            _note_refusal(cfg, raw)
            return _result(False, refusal)

        message = _perform_external_write(index, cfg, resolved, text, existed,
                                          raw, verb, append)
        return _result(not message.startswith("ERROR:"), message,
                       original, text, scrubbed_diff)

    # No broker and not unattended: the plain-CLI pre-approval path.
    if not tainted and not host_denied and matched is not None:
        message = _perform_external_write(
            index, cfg, resolved, text, existed, raw, verb, append)
        return _result(not message.startswith("ERROR:"), message,
                       original, text, scrubbed_diff)

    _note_refusal(cfg, raw)
    if tainted:
        return _result(False, ("ERROR: external write blocked: " +
                               taint_reason + " (headless: a quarantined "
                               "turn needs explicit human approval)"))
    return _result(False, security.EXTERNAL_WRITE_DENIED_MESSAGE)


def _perform_external_write(index, cfg, resolved: Path, text: str,
                            existed: bool, raw: str, verb: str,
                            append: bool) -> str:
    """Back up the preimage, then write atomically. Never touches the index.

    The preimage backup is a hard requirement, not a best-effort nicety: without
    it an external write has no `/undo` safety net, so a backup failure refuses
    the write outright instead of overwriting a host file with no recovery path
    (WP-8501)."""
    backup = None
    try:
        from .. import external_backups
        from .. import session_ctx as _session_ctx
        session_id = ""
        try:
            sess = _session_ctx.current_session()
            if sess is not None:
                session_id = sess.session_id
        except Exception:
            session_id = ""
        backup = external_backups.record_external_backup(
            index.root, resolved, session_id=session_id)
    except Exception as e:
        _note_refusal(cfg, raw)
        return f"ERROR: could not save preimage backup for {raw}: {e}"

    payload = text.encode("utf-8")
    try:
        resolved.parent.mkdir(parents=True, exist_ok=True)
        fileio.write_bytes(resolved, payload)
    except OSError as e:
        return f"ERROR: could not write {raw}: {e}"

    # Verify the committed bytes before recording an accepted-effect receipt:
    # only the exact resulting content that is actually on disk can settle a
    # task obligation or be reported as a successful external effect.
    try:
        actual = resolved.read_bytes()
    except OSError as e:
        _note_refusal(cfg, raw)
        return f"ERROR: could not verify external write {raw}: {e}"
    if actual != payload:
        _note_refusal(cfg, raw)
        return (f"ERROR: external write verification failed for {raw}: the "
                "file on disk does not match the approved content.")
    sha_after = hashlib.sha256(actual).hexdigest()

    if backup is not None:
        try:
            from .. import external_backups
            external_backups.finalize_external_backup(
                index.root, backup["backup_id"], sha256_after=sha_after)
        except Exception:
            pass

    _note_external_effect(
        cfg, target=raw, resolved=resolved, operation=verb,
        content=text, sha256=sha_after, existed=existed,
        backup_id=str((backup or {}).get("backup_id") or ""))

    n = len(text.splitlines())
    if append and existed:
        return (f"APPENDED to external file {raw} (now {n} lines total). "
                "[This external write was approved and applied directly; "
                "undo with `pedacito undo` if it was wrong.]")
    return (f"WROTE external file {raw} ({n} lines). "
            "[This external write was approved and applied directly; "
            "undo with `pedacito undo` if it was wrong.]")


def apply_external_edit(index, cfg, file: str, text: str, *,
                        dry_run: bool = False) -> dict:
    """Route a whole-file external edit through the CAT_EXTERNAL_WRITE pipeline.

    `text` is the complete proposed new content (a search/replace or a
    whole-file replacement already applied against the external file's current
    content by the caller). The pipeline re-reads the preimage, scans for
    secrets, computes a scrubbed diff, prompts the diff-gated broker (never in
    `dry_run`), records the preimage backup and writes atomically -- the exact
    same authorization + backup + atomic-write path as
    `tools.write._external_write` (WP-8521 BUG-015). Returns the same
    Result-shaped dict as `_external_write_run`.
    """
    return _external_write_run(index, cfg, file, text, append=False,
                               verb="write", dry_run=dry_run)


def tool_write(index, cfg, file: str, content: str,
               append: bool = False, chunked: bool = False) -> str:
    """Replace a whole file with `content` (or append it when `append` is
    true), backing the original up first. Gated by `allow_write` in dispatch.

    Refuses paths outside the project root, non-UTF-8 files and empty content;
    preserves the file's line-ending/BOM style; creates missing files. There
    is no review diff, so the observation points at `restore`. `append` makes
    chunked creation explicit: write the first <=max_write_lines lines, then
    append the next chunk, and so on."""
    verb = "append" if append else "write"
    if not _as_text(file).strip():
        return f"ERROR: {verb} needs a `file` path."
    # An explicit external absolute/`..` path that actually escapes the project
    # root is authorized (diff-gated) and written outside -- never indexed. An
    # absolute path that stays INSIDE the root keeps the normal in-root flow.
    if _is_external_write_candidate(file):
        try:
            security.resolve_safe_path(index.root, file)
        except security.SecurityError:
            return _external_write(index, cfg, file, content, append=append,
                                   verb=verb)
    rel = _root_rel(index, file)
    if rel is None:
        return f"ERROR: refusing to write outside the project root: {file}"
    denial = security.permission_denial_for(
        cfg, action=verb, target=rel, root=index.root)
    if denial:
        _note_refusal(cfg, rel)
        return denial
    if not isinstance(content, str):
        return (f"ERROR: {verb} needs `content` to be a string of file text, "
                f"not {type(content).__name__}.")
    # TUI-01: drop a leading self-path line (`package.json\n{...}`) so a whole
    # file write never records its own path as line 1 of the content.
    content = _strip_leading_self_path(rel, content)
    if not content.strip():
        if append:
            return ("ERROR: append needs non-empty `content` (the next lines to "
                    "add to the end of the file).")
        return ("ERROR: write needs non-empty `content` (the complete new file "
                "text). To change part of a file, use search/replace edit blocks "
                "in your answer instead.")
    # WP-8103: a text write/append can never produce a binary asset; refusing
    # here stops a 130-byte placeholder text file from masquerading as a PNG
    # (or a truncated script as a .wasm/.woff2) and later passing an
    # existence/content check.
    suffix = Path(rel).suffix.lower()
    if suffix in BINARY_ASSET_EXTS:
        return (f"ERROR: binary asset protected: cannot overwrite {rel} with "
                f"text. It is a binary {suffix} asset, which text "
                "`write`/`append`/`create` cannot produce. Use the "
                "binary-producing tool for this format (e.g. `generate_image` "
                "for images) instead of writing text into a binary path.")
    root = Path(index.root).resolve()
    path = (root / rel).resolve()
    try:
        path.relative_to(root)
    except ValueError:
        return f"ERROR: refusing to write outside the project root: {file}"
    protected_refusal = security.protected_host_write_refusal(
        path, rel, verb=verb)
    if protected_refusal:
        _note_refusal(cfg, rel)
        return protected_refusal
    if path.is_dir():
        return f"ERROR: {rel} is a directory, not a file."
    policy_err = _pkg_call("_policy_denied", cfg, "write", rel, root=index.root)
    if policy_err:
        return policy_err
    allowed, sensitive_error = security.check_sensitive_write(
        root, rel, action=verb, policy=getattr(cfg, "policy", None))
    if not allowed:
        _note_refusal(cfg, rel)
        return f"ERROR: {sensitive_error}"
    err = _protected_error(cfg, rel, verb) \
        or _task_allowlist_error(index, cfg, rel, verb) \
        or security.unexpected_creation_refusal(
            cfg, root, rel, verb=verb, exists=path.is_file())
    if err:
        if ("unexpected creation" in err.lower()
                or "target substitution" in err.lower()):
            _note_refusal(cfg, rel)
        return err

    existed = path.is_file()
    original = None
    style = None
    if existed:
        try:
            original, style = fileio.read(path, errors="strict")
        except UnicodeDecodeError:
            return (f"ERROR: {rel} is not valid UTF-8. Refusing to rewrite it "
                    "as UTF-8; edit it with another tool instead.")
        except OSError as e:
            return f"ERROR: could not read {rel} before writing: {e}"

    new_text = content.replace("\r\n", "\n").replace("\r", "\n")
    if not new_text.endswith("\n"):
        new_text += "\n"
    if append and existed and not chunked \
            and _append_is_replay(cfg, rel, original or "", new_text):
        return _append_replay_message(rel, original or "")
    if append and existed:
        base = original or ""
        if base and not base.endswith("\n"):
            base += "\n"
        text = base + new_text
    else:
        text = new_text
    max_chars = max(1, _as_int(getattr(cfg, "max_write_chars", 200_000),
                               200_000))
    if len(text) > max_chars:
        return (f"ERROR: the resulting file is {len(text):,} chars, over the "
                f"{max_chars:,} limit. Write a smaller file, or use edit "
                "blocks.")
    if existed and not append and original is not None and not chunked:
        # Partial-rewrite guard, shared with the edit path's empty-SEARCH
        # whole-file replacement (edits.fragment_refusal): a `write` step can
        # only carry what the model actually composed; overwriting an existing
        # file from a partial read (or from a fragment it stitched together)
        # erases every line outside that fragment -- silently, since the
        # result is still valid text. Refused shapes: tiny fragments, window
        # re-quotes, and lost head/tail fragments; genuine rewrites and small
        # shrinks stay allowed.
        refusal = edits_mod.fragment_refusal(
            rel, original, new_text,
            task=str(getattr(cfg, "_task_text", "") or ""))
        if refusal:
            return refusal
        # Syntax gate: refusing here is the write-action equivalent of the
        # edit path's "edit produced a syntax error; not written". A file
        # that parses now must not be replaced by text that does not; a
        # recovery write over an already-broken file is still allowed (the
        # warning below tells the model to finish it).
        if not _parse_error(path, original):
            syntax_err = _parse_error(path, text)
            if syntax_err:
                return (f"ERROR: refusing to overwrite {rel}: the new content "
                        f"has {syntax_err} while the file parses now. Fix the "
                        "syntax, or use targeted search/replace edit blocks; "
                        "the file was left untouched.")

    if existed:
        err = _pkg_call("_snapshot", index, cfg, rel, path)
        if err:
            return err
    else:
        _note_created(index, cfg, rel)

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fileio.write(path, text, style or fileio.TextStyle())
    except OSError as e:
        return f"ERROR: could not write {rel}: {e}"

    # Refresh the index so line ranges describe the bytes now on disk.
    try:
        from .. import index as index_mod
        fresh = index_mod.reindex_file(index, rel, cfg, save=False)
        index.__dict__.update(fresh.__dict__)
    except Exception as e:
        print(f"  [write] index refresh failed for {rel}: {e}", file=sys.stderr)

    _note_mutation(cfg, rel)
    if append and not chunked:
        _note_append_applied(cfg, rel, new_text)

    n = len(text.splitlines())
    syntax = _syntax_note(path, text)
    if append:
        added = len(new_text.splitlines())
        note = (f"APPENDED {added} line(s) to {rel} (now {n} lines total)."
                if existed else f"CREATED {rel} ({n} lines).")
        return (note + "\n[This change was applied directly, without a review "
                "page. Undo with `pedacito restore` if it was wrong. If the "
                "file is not complete yet, `append` the next chunk now; choose "
                "`done` only once every part of the task is written.]"
                + syntax)

    note = (f"WROTE {rel} ({n} lines), replacing {len(original.splitlines())} "
            f"previous line(s)." if existed else f"CREATED {rel} ({n} lines).")
    budget = max(1, _as_int(getattr(cfg, "max_write_lines", 0), 0))
    if budget and n > budget:
        return (note + f"\n[This file has {n} lines; the per-step write budget "
                f"is {budget} lines ({max_chars:,} chars). The payload landed "
                "as harness-side chunks -- do NOT re-write or minify it. If "
                "the file is still incomplete, `append` the next chunk.]"
                + "\n[This overwrite was applied directly, without a review "
                "page. Undo with `pedacito restore` if it was wrong.]"
                + syntax)
    return (note + "\n[This overwrite was applied directly, without a review "
            "page. Undo with `pedacito restore` if it was wrong. Now choose "
            "`done` and summarise what you wrote.]"
            + syntax)


def tool_move(index, cfg, file: str, to: str) -> str:
    """Rename/move one file, refusing to overwrite an existing destination.
    Gated by `allow_write`."""
    src_name = _as_text(file).strip()
    dst_name = _as_text(to).strip()
    if not src_name:
        return "ERROR: move needs `file` (the old path)."
    if not dst_name:
        return "ERROR: move needs `to` (the new path)."
    src_rel = index.resolve_file(src_name) or _root_rel(index, src_name)
    dst_rel = _root_rel(index, dst_name)
    if src_rel is None or dst_rel is None:
        return f"ERROR: refusing to move outside the project root: {file} -> {to}"
    for rel in (src_rel, dst_rel):
        denial = security.permission_denial_for(
            cfg, action="move", target=rel, root=index.root)
        if denial:
            _note_refusal(cfg, rel)
            return denial
    root = Path(index.root).resolve()
    src = (root / src_rel).resolve()
    dst = (root / dst_rel).resolve()
    try:
        src.relative_to(root)
        dst.relative_to(root)
    except ValueError:
        return f"ERROR: refusing to move outside the project root: {file} -> {to}"
    for label, target in ((src_rel, src), (dst_rel, dst)):
        protected_refusal = security.protected_host_write_refusal(
            target, label, verb="move")
        if protected_refusal:
            _note_refusal(cfg, label)
            return protected_refusal
    if not src.is_file():
        return f"ERROR: {src_rel} is not an existing file."
    policy_err = _pkg_call("_policy_denied", cfg, "write", src_rel, root=index.root) \
        or _pkg_call("_policy_denied", cfg, "write", dst_rel, root=index.root)
    if policy_err:
        return policy_err
    policy = getattr(cfg, "policy", None)
    for label in (src_rel, dst_rel):
        allowed, sensitive_error = security.check_sensitive_write(
            root, label, action="move", policy=policy)
        if not allowed:
            return f"ERROR: {sensitive_error}"
    err = _protected_error(cfg, src_rel, "move") \
        or _protected_error(cfg, dst_rel, "move") \
        or _task_allowlist_error(index, cfg, src_rel, "move")
    if err:
        return err
    case_only = False
    if dst.exists():
        try:
            same_file = os.path.samefile(src, dst)
        except OSError:
            same_file = False
        if not same_file or fileio.path_key(src_rel) != fileio.path_key(dst_rel):
            return (f"ERROR: destination already exists: {dst_rel}. Choose "
                    f"another path or read it first.")
        # A case-only rename (notes.md -> NOTES.md) looks like an existing
        # destination on case-insensitive filesystems. Resolving the path
        # folds it back onto the source name (Windows always, macOS often),
        # so rebuild it from the requested spelling before touching disk.
        requested = Path(fileio.normalise_rel(dst_name))
        if not requested.is_absolute():
            requested = root / requested
        try:
            requested = Path(os.path.normpath(str(requested)))
            dst_rel = requested.relative_to(root).as_posix()
        except ValueError:                    # pragma: no cover
            requested = dst
        dst = requested
        case_only = src_rel != dst_rel
        if not case_only:
            return (f"ERROR: destination already exists: {dst_rel}. Choose "
                    f"another path or read it first.")
    try:
        original = fileio.read_text(src)      # only for the line count
    except OSError as e:
        return f"ERROR: could not read {src_rel}: {e}"
    err = _pkg_call("_snapshot", index, cfg, src_rel, src)
    if err:
        return err
    if not dst.exists():
        _note_created(index, cfg, _rel_or_abs(Path(index.root).resolve(), dst))
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        if case_only:
            # Renaming directly between names that differ only in case is a
            # no-op (or a failure) on a case-insensitive filesystem; go via a
            # temporary name so the spelling actually changes.
            tmp = dst.with_name(dst.name + ".pedacito-move-tmp")
            n = 0
            while tmp.exists():
                n += 1
                tmp = dst.with_name(f"{dst.name}.pedacito-move-tmp{n}")
            os.rename(src, tmp)
            try:
                os.rename(tmp, dst)
            except OSError:
                try:
                    os.rename(tmp, src)
                except OSError:
                    pass
                raise
        else:
            shutil.move(str(src), str(dst))
    except OSError as e:
        return f"ERROR: could not move {src_rel} -> {dst_rel}: {e}"

    summary = index.file_summaries.get(src_rel)
    index.forget(src_rel)
    if summary:
        index.file_summaries[dst_rel] = summary
    try:
        from .. import index as index_mod
        fresh = index_mod.reindex_file(index, dst_rel, cfg, save=False)
        index.__dict__.update(fresh.__dict__)
    except Exception as e:
        print(f"  [move] index refresh failed for {dst_rel}: {e}", file=sys.stderr)

    _note_mutation(cfg, src_rel, dst_rel)
    n = len(original.splitlines())
    return (f"MOVED {src_rel} -> {dst_rel} ({n} lines). "
            "[This change was applied directly, without a review page. Undo "
            "with `pedacito restore` if it was wrong.]")


def tool_delete(index, cfg, file: str) -> str:
    """Delete one file, after snapshotting it when backups are on. Refuses
    directories and paths outside the root. Gated by `allow_write`."""
    name = _as_text(file).strip()
    if not name:
        return "ERROR: delete needs a `file` path."
    rel = index.resolve_file(name) or _root_rel(index, name)
    if rel is None:
        return f"ERROR: refusing to delete outside the project root: {file}"
    denial = security.permission_denial_for(
        cfg, action="delete", target=rel, root=index.root)
    if denial:
        _note_refusal(cfg, rel)
        return denial
    root = Path(index.root).resolve()
    path = (root / rel).resolve()
    try:
        path.relative_to(root)
    except ValueError:
        return f"ERROR: refusing to delete outside the project root: {file}"
    protected_refusal = security.protected_host_write_refusal(
        path, rel, verb="delete")
    if protected_refusal:
        _note_refusal(cfg, rel)
        return protected_refusal
    if not path.is_file():
        return f"ERROR: {rel} is not an existing file."
    policy_err = _pkg_call("_policy_denied", cfg, "delete", rel, root=index.root)
    if policy_err:
        return policy_err
    allowed, sensitive_error = security.check_sensitive_write(
        root, rel, action="delete", policy=getattr(cfg, "policy", None))
    if not allowed:
        return f"ERROR: {sensitive_error}"
    err = _protected_error(cfg, rel, "delete") \
        or _task_allowlist_error(index, cfg, rel, "delete")
    if err:
        return err
    try:
        original = fileio.read_text(path)     # only for the line count
    except OSError as e:
        return f"ERROR: could not read {rel}: {e}"
    err = _pkg_call("_snapshot", index, cfg, rel, path)
    if err:
        return err
    try:
        path.unlink()
    except OSError as e:
        return f"ERROR: could not delete {rel}: {e}"
    index.forget(rel)
    _note_mutation(cfg, rel)
    n = len(original.splitlines())
    undo = ("backed up; use `pedacito restore` to undo."
            if getattr(cfg, "backup", False) else
            "backups are OFF, so this cannot be undone.")
    return f"DELETED {rel} ({n} lines) -- {undo}"


def tool_undo(index, cfg, file: str = "") -> str:
    """Revert this task's own mutations from its backup snapshot.

    A gather-phase worker that notices its write/append/move/delete was a
    mistake has, until now, had exactly one recovery path: rewriting the
    file from memory -- which is how botched renames ended in half-remembered
    files. The task's backup dir already holds the pre-task bytes of every
    file it touched (the first copy `_snapshot` keeps), and the created
    manifest lists the files that did not exist before; together they are
    exactly the information an undo needs. Without `file` it reverts every
    mutation this task made (newest first); with `file` only that one.
    Gated by `allow_write` and `backup`."""
    if not getattr(cfg, "allow_write", False):
        return "ERROR: `undo` is disabled (config allow_write = false)."
    if not getattr(cfg, "backup", False):
        return ("ERROR: `undo` needs backups (config backup = false): there "
                "is no pre-task snapshot of this task's changes.")
    policy_err = _pkg_call("_policy_denied", cfg, "write", "", root=index.root)
    if policy_err:
        return policy_err
    muts = list(getattr(cfg, "_task_mutations", None) or ())
    if not muts:
        return "Nothing to undo: this task has not mutated any file yet."
    want = _as_text(file).strip()
    if want:
        key = fileio.path_key(_root_rel(index, want) or want)
        targets = [rel for rel in muts if fileio.path_key(rel) == key]
        if not targets:
            # The index may no longer resolve a name the task moved/deleted
            # away, so fall back to a basename match inside the ledger.
            base = PurePosixPath(want.replace("\\", "/")).name
            targets = [rel for rel in muts
                       if PurePosixPath(rel).name == base]
        if not targets:
            return (f"Nothing to undo for '{want}': not a file this task "
                    f"mutated. It mutated: {', '.join(muts)}.")
    else:
        targets = muts
    bdir = getattr(cfg, "_backup_dir", None)
    if bdir is None:
        from .. import workspace
        bdir = workspace.new_backup_dir(index.root)
    bdir = Path(bdir)
    try:
        created = set(fileio.created_manifest(bdir)
                      .read_text(encoding="utf-8").splitlines())
    except OSError:
        created = set()
    root = Path(index.root).resolve()
    restored: list[str] = []
    removed: list[str] = []
    notes: list[str] = []
    for rel in reversed(targets):
        err = _protected_error(cfg, rel, "undo")
        if err:
            notes.append(err)
            continue
        snap = bdir / rel
        dest = root / rel
        if snap.is_file():
            # Snapshot-first, not created-first: a file the task deleted and
            # then recreated has BOTH marks, and the honest undo restores the
            # original bytes rather than leaving the world without the file.
            try:
                fileio.backup_copy(snap, dest, keep_existing=False)
            except OSError as e:
                notes.append(f"ERROR: could not restore {rel}: {e}")
                continue
            # Refresh the index so line ranges describe the restored bytes.
            try:
                from .. import index as index_mod
                fresh = index_mod.reindex_file(index, rel, cfg, save=False)
                index.__dict__.update(fresh.__dict__)
            except Exception as e:
                print(f"  [undo] index refresh failed for {rel}: {e}",
                      file=sys.stderr)
            restored.append(rel)
        elif rel in created and dest.exists():
            try:
                dest.unlink()
            except OSError as e:
                notes.append(f"ERROR: could not remove {rel}: {e}")
                continue
            index.forget(rel)
            removed.append(rel)
        else:
            notes.append(f"{rel}: no snapshot and not a file this task "
                         "created -- left as-is.")
    out: list[str] = []
    if restored:
        out.append("UNDONE (pre-task contents restored): "
                   + ", ".join(restored))
    if removed:
        out.append("REMOVED (created by this task, did not exist before): "
                   + ", ".join(removed))
    out.extend(notes)
    return "\n".join(out) if out else "Nothing to undo."


def _codemod_catalog_text() -> str:
    """The bounded, deterministic recipe catalog shown by operation=list."""
    from .. import codemod as codemod_mod
    lines = [
        "CODEMOD RECIPES (deterministic; list/preview never write; apply "
        "needs allow_write and the write policy):",
    ]
    for recipe in codemod_mod.list_recipes():
        options = ", ".join(
            (o["name"] + "*") if o.get("required") else o["name"]
            for o in recipe.get("options") or ()) or "(none)"
        lines.append(
            f"- {recipe['id']} [{recipe['status']}]: {recipe['title']} -- "
            f"symbol: {recipe.get('symbol', 'ignored')}; options: {options}; "
            f"languages: {', '.join(recipe.get('languages') or ())}")
    lines.append(
        "Call codemod with operation=preview|apply, recipe=<id>, "
        "file=<project-relative path>, symbol=<recipe target>, and options="
        "<JSON object of string values>. * = required option.")
    text = "\n".join(lines)
    return text[:6000] + ("\n[catalog clipped]" if len(text) > 6000 else "")


def _codemod_observation(result, recipe: str, *, applied: bool) -> str:
    """One bounded observation for an agent codemod preview or apply."""
    if not result.ok:
        error = result.error or "codemod refused"
        if not error.lower().startswith("error:"):
            error = "ERROR: " + error
        return error
    if not result.changed:
        detail = "; ".join(result.warnings) or "the transformation produced no change"
        return (f"CODEMOD {'APPLIED' if applied else 'PREVIEW'} "
                f"`{recipe}`: NOTHING TO DO -- {detail}"
                + ("" if applied else " (nothing was written)"))
    head = (f"CODEMOD APPLIED `{recipe}`" if applied
            else f"CODEMOD PREVIEW `{recipe}` (nothing was written)")
    lines = [head + ": changed " + ", ".join(result.changed)]
    for rel in result.changed:
        diff = result.diffs.get(rel, "")
        if diff:
            lines.append(diff.rstrip("\n"))
    if result.warnings:
        lines.append("WARNINGS: " + "; ".join(result.warnings))
    if not applied:
        lines.append("(preview only: nothing was written)")
    text = "\n".join(lines)
    if len(text) > 6000:
        text = text[:6000] + "\n[...diff clipped]"
    return text


def tool_codemod(index, cfg, operation: str = "", recipe: str = "",
                 file: str = "", symbol: str = "", options: Any = "") -> str:
    """`codemod` action: list, preview or apply one deterministic recipe.

    `list` and `preview` are read-only; they never create a backup, index or
    checkpoint and never write a source file. `apply` requires allow_write and
    runs the same write gate as any other mutation -- policy, protected and
    sensitive paths, the task write allowlist, one atomic transaction and the
    task's mutation ledger -- so a denied call leaves every file untouched.
    Recipe ids and files are resolved by `pedacito.codemod` through
    `security.resolve_safe_path`, and the options object is parsed as data
    (JSON only); no subprocess or shell is involved.
    """
    from .. import codemod as codemod_mod

    op = str(operation or "").strip().lower() or "preview"
    if op not in ("list", "preview", "apply"):
        return ("ERROR: codemod operation must be list, preview or apply "
                f"(got {operation!r}); preview is the default.")
    if op == "list":
        return _codemod_catalog_text()

    recipe = str(recipe or "").strip()
    if not recipe:
        return ("ERROR: codemod needs a recipe id; call codemod with "
                "operation=list to see the catalog.")
    if not str(file or "").strip():
        return ("ERROR: codemod needs a project-relative `file` path for "
                "preview or apply.")
    try:
        parsed_options = codemod_mod.parse_options_json(options)
    except ValueError as exc:
        return f"ERROR: codemod options: {exc}"
    request = codemod_mod.CodemodRequest(
        recipe=recipe, file=str(file), symbol=str(symbol or ""),
        options=parsed_options)
    root = Path(getattr(index, "root", None)
                or getattr(cfg, "_root", None) or ".").resolve()

    if op == "preview":
        return _codemod_observation(
            codemod_mod.preview(root, request, index=index, cfg=cfg),
            recipe, applied=False)

    if not getattr(cfg, "allow_write", False):
        return ("ERROR: codemod apply needs allow_write = true. Preview the "
                "recipe first (operation=preview) and ask the user to enable "
                "writes; list and preview remain available.")

    # A codemod can touch several files (callers, importers, a moved file).
    # The callback below runs inside `codemod.apply` against the exact batch it
    # is about to commit, so every path is gated before the one atomic write
    # and a concurrent change cannot add an ungated file.
    def _write_gate(rel: str, _path: Path) -> str | None:
        denial = security.permission_denial_for(
            cfg, action="codemod", target=rel, root=root)
        if denial:
            _note_refusal(cfg, rel)
            return denial
        denial = _pkg_call("_policy_denied", cfg, "write", rel, root=root)
        if denial:
            return denial.removeprefix("ERROR: ")
        allowed, sensitive_error = security.check_sensitive_write(
            root, rel, action="codemod apply",
            policy=getattr(cfg, "policy", None))
        if not allowed:
            return "ERROR: " + sensitive_error
        refusal = _protected_error(cfg, rel, "codemod apply")
        if refusal:
            return refusal.removeprefix("ERROR: ")
        if index is not None:
            refusal = _task_allowlist_error(
                index, cfg, rel, "codemod apply")
            return refusal.removeprefix("ERROR: ") or None
        return None

    result = codemod_mod.apply(
        root, request, index=index, cfg=cfg, before_write=_write_gate)
    if result.ok and result.changed:
        _note_mutation(cfg, *result.changed)
        try:
            from .. import index as index_mod
            for rel in result.changed:
                if (root / rel).is_file():
                    index_mod.reindex_file(index, rel, cfg, save=False)
                else:
                    index.forget(rel)
        except Exception:
            pass                    # a stale index is not a failed apply
    return _codemod_observation(result, recipe, applied=True)


def tool_generate_image(index, cfg, prompt: str, file: str = "",
                        size: str = "") -> str:
    """`generate_image` action: draw one image and save it into the project.

    Gated by the human Permission Broker when `allow_image_gen` is off (an
    image profile must still be configured -- `schema_for` only offers the
    action then). The output path is validated inside the project root by
    `generate_image` (`security.resolve_safe_path`); the observation names the
    saved relative path, dimensions and byte size."""
    from .. import imagegen
    prompt = str(prompt or "").strip()
    if not prompt:
        return "ERROR: generate_image needs a prompt (what to draw)."
    if not getattr(cfg, "allow_image_gen", False):
        if not security.permission_broker_active():
            return ("ERROR: `generate_image` is disabled (config "
                    "allow_image_gen = false) and no permission broker is "
                    "listening. Configure an image profile and set "
                    "allow_image_gen = true, or run from the GUI to approve "
                    "each call.")
        allowed, msg = security.request_permission(
            category=security.CAT_IMAGE_GENERATION,
            action_summary=f"Generate an image: {prompt[:120]}",
            detail=f"prompt: {prompt}"[:4000],
            risk_level="medium",
            reason="allow_image_gen is off in the config",
            key=prompt[:120],
            setting_key="allow_image_gen")
        if not allowed:
            return msg
    root = Path(index.root).resolve()
    target_rel = fileio.normalise_rel(str(file or "")) \
        if str(file or "").strip() else ".pedacito/images/image"
    policy_err = _pkg_call("_policy_denied", cfg, "write", target_rel, root=index.root)
    if policy_err:
        return policy_err
    cancel_event = None
    try:
        from .. import session_ctx
        sess = session_ctx.current_session()
        if sess is not None:
            cancel_event = getattr(sess, "cancel_event", None)
    except Exception:
        cancel_event = None
    if cancel_event is None:
        cancel_event = getattr(cfg, "_cancel_event", None)
    try:
        result = imagegen.generate_image(
            cfg, prompt, output_path=(file or None), size=size, root=root,
            cancel_event=cancel_event)
    except imagegen.ImageGenError as exc:
        return f"ERROR: generate_image failed: {exc}"
    except security.SecurityError as exc:
        return f"ERROR: generate_image refused the output path: {exc}"
    summary = (f"Generated image saved to {result['rel_path']} "
               f"({result.get('format', 'bin')}, {result.get('width', 0)}x"
               f"{result.get('height', 0)}, {result.get('bytes', 0)} bytes).")
    if result.get("vram_handoff"):
        summary += f" {result['vram_handoff']}."
    return summary
