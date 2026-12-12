"""File selection: deciding which files on disk get indexed.

Usage
-----
    from .select import Matcher, select, CODE_EXTS, REFERENCE_EXTS

    matcher = Matcher.from_files(project_root)     # reads .pedacitoignore/.gitignore
    matcher.extend(["--exclude-style/pattern/"])   # optional extra patterns
    files = select(["src", "README.md"], project_root, matcher,
                   exts=CODE_EXTS | REFERENCE_EXTS)

Supports a `.pedacitoignore` file (and a project's `.gitignore`) using a
practical subset of gitignore syntax, plus programmatic include/exclude
patterns from the CLI's `--exclude` / `--include` flags:

    build/              directory and everything under it
    *.min.py            glob on the file name
    /scratch            anchored to the project root
    old/**/legacy.py    ** spans directories
    !keep/important.py  negation; last matching pattern wins

Nested `.gitignore`/`.pedacitoignore` files are honoured inside their own
directory (a deeper file overrides a shallower one). Excluded directories are
pruned before they are walked (`node_modules` is never enumerated) unless a
negation rule could re-include something beneath them.

Not supported: character ranges like [abc], and gitignore's rule that a
negation cannot resurrect a file under an excluded directory (here a later
negation always wins).

Directory walking follows symlinks (`Path.rglob` does not descend into
symlinked directories) and guards against cycles by tracking resolved paths;
a file reachable by several routes is kept once.

The Interactive Index Scope helpers (WP-9013) live here too:
`index_scope_tree()` previews per-folder counts/reasons/token weight, and
`update_pedacitoignore()` atomically manages `.pedacitoignore` rules/presets.
"""

from __future__ import annotations

import difflib
import fnmatch
import os
import re
import threading
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path

from . import fileio, security

# Directories and files excluded from every project by default -- even when
# `.pedacitoignore` is missing or empty (WP-9013). CI/meta dirs (`.github/`,
# `.gitlab/`) are excluded too; a project that WANTS its workflows indexed
# opts back in with a negation line in `.pedacitoignore` (`!.github/` or
# `!.github/workflows/`); the last matching rule wins.
DEFAULT_IGNORE = [
    ".git/", ".github/", ".gitlab/", "__pycache__/", ".venv/", "venv/",
    "env/", "node_modules/",
    ".mypy_cache/", ".pytest_cache/", ".ruff_cache/", ".tox/",
    ".pedacito/", "build/", "dist/", "*.egg-info/",
    # Game-engine build/cache trees (Godot, Unity, Unreal).
    "Library/", "Temp/", "Obj/", "Intermediate/", "Saved/",
    "DerivedDataCache/", "Binaries/", ".godot/",
    # pytest's per-run temp tree (BUG-009): never index or checkpoint it.
    "pytest-of-*/",
    # Pedacito's own files.
    ".pedacito.toml", "pedacito.toml", ".pedacitoignore",
    "*.pyc", "*.pyo", "*.so", "*.bak", ".DS_Store",
    # Secret-bearing files are never indexed (so never sent to a model).
    # Re-include one deliberately with `!.env` in .pedacitoignore, or by
    # naming it on the command line.
    ".env", ".env.*", "*.env", "!.env.example", "!.env.sample",
    "!.env.template",
    "*.pem", "*.key", "*.p12", "*.pfx", "*.jks", "id_rsa*", "id_dsa*",
    "id_ecdsa*", "id_ed25519*", "!*.pub", ".npmrc", ".pypirc", ".netrc",
    ".git-credentials", "credentials.json", "secrets.json", "secrets.yaml",
    "secrets.yml", "service-account*.json",
]

# Chunked by the Python AST (chunker.py).
PY_EXTS = {".py"}

# Chunked via tree-sitter (chunker_ts.py); falls back to structural
# reference-chunking (references.py) if tree-sitter is unavailable.
JS_TS_EXTS = {".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx"}
RUBY_EXTS = {".rb"}
# Go, Rust, Java, C, C++, C#, PHP, Kotlin, Swift, Scala and Lua (chunker_ts.GENERIC_SPECS). Must mirror
# chunker_ts.LANG_BY_EXT: an extension missing here is never selected by a
# directory walk, so the language is silently invisible to the index.
COMPILED_EXTS = {".go", ".rs", ".java", ".c", ".h", ".cc", ".cpp", ".cxx",
                 ".hpp", ".hh", ".cs", ".php", ".kt", ".kts", ".swift",
                 ".scala", ".lua"}
# Game-dev, shader, scientific, web/mobile, and DevOps/schema code files
# (parsed via tree-sitter when available, else structural reference chunking).
GAME_SHADER_EXTS = {".gd", ".glsl", ".vert", ".frag", ".wgsl", ".hlsl", ".gdshader"}
SCIENTIFIC_EXTS = {".f90", ".f95", ".f", ".cu", ".cuh", ".jl", ".r"}
WEB_MOBILE_EXTS = {".vue", ".svelte", ".astro", ".dart", ".zig", ".ex", ".exs", ".hs", ".ml"}
DEVOPS_EXTS = {".cmake", ".tf", ".hcl", ".proto", ".graphql", ".prisma",
               ".ps1", ".bash", ".zsh", ".ksh", ".bat"}

CODE_EXTS = (
    PY_EXTS | JS_TS_EXTS | RUBY_EXTS | COMPILED_EXTS
    | GAME_SHADER_EXTS | SCIENTIFIC_EXTS | WEB_MOBILE_EXTS | DEVOPS_EXTS
)

# Bounded text Unity scene/prefab/meta/asset files (binary assets skipped).
UNITY_TEXT_EXTS = frozenset({".unity", ".prefab", ".meta", ".asset"})

# Extensionless / special build filenames supported without requiring a suffix match.
EXTENSIONLESS_NAMES = frozenset({"dockerfile", "makefile", "cmakelists.txt"})

# Indexed structurally (references.py): readable and greppable, with the map
# showing their shape (CSV columns, JSON keys, markdown headings).
REFERENCE_EXTS = {
    ".md", ".rst", ".txt", ".csv", ".tsv", ".json", ".toml",
    ".yaml", ".yml", ".ini", ".cfg", ".conf", ".env", ".sql", ".sh",
    ".html", ".htm", ".xhtml", ".css", ".scss", ".less",
    ".tscn", ".tres", ".tex", ".bib", ".xml", ".svg",
    *UNITY_TEXT_EXTS,
}


_HARD_PRUNE_DIRS = frozenset({".git", ".pedacito", "node_modules"})


def _negation_targets_dir(pat: str, dir_only: bool, anchored: bool,
                          parts: list[str]) -> bool:
    """True when a negation pattern explicitly targets `parts` (a directory
    path split on `/`) or a subtree beneath it."""
    if dir_only and not anchored:
        return any(fnmatch.fnmatch(seg, pat) for seg in parts)
    if anchored:
        pat_parts = pat.split("/")
        for i in range(min(len(pat_parts), len(parts))):
            if pat_parts[i] == "**":
                return True
            if not fnmatch.fnmatch(parts[i], pat_parts[i]):
                return False
        return True
    if pat.startswith("**/"):
        rest = pat[3:]
        if "/" in rest:
            rest_parts = rest.split("/")
            for start in range(len(parts)):
                matched = True
                for j in range(min(len(rest_parts), len(parts) - start)):
                    if rest_parts[j] == "**":
                        return True
                    if not fnmatch.fnmatch(parts[start + j], rest_parts[j]):
                        matched = False
                        break
                if matched:
                    return True
        return False
    # Bare unanchored file negation (e.g. `!.env.example`, `!.gitkeep`) never
    # un-prunes an excluded directory.
    return False


