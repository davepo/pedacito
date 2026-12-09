"""Rename/move/create/delete classification and grouping.

Classifies each path's raw blocks as a potential creator (empty-SEARCH,
non-empty REPLACE) or remover (content-quoting SEARCH, empty REPLACE), pairs
rename sources with their targets, and computes the per-file application plan
plus the orphan-placeholder refusal set. The real bytes move in the apply
phase; this stage only decides what moved and what to refuse.
"""

from __future__ import annotations

import re
from pathlib import Path

from .. import fileio
from ._common import Edit, _ARCHIVE_DIRS, _is_anchored
from .resolve_anchor import locate
from .validate_targets import resolve_inside


_BLOCK_COMMENT_RE = re.compile(r"^/\*.*?\*/", re.DOTALL)
_HTML_COMMENT_RE = re.compile(r"^<!--.*?-->", re.DOTALL)


def _is_placeholder_only(text: str) -> bool:
    """True when `text` is nothing but a short comment -- the shape of a rename
    placeholder ("/* moved from sentences.js */"). Used to refuse half-renames
    that would otherwise write a few-byte stub in place of real content."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines or len(lines) > 3:
        return False
    joined = "\n".join(lines)
    if len(joined.encode("utf-8")) > 200:
        return False
    rest = joined
    m = _BLOCK_COMMENT_RE.match(rest)
    while m:
        rest = rest[m.end():].strip()
        m = _BLOCK_COMMENT_RE.match(rest)
    m = _HTML_COMMENT_RE.match(rest)
    while m:
        rest = rest[m.end():].strip()
        m = _HTML_COMMENT_RE.match(rest)
    if rest == "":
        return True
    return all(ln.startswith(("#", "//", "<!--")) for ln in lines)


def _placeholder_comment(ph: str, suffix: str) -> str:
    """Render a rename placeholder as a leading comment for a file of the given
    suffix, without double-wrapping text the model already wrote as a comment."""
    lines = ph.splitlines()
    if suffix in (".html", ".htm"):
        return "\n".join(lines) + "\n"
    if suffix == ".py":
        return "".join(
            (ln if ln.lstrip().startswith("#") else "# " + ln) + "\n"
            for ln in lines)
    if suffix in (".css", ".js", ".ts", ".scss"):
        return "".join(
            (ln if (ln.lstrip().startswith("//") or ln.lstrip().startswith("/*"))
             else "/* " + ln + " */") + "\n"
            for ln in lines)
    return ph + "\n"


_ORPHAN_CREATE_MSG = (
    "refusing to create this file: its content is only a placeholder "
    "comment and no rename source matched. If you are renaming a file, "
    "emit ONLY the empty-SEARCH creation block for the new path plus a "
    "block for the old path whose SEARCH is part of its content and whose "
    "REPLACE is empty -- Pedacito moves the real bytes; never copy them. "
    "If you mean to write this file's content yourself, put that content "
    "in REPLACE.")


def _creation_text(group: list[Edit]) -> str:
    """Body of a new file: the REPLACE bodies of the empty-SEARCH blocks, in
    reply order (anchored blocks are line replacements, never creation text).
    parse_edits drops one trailing newline from every body, so joining with
    "\\n" never invents a blank line."""
    text = "\n".join(e.replace for e in group
                     if not e.search.strip() and not _is_anchored(e))
    if text and not text.endswith("\n"):
        text += "\n"
    return text


def classify_renames(groups: dict[str, list[Edit]], root_resolved: Path,
                     cfg) -> tuple[dict[str, str],
                                    dict[str, list[Edit]],
                                    set[str]]:
    """Classify rename pairs and return ``(renames, by_file,
    orphan_placeholders)``.

    Rename protocol: an empty-SEARCH creation block for the NEW path (a
    placeholder) plus a content-quoting SEARCH / empty-REPLACE "clear" block
    for each OLD path. Pedacito moves the old file's real bytes to the new
    path and removes it. ``renames`` maps each cleared source to its created
    target; ``by_file`` is the per-path application plan (rename sources lose
    their clear blocks); ``orphan_placeholders`` names placeholder-only
    creations with no matching source, which apply refuses.
    """
    def _classify(rel: str, g: list[Edit]) -> tuple[bool, bool]:
        """Return (can_create, can_clear) for one path's raw blocks. Anchored
        blocks never count: they replace a line range, not a whole file."""
        path = resolve_inside(root_resolved, rel)
        if path is None:
            return False, False
        g = [e for e in g if not _is_anchored(e)]
        can_create = any(not e.search.strip() and e.replace.strip() for e in g)
        can_clear = False
        if path.is_file():
            original, _style = fileio.read(path, errors="replace")

            def _reaches_eof(search: str, span) -> bool:
                # locate() excludes a trailing newline from its span, so
                # tolerate one optional terminator after a whole-file clear.
                tail = original[span.stop:]
                if not tail.strip():
                    return True
                return tail in ("\n", "\r\n") and bool(search.strip())

            for e in g:
                if e.replace.strip():
                    continue
                if not e.search.strip():
                    # A path that also creates itself is never a remover: it
                    # would pair with itself and delete the real file.
                    if not can_create:
                        can_clear = True     # explicit wipe of an existing file
                    continue
                span = locate(original, e.search, cfg)
                if span is None:
                    # A truncated whole-file SEARCH (quoted from memory) still
                    # identifies the file if it matches contiguously at the
                    # START and again at the very END. The SEARCH text is
                    # never used as content.
                    first_nl = e.search.find("\n")
                    head = (e.search if first_nl < 0 else e.search[:first_nl])
                    if original.startswith(head):
                        tail = e.search[first_nl + 1:] if first_nl >= 0 else ""
                        if tail.strip():
                            tspan = locate(original, tail, cfg)
                            if tspan is not None and _reaches_eof(tail, tspan):
                                can_clear = True
                                continue
                elif not span.fuzzy:
                    # A unique exact match anywhere names the file as the move
                    # source; the SEARCH is never used as content. Fuzzy
                    # matches are too weak an identifier.
                    can_clear = True
        return can_create, can_clear

    classified = {rel: _classify(rel, g) for rel, g in groups.items()}
    creators = {rel for rel, (c, _cl) in classified.items() if c}
    removers = {rel for rel, (_c, cl) in classified.items() if cl}

    renames: dict[str, str] = {}             # cleared rel -> created rel
    if cfg is None or getattr(cfg, "allow_rename", True):
        used: set[str] = set()

        def _is_archive_dir(path: str) -> bool:
            return any(part.lower() in _ARCHIVE_DIRS
                       for part in Path(path).parts[:-1])

        def _placeholder_names_source(new: str, old: str) -> bool:
            """True when a placeholder creation for `new` mentions `old` (the
            "moved from X" comment of the rename idiom)."""
            names = {Path(old).name.lower(), Path(old).as_posix().lower(),
                     Path(old).stem.lower()}
            for e in groups.get(new, []):
                if e.search.strip() or not e.replace.strip():
                    continue
                body = e.replace.lower()
                if any(n and n in body for n in names):
                    return True
            return False

        def _pair_score(old: str, new: str) -> int:
            """Rank candidate pairings; -1 rejects a pair.

            Same-directory renames are unambiguous. Cross-directory ones need
            the old relative path to survive as a suffix, or, for a basename-
            only move, an explicit signal (archive folder, or a placeholder
            naming the source). A bare basename match into an arbitrary
            sibling directory is rejected: the overwrite-and-archive trap."""
            same_dir = Path(old).parent == Path(new).parent
            old_posix = fileio.path_key(Path(old).as_posix())
            new_posix = fileio.path_key(Path(new).as_posix())
            old_name = Path(old).name.lower()
            new_name = Path(new).name.lower()
            if same_dir:
                return 3 if old_name in new_name else 2
            if "/" in old_posix and new_posix.endswith("/" + old_posix):
                return 2
            # Moving a file back out of a subdirectory to the same name.
            if "/" in old_posix and old_posix.endswith("/" + new_posix):
                return 1
            if new_name == old_name and (
                    _is_archive_dir(new) or _placeholder_names_source(new, old)):
                return 1
            return -1

        def _pair(old: str, cands: list[str]):
            scored = [(s, n) for n in cands if (s := _pair_score(old, n)) >= 0]
            if not scored:
                return None
            scored.sort(key=lambda t: (-t[0], t[1]))
            return scored[0][1]

        rem_list, cre_list = sorted(removers), sorted(creators)

        def _source_is_real(old: str) -> bool:
            """True when the would-be source holds content worth moving. A file
            that is itself a rename placeholder carries no real bytes; pairing
            it as a source would wipe a live file."""
            path = root_resolved / old
            if not path.is_file():
                return False
            try:
                text, _ = fileio.read(path, errors="replace")
            except OSError:
                return False
            return not _is_placeholder_only(text)

        def _placeholder_target(new: str) -> bool:
            """True when `new`'s create blocks are only a short placeholder.
            Such a target may pair only with a source that has a
            content-quoting clear block; pairing it with a bare wipe would
            move zero bytes and leave a half-rename."""
            bodies = [e.replace.strip() for e in groups.get(new, [])
                      if not e.search.strip() and e.replace.strip()]
            return bool(bodies) and all(_is_placeholder_only(b) for b in bodies)

        def _explicit_wipe_only(old: str) -> bool:
            """True when every clear block for `old` has an EMPTY search."""
            clears = [e for e in groups.get(old, []) if not e.replace.strip()]
            return bool(clears) and all(not e.search.strip() for e in clears)

        # Pass 1: same-directory pairs first, ranked by name affinity. With a
        # single candidate the pairing is unambiguous; with several, the
        # alphabetical first is not necessarily the intended target, so score
        # them exactly as pass 2 does instead of taking `min(cand)`.
        for old in rem_list:
            if not _source_is_real(old):
                continue
            suffix = Path(old).suffix.lower()
            cand = [n for n in cre_list if n != old and n not in used
                    and Path(n).suffix.lower() == suffix
                    and Path(n).parent == Path(old).parent
                    and not (_placeholder_target(n) and _explicit_wipe_only(old))]
            if cand:
                new = _pair(old, cand)
                if new:
                    renames[old] = new
                    used.add(new)
        # Pass 2: remaining sources pair with remaining targets by score.
        for old in rem_list:
            if old in renames or not _source_is_real(old):
                continue
            suffix = Path(old).suffix.lower()
            cand = [n for n in cre_list if n != old and n not in used
                    and Path(n).suffix.lower() == suffix
                    and not (_placeholder_target(n) and _explicit_wipe_only(old))]
            if not cand:
                continue
            new = _pair(old, cand)
            if new:
                renames[old] = new
                used.add(new)

    # Blocks to apply, per path, in reply order. A rename source loses its
    # clear blocks (they would fail to match after the move); a path that is
    # also a creator keeps its create blocks, a pure source drops out.
    by_file: dict[str, list[Edit]] = {}
    for rel, g in groups.items():
        if rel in renames:
            keep = [e for e in g
                    if not (not e.replace.strip()
                            and (e.search.strip() or rel in creators))]
            if not keep:
                continue
            by_file[rel] = keep
            continue
        by_file[rel] = list(g)

    # ---- orphan placement guard -------------------------------------------
    # A placeholder-only creation with no rename source is a half-rename (the
    # clear block never matched). Refuse the new path AND any content-quoting
    # clears in the same reply: applying a leftover clear would strip lines
    # off the live file. The repair loop then re-asks with the rename protocol.
    rename_targets = set(renames.values())
    orphan_placeholders = {
        rel for rel, g in by_file.items()
        if rel not in rename_targets
        and (plain := [e for e in g if not _is_anchored(e)])
        and all(not e.search.strip() for e in plain)
        and any(e.replace.strip() for e in plain)
        and _is_placeholder_only(_creation_text(plain))
        and not any(o for o, n in renames.items()
                    if n == rel and (root_resolved / o).is_file())
    }

    return renames, by_file, orphan_placeholders
