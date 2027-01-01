"""Target-path validation, syntax checks, and the whole-file/shrink guards.

Pure validation shared by the legacy edit path, the structured-edit
materialization, and the review sign-off: source syntax validation
(``_validate``/``syntax_error``), new-path plausibility, containment
(``resolve_inside``), and the fragment/wipe/shrink/duplicate refusals that
protect file integrity (WP-8103 and friends).
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

from ..chunker_ts import (
    LANG_BY_EXT,
    TS_AVAILABLE,
    TreeSitterUnavailableError,
    has_syntax_error,
)

# Binary asset extensions a text edit can never legitimately produce
# (BUG-014 / WP-8512). Mirrors `pedacito.tools.schema.BINARY_ASSET_EXTS`; the
# set is duplicated here rather than imported because `pedacito.tools` imports
# `pedacito.edits`, so an `edits -> tools.schema` import would be circular.
BINARY_ASSET_EXTS = frozenset({
    ".png", ".jpg", ".jpeg", ".webp", ".ico", ".gif", ".bmp",
    ".wav", ".mp3", ".ogg", ".flac", ".pdf", ".zip", ".wasm",
    ".ttf", ".otf", ".woff", ".woff2",
})


def _asset_key(path: str) -> str:
    """Comparison key for an asset path: forward slashes, no `./`, lowercase."""
    p = str(path or "").strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p.lower()


def binary_asset_text_refusal(rel: str, generated=None) -> str | None:
    """Why a text edit targeting `rel` must be refused, or None when it is not
    a binary asset path (BUG-014 / WP-8512).

    A model writing "placeholder text" into a `.png`/`.wasm`/`.pdf` corrupts a
    binary asset the task asked for; the edit path used to bypass the check
    that `tools.write` already applies. Deletions are the caller's business
    (an explicit `DELETE_FILE` may still be policy-checked and removed).

    `generated`, when given, is the set of binary paths this run already wrote
    with `generate_image`: such a path is NOT refused, because the text block
    is a no-op confirmation of an asset that is already correct (B8). Callers
    that want an explicit skip Result must use
    :func:`generated_asset_text_skip` first."""
    suffix = Path(rel or "").suffix.lower()
    if suffix not in BINARY_ASSET_EXTS:
        return None
    if generated is not None and _asset_key(rel) in {
            _asset_key(g) for g in generated}:
        return None
    return (f"refusing text edit to binary asset '{rel}' ({suffix}): use "
            "generate_image for image assets instead of writing plain text.")


def generated_asset_text_skip(rel: str, generated) -> str | None:
    """The informational skip note for a binary asset already generated this
    run, or None when `rel` is not such an asset (B8).

    A successful `generate_image` wrote the real bytes; the answer model often
    re-emits a text block for the same path as a confirmation. Applying it
    would corrupt the image and failing it marked the whole task FAILED --
    skipping it as already satisfied is the honest outcome."""
    if binary_asset_text_refusal(rel) is None:
        return None
    if _asset_key(rel) not in {_asset_key(g) for g in (generated or ())}:
        return None
    return (f"text edit to '{rel}' skipped: generate_image already wrote this "
            "asset in this run, so its bytes are correct and no text edit "
            "is needed.")


def _validate_checked(path: Path, text: str) -> tuple[str | None, bool]:
    """(error, unavailable) for `text` as `path`'s language.

    ``unavailable`` is True when the optional tree-sitter grammar could not be
    loaded (offline/clean-cache install, R11-NEW-03): the syntax gate is
    skipped cleanly instead of crashing the edit path.
    """
    if path.suffix == ".py":
        try:
            ast.parse(text)
        except SyntaxError as e:
            return f"a syntax error at line {e.lineno}: {e.msg}", False
        except ValueError as e:               # null bytes (Python < 3.12)
            return f"a parse error: {e}", False
    elif path.suffix.lower() in LANG_BY_EXT and TS_AVAILABLE:
        try:
            bad, lineno = has_syntax_error(
                text, LANG_BY_EXT[path.suffix.lower()])
        except TreeSitterUnavailableError:
            return None, True
        except RuntimeError as e:
            if "tree-sitter" in str(e).lower():
                return None, True
            raise
        if bad:
            return f"a syntax error near line {lineno}", False
    return None, False


def _validate(path: Path, text: str) -> str | None:
    """Return an error message if `text` does not parse as source of `path`'s
    language, else None.

    A missing optional tree-sitter grammar is skipped cleanly for edit paths
    (R11-NEW-03). The refactor rename wrapper owns its own warning list and
    catches ``TreeSitterUnavailableError`` to append the clean
    ``syntax gate skipped`` note, so it still receives the exception.
    """
    err, unavailable = _validate_checked(path, text)
    if unavailable:
        try:
            caller = sys._getframe(1).f_globals.get("__name__", "")
        except Exception:
            caller = ""
        if caller == "pedacito.refactor":
            raise TreeSitterUnavailableError(
                f"tree-sitter grammar unavailable for {path.suffix or path.name} "
                "(offline/clean cache)")
    return err


def syntax_check(path, text: str) -> tuple[str | None, bool]:
    """Public (error, gate_unavailable) syntax check used by callers that
    want to report an offline-skipped tree-sitter gate as a clean note."""
    return _validate_checked(Path(path), text)


def syntax_error(path, text: str) -> str | None:
    """Public syntax check: an actionable error message when `text` does not
    parse as source of `path`'s language, else None. The review's hunk-level
    sign-off uses it to refuse a partial acceptance that would leave a file
    syntactically broken (e.g. half of a bracket pair)."""
    return _validate(Path(path), text)


def resolve_inside(root_resolved: Path, rel: str) -> Path | None:
    """Resolved path of `rel` when it stays inside the root (following
    symlinks), else None."""
    try:
        p = (root_resolved / rel).resolve()
        p.relative_to(root_resolved)
    except (OSError, RuntimeError, ValueError):
        return None
    return p


def existing_path_alias(root_resolved: Path, rel: str) -> str | None:
    """Canonical relative path of an EXISTING in-root file when `rel` misses.

    R13-010: a model often spells a project file with the project folder in
    front of it (``project/hello.py`` for ``hello.py``) or with the working
    directory pasted in.  The literal path then does not exist, and a plain
    read-only ``pdc ask`` used to fail with "no edit matched: this path does
    not exist yet ... To CREATE the file" -- for a file that demonstrably
    exists.  Only an alias that resolves to a file already on disk is returned,
    so a genuine new-file creation is never rewritten.
    """
    raw = str(rel or "").strip().replace("\\", "/")
    if not raw:
        return None
    literal = resolve_inside(root_resolved, raw)
    if literal is not None and literal.is_file():
        return None                    # the literal path is already right
    parts = [part for part in raw.lstrip("/").split("/")
             if part and part != "."]
    if len(parts) < 2:
        return None
    # Strip at most a few leading segments (project folder name, a parent
    # directory the model copied from the prompt) and accept the first
    # candidate that is a real file inside the project.
    for drop in range(1, min(len(parts), 4)):
        candidate = "/".join(parts[drop:])
        if not candidate:
            continue
        path = resolve_inside(root_resolved, candidate)
        if path is not None and path.is_file():
            return candidate
    return None


def is_external_edit_target(root_resolved: Path, rel: str) -> bool:
    """True when `rel` is an explicit absolute/`~` path that resolves OUTSIDE
    the project root (an external edit target, WP-8521 BUG-015).

    Only a genuine absolute (or `~`-expanded) path that resolves outside the
    root qualifies, so it can be routed through the ``CAT_EXTERNAL_WRITE``
    pipeline (``commit_batch._apply_external_group``) instead of being refused
    as an escape. A project-relative path -- INCLUDING a relative traversal
    such as ``../../etc/passwd`` -- is NOT external: it stays on the ordinary
    in-root path, where the containment guard must keep refusing it. An
    absolute path that stays inside the root (the model spelled a project
    file with its full path) is also an ordinary in-root edit, not an
    external one.
    """
    raw = str(rel or "").strip()
    p = Path(raw).expanduser()
    if not p.is_absolute():
        return False
    try:
        p.resolve().relative_to(root_resolved)
        return False
    except (OSError, ValueError):
        return True


_DEF_NAME_RE = re.compile(
    r"^[ \t]*(?:export\s+)?(?:async\s+)?"
    r"(?:def|function|class|func|type)\s+"
    r"([A-Za-z_$][\w$]*)", re.M)


def _defined_names(text: str) -> set[str]:
    """Top-level declaration names in a source file, language-agnostic
    enough for the fragment guard (function/def/class/func/type/const...)."""
    return set(_DEF_NAME_RE.findall(text))


# The public surface of a JS/TS module in its three idioms: ESM `export`,
# CommonJS `module.exports` / `exports.x`, and classic-script `window.x` /
# `globalThis.x` globals. A whole-file rewrite that drops ALL of them breaks
# every importer and every page script that reads the global.
_EXPORT_FORM_RE = re.compile(
    r"\bexport\s+(?:default|const|let|var|function|class|async|type|"
    r"interface|enum|\{|\*)"
    r"|\bmodule\.exports\s*[.=]"
    r"|\bexports\.[A-Za-z_$][\w$]*\s*=(?!=)"
    r"|\b(?:window|globalThis)\.[A-Za-z_$][\w$]*\s*=(?!=)"
    r"|\b(?:window|globalThis)\[\s*['\"][A-Za-z_$][\w$]*['\"]\s*\]\s*=(?!=)")
_JS_FAMILY_EXT = (".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".mts",
                  ".cts")


_IMPLAUSIBLE_PATH_CHARS = set('`${};=<>|"*?\x00\n\r\t\'()[]:,#@')
_PLACEHOLDER_PATHS = frozenset({
    "", "n/a", "na", "n.a.", "none", "null", "nil", "tbd", "todo",
    "unknown", "target", "targets", "target file", "target files",
    "file", "files", "all files", "each file",
})
_PROSE_PATH_RX = re.compile(
    r"(?i)\b(?:applies\s+to|applies|target\s+files?|all\s+files?|each\s+file|"
    r"n/a|not\s+applicable)\b")


def _is_placeholder_path(rel: str) -> bool:
    raw = str(rel or "").strip()
    if raw.lower() in _PLACEHOLDER_PATHS:
        return True
    bare = raw.strip("`\"' ").rstrip(".,;:").lower()
    return bare in _PLACEHOLDER_PATHS


def _plausible_new_path(rel: str) -> bool:
    """Whether `rel` looks like a file path rather than a copied code line.

    A model can emit the line it meant to edit as the `--- FILE:` header. The
    path is normalised and confined to the project, so that used to create a
    real file named after the code line (for example
    `tile.className = `tile tile-${value}`;`) while the target file stayed
    untouched. New paths must not carry code/prose punctuation or padded
    segments. The punctuation set covers the common code-line shapes --
    single-quoted calls (`console.log('hi')`), signatures (`def greet(name):`),
    indexing (`arr[0]`), comments (`# ...`) and decorators (`@app.route`) --
    while leaving ordinary names alone (`Q&A.md`, `a+b.txt`, `my file.txt`,
    unicode names). A multi-word basename with no extension (`import os`,
    `return x`) is a code line too: real extensionless files (Makefile,
    LICENSE) are single tokens.
    """
    if not rel or len(rel) > 240:
        return False
    if _is_placeholder_path(rel):
        return False
    if any(ch in _IMPLAUSIBLE_PATH_CHARS for ch in rel):
        return False
    if _PROSE_PATH_RX.search(rel):
        return False
    parts = Path(rel).parts
    if not parts or not all(part and part == part.strip()
                            and part not in (".", "..") for part in parts):
        return False
    name = parts[-1]
    if " " in name and "." not in name:
        return False
    return True


def malformed_write_path_refusal(rel, verb: str = "write") -> str | None:
    """Clear refusal for a prose/placeholder write path, or None.

    A small model can put an explanatory label where the tool's `file` argument
    belongs (`N/A (applies to alpha.txt, beta.txt)`, `Target files: a.py`,
    bare `N/A`).  Slash/space punctuation used to be treated as a normal nested
    relative path, creating a bogus `N/` directory and file on disk.  Reject
    these labels BEFORE any staging or write, while leaving genuine names
    (`src/app.py`, `my file.txt`, `Q&A.md`) and explicit external absolute
    paths untouched.
    """
    raw = str(rel if rel is not None else "").strip()
    if not raw:
        return f"ERROR: {verb} needs a file path."
    probe = raw
    while probe.startswith("./"):
        probe = probe[2:]
    if _is_placeholder_path(raw) or _is_placeholder_path(probe):
        return (f"ERROR: refusing to {verb} {raw!r}: this looks like a "
                "placeholder label, not a project file path. Pass an exact "
                "file path.")
    # Explicit external absolute/~ paths are validated by the external-write
    # pipeline (and Windows drive letters carry ':' legitimately).
    if Path(raw).expanduser().is_absolute() or raw.startswith("~"):
        return None
    # A relative traversal stays on the ordinary containment guard so its
    # established "outside project root" refusal message is preserved.
    if any(part == ".." for part in probe.replace("\\", "/").split("/")):
        return None
    if not _plausible_new_path(probe):
        return ("refusing to create this file: its name looks like a copied "
                f"source line, not a project path ({raw!r})")
    return None


def _wipe_refusal(rel: str) -> str:
    """The shared refusal for a whole-file replacement to nothing."""
    return (f"ERROR: refusing to overwrite {rel}: the replacement is empty, "
            "which would erase the whole file -- every definition, export "
            "and comment in it. An empty REPLACE is not how a file is "
            f"emptied: to remove the file emit `DELETE_FILE: {rel}` (or a "
            f"`--- FILE: {rel}` header with `<<<<<<< DELETE` / "
            "`>>>>>>> DELETE` lines), or keep the file and make targeted "
            "search/replace edits.")


# A targeted (non-whole-file) edit that shrinks the file this hard is not a
# surgical change: its SEARCH text must have matched most of the file to drop
# that many lines, which is a whole-file rewrite wearing a targeted-edit
# costume -- the exact shape a lost-head/tail fragment takes. Below these
# floors ordinary large deletions stay allowed.
_SHRINK_MIN_LINES = 40          # the file must be big enough to matter
_SHRINK_DROP_RATIO = 2          # refuse when 2 * kept < original (drop > half)


def unexpected_shrink_refusal(rel: str, before: str, after: str) -> str | None:
    """Why a targeted edit that drops more than a safe fraction of a file
    should be refused, or None when the shrink is acceptable (WP-8103).

    A whole-file rewrite is guarded separately by ``fragment_refusal``; this
    catches the non-whole-file twin: a SEARCH that matched a huge span and was
    replaced by a fragment. A file that shrank to empty is the wipe guard's
    job, and a deliberate large deletion is still possible with a LINES anchor
    (the caller only invokes this for non-anchored SEARCH edits)."""
    if not before.strip() or not after.strip():
        return None
    b_lines = [l for l in before.splitlines() if l.strip()]
    a_lines = [l for l in after.splitlines() if l.strip()]
    if len(b_lines) < _SHRINK_MIN_LINES:
        return None
    if _SHRINK_DROP_RATIO * len(a_lines) >= len(b_lines):
        return None
    return (f"ERROR: refusing to shrink {rel}: this edit deletes "
            f"{len(b_lines) - len(a_lines)} of {len(b_lines)} non-blank "
            "lines, which is a whole-file rewrite, not a targeted edit. "
            "Keep the surrounding code and make a smaller search/replace "
            "edit, or anchor a deliberate large deletion with "
            "`--- FILE: <path> LINES <start>-<end>`.")


# A single symbol/LINES-anchored hunk that replaces one large function/block
# with a much smaller body is a silent deletion, not a surgical edit (CLI-15):
# a coverage follow-up replaced an entire `updateGame` function and deleted its
# enemy-bolt and projectile blocks. The whole-file shrink guard never sees that
# shape -- the file shrank by one function, not by half -- so the replaced span
# is compared to its replacement here. Below these floors ordinary function
# shrinks stay allowed.
_BLOCK_SHRINK_MIN_LINES = 25   # the replaced block must be big enough to matter
_BLOCK_SHRINK_KEEP_RATIO = 5   # refuse when 5 * kept < 2 * original (drop > 60%)

# Explicit rewrite/delete intent: a task that says "rewrite/delete/simplify the
# function" sanctions a large shrink, so the guard stands down.
_SYMBOL_REWRITE_DELETE_RE = re.compile(
    r"\b(?:delete|remove|drop|strip|cut|rewrite|re-?write|overhaul|"
    r"replace|simplify|shorten|reduce|shrink)\b", re.IGNORECASE)


def symbol_shrink_refusal(rel: str, needle: str, repl: str,
                          task: str = "") -> str | None:
    """Why a single symbol/LINES-anchored hunk replacing a large block with a
    much smaller body should be refused, or None when it is acceptable
    (CLI-15).

    `needle` is the exact replaced span (the function/block text), `repl` the
    replacement body. A block over `_BLOCK_SHRINK_MIN_LINES` lines whose
    replacement drops more than 60% of those lines, without explicit
    rewrite/delete intent in the task, is a silent deletion wearing a targeted
    edit's costume."""
    b_lines = [l for l in (needle or "").splitlines() if l.strip()]
    a_lines = [l for l in (repl or "").splitlines() if l.strip()]
    if not b_lines or len(b_lines) <= _BLOCK_SHRINK_MIN_LINES:
        return None
    # kept >= 40% of original (dropped <= 60%): a real edit, not a wipe.
    if _BLOCK_SHRINK_KEEP_RATIO * len(a_lines) >= 2 * len(b_lines):
        return None
    from ..prompts import whole_rewrite_allowed
    if whole_rewrite_allowed(task, rel):
        return None
    if _SYMBOL_REWRITE_DELETE_RE.search(task or ""):
        return None
    return (f"ERROR: refusing to shrink {rel}: this block replaces "
            f"{len(b_lines)} non-blank lines with {len(a_lines)}, deleting "
            f"{len(b_lines) - len(a_lines)} lines (over 60%) with no "
            "rewrite/delete intent in the task. If you truly mean to rewrite "
            "or delete this function/block, say so in the task; otherwise "
            "keep the surrounding code and make a smaller targeted edit.")