class Matcher:
    """An ordered list of gitignore-style patterns; the last match wins."""

    def __init__(self, patterns: list[str] | None = None):
        """Build a Matcher from an initial list of pattern lines."""
        # Each rule: (pattern, negate, dir_only, anchored).
        self.rules: list[tuple[str, bool, bool, bool]] = []
        # (directory rel path, Matcher) for nested ignore files, shallow first.
        self.scoped: list[tuple[str, "Matcher"]] = []
        # Ignore-file names read again in every directory the walker enters.
        self.nested_names: tuple[str, ...] = ()
        # Leading rules that are built-in defaults: their negations
        # (`!.env.example`) never keep an excluded directory walkable.
        self._default_count = 0
        for p in patterns or []:
            self.add(p)

    def add(self, raw: str) -> None:
        """Parse and append one pattern line (blank lines and #comments skipped)."""
        p = raw.strip()
        if not p or p.startswith("#"):
            return
        negate = p.startswith("!")
        if negate:
            p = p[1:]
        dir_only = p.endswith("/")
        p = p.rstrip("/")
        anchored = p.startswith("/") or ("/" in p.rstrip("/") and not p.startswith("**/"))
        p = p.lstrip("/")
        if p:
            self.rules.append((p, negate, dir_only, anchored))

    def extend(self, patterns) -> Matcher:
        """Append multiple pattern lines at once; returns self for chaining."""
        for p in patterns or []:
            self.add(p)
        return self

    @classmethod
    def from_files(cls, root: Path, names=(".pedacitoignore", ".gitignore")
                   ) -> Matcher:
        """Build a Matcher from the built-in defaults plus any of the named
        ignore files that exist under `root`, read in order."""
        m = cls(DEFAULT_IGNORE)
        m._default_count = len(m.rules)
        m.nested_names = tuple(names)
        for name in names:
            f = root / name
            if f.exists():
                for line in fileio.read_lines(f):
                    m.add(line)
        return m

    def add_scoped(self, base: str, lines) -> None:
        """Register the lines of a nested ignore file living in directory
        `base` (project-relative, POSIX). Its patterns only see paths below
        `base`, and its verdict beats the shallower files'."""
        sub = Matcher()
        for line in lines:
            sub.add(line)
        if not sub.rules:
            return
        base = base.strip("/")
        # Re-reading the same file (a second walk) replaces, never stacks.
        self.scoped = [(b, m) for b, m in self.scoped if b != base]
        self.scoped.append((base, sub))
        self.scoped.sort(key=lambda t: t[0].count("/"))

    def _hit(self, rel: str, pat: str, dir_only: bool, anchored: bool) -> bool:
        """Test whether one pattern matches a given relative path."""
        parts = rel.split("/")
        if dir_only:
            # Match any ancestor directory of this path.
            for i in range(len(parts) - 1):
                seg = "/".join(parts[: i + 1]) if anchored else parts[i]
                if fnmatch.fnmatch(seg, pat):
                    return True
            return False
        if anchored:
            return fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(rel, pat + "/*")
        # Unanchored: match the basename, or any path suffix.
        if fnmatch.fnmatch(parts[-1], pat):
            return True
        return any(fnmatch.fnmatch("/".join(parts[i:]), pat) for i in range(len(parts)))

    def _verdict(self, rel: str) -> bool | None:
        """Last matching rule's verdict, or None when no rule matched."""
        for pat, negate, dir_only, anchored in reversed(self.rules):
            if self._hit(rel, pat, dir_only, anchored):
                return not negate
        return None

    def excluded(self, rel: str) -> bool:
        """True if the project-relative path `rel` is excluded."""
        rel = rel.replace("\\", "/")   # index paths are POSIX; inputs may not be
        verdict = bool(self._verdict(rel))
        for base, sub in self.scoped:
            if rel.startswith(base + "/"):
                v = sub._verdict(rel[len(base) + 1:])
                if v is not None:
                    verdict = v
        return verdict

    def prunable_dir(self, rel_dir: str) -> bool:
        """True when nothing beneath directory `rel_dir` can be selected, so a
        walk may skip it without listing it.

        Hard-prunes `.git`, `.pedacito`, and `node_modules` unless explicitly
        targeted by a negation matching that directory prefix; unanchored
        file negations (e.g. `!.env.example`, `!.gitkeep`) never collapse
        directory pruning."""
        rel_dir = rel_dir.replace("\\", "/").strip("/")
        if not rel_dir:
            return False
        parts = rel_dir.split("/")
        hard_pruned = any(part in _HARD_PRUNE_DIRS for part in parts)
        if not hard_pruned and not self.excluded(rel_dir + "/_"):
            return False
        for pat, negate, dir_only, anchored in self.rules[self._default_count:]:
            if negate and _negation_targets_dir(pat, dir_only, anchored, parts):
                return False
        for base, sub in self.scoped:
            if rel_dir.startswith(base + "/"):
                sub_parts = rel_dir[len(base) + 1:].split("/")
                for pat, negate, dir_only, anchored in sub.rules:
                    if negate and _negation_targets_dir(
                            pat, dir_only, anchored, sub_parts):
                        return False
        return True


def _rel_posix(p: Path, root: Path) -> str | None:
    """`p` relative to `root` as a POSIX string ("." for the root itself)."""
    try:
        r = p.relative_to(root).as_posix()
    except ValueError:
        return None
    return r or "."


def is_venv_dir(path: Path) -> bool:
    """True when `path` is the root of a Python virtual environment (it holds
    a ``pyvenv.cfg``, whatever the directory is named), so its site-packages
    is never indexed as project code."""
    try:
        return (path / "pyvenv.cfg").is_file()
    except OSError:
        return False


def _walk(path: Path, matcher: "Matcher | None" = None,
          root: Path | None = None) -> list[Path]:
    """Return every file under `path`, following symlinked directories but
    visiting each real directory once (cycle-safe) and skipping virtualenvs.

    With a `matcher`, directories it excludes are pruned before descending and
    nested ignore files are read as each directory is entered."""
    visited: set[Path] = set()
    root_r = Path(root).resolve() if root is not None else None
    stack: list[Path] = [path]
    files: list[Path] = []
    while stack:
        d = stack.pop()
        try:
            real = d.resolve()
        except OSError:
            continue
        if real in visited:
            continue
        visited.add(real)
        if matcher is not None and root_r is not None:
            rel_d = _rel_posix(real, root_r)
            if rel_d is not None and rel_d != "." and d != path:
                if matcher.prunable_dir(rel_d):
                    continue
            if rel_d is not None and matcher.nested_names \
                    and rel_d not in ("", "."):
                for name in matcher.nested_names:
                    f = d / name
                    if f.is_file():
                        try:
                            matcher.add_scoped(rel_d, fileio.read_lines(f))
                        except OSError:
                            pass
        try:
            entries = sorted(d.iterdir(), key=lambda p: p.name)
        except OSError:
            continue
        for entry in entries:
            if entry.is_dir():
                if is_venv_dir(entry):
                    continue
                stack.append(entry)
            elif entry.is_file():
                files.append(entry)
    return sorted(files)


def is_text_unity_asset(path: Path, max_bytes: int = 2_000_000) -> bool:
    """True when a Unity asset (`.unity`, `.prefab`, `.meta`, `.asset`) is a
    bounded UTF-8/YAML text file rather than a binary blob."""
    try:
        st = path.stat()
        if st.st_size > max_bytes:
            return False
        with path.open("rb") as fh:
            head = fh.read(4096)
    except OSError:
        return False
    if b"\x00" in head:
        return False
    for byte in head:
        if byte < 32 and byte not in (9, 10, 13):
            return False
    return True


def select(paths: list[str], root: Path, matcher: Matcher,
           exts: set[str]) -> list[Path]:
    """Expand files/directories into a filtered, deduplicated file list.

    Directory walks keep files whose extension is in `exts` (plus the
    non-sensitive env-template and public-key carve-outs of BUG-19) and that
    `matcher` does not exclude; a file named explicitly is exempt from ignore
    rules. A sensitive file (secret/credential material) is NEVER selected --
    not even when named explicitly -- so no secret can reach the index or a
    model prompt (BUG-03)."""
    out: list[Path] = []
    seen: set[Path] = set()
    root_r = Path(root).resolve()

    def keep(f: Path, explicit: bool) -> None:
        suffix = f.suffix.lower()
        if not _selectable_suffix(f.name, suffix, exts):
            return
        if suffix in UNITY_TEXT_EXTS and not is_text_unity_asset(f):
            return
        r = f.resolve()
        if r in seen:
            return
        try:
            rel = r.relative_to(root_r).as_posix()
        except ValueError:
            # BUG-02: a file outside `root` must never be selected under a fake
            # root-relative basename (`f.name`). Skip it cleanly.
            return
        # A secret/credential file is never selected, whatever the extension
        # filter or a `!.env` style re-inclusion says.
        if security.is_sensitive_path(rel):
            return
        if not explicit:
            if matcher.excluded(rel):
                return
        seen.add(r)
        out.append(f)

    for p in paths:
        path = Path(p)
        if path.is_file():
            keep(path, explicit=True)
        elif path.is_dir():
            for f in _walk(path, matcher, root):
                keep(f, explicit=False)
    return out


