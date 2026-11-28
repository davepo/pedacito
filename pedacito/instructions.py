"""Project instruction files: the conventions a repository wants every task to
follow (build commands, style rules, forbidden areas, verification steps),
following the `AGENTS.md` / `CLAUDE.md` / `GEMINI.md` convention.

At the project root only the first file found is used, in the order of
`CANDIDATE_FILES`. For a task that names a file, `find_for_path` walks the
target's ancestor directories root-to-leaf and collects the instructions that
apply to that path, so a `web/AGENTS.md` can steer edits under `web/` without
entering every prompt. Both forms are capped by `max_instruction_chars` so a
long document cannot crowd out the project map on a small context window.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from pathlib import Path, PurePosixPath

from . import fileio, safety, security

CANDIDATE_FILES = (
    "PEDACITO.md",
    "PEDACEITO.md",
    "AGENTS.md",
    "CLAUDE.md",
    "GEMINI.md",
    ".pedacito/instructions.md",
    ".pedacito/PEDACITO.md",
    ".pedacito/PEDACEITO.md",
)

# A Windows drive (`C:`) or a leading slash means the caller handed us an
# absolute path; it can never name a project-relative target.
_DRIVE_RE = re.compile(r"^[A-Za-z]:")

# (path, mtime_ns, size) -> text. A changed file gets a new key, so edits are
# picked up; the cache only avoids re-reading an unchanged file every turn.
_CACHE: dict[tuple[str, int, int], str] = {}


def _read_cached(path: Path) -> str | None:
    """The file's control-stripped text, or None when it cannot be read."""
    try:
        st = path.stat()
    except OSError:
        return None
    if not path.is_file():
        return None
    key = (str(path), st.st_mtime_ns, st.st_size)
    text = _CACHE.get(key)
    if text is None:
        try:
            text = fileio.read_text(path, errors="replace")
        except OSError:
            return None
        text = safety.strip_control(text)
        _CACHE[key] = text
    return text


def find(root) -> tuple[str, str]:
    """Return (relative_path, text) for the first instruction file, or ("", "")."""
    base = Path(root)
    for rel in CANDIDATE_FILES:
        try:
            p = security.resolve_safe_path(base, rel)
        except security.SecurityError:
            continue
        if security.is_sensitive_path(p):
            continue
        text = _read_cached(p)
        if text is None:
            continue
        return rel, text
    return "", ""


def _target_parts(target_rel: str) -> tuple[str, ...] | None:
    """The safe project-relative components of a target path, or None."""
    raw = str(target_rel or "").strip().strip("`\"'").replace("\\", "/")
    if not raw or raw.startswith("/") or _DRIVE_RE.match(raw):
        return None
    parts = tuple(part for part in raw.split("/") if part not in ("", "."))
    if not parts or any(part == ".." for part in parts):
        return None
    return parts


def find_for_path(root: Path | str,
                  target_rel: str) -> tuple[tuple[str, str], ...]:
    """Instructions that apply to `target_rel`, root-to-leaf.

    Every ancestor directory of the target (inclusive of its parent) is
    checked in order; the first `CANDIDATE_FILES` match per directory wins, so
    one directory never contributes two convention files. Paths are resolved
    through `security.resolve_safe_path`, which skips `..`, sensitive files and
    symlinks/junctions that escape the project.
    """
    base = Path(root)
    parts = _target_parts(target_rel)
    if parts is None:
        return ()
    out: list[tuple[str, str]] = []
    # "" is the project root; then each directory down to the target's parent.
    directories: list[PurePosixPath] = [PurePosixPath()]
    for index in range(1, len(parts)):
        directories.append(PurePosixPath(*parts[:index]))
    for directory in directories:
        for name in CANDIDATE_FILES:
            rel = (f"{directory.as_posix()}/{name}"
                   if str(directory) not in ("", ".") else name)
            try:
                path = security.resolve_safe_path(base, rel)
            except security.SecurityError:
                continue
            if (security.is_sensitive_path(rel)
                    or security.is_sensitive_path(path)):
                continue
            text = _read_cached(path)
            if text is None:
                continue
            out.append((PurePosixPath(rel).as_posix(), text))
            break
    return tuple(out)


def _truncate(text: str, limit: int) -> str:
    """Cap `text` at `limit` characters, including a visible truncation note."""
    if limit <= 0 or len(text) <= limit:
        return text
    note = "\n[... truncated]"
    if limit <= len(note):
        return text[:limit]
    return text[:limit - len(note)].rstrip() + note


def render_for_paths(root: Path | str, rel_paths: Sequence[str], cfg=None, *,
                     exclude: tuple[str, ...] = ()) -> str:
    """Render the instructions applying to `rel_paths`, or '' when none.

    Matched files are deduplicated in root-to-leaf order. `exclude` lets a
    caller omit files it already injected elsewhere (the agent passes the
    root-level instruction file, which rides the system prompt). The whole
    block, truncation note included, stays within `max_instruction_chars`.
    """
    if cfg is not None and not getattr(cfg, "use_project_instructions", True):
        return ""
    found: dict[str, str] = {}
    excluded = {str(rel).replace("\\", "/") for rel in exclude}
    for target in rel_paths or ():
        for rel, text in find_for_path(root, target):
            if rel in excluded or rel in found:
                continue
            found[rel] = text
    ordered = sorted(
        found.items(),
        key=lambda item: (len(PurePosixPath(item[0]).parts), item[0]))
    sections = []
    for rel, raw_text in ordered:
        text = safety.strip_control(raw_text or "").strip()
        if not text:
            continue
        sections.append(
            f"NESTED PROJECT INSTRUCTIONS (from {rel}):\n{text}")
    if not sections:
        return ""
    limit = int(getattr(cfg, "max_instruction_chars", 2000) or 0)
    return _truncate("\n\n".join(sections), limit)


def render(root, cfg=None) -> str:
    """Render the project's instructions for a prompt, or '' when disabled."""
    if cfg is not None and not getattr(cfg, "use_project_instructions", True):
        return ""
    rel, text = find(root)
    text = safety.strip_control(text or "").strip()
    if not rel or not text:
        return ""
    limit = int(getattr(cfg, "max_instruction_chars", 2000) or 0)
    if limit > 0 and len(text) > limit:
        text = (text[:limit].rstrip()
                + f"\n[... truncated; read {rel} for the rest]")
    return f"PROJECT INSTRUCTIONS (from {rel}):\n{text}"


__all__ = [
    "CANDIDATE_FILES",
    "find",
    "find_for_path",
    "render",
    "render_for_paths",
]