def fragment_refusal(rel: str, original: str, new_text: str,
                     task: str = "") -> str | None:
    """Why replacing `original` with `new_text` looks like a fragment of a
    partial read rather than a whole-file rewrite, or None when it is safe.
    Shared by the `write` tool and the edit path's empty-SEARCH whole-file
    replacement, so a model cannot dodge the guard by picking the other
    shape. Two shrinking forms are refused when the file is big enough to
    matter:

      (1) a tiny fragment: the file has >= 20 non-blank lines and the new
          content has < 10 (deepclitest: a 42-line module replaced by the
          2-line helper the task asked to append);
      (2) a window re-quote: the content shrinks the file by more than half
          and every new line is a verbatim, in-order copy of the original
          (the game-session PED-4 write), or it reuses original lines but
          drops the file's first or last one (a lost head/tail fragment).

    A genuine rewrite (no copied lines) still goes through, as does a full
    re-quote that only deletes a line or two. Below the floor a shrink is
    ordinary small-file editing and stays allowed. Two wipe forms are
    refused at any size: a replacement with no content at all, and a JS/TS
    rewrite that drops the file's entire export surface."""
    old_ls = [l.strip() for l in original.splitlines() if l.strip()]
    new_ls = [l.strip() for l in new_text.splitlines() if l.strip()]
    # Every shrinking rule below is gated on `new_ls`, so an empty (or
    # whitespace-only) replacement used to pass them all and wipe the file.
    # A whole-file replacement to nothing is never an edit.
    if old_ls and not new_ls:
        return _wipe_refusal(rel)
    # A JS/TS module whose replacement keeps content but drops EVERY export
    # form breaks each importer (`does not provide an export named ...`)
    # and each classic script reading the global. Targeted edits can still
    # remove exports one at a time when the task really asks for it. This
    # guard runs BEFORE the creative bypass so a .jsx/.tsx design rewrite
    # keeps its export-surface protection.
    if (new_ls and rel.lower().endswith(_JS_FAMILY_EXT)
            and _EXPORT_FORM_RE.search(original)
            and not _EXPORT_FORM_RE.search(new_text)):
        return (f"ERROR: refusing to overwrite {rel}: the file exports "
                "symbols (export / module.exports / window.*) but the "
                "replacement has no exports at all -- every importer and "
                "page script using them would break. Keep the export "
                "surface in the rewrite, or remove individual exports "
                "with targeted search/replace edits.")
    # Creative/design bypass: a whole-file rewrite of a hand-authored page /
    # stylesheet / doc, a creative task, or a restructure/replace brief is the
    # requested outcome, not the signature of a partial read. The wipe refusal
    # and the export guard above still apply; only the fragment heuristics
    # below stand down.
    from ..prompts import whole_rewrite_allowed
    if whole_rewrite_allowed(task, rel):
        return None
    # A chunked write that stops early keeps most of the file's text but
    # drops the definitions that lived in the tail (test_1a: a 182-line
    # module written back as its first 120 lines passed the >half-shrink
    # rule and deleted checkLanding, calculateScore, isGameOver and
    # restart). If the new content is largely an in-order copy of the old
    # and loses a top-level name, it is a fragment even when it is not a
    # tiny one and the file did not shrink by half.
    if new_ls and len(old_ls) >= 8:
        lost = _defined_names(original) - _defined_names(new_text)
        if lost:
            probe = iter(old_ls)
            copied = sum(1 for l in new_ls if l in probe)
            if copied >= max(5, int(0.8 * len(new_ls))):
                names = ", ".join(sorted(lost)[:4])
                more = "" if len(lost) <= 4 else f" (+{len(lost) - 4} more)"
                return (f"ERROR: refusing to overwrite {rel}: the new "
                        f"content is an in-order copy of the file but drops "
                        f"top-level definition(s) {names}{more} -- the "
                        "signature of writing back only the first chunk you "
                        "read (lost fragment). Keep the file and use "
                        "targeted search/replace edits, or `append` the "
                        "remaining lines.")
    # A handful of lines is never a full-file rewrite of a real module:
    # it is the fragment the model composed for its addition, not the
    # file. (deepclitest: a 42-line module was replaced by the 2-line
    # helper the task asked to append.)
    if new_ls and len(old_ls) >= 20 and len(new_ls) < 10:
        return (f"ERROR: refusing to overwrite {rel}: your content has only "
                f"{len(new_ls)} non-blank lines but the file has "
                f"{len(old_ls)} -- that is a fragment, not a whole file. "
                "Keep the existing file and add your lines with a "
                "search/replace edit block (or `append` for the end of "
                "the file).")
    # The floor for a head/tail loss is lower than the window re-quote
    # floor: test_1a's 7-line README was written back as its 2-line
    # Changelog tail, which is data loss even though the file is small.
    if new_ls and len(old_ls) >= 5 and 2 * len(new_ls) < len(old_ls):
        shared_small = set(old_ls) & set(new_ls)
        keeps_ends_small = old_ls[0] in new_ls and old_ls[-1] in new_ls
        if shared_small and not keeps_ends_small:
            return (f"ERROR: refusing to overwrite {rel}: your content has "
                    f"{len(new_ls)} non-blank lines but the file has "
                    f"{len(old_ls)}, reuses text from the file, and drops "
                    "its beginning or end -- the signature of a lost "
                    "fragment, which would erase the lines you never "
                    "included. Make a targeted search/replace edit "
                    "instead. If you truly mean to shrink the whole file, "
                    "read it completely and rewrite it without copying "
                    "pieces of the old text.")
    if new_ls and len(old_ls) >= 8 and 2 * len(new_ls) < len(old_ls):
        probe = iter(old_ls)
        if all(l in probe for l in new_ls):
            return (f"ERROR: refusing to overwrite {rel}: your content has "
                    f"{len(new_ls)} non-blank lines but the file has "
                    f"{len(old_ls)}, and every one of your lines is a "
                    "verbatim copy from the file in order -- the signature "
                    "of rewriting a file from a PARTIAL read, which would "
                    "erase the lines you never saw. Make a targeted "
                    "search/replace edit instead. If you truly mean to "
                    "shrink this file, `read` it completely first so your "
                    "new content can differ from what you keep.")
        shared = set(old_ls) & set(new_ls)
        keeps_ends = old_ls[0] in new_ls and old_ls[-1] in new_ls
        if shared and not keeps_ends:
            return (f"ERROR: refusing to overwrite {rel}: your content has "
                    f"{len(new_ls)} non-blank lines but the file has "
                    f"{len(old_ls)}, reuses text from the file, and drops "
                    "its beginning or end -- the signature of a lost "
                    "fragment, which would erase the lines you never "
                    "included. Make a targeted search/replace edit "
                    "instead. If you truly mean to shrink the whole file, "
                    "read it completely and rewrite it without copying "
                    "pieces of the old text.")
    return None