def _selectable_suffix(name: str, suffix: str, exts: set[str]) -> bool:
    """Whether a file named `name` with `suffix` may be selected even when its
    extension is not in `exts`: extensionless build files (`Dockerfile`,
    `Makefile`, `CMakeLists.txt`), `extra_extensions` filename entries, the
    documented env templates (`.env.example`, `.env.sample`, `.env.template`,
    `.env.dist`, `.env.defaults`) and public keys (`*.pub`) that are NOT
    sensitive (BUG-19)."""
    if suffix and suffix in exts:
        return True
    low = name.lower()
    if low in exts:
        return True
    if low in EXTENSIONLESS_NAMES and (CODE_EXTS <= exts or REFERENCE_EXTS <= exts):
        return True
    if low in security.ENV_TEMPLATE_NAMES:
        return True
    if suffix == ".pub" and not security.is_sensitive_path(low):
        return True
    return False


# --------------------------------------------------------------------------
# Interactive Index Scope (WP-9013): folder-tree preview + .pedacitoignore
# management. Pure stdlib, offline, no model calls.
# --------------------------------------------------------------------------

# Size-based token estimate for the scope tree (~3.6 chars/token for source,
# mirroring llm.tokens.CHARS_PER_TOKEN without importing the LLM stack).
_SCOPE_CHARS_PER_TOKEN = 3.6
# Never walked by the scope preview, whatever the ignore rules say.
_SCOPE_HARD_PRUNE = frozenset({".git", "node_modules"})

# Quick presets for `update_pedacitoignore` and the GUI picker.
SCOPE_PRESETS: dict[str, tuple[str, ...]] = {
    "defaults": (
        ".git/", ".github/", ".gitlab/", ".venv/", "venv/", "node_modules/",
        "__pycache__/", "dist/", "build/", ".pedacito/",
    ),
    "ignore_ci": (
        ".github/", ".gitlab/", ".circleci/", ".travis.yml",
        "azure-pipelines.yml", "Jenkinsfile",
    ),
    "ignore_tests": (
        "tests/", "test/", "__tests__/", "test_*.py", "*_test.py",
        "*_test.go", "*.test.js", "*.spec.js", "*.test.jsx", "*.spec.jsx",
        "*.test.ts", "*.spec.ts", "*.test.tsx", "*.spec.tsx",
    ),
    # Special: copy the project's .gitignore rules (handled in the function).
    "sync_gitignore": (),
}


def index_scope_tree(root: Path, *, max_depth: int = 3) -> dict:
    """A bounded folder-tree preview of what the index would select.

    Each node carries ``path`` (project-relative POSIX, "" for the root),
    ``name``, ``depth``, ``ignored``, ``reason`` (``default`` /
    ``.pedacitoignore`` / ``.gitignore`` / ``included``), recursive ``files``
    and ``included_files`` counts, an estimated ``tokens`` weight for the
    included files, ``children`` (emitted down to `max_depth`) and
    ``truncated`` when deeper folders were counted but not emitted.

    Symlinked directories and Windows junctions/reparse points are never
    followed; `.git/` and `node_modules/` are never walked inside (they are
    reported as pruned nodes). Ignored directories are pruned before descent,
    so their counts are zero. Reason attribution is best-effort: the
    last-read ignore file wins, matching `Matcher.from_files` order.
    """
    root = Path(root).expanduser().resolve()
    if not root.is_dir():
        raise NotADirectoryError(f"project root is not a directory: {root}")
    try:
        max_depth = int(max_depth)
    except (TypeError, ValueError):
        max_depth = 3
    max_depth = max(0, min(8, max_depth))

    matcher = Matcher.from_files(root)
    m_defaults = Matcher(DEFAULT_IGNORE)
    ped_path, git_path = root / ".pedacitoignore", root / ".gitignore"
    ped_lines = fileio.read_lines(ped_path) if ped_path.is_file() else []
    git_lines = fileio.read_lines(git_path) if git_path.is_file() else []
    m_ped, m_git = Matcher(ped_lines), Matcher(git_lines)
    indexable = CODE_EXTS | REFERENCE_EXTS
    ignored_dirs = 0

    def reason_for(rel: str) -> str:
        if m_git.excluded(rel):
            return ".gitignore"
        if m_ped.excluded(rel):
            return ".pedacitoignore"
        if m_defaults.excluded(rel):
            return "default"
        return "included"

    def read_nested(d: Path, rel: str) -> None:
        if not rel:
            return                      # root files already in the matchers
        for name, m in ((".pedacitoignore", m_ped), (".gitignore", m_git)):
            f = d / name
            if f.is_file():
                try:
                    lines = fileio.read_lines(f)
                except OSError:
                    continue
                matcher.add_scoped(rel, lines)
                m.add_scoped(rel, lines)

    def pruned_node(rel: str, name: str, depth: int, reason: str) -> dict:
        return {"path": rel, "name": name, "depth": depth, "ignored": True,
                "reason": reason, "files": 0, "included_files": 0,
                "tokens": 0, "children": [], "truncated": False,
                "pruned": True}

    def walk(d: Path, rel: str, depth: int) -> dict:
        nonlocal ignored_dirs
        read_nested(d, rel)
        node = {"path": rel, "name": d.name if rel else root.name,
                "depth": depth, "ignored": False, "reason": "included",
                "files": 0, "included_files": 0, "tokens": 0,
                "children": [], "truncated": False}
        if rel:
            probe = rel + "/_"
            node["ignored"] = bool(matcher.excluded(probe))
            node["reason"] = reason_for(probe) if node["ignored"] else "included"
        try:
            entries = sorted(os.scandir(d), key=lambda e: e.name)
        except OSError:
            return node
        for entry in entries:
            child_rel = f"{rel}/{entry.name}" if rel else entry.name
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
            except OSError:
                continue
            if is_dir:
                child = Path(entry.path)
                # Never follow symlinks or Windows junctions/reparse points.
                if entry.is_symlink() or security.is_junction_or_reparse(child):
                    continue
                if entry.name in _SCOPE_HARD_PRUNE or is_venv_dir(child):
                    ignored_dirs += 1
                    if depth < max_depth:
                        node["children"].append(pruned_node(
                            child_rel, entry.name, depth + 1, "default"))
                    continue
                if matcher.prunable_dir(child_rel):
                    ignored_dirs += 1
                    if depth < max_depth:
                        node["children"].append(pruned_node(
                            child_rel, entry.name, depth + 1,
                            reason_for(child_rel + "/_")))
                    continue
                sub = walk(child, child_rel, depth + 1)
                if depth < max_depth:
                    node["children"].append(sub)
                else:
                    node["truncated"] = True
                node["files"] += sub["files"]
                node["included_files"] += sub["included_files"]
                node["tokens"] += sub["tokens"]
            elif entry.is_file(follow_symlinks=False):
                node["files"] += 1
                suffix = os.path.splitext(entry.name)[1].lower()
                if not _selectable_suffix(entry.name, suffix, indexable):
                    continue
                if matcher.excluded(child_rel):
                    continue
                if security.is_sensitive_path(child_rel):
                    continue
                node["included_files"] += 1
                try:
                    size = entry.stat(follow_symlinks=False).st_size
                except OSError:
                    size = 0
                node["tokens"] += int(size / _SCOPE_CHARS_PER_TOKEN) + 1
        return node

    tree = walk(root, "", 0)
    return {
        "root": str(root),
        "max_depth": max_depth,
        "tree": tree,
        "totals": {"files": tree["files"],
                   "included_files": tree["included_files"],
                   "tokens": tree["tokens"],
                   "ignored_dirs": ignored_dirs},
        "defaults": list(DEFAULT_IGNORE),
        "rules": {".pedacitoignore": ped_lines, ".gitignore": git_lines},
    }


def _scope_rule_key(line: str) -> tuple[bool, str] | None:
    """(negate, pattern without trailing '/') for one rule line, else None."""
    p = str(line or "").strip()
    if not p or p.startswith("#"):
        return None
    negate = p.startswith("!")
    if negate:
        p = p[1:].strip()
    if not p:
        return None
    return negate, p.rstrip("/")


def _validate_scope_pattern(raw: str) -> str:
    """One gitignore-style pattern, normalised to POSIX, escape-free.

    A leading '/' is the gitignore root anchor (allowed); '..' components,
    drive letters and empty patterns are refused so a rule can never name a
    path outside the project.
    """
    p = str(raw or "").strip().replace("\\", "/")
    if not p:
        raise ValueError("empty ignore pattern")
    if p.startswith("#"):
        raise ValueError(f"a comment is not an ignore pattern: {raw!r}")
    if re.match(r"^[A-Za-z]:", p):
        raise ValueError(f"absolute/drive path refused in ignore rule: {raw!r}")
    if p.startswith("//"):
        raise ValueError(f"absolute/UNC path refused in ignore rule: {raw!r}")
    if ".." in [x for x in p.split("/") if x not in ("", ".")]:
        raise ValueError(f"path escape refused ('..') in ignore rule: {raw!r}")
    return p


def update_pedacitoignore(root: Path, *, add_ignores=(), remove_ignores=(),
                          include_paths=(), preset: str = "") -> dict:
    """Atomically update `<root>/.pedacitoignore` with deduplicated rules.

    `add_ignores` appends patterns, `remove_ignores` drops matching rules,
    `include_paths` appends `!path` negations (the explicit opt-in that
    re-includes a default-excluded dir such as `.github/workflows/`), and
    `preset` applies one of `SCOPE_PRESETS` (`defaults`, `ignore_ci`,
    `ignore_tests`, `sync_gitignore`). Comments and rule order are preserved;
    the write is a temp-file + rename (`fileio.write`), never an in-place
    truncation. Every pattern is validated against path escapes first.
    Returns ``{ok, path, changed, added, removed, included, preset, rules}``.
    """
    root = Path(root).expanduser().resolve()
    if not root.is_dir():
        raise NotADirectoryError(f"project root is not a directory: {root}")
    preset = str(preset or "").strip().lower()
    if preset and preset not in SCOPE_PRESETS:
        raise ValueError(
            f"unknown preset {preset!r}; choose from "
            + ", ".join(sorted(SCOPE_PRESETS)))
    # Validate everything BEFORE touching the file: a bad pattern in the
    # middle of a batch must not leave a half-applied update behind.
    add_rules = [_validate_scope_pattern(p) for p in (add_ignores or ())]
    remove_rules = [_validate_scope_pattern(p) for p in (remove_ignores or ())]
    include_rules = [_validate_scope_pattern(p) for p in (include_paths or ())]

    target = root / ".pedacitoignore"
    if target.is_symlink():
        raise ValueError(
            "refusing to write through a symlinked .pedacitoignore")
    try:
        text, style = fileio.read(target) if target.exists() \
            else ("", fileio.TextStyle())
    except OSError:
        text, style = "", fileio.TextStyle()
    original = text.splitlines()
    lines = list(original)
    added: list[str] = []
    removed: list[str] = []
    included: list[str] = []

    def present_keys() -> set:
        return {k for k in (_scope_rule_key(ln) for ln in lines)
                if k is not None}

    # 1. Explicit removals (exact rule match; '!x' removes the negation).
    remove_keys = set()
    for p in remove_rules:
        k = _scope_rule_key(p)
        if k is not None:
            remove_keys.add(k)
    if remove_keys:
        kept = []
        for ln in lines:
            k = _scope_rule_key(ln)
            if k is not None and k in remove_keys:
                removed.append(ln.strip())
                continue
            kept.append(ln)
        lines = kept

    # 2. Preset rules.
    preset_rules: list[str] = []
    if preset == "sync_gitignore":
        gi = root / ".gitignore"
        if gi.is_file():
            preset_rules = [ln.strip() for ln in fileio.read_lines(gi)
                            if _scope_rule_key(ln) is not None]
    elif preset:
        preset_rules = list(SCOPE_PRESETS[preset])
        # The preset's intent beats an earlier opt-in negation of the same
        # path (e.g. `!.github/` before the "Ignore CI" preset).
        drop = {(False, p.rstrip("/")) for p in preset_rules}
        kept = []
        for ln in lines:
            k = _scope_rule_key(ln)
            if k is not None and k[0] and (False, k[1]) in drop:
                removed.append(ln.strip())
                continue
            kept.append(ln)
        lines = kept
    present = present_keys()
    for rule in preset_rules:
        k = _scope_rule_key(rule)
        if k is None or k in present:
            continue
        lines.append(rule)
        present.add(k)
        added.append(rule)

    # 3. Explicit adds (an add overrides an earlier negation of the path).
    for p in add_rules:
        k = _scope_rule_key(p)
        if k is None or k in present:
            continue
        if not k[0] and (True, k[1]) in present:
            lines = [ln for ln in lines
                     if _scope_rule_key(ln) != (True, k[1])]
            present.discard((True, k[1]))
        lines.append(p)
        present.add(k)
        added.append(p)

    # 4. Explicit includes: negation lines, last match wins.
    for p in include_rules:
        body = p[1:].strip() if p.startswith("!") else p
        if not body:
            raise ValueError("empty include path")
        rule = "!" + body
        k = _scope_rule_key(rule)
        if k is None or k in present:
            continue
        lines.append(rule)
        present.add(k)
        included.append(rule)

    changed = lines != original
    if changed:
        fileio.write(target, "\n".join(lines) + "\n", style)
    return {
        "ok": True,
        "path": str(target),
        "changed": changed,
        "added": list(dict.fromkeys(added)),
        "removed": list(dict.fromkeys(removed)),
        "included": included,
        "preset": preset,
        "rules": [ln.strip() for ln in lines
                  if _scope_rule_key(ln) is not None],
    }


# --------------------------------------------------------------------------
# Explicit context pinning: `@file` and `@Class.method` mentions in a prompt
# --------------------------------------------------------------------------
# The planner/model may want a file (or one definition) in context no matter
# what automatic retrieval scores. These helpers turn a prompt's @-mentions
# (and an API client's `pinned` list) into resolved, already-read spans that
# the gather and answer phases place ahead of every automatically chosen item.

# A mention starts at a boundary, so `user@example.com` is not one. Supports:
# - Quoted paths containing spaces/Unicode/dots: `@"src/mi módulo.py"`,
#   `@"src/mi módulo.py":symbol`, `@'docs/my file.md'`
# - Unquoted relative paths, Unicode paths, leading-dot configs, qualnames,
#   and `file.py:symbol`: `@docs/設計.md`, `@.editorconfig`, `@Class.method`
# Trailing sentence punctuation is trimmed after an unquoted match.
_MENTION_RE = re.compile(
    r'(?<![\w.])@(?:'
    r'"([^"\r\n]+)"(?::([^\s"\'`()\[\]{}<>,;!?]+))?'
    r"|'([^'\r\n]+)'(?::([^\s\"'`()\[\]{}<>,;!?]+))?"
    r'|([^\s"\'`()\[\]{}<>,;!?]+)'
    r')'
)
# `@session:<id>` / `session:<id>` pin a distilled closed-session summary.
# Session ids are `ses_<32 hex>`; a unique prefix (>= 3 chars) is accepted.
_SESSION_TOKEN_RE = re.compile(r"^session:([A-Za-z0-9_-]{3,64})$", re.I)
_PY_FENCE_RE = re.compile(r"```(?:python|py|python3|py3)\b[^\n]*\n(.*?)```",
                          re.DOTALL | re.IGNORECASE)
_TRAILING_PUNCT = ".,;!?)]}>\"'`"
_MAX_PIN_SCAN_FILES = 4000
_MAX_SYMBOL_SCAN_FILES = 500
_NEEDS_QUOTE_RE = re.compile(r'[\s"\'`()\[\]{}<>,;!?]')


def format_pin_token(ref: str) -> str:
    """Canonical unambiguous `@` mention token for `ref` (LH5).

    Paths containing spaces or delimiter characters are wrapped in `@"..."`;
    ordinary ASCII/Unicode/leading-dot paths use `@path`.
    """
    text = str(ref or "").strip()
    if text.startswith("@"):
        text = text[1:].strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ('"', "'"):
        text = text[1:-1]
    if not text:
        return ""
    if _NEEDS_QUOTE_RE.search(text):
        escaped = text.replace('"', '\\"')
        return f'@"{escaped}"'
    return f"@{text}"


@dataclass
class PinnedContext:
    """One explicitly pinned file or AST symbol definition.

    `content` is the exact source text (already read from disk), so the prompt
    builder never has to hydrate an index chunk again. `start_line` and
    `end_line` are 1-based inclusive, matching `Chunk.start`/`Chunk.end` and
    the numbered SOURCE blocks elsewhere in the harness.
    """

    raw_token: str
    kind: str                    # "file" | "symbol" | "session" | "skill"
    path: str                    # project-relative, POSIX ("" for a session)
    symbol_name: str = ""
    start_line: int = 0
    end_line: int = 0
    content: str = ""
    source: str = "typed"        # "typed" | "pill" | "inserted" | "skill"


@dataclass(frozen=True)
class PinIssue:
    """One unresolved, ambiguous, or refused `@` pin reference (LH5)."""

    raw_token: str
    token: str
    reason: str                  # "ambiguous" | "unresolved" | "sensitive"
    candidates: tuple[str, ...] = ()
    detail: str = ""


@dataclass
class PinResolution:
    """Complete result of resolving prompt + explicit + unpinned references."""

    pins: list[PinnedContext]
    issues: list[PinIssue]
    unpinned: list[str]
    disclosure: str = ""


def _split_root_index(index_or_root) -> tuple[Path | None, object | None]:
    """(root, index) for an Index, a project root Path/str, or None."""
    if index_or_root is None:
        return None, None
    if isinstance(index_or_root, (str, os.PathLike)):
        return Path(index_or_root).expanduser().resolve(), None
    root = getattr(index_or_root, "root", None)
    if root is not None and (hasattr(index_or_root, "chunks")
                             or hasattr(index_or_root, "find_symbol")
                             or hasattr(index_or_root, "files")):
        return Path(root).expanduser().resolve(), index_or_root
    return None, None


def _workspace_files(root: Path | None, index=None) -> list[str]:
    """Project-relative files a pin may name, honouring ignore rules.

    An index already knows the selected files, so it is the fast path; a
    bounded workspace walk adds files created since the last index (and makes
    pinning work before the first index exists).
    """
    if root is None:
        return sorted(getattr(index, "files", []) or [])
    found: set[str] = set(getattr(index, "files", []) or [])
    matcher = Matcher.from_files(root)
    scanned = 0
    for dirpath, dirnames, filenames in os.walk(root):
        d = Path(dirpath)
        base = "" if d == root else d.relative_to(root).as_posix()
        dirnames[:] = [
            name for name in dirnames
            if not is_venv_dir(d / name)
            and not matcher.prunable_dir(f"{base}/{name}" if base else name)
        ]
        for name in sorted(filenames):
            rel = f"{base}/{name}" if base else name
            if security.is_sensitive_path(rel):
                continue
            if matcher.excluded(rel):
                continue
            found.add(rel)
            scanned += 1
            if scanned >= _MAX_PIN_SCAN_FILES:
                return sorted(found)
    return sorted(found)


def _read_lines(root: Path | None, rel: str) -> list[str]:
    if root is None or not rel:
        return []
    try:
        return fileio.read_lines(root / rel)
    except OSError:
        return []


def _has_known_extension(token: str) -> bool:
    p = Path(token)
    if p.name.lower() in EXTENSIONLESS_NAMES:
        return True
    suffix = p.suffix.lower()
    return suffix in CODE_EXTS or suffix in REFERENCE_EXTS or suffix in {
        ".md", ".html", ".yaml", ".yml", ".toml", ".json", ".csv",
        ".txt", ".rst", ".css", ".scss", ".less",
    }


def _resolve_file_detailed(token: str, files: list[str]
                           ) -> tuple[str | None, str, list[str]]:
    """Resolve a typed file reference without accidental fuzzy substitution.

    Returns ``(path, status, candidates)`` where ``status`` is one of:
    - ``"ok"``: exact relative path, unique basename, unique path suffix, or
      unique basename stem (e.g. ``gui`` -> ``gui.py``).
    - ``"ambiguous"``: multiple matching files (``candidates`` lists them).
    - ``"unresolved"``: no exact/unique match (``candidates`` holds optional
      close-match suggestions for reporting only, never substituted).
    """
    norm = fileio.normalise_rel(token).strip("/")
    want = norm.lower()
    if not want or not files:
        return None, "unresolved", []

    # 1. Exact relative path (case-exact first, then case-insensitive).
    exact_cs = [f for f in files if f == norm]
    if len(exact_cs) == 1:
        return exact_cs[0], "ok", []
    exact_ci = [f for f in files if f.lower() == want]
    if len(exact_ci) == 1:
        return exact_ci[0], "ok", []
    if len(exact_ci) > 1:
        return None, "ambiguous", sorted(exact_ci)

    # 2. If the token includes a directory separator, only path-suffix matches
    # are eligible (never silently collapse `x/util.py` to `y/util.py`).
    if "/" in want:
        suffix = [f for f in files if f.lower().endswith("/" + want)]
        if len(suffix) == 1:
            return suffix[0], "ok", []
        if len(suffix) > 1:
            return None, "ambiguous", sorted(suffix)
        close = difflib.get_close_matches(want, [f.lower() for f in files],
                                          n=3, cutoff=0.72)
        suggestions = [f for f in files if f.lower() in close]
        return None, "unresolved", sorted(suggestions)

    # 3. Bare filename: unique basename match.
    base_hits = [f for f in files if f.rsplit("/", 1)[-1].lower() == want]
    if len(base_hits) == 1:
        return base_hits[0], "ok", []
    if len(base_hits) > 1:
        return None, "ambiguous", sorted(base_hits)

    # 4. Bare extensionless stem (e.g. `@gui` -> `gui.py`), only when unique
    # and the token has no dot (so `@.editorconfig` or `@missing.py` never
    # matches by stem).
    if "." not in want:
        stem_hits = [
            f for f in files
            if os.path.splitext(f.rsplit("/", 1)[-1])[0].lower() == want
        ]
        if len(stem_hits) == 1:
            return stem_hits[0], "ok", []
        if len(stem_hits) > 1:
            return None, "ambiguous", sorted(stem_hits)

    # 5. Never silently substitute a fuzzy match; return suggestions only.
    close_base = difflib.get_close_matches(
        want, [f.rsplit("/", 1)[-1].lower() for f in files],
        n=3, cutoff=0.75)
    suggestions = [
        f for f in files if f.rsplit("/", 1)[-1].lower() in close_base
    ]
    return None, "unresolved", sorted(suggestions)


def _resolve_file(token: str, files: list[str]) -> str | None:
    """Resolve a typed file reference to one indexed/workspace path.

    Exact relative paths, unique basenames, unique path suffixes, and unique
    extensionless stems win. Ambiguous duplicate basenames and near-misses
    return None rather than silently substituting the wrong file (LH5).
    """
    path, status, _candidates = _resolve_file_detailed(token, files)
    return path if status == "ok" else None


_SYMBOL_CACHE_MAX = 512
_SYMBOL_CACHE: OrderedDict[str, tuple[tuple, list]] = OrderedDict()
_SYMBOL_CACHE_LOCK = threading.Lock()


def _symbol_records(root: Path | None, index=None) -> list:
    """Chunks (or lightweight AST/tree-sitter chunks for a root with no index)."""
    if index is not None:
        return list(getattr(index, "chunks", []) or [])
    if root is None:
        return []
    from .chunker import chunk_source
    from .chunker_ts import LANG_BY_EXT, TS_AVAILABLE, chunk_file_ts

    files = _workspace_files(root, None)
    code_exts = PY_EXTS | (set(LANG_BY_EXT) if TS_AVAILABLE else set())
    code_files = [f for f in files if Path(f).suffix.lower() in code_exts]
    code_files = code_files[:_MAX_SYMBOL_SCAN_FILES]
    sig_parts: list[tuple] = []
    for rel in code_files:
        try:
            st = (root / rel).stat()
            sig_parts.append((rel, st.st_mtime_ns, st.st_size))
        except OSError:
            sig_parts.append((rel, 0, 0))
    sig = tuple(sig_parts)
    key = str(root)
    with _SYMBOL_CACHE_LOCK:
        hit = _SYMBOL_CACHE.get(key)
        if hit is not None and hit[0] == sig:
            _SYMBOL_CACHE.move_to_end(key)
            return hit[1]
    records: list = []
    for rel in code_files:
        try:
            text = fileio.read_text(root / rel)
            if len(text) > 2_000_000:
                continue
            suffix = Path(rel).suffix.lower()
            if suffix == ".py":
                records.extend(chunk_source(rel, text))
            elif suffix in LANG_BY_EXT and TS_AVAILABLE:
                records.extend(chunk_file_ts(rel, text, suffix))
        except (OSError, SyntaxError, ValueError, RuntimeError):
            continue
    with _SYMBOL_CACHE_LOCK:
        _SYMBOL_CACHE[key] = (sig, records)
        _SYMBOL_CACHE.move_to_end(key)
        while len(_SYMBOL_CACHE) > _SYMBOL_CACHE_MAX:
            _SYMBOL_CACHE.popitem(last=False)
    return records


def _symbol_hits(token: str, file: str | None, root: Path | None,
                 index=None) -> list:
    """Chunks defining `token` (exact qualname, dotted suffix, or member)."""
    records = _symbol_records(root, index)
    if not records and index is not None and hasattr(index, "find_symbol"):
        try:
            records = list(index.find_symbol(token) or [])
        except Exception:
            records = []
    if file:
        key = fileio.path_key(file)
        records = [c for c in records
                   if fileio.path_key(getattr(c, "file", "")) == key]
    want = token.strip()
    if not want:
        return []
    low = want.lower()
    hits = [c for c in records if getattr(c, "qualname", "") == want]
    if not hits:
        hits = [c for c in records
                if getattr(c, "qualname", "").lower() == low]
    if not hits:
        hits = [c for c in records
                if getattr(c, "qualname", "").lower().endswith("." + low)]
    if not hits:
        base = low.rsplit(".", 1)[-1]
        hits = [c for c in records
                if base in {str(m).lower()
                            for m in getattr(c, "members", ())}]
    # A split unit's continuation chunks all match the base qualname; keep
    # the first part only, which carries the signature and docstring.
    out, seen = [], set()
    for c in hits:
        key = (getattr(c, "file", ""), getattr(c, "qualname", ""),
               getattr(c, "start", 0), getattr(c, "end", 0))
        if key in seen or getattr(c, "part_of", ""):
            continue
        seen.add(key)
        out.append(c)
    return out


def _ast_symbol_span(root: Path | None, rel: str, token: str
                     ) -> tuple[int, int] | None:
    """Exact source span of `Class.method`/`method` via `chunker.locate_symbol_span`.

    A small class is indexed as one whole-class chunk, so a pin for one of its
    methods would otherwise quote the entire class. Delegating to
    `locate_symbol_span` gives the method its own definition boundary for
    Python as well as JS/TS/Go/Rust and other tree-sitter languages.
    """
    if root is None or not rel or not token:
        return None
    from .chunker import locate_symbol_span
    hit = locate_symbol_span(root / rel, token)
    if hit is None:
        return None
    return hit[0], hit[1]


def _symbol_pin(raw_token: str, token: str, chunk, root: Path | None
                ) -> PinnedContext | None:
    rel = getattr(chunk, "file", "")
    if not rel:
        return None
    start = int(getattr(chunk, "start", 0) or 0)
    end = int(getattr(chunk, "end", start) or start)
    if getattr(chunk, "kind", "") == "classheader":
        end = max(end, int(getattr(chunk, "scope_end", 0) or 0))
    span = _ast_symbol_span(root, rel, token)
    if span:
        start, end = span
    lines = _read_lines(root, rel)
    if lines:
        start = max(1, min(start or 1, len(lines)))
        end = max(start, min(end or start, len(lines)))
        content = "\n".join(lines[start - 1:end])
    else:
        content = str(getattr(chunk, "source", "") or "")
        if not content:
            return None
    name = token.strip()
    return PinnedContext(raw_token=raw_token, kind="symbol", path=rel,
                         symbol_name=name, start_line=start,
                         end_line=end, content=content)


def _file_pin(raw_token: str, rel: str, root: Path | None) -> PinnedContext:
    lines = _read_lines(root, rel)
    while lines and lines[-1] == "":
        lines.pop()
    content = "\n".join(lines)
    return PinnedContext(raw_token=raw_token, kind="file", path=rel,
                         start_line=1 if lines else 0,
                         end_line=len(lines), content=content)


def _session_pin(raw_token: str, session_ref: str, root: Path | None
                 ) -> list[PinnedContext]:
    """A closed session's bounded distilled summary as a pinned context block.

    The repo store is tried first and the global store second (the GUI's
    project-less mode), always through `distill_summary(max_chars=2400)` so a
    pin can never import a raw transcript or exceed the hard 4,000-char cap.
    """
    from . import config as config_mod
    from . import session_store
    roots: list[Path | None] = [root] if root is not None else [None]
    if root is not None:
        roots.append(None)
    for base in roots:
        if base is None:
            # Do not create an empty global store just to discover a missing
            # session; the fallback only matters when the file already exists.
            global_db = (config_mod.USER_STATE_DIR
                         / session_store.GLOBAL_SESSIONS_SUBDIR
                         / session_store.DB_NAME)
            if not global_db.exists():
                continue
        try:
            # WP-9101: read-only open -- a session pin only reads, so it must
            # never run DDL/migrations or create an empty sessions.db.
            with session_store.SessionStore(base, read_only=True) as store:
                rec = store.get_session(session_ref)
                if rec is None:
                    continue
                result = store.distill_summary(rec.session_id,
                                               max_chars=2400)
        except Exception:
            continue
        if not result.get("ok"):
            continue
        return [PinnedContext(
            raw_token=raw_token, kind="session", path="",
            symbol_name=str(result.get("session_id") or rec.session_id),
            start_line=0, end_line=0,
            content=str(result.get("summary") or ""))]
    return []


def _trim_token(token: str, *, quoted: bool = False) -> str:
    token = (token or "").strip()
    if quoted:
        return token
    while token and token[-1] in _TRAILING_PUNCT:
        token = token[:-1]
    return token


def _unquote_pin_ref(value: str) -> tuple[str, bool]:
    """Strip optional leading `@` and surrounding quotes from a pin ref."""
    text = str(value or "").strip()
    if text.startswith("@"):
        text = text[1:].strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ('"', "'"):
        inner = text[1:-1].replace('\\"', '"').replace("\\'", "'")
        return inner.strip(), True
    # Handle `"path with spaces.py":symbol`
    if text.startswith(('"', "'")):
        q = text[0]
        end = text.find(q, 1)
        if end > 1:
            head = text[1:end].replace('\\"', '"').replace("\\'", "'")
            tail = text[end + 1:]
            if tail.startswith(":"):
                return f"{head}:{_trim_token(tail[1:])}", True
            return head.strip(), True
    return _trim_token(text), False


def _extract_mentions(prompt: str) -> list[tuple[str, str, bool]]:
    """Extract ``(token, raw_token, quoted)`` mentions from `prompt`.

    Ignores email addresses and Python decorators inside fenced code blocks.
    """
    text = str(prompt or "")
    if not text:
        return []
    ignored = _decorator_spans(text)
    out: list[tuple[str, str, bool]] = []
    for match in _MENTION_RE.finditer(text):
        if any(a <= match.start() < b for a, b in ignored):
            continue
        if match.group(1) is not None:
            path_part = match.group(1).replace('\\"', '"').strip()
            sym_part = _trim_token(match.group(2) or "")
            token = f"{path_part}:{sym_part}" if sym_part else path_part
            raw = f'@"{path_part}"' + (f":{sym_part}" if sym_part else "")
            quoted = True
        elif match.group(3) is not None:
            path_part = match.group(3).replace("\\'", "'").strip()
            sym_part = _trim_token(match.group(4) or "")
            token = f"{path_part}:{sym_part}" if sym_part else path_part
            raw = f"@'{path_part}'" + (f":{sym_part}" if sym_part else "")
            quoted = True
        else:
            token = _trim_token(match.group(5) or "")
            raw = "@" + token if token else ""
            quoted = False
        if not token or not token.strip("."):
            continue
        out.append((token, raw, quoted))
    return out


def _resolve_token_detailed(
    token: str,
    raw_token: str,
    index_or_root,
    *,
    files: list[str] | None = None,
    source: str = "typed",
) -> tuple[list[PinnedContext], PinIssue | None]:
    root, index = _split_root_index(index_or_root)
    if files is None:
        files = _workspace_files(root, index)
    token = (token or "").strip()
    if not token or not token.strip("."):
        return [], None

    session_match = _SESSION_TOKEN_RE.match(token)
    if session_match:
        pins = _session_pin(raw_token, session_match.group(1), root)
        if pins:
            for p in pins:
                p.source = source
            return pins, None
        return [], PinIssue(
            raw_token=raw_token, token=token, reason="unresolved",
            detail=f"Session reference {raw_token} was not found.",
        )

    # Refuse sensitive/secret paths explicitly before file lookup.
    norm_check = fileio.normalise_rel(token.split(":", 1)[0]).strip("/")
    if norm_check and security.is_sensitive_path(norm_check):
        return [], PinIssue(
            raw_token=raw_token, token=token, reason="sensitive",
            detail=f"Refused sensitive path {raw_token} (secret/credential file).",
        )

    # `file.py:symbol` -- scope the symbol lookup to that file.
    if ":" in token:
        left, right = token.split(":", 1)
        rel, status, candidates = _resolve_file_detailed(left, files)
        if status == "ok" and rel:
            if not right.strip():
                pin = _file_pin(raw_token, rel, root)
                pin.source = source
                return [pin], None
            hits = _symbol_hits(right.strip(), rel, root, index)
            pins = [p for c in hits
                    for p in [_symbol_pin(raw_token, right.strip(), c, root)]
                    if p is not None]
            if pins:
                for p in pins:
                    p.source = source
                return pins, None
            pin = _file_pin(raw_token, rel, root)
            pin.source = source
            return [pin], None
        if status == "ambiguous":
            return [], PinIssue(
                raw_token=raw_token, token=token, reason="ambiguous",
                candidates=tuple(candidates),
                detail=(f"Ambiguous file reference {raw_token}; specify an "
                        f"exact relative path ({', '.join(candidates[:5])})."),
            )
        return [], PinIssue(
            raw_token=raw_token, token=token, reason="unresolved",
            candidates=tuple(candidates),
            detail=f"Unresolved reference {raw_token}.",
        )

    file_rel, file_status, file_candidates = _resolve_file_detailed(token, files)
    hits = _symbol_hits(token, None, root, index)
    file_like = (
        "/" in token
        or "\\" in token
        or token.startswith(".")
        or _has_known_extension(token)
        or (file_rel is not None and token.lower() == file_rel.lower())
    )
    if hits and not file_like:
        pins = [p for c in hits
                for p in [_symbol_pin(raw_token, token, c, root)]
                if p is not None]
        if pins:
            for p in pins:
                p.source = source
            return pins, None
    if file_status == "ok" and file_rel:
        pin = _file_pin(raw_token, file_rel, root)
        pin.source = source
        return [pin], None
    if file_status == "ambiguous":
        return [], PinIssue(
            raw_token=raw_token, token=token, reason="ambiguous",
            candidates=tuple(file_candidates),
            detail=(f"Ambiguous file reference {raw_token}; specify an exact "
                    f"relative path ({', '.join(file_candidates[:5])})."),
        )
    if hits:
        pins = [p for c in hits
                for p in [_symbol_pin(raw_token, token, c, root)]
                if p is not None]
        if pins:
            for p in pins:
                p.source = source
            return pins, None
    return [], PinIssue(
        raw_token=raw_token, token=token, reason="unresolved",
        candidates=tuple(file_candidates),
        detail=(f"Unresolved reference {raw_token}"
                + (f" (did you mean: {', '.join(file_candidates[:3])}?)"
                   if file_candidates else ".")),
    )


def _resolve_token(token: str, raw_token: str, index_or_root
                   ) -> list[PinnedContext]:
    pins, _issue = _resolve_token_detailed(token, raw_token, index_or_root)
    return pins


def _decorator_spans(prompt: str) -> list[tuple[int, int]]:
    """Character spans of decorator lines inside fenced Python code."""
    spans: list[tuple[int, int]] = []
    for block in _PY_FENCE_RE.finditer(prompt):
        start = block.start(1)
        pos = 0
        for line in block.group(1).splitlines(True):
            if line.lstrip().startswith("@") and len(line.lstrip()) > 1:
                spans.append((start + pos, start + pos + len(line)))
            pos += len(line)
    return spans


def _pin_key(pin: PinnedContext) -> tuple:
    return (pin.kind, fileio.path_key(pin.path), pin.symbol_name,
            pin.start_line, pin.end_line)


def _dedupe_pins(pins: list[PinnedContext]) -> list[PinnedContext]:
    out: list[PinnedContext] = []
    seen: set[tuple] = set()
    for pin in pins:
        key = _pin_key(pin)
        if key in seen:
            continue
        seen.add(key)
        out.append(pin)
    return out


def _normalize_unpinned_set(values, files: list[str]) -> tuple[set[str], list[str]]:
    """Resolve explicit unpin entries to normalized path keys and display paths."""
    if isinstance(values, str):
        values = [values]
    keys: set[str] = set()
    labels: list[str] = []
    for raw in values or ():
        if isinstance(raw, dict):
            raw = (raw.get("path") or raw.get("file")
                   or raw.get("insert") or raw.get("label") or "")
        tok, _quoted = _unquote_pin_ref(str(raw or ""))
        if not tok:
            continue
        path_part = tok.split(":", 1)[0]
        rel, status, _cands = _resolve_file_detailed(path_part, files)
        chosen = rel if status == "ok" and rel else fileio.normalise_rel(path_part).strip("/")
        key = fileio.path_key(chosen)
        if key:
            keys.add(key)
        tok_key = fileio.path_key(fileio.normalise_rel(tok).strip("/"))
        if tok_key:
            keys.add(tok_key)
        if chosen and chosen not in labels:
            labels.append(chosen)
    return keys, labels


def resolve_prompt_pins(
    prompt: str,
    index_or_root,
    *,
    explicit_refs=(),
    unpinned_refs=(),
    inserted_refs=(),
) -> PinResolution:
    """Resolve prompt `@` mentions and explicit pill pins with LH5 semantics.

    - Supports `@"src/mi módulo.py"`, `@docs/設計.md`, `@.editorconfig`, and
      exact relative paths for duplicate basenames without fuzzy substitution.
    - Distinguishes intentionally typed mentions (`source="typed"`) from
      UI-inserted pin tokens (`source="inserted"`) and pill refs (`source="pill"`).
    - Explicit unpin (`unpinned_refs`) removes forced inclusion for that file
      and records a disclosure that ordinary authorized retrieval can still
      find the file if needed.
    - Reports unresolved, ambiguous, and sensitive references in `issues`.
    """
    root, index = _split_root_index(index_or_root)
    files = _workspace_files(root, index)

    unpinned_keys, unpinned_labels = _normalize_unpinned_set(unpinned_refs, files)
    inserted_keys, _ = _normalize_unpinned_set(inserted_refs, files)

    def _is_unpinned(pin: PinnedContext) -> bool:
        if not unpinned_keys:
            return False
        if pin.path and fileio.path_key(pin.path) in unpinned_keys:
            return True
        tok, _q = _unquote_pin_ref(pin.raw_token)
        if tok and fileio.path_key(fileio.normalise_rel(tok).strip("/")) in unpinned_keys:
            return True
        return False

    pins: list[PinnedContext] = []
    issues: list[PinIssue] = []
    seen_issues: set[tuple[str, str]] = set()
    removed_unpinned: list[str] = []

    def _record_issue(issue: PinIssue | None) -> None:
        if issue is None:
            return
        ikey = (issue.reason, issue.token.lower())
        if ikey not in seen_issues:
            seen_issues.add(ikey)
            issues.append(issue)

    # 1. Prompt mentions (`source="typed"` unless matched in `inserted_refs`).
    for token, raw_token, _quoted in _extract_mentions(prompt):
        norm_tok = fileio.path_key(fileio.normalise_rel(token.split(":", 1)[0]).strip("/"))
        src = "inserted" if (inserted_keys and norm_tok in inserted_keys) else "typed"
        resolved, issue = _resolve_token_detailed(
            token, raw_token, index_or_root, files=files, source=src)
        if resolved:
            for p in resolved:
                if _is_unpinned(p):
                    if p.path and p.path not in removed_unpinned:
                        removed_unpinned.append(p.path)
                else:
                    pins.append(p)
        elif issue is not None:
            # If an explicitly unpinned inserted token doesn't resolve, skip noise.
            if not (src == "inserted" and norm_tok in unpinned_keys):
                _record_issue(issue)

    # 2. Explicit pill / API refs (`source="pill"`).
    if isinstance(explicit_refs, str):
        explicit_refs = [explicit_refs]
    for value in explicit_refs or ():
        if isinstance(value, dict):
            value = (value.get("insert") or value.get("label")
                     or value.get("path") or value.get("file") or "")
        token, _quoted = _unquote_pin_ref(str(value or ""))
        if not token:
            continue
        raw_token = format_pin_token(token) or ("@" + token)
        resolved, issue = _resolve_token_detailed(
            token, raw_token, index_or_root, files=files, source="pill")
        if resolved:
            for p in resolved:
                if _is_unpinned(p):
                    if p.path and p.path not in removed_unpinned:
                        removed_unpinned.append(p.path)
                else:
                    pins.append(p)
        else:
            _record_issue(issue)

    # Track all explicitly unpinned files (including those removed before
    # resolution so the caller always gets the disclosure).
    for lbl in unpinned_labels:
        if lbl not in removed_unpinned:
            removed_unpinned.append(lbl)

    disclosure = ""
    if removed_unpinned:
        disclosure = (
            "Explicitly unpinned (removed from forced context; ordinary "
            "authorized retrieval can still read these files if needed): "
            + ", ".join(removed_unpinned)
        )

    return PinResolution(
        pins=_dedupe_pins(pins),
        issues=issues,
        unpinned=removed_unpinned,
        disclosure=disclosure,
    )


def format_pin_issues(issues: list[PinIssue]) -> str:
    """Human-readable summary of unresolved/ambiguous/sensitive `@` pins."""
    if not issues:
        return ""
    lines = ["Pin reference notice:"]
    for issue in issues:
        lines.append(f"- {issue.detail or issue.raw_token}")
    return "\n".join(lines)


def parse_pinned_references(prompt: str, index_or_root
                            ) -> list[PinnedContext]:
    """Resolve `@file` and `@symbol` mentions in `prompt`.

    Supports unambiguous `@"src/mi módulo.py"`, `@docs/設計.md`, `@.editorconfig`,
    exact relative paths, unique basenames, and AST symbols (`Class.method`,
    `file.py:symbol`). Email addresses (`name@domain.com`) and decorator lines
    inside fenced Python blocks are ignored. Resolution order follows the
    prompt, and each resolved item is deduplicated by (kind, path, symbol,
    line span).
    """
    return resolve_prompt_pins(prompt, index_or_root).pins


def resolve_pinned_references(values, index_or_root) -> list[PinnedContext]:
    """Resolve an explicit `pinned` request list (`["@a.py", "Class.run"]`).

    A dict item from the GUI's autocomplete uses its `insert`, `label` or
    `path` field. Leading `@` and surrounding quotes are optional; order is
    preserved and duplicate resolutions collapse.
    """
    return resolve_prompt_pins("", index_or_root, explicit_refs=values).pins


def render_pinned_context(pins) -> str:
    """Prompt-ready `--- pinned ...` blocks, or "" when nothing resolved."""
    parts: list[str] = []
    for pin in pins or ():
        if pin.kind == "session":
            head = f"--- pinned session {pin.symbol_name}"
        elif pin.kind == "symbol":
            head = (f"--- pinned symbol {pin.symbol_name} "
                    f"({pin.path} L{pin.start_line}-{pin.end_line})")
        elif pin.kind == "skill":
            head = f"--- pinned skill {pin.symbol_name}"
            if pin.path and pin.path != "bundled":
                head += f" ({pin.path})"
        else:
            head = (f"--- pinned file {pin.path} "
                    f"(L{pin.start_line}-{pin.end_line})")
        parts.append(head + "\n" + (pin.content or ""))
    return "\n\n".join(parts)


def pinned_summary(pins) -> str:
    """`pedacito/llm.py, ScientificCalculator.evaluate_expression`."""
    labels: list[str] = []
    for pin in pins or ():
        label = (pin.symbol_name if pin.kind in ("symbol", "session")
                 else pin.path)
        if label and label not in labels:
            labels.append(label)
    return ", ".join(labels)


def _match_score(query: str, text: str) -> float:
    """A fast, deterministic fuzzy score (0 = no match)."""
    if not query:
        return 1.0
    q, t = query.lower(), text.lower()
    if not q or not t:
        return 0.0
    base = t.rsplit("/", 1)[-1]
    if t == q:
        return 100.0
    if base == q:
        return 96.0
    if t.endswith("/" + q):
        return 92.0
    if base.startswith(q):
        return 84.0
    if t.startswith(q):
        return 78.0
    if q in base:
        return 64.0 - min(20.0, (len(base) - len(q)) * 0.2)
    if q in t:
        return 54.0 - min(20.0, (len(t) - len(q)) * 0.1)
    # subsequence: `pdcgui` finds `pedacito/gui/server.py`
    pos = 0
    for ch in q:
        pos = t.find(ch, pos)
        if pos < 0:
            break
        pos += 1
    else:
        return 34.0
    # Prefilter before SequenceMatcher: ratio >= 0.55 is impossible if
    # length ratio or character-set overlap is below threshold.
    lq, lt = len(q), len(t)
    if (2 * min(lq, lt)) / (lq + lt) < 0.55:
        return 0.0
    if (2 * len(set(q) & set(t))) / (lq + lt) < 0.30:
        return 0.0
    ratio = difflib.SequenceMatcher(None, q, t).ratio()
    return ratio * 40.0 if ratio >= 0.55 else 0.0


def suggest_context(index_or_root, query: str = "", limit: int = 20) -> list[dict]:
    """Fast autocomplete entries for the GUI's `@` menu.

    Returns up to `limit` dicts shaped `{"kind", "label", "insert", "detail"}`
    for workspace files and indexed AST symbols, sorted by a fuzzy score.
    """
    root, index = _split_root_index(index_or_root)
    q = str(query or "").strip().lstrip("@")
    try:
        limit = max(1, min(50, int(limit or 20)))
    except (TypeError, ValueError):
        limit = 20
    if index is not None and getattr(index, "files", None):
        files = sorted(index.files)
    else:
        files = _workspace_files(root, index)

    scored: list[tuple[float, int, dict]] = []
    for rel in files:
        score = _match_score(q, rel)
        if score <= 0:
            continue
        scored.append((score, 0, {
            "kind": "file", "label": rel, "insert": "@" + rel,
            "detail": "workspace file"}))
    seen_symbols: set[str] = set()
    for chunk in _symbol_records(root, index):
        if getattr(chunk, "kind", "") in ("module", "reference"):
            continue
        if getattr(chunk, "part_of", ""):
            continue
        name = str(getattr(chunk, "qualname", "") or "")
        if not name or name in seen_symbols:
            continue
        score = _match_score(q, name)
        # A symbol's file is useful context in the query too.
        if score <= 0 and getattr(chunk, "file", ""):
            score = _match_score(q, str(chunk.file)) * 0.8
        seen_symbols.add(name)
        if score > 0:
            detail = (f"{chunk.file}:{chunk.start}-{chunk.end} "
                      f"{getattr(chunk, 'kind', 'symbol')}")
            scored.append((score, 1, {
                "kind": "symbol", "label": name, "insert": "@" + name,
                "detail": detail}))
        # A small class is indexed whole; its methods are still AST symbols a
        # user can pin (`@Class.method`). Offer them as first-class entries.
        members = getattr(chunk, "members", ()) or ()
        for member in members:
            child = f"{name}.{member}"
            if child in seen_symbols:
                continue
            child_score = _match_score(q, child)
            if child_score <= 0:
                continue
            seen_symbols.add(child)
            scored.append((child_score, 1, {
                "kind": "symbol", "label": child,
                "insert": "@" + child,
                "detail": f"{chunk.file} (method of {name})"}))
    scored.sort(key=lambda row: (-row[0], row[1], len(row[2]["label"]),
                                 row[2]["label"].lower()))
    return [row[2] for row in scored[:limit]]
