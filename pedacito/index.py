"""Index construction, persistence, and tiered rendering.

    idx = build(["src", "README.md"], cfg, client=llm_client, root=project_root)
    text, tier = idx.map_for_prompt(cfg)         # what goes in every prompt
    idx = reindex_file(idx, "src/app.py", cfg)   # after an edit

An Index has a static layer from the chunkers (chunker.py, chunker_ts.py,
references.py: exact, free) and a semantic layer of one-line LLM summaries
(slow, cached, rationed).

The map goes into every prompt, so rendering is tiered: the flat map (every
unit with its summary) when it fits the token budget, else one card per file,
else one card per directory. The model descends with `outline` and `read`.

Summarisation is rationed: only undocumented top-level units above a length
threshold are summarised (methods are covered by their class summary plus
signature), which cut a 570-unit stdlib sample from 442 calls to 76.
"""

from __future__ import annotations

import ast
import hashlib
import json
import logging
import os
import posixpath
import re
import sqlite3
import sys
import tempfile
import threading
import unicodedata
from collections import defaultdict
from pathlib import Path

from . import fileio, index_store, testlinks
from . import imports as imports_mod
from .chunker import Chunk, chunk_source
from .imports import raw_imports
from .llm import CancelledError, LLMError, ModelLoadError, estimate_tokens
from .references import chunk_reference
from .select import (
    CODE_EXTS,
    EXTENSIONLESS_NAMES,
    PY_EXTS,
    REFERENCE_EXTS,
    UNITY_TEXT_EXTS,
    Matcher,
    is_text_unity_asset,
    select,
)

logger = logging.getLogger(__name__)
_BEST_EFFORT_ERRORS = (
    OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError,
    ImportError, SyntaxError, sqlite3.Error,
)

INDEX_DIR = ".pedacito"
CACHE_FILE = "summaries.json"
# Legacy pre-FTS5 index blob: kept only so `Index.load` can recognise a
# project that still carries one and emit an upgrade notice. SQLite
# (`.pedacito/index.db`) is the sole persistence format since v0.6.0.
INDEX_FILE = "index.json"
BACKUP_DIR = "backups"
SESSION_DIR = "sessions"


def file_hash(path: Path) -> str:
    """Short content hash of a file's raw bytes ("" if unreadable)."""
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()[:16]
    except OSError:
        return ""


def file_stat(path: Path) -> "list[int] | None":
    """[mtime_ns, size] of a file, or None when it cannot be stat-ed. The
    cheap freshness prefilter for `Index.stale()`: only a stat mismatch pays
    for a content hash."""
    try:
        st = path.stat()
        return [st.st_mtime_ns, st.st_size]
    except OSError:
        return None


def state_dir(root: Path, *parts: str) -> Path:
    """Path under the active instance's project state dir with subpaths.

    Personal (no instance selected) remains ``<root>/.pedacito``; named and
    temporary instances isolate project state under
    ``<root>/.pedacito/instances/<name>``.
    """
    from . import instance_paths
    d = instance_paths.project_state_dir(Path(root))
    for p in parts:
        d = d / p
    return d


# Files/folders that mark a project root when walking upward from a path that
# lives inside the current working directory (BUG-007). A `.pedacito` state
# dir counts too: once a project has been indexed it must keep anchoring there.
_PROJECT_MARKERS = (
    ".git", ".pedacito", ".pedacito.toml", ".pedacitoignore",
    "pyproject.toml", "package.json", "Cargo.toml", "go.mod",
)


def _has_project_marker(d: Path) -> bool:
    """True when directory `d` contains a file/folder that marks a project root."""
    try:
        return any((d / name).exists() for name in _PROJECT_MARKERS)
    except OSError:
        return False


def _cwd_has_files(d: Path) -> bool:
    """True when `d` holds at least one regular file directly (a markerless
    project root: source files at the top level, even without `.git` etc.)."""
    try:
        return any(p.is_file() for p in d.iterdir())
    except OSError:
        return False


def infer_root(paths: list[str]) -> Path:
    """Project root when --root wasn't given.

    Every path (whether inside the current working directory or an external
    repository subpath) walks upward past ``cwd`` to the nearest enclosing
    project root (a folder carrying ``.git``, ``.pedacito``,
    ``.pedacito.toml``, ``.pedacitoignore``, ``pyproject.toml``,
    ``package.json``, ``Cargo.toml`` or ``go.mod``) -- preventing duplicate
    ``.pedacito/`` state folders inside subdirectories. With no marker
    anywhere up the tree, a markerless ``cwd`` with regular files anchors at
    ``cwd`` for in-cwd paths, while standalone paths keep the
    common-ancestor / single-path-parent rule.
    """
    if isinstance(paths, str):
        # A command whose positional is optional (`rpc`) hands one string;
        # iterating it as a sequence of characters resolved the root to `/`.
        paths = [paths]
    resolved = []
    for p in paths:
        q = Path(p).expanduser().resolve()
        resolved.append(q if q.is_dir() else q.parent)
    if not resolved:
        return Path.cwd().resolve()

    cwd = Path.cwd().resolve()

    def _inside_cwd(path: Path) -> bool:
        try:
            path.relative_to(cwd)
            return True
        except ValueError:
            return False

    # Walk upward from each path (past cwd, including external repo subpaths)
    # to the nearest enclosing project root marker, never climbing into
    # filesystem/home/shared-temp roots (e.g. `/`, `~`, `/tmp`) which can
    # carry stray `.pedacito` folders from unrelated runs.
    import tempfile
    stop_ancestors = {Path("/")}
    for base in (Path.home(), Path(tempfile.gettempdir()), Path("/tmp"), Path("/var/tmp")):
        try:
            stop_ancestors.add(base.resolve())
        except OSError:
            pass

    candidates: list[Path] = []
    for r in resolved:
        cur = r
        while True:
            if cur in stop_ancestors:
                break
            if _has_project_marker(cur):
                candidates.append(cur)
                break
            nxt = cur.parent
            if nxt == cur:
                break
            cur = nxt
    if candidates:
        # The deepest marker is the tightest enclosing project.
        return max(candidates, key=lambda c: len(c.parts))

    # No marker anywhere up the tree. If every path is inside CWD and CWD
    # itself looks like a markerless project (has source files at top level),
    # anchor there -- `pdc ask tests/foo.py` from a markerless project root
    # must not re-root at `tests/`. Otherwise (a standalone file in an empty
    # temp dir) fall through to the common-ancestor / single-path-parent rule.
    if all(_inside_cwd(r) for r in resolved) and _cwd_has_files(cwd):
        return cwd

    if len(resolved) == 1:
        return resolved[0]
    try:
        return Path(os.path.commonpath([str(r) for r in resolved]))
    except ValueError:
        # Different Windows drives have no common path. Fall back to the first.
        return resolved[0]


TOP_KINDS = ("function", "class", "classheader", "module")

SUMMARY_SYSTEM = (
    "You summarise source code for a lookup index. Given one unit of code, reply with "
    "ONE sentence (two at most) describing what it does and any non-obvious assumption, "
    "side effect, or external dependency it has. Do not restate the signature. Do not "
    "list parameters. Do not use bullet points, markdown, or a preamble. Start directly "
    "with a verb."
)

FILE_SUMMARY_SYSTEM = (
    "You summarise a source file for a lookup index. You are given the module's "
    "skeleton: its imports and the signatures of everything it defines. Reply with TWO "
    "sentences: what this module is responsible for, and what another part of the system "
    "would come here to do. Do not list the functions back. No markdown, no preamble."
)

# Phrasings a small local model echoes back from the summariser system/user
# prompt (or its reasoning meta) instead of producing a real summary. All
# matched case-insensitively on the whole summary text (BUG-10).
_PROMPT_ECHO_PHRASES = (
    "you summarise source code",
    "you summarize source code",
    "summarise source code for",
    "summarize source code for",
    "given one unit of code",
    "reply with one sentence",
    "reply with one sentence (two at most)",
    "one sentence (two at most)",
    "we need to respond to user",
    "we need answer user",
    "we need to answer the user",
    "the user wants me to summarize",
    "lookup index. one sentence",
    "lookup index. one sentence (two at most)",
)


_ECHO_ZERO_WIDTH = ("\u200b", "\u200c", "\u200d", "\ufeff")
_ECHO_WS = re.compile(r"\s+")
_IDENT_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{2,}")
_STOP_LEX_TOKENS = frozenset({
    "src", "lib", "pkg", "app", "test", "tests", "spec", "specs",
    "init", "__init__", "main", "__main__", "mod", "index", "util", "utils",
    "helper", "helpers", "common", "core", "base", "types", "config",
})


def _git_dir_for(root: Path) -> Path | None:
    """Locate ``.git`` dir for ``root`` without spawning subprocesses."""
    stop_ancestors = {Path("/")}
    for base in (Path.home(), Path(tempfile.gettempdir()), Path("/tmp"), Path("/var/tmp")):
        try:
            stop_ancestors.add(base.resolve())
        except OSError:
            pass
    try:
        cur = Path(root).resolve()
    except OSError:
        return None
    while True:
        if cur in stop_ancestors:
            break
        dot_git = cur / ".git"
        try:
            if dot_git.is_dir():
                return dot_git
            if dot_git.is_file():
                raw = dot_git.read_text(encoding="utf-8", errors="replace").strip()
                if raw.lower().startswith("gitdir:"):
                    target = Path(raw.split(":", 1)[1].strip())
                    if not target.is_absolute():
                        target = (cur / target).resolve()
                    if target.is_dir():
                        return target
        except OSError:
            pass
        nxt = cur.parent
        if nxt == cur:
            break
        cur = nxt
    return None


def _read_git_head_sig(root: Path) -> tuple[str, str]:
    """Return ``(short_sha, branch)`` for ``root``, or ``('', '')`` outside git."""
    git_dir = _git_dir_for(root)
    if git_dir is None:
        return ("", "")
    head_file = git_dir / "HEAD"
    try:
        text = head_file.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ("", "")
    if not text:
        return ("", "")
    if text.startswith("ref:"):
        ref = text[4:].strip()
        branch = ref[len("refs/heads/"):] if ref.startswith("refs/heads/") else ref
        sha = ""
        ref_file = git_dir / ref
        try:
            if ref_file.is_file():
                sha = ref_file.read_text(encoding="utf-8", errors="replace").strip()[:7]
        except OSError:
            pass
        if not sha:
            packed = git_dir / "packed-refs"
            try:
                if packed.is_file():
                    for line in packed.read_text(encoding="utf-8", errors="replace").splitlines():
                        line = line.strip()
                        if not line or line.startswith(("#", "^")):
                            continue
                        parts = line.split()
                        if len(parts) >= 2 and parts[1] == ref:
                            sha = parts[0][:7]
                            break
            except OSError:
                pass
        if not sha:
            try:
                from . import gitinfo
                sha = gitinfo.head(root)
            except _BEST_EFFORT_ERRORS:
                sha = ""
        return (sha, branch)
    return (text[:7], "")


def _encode_git_head(sig: tuple[str, str]) -> str:
    sha, branch = sig
    if not sha and not branch:
        return ""
    return f"{sha}@{branch}"


def _decode_git_head(raw: str) -> tuple[str, str]:
    text = str(raw or "").strip()
    if not text:
        return ("", "")
    if "@" in text:
        sha, _, branch = text.partition("@")
        return (sha, branch)
    return (text, "")


def _path_tokens(rel: str) -> set[str]:
    """Meaningful lowercase stem/directory tokens for lexical filename matching."""
    clean = rel.replace("\\", "/")
    base = posixpath.basename(clean)
    stem = base.rsplit(".", 1)[0] if "." in base else base
    # Split camelCase before punctuation splitting.
    expanded = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", stem)
    # Strip common test affixes so test_foo_bar matches foo_bar.
    low_stem = expanded.lower()
    for prefix in ("test_",):
        if low_stem.startswith(prefix):
            low_stem = low_stem[len(prefix):]
    for suffix in ("_test", "_spec", ".test", ".spec"):
        if low_stem.endswith(suffix):
            low_stem = low_stem[:-len(suffix)]
    toks = {
        tok for tok in re.split(r"[^a-z0-9]+", low_stem)
        if len(tok) >= 3 and tok not in _STOP_LEX_TOKENS
    }
    return toks


def _is_prompt_echo_summary(text: str) -> bool:
    """True when a model "summary" is really the summariser prompt echoed back
    (or reasoning meta about it) rather than a one-sentence description of the
    code unit. An empty/whitespace text is also treated as echo -- there is
    nothing worth caching (BUG-10)."""
    s = text or ""
    if not s.strip():
        return True
    # Normalise so whitespace/Unicode mutations cannot bypass the guard: NFKC
    # compatibility folding collapses fullwidth/ligature forms, zero-width and
    # format characters become word separators (a model can sprinkle `\u200b`
    # between words to evade a substring match), and all runs of whitespace
    # become a single space before the case-insensitive phrase match
    # (R2-BUG-05).
    s = unicodedata.normalize("NFKC", s)
    s = "".join(" " if ch in _ECHO_ZERO_WIDTH or unicodedata.category(ch) == "Cf"
                else ch for ch in s)
    low = _ECHO_WS.sub(" ", s).strip().lower()
    if not low:
        return True
    return any(phrase in low for phrase in _PROMPT_ECHO_PHRASES)


class Index:
    """A project's chunk collection plus derived summaries, with query and
    rendering methods for the agent's tool loop and prompt construction.

    Mutations (`replace_file`, `forget`) update the lookup tables, the BM25
    index and the generation counter incrementally; derived structures (graph,
    rendered maps) key off `generation`, so they are rebuilt only when the
    index really changed."""

    def __init__(self, root: Path, chunks: list[Chunk],
                 file_summaries: dict[str, str] | None = None,
                 file_hashes: dict[str, str] | None = None,
                 file_stats: dict[str, list] | None = None,
                 file_imports: dict[str, list[str]] | None = None,
                 *,
                 _lazy_store: bool = False,
                 _file_is_ref: dict[str, bool] | None = None,
                 _git_head: tuple[str, str] | None = None,
                 _exts: set[str] | None = None,
                 _scan_roots: list[Path] | None = None):
        """Build an Index in memory from a flat list of chunks. Prefer
        `build()` or `Index.load()`."""
        # WP-8102: one reentrant lock guards every mutation, derived-cache
        # build, and read so daemon, GUI tabs, ACP sessions and IndexWatcher
        # can share an Index without corrupting its lookup tables. Lock
        # ordering: Index._lock may be held while opening an IndexStore, but
        # never the reverse, so it cannot deadlock against the store.
        self._lock = threading.RLock()
        self.root = root
        self._all_chunks_loaded = not _lazy_store
        self._chunks: list[Chunk] = list(chunks) if not _lazy_store else []
        self.file_summaries = file_summaries or {}
        # content hash per file at index time: line ranges are only valid
        # against the bytes they were computed from
        self.file_hashes = file_hashes or {}
        # [mtime_ns, size] per file at index time (fast path for stale())
        self.file_stats = file_stats or {}
        # full import specifiers per file (the graph's raw material); a file
        # missing here is read lazily by `imports_of`
        self.file_imports = file_imports or {}
        # set by stale() when stat entries were refreshed without content
        # changes; callers persist the index so the next run skips the hashes
        self.stats_refreshed = False
        # the exact rel paths whose [mtime_ns, size] was refreshed by stale()
        # without a content change (stat-only updates). Callers persist ONLY
        # these (plus changed/missing/added) via save_files() instead of a
        # full save().
        self.refreshed_stat_files: list[str] = []
        # populated by stale() / reconcile_git_head() when files are added or
        # renamed on disk since the last index build/load.
        self.added_files: list[str] = []
        self.renamed_files: list[tuple[str, str]] = []
        self._exts: set[str] | None = set(_exts) if _exts is not None else None
        self._scan_roots: list[Path] | None = (
            list(_scan_roots) if _scan_roots is not None else None
        )
        self._git_head: tuple[str, str] = (
            tuple(_git_head) if _git_head is not None
            else _read_git_head_sig(Path(root))
        )
        # bumped by every mutation; derived caches key off it
        self.generation = 0
        # Cached COUNT(*) for a lazily-loaded index; invalidated by mutations.
        # Never populated by hydrating `self.chunks`.
        self._chunk_count_cache: int | None = None
        # (file::qualname) of units whose summary predates their last edit
        self.stale_summaries: set[str] = set()
        self._by_file: dict[str, list[Chunk]] = defaultdict(list)
        if not _lazy_store:
            for c in self._chunks:
                self._by_file[c.file].append(c)
            for v in self._by_file.values():
                v.sort(key=lambda c: c.start)
            self._known_files: set[str] = {
                f for f, v in self._by_file.items() if v}
            self._loaded_files: set[str] = set(self._known_files)
            self._file_is_ref: dict[str, bool] = {
                f: all(c.kind == "reference" for c in v)
                for f, v in self._by_file.items() if v
            }
        else:
            self._file_is_ref = dict(_file_is_ref or {})
            self._known_files = set(self._file_is_ref.keys())
            self._loaded_files = set()
        self._files_sorted: "list[str] | None" = None
        self._bm25 = None
        self._graph = None
        self._graph_gen = -1
        self._map_cache: dict = {}
        # Incremental file/symbol edge caches (WP-9311).
        self._edges_out: dict[str, set[tuple[str, str, str]]] = defaultdict(set)
        self._edges_in: dict[str, set[tuple[str, str, str]]] = defaultdict(set)
        self._def_files: dict[str, set[str]] = defaultdict(set)
        self._qual_def_files: dict[str, set[str]] = defaultdict(set)
        self._import_stem_index: dict[str, set[str]] = defaultdict(set)
        self._dirty_edge_files: set[str] = set()
        self._retired_edge_files: set[str] = set()
        self._last_staleness_sig: tuple | None = None
        self._file_set_cache = None
        self._py_suffix_cache: dict[str, list[str]] | None = None
        self._test_maps_cache: tuple[dict, dict] | None = None
        # An optional open SQLite backing store (index_store.IndexStore) that
        # `close()` releases; load/save use short-lived stores instead, so this
        # is usually None.
        self._store = None
        # Optional cancellation token checked between files during save/save_files
        # (the GUI sets it to the active job's cancel_event before a long refresh).
        self.cancel_event = None
        self._build_symbol_caches()
        self._build_initial_edges()

    @property
    def chunks(self) -> list[Chunk]:
        """All indexed chunks, hydrated lazily from SQLite on first access
        when loaded via ``Index.load``."""
        with self._lock:
            if not self._all_chunks_loaded:
                self._ensure_all_chunks_loaded()
            return self._chunks

    @chunks.setter
    def chunks(self, value: list[Chunk]) -> None:
        with self._lock:
            self._chunks = list(value)
            self._all_chunks_loaded = True

    @property
    def chunk_count(self) -> int:
        """Number of indexed chunks without forcing lazy hydration.

        A lazily loaded index answers from a cached ``COUNT(*)`` over the
        SQLite store; touching ``self.chunks`` here would hydrate every chunk
        row and rebuild the symbol/call caches while holding ``_lock``, which
        freezes status/snapshot polling for large projects.
        """
        if self._all_chunks_loaded:
            return len(self._chunks)
        cached = self._chunk_count_cache
        if cached is not None:
            return cached
        count: int | None = None
        try:
            db_path = state_dir(self.root, index_store.INDEX_DB_FILE)
            if db_path.exists():
                with index_store.IndexStore(self.root, read_only=True) as store:
                    count = int(store.stats().chunk_count)
        except _BEST_EFFORT_ERRORS as exc:
            logger.debug("Could not count chunks for %s: %s", self.root, exc)
        if count is None:
            # No usable store: only the already-loaded files are knowable.
            count = sum(len(v) for v in self._by_file.values())
        self._chunk_count_cache = count
        return count

    def _ensure_all_chunks_loaded(self) -> None:
        """Load any not-yet-loaded file chunks from ``.pedacito/index.db``."""
        if self._all_chunks_loaded:
            return
        db_path = state_dir(self.root, index_store.INDEX_DB_FILE)
        unloaded = self._known_files - self._loaded_files
        if unloaded and db_path.exists():
            try:
                with index_store.IndexStore(self.root, read_only=True) as store:
                    db_chunks = store.get_all_chunks()
            except _BEST_EFFORT_ERRORS as exc:
                logger.debug("Could not lazy-load chunks from %s: %s",
                             self.root, exc)
                return
            by_file: dict[str, list[Chunk]] = defaultdict(list)
            for c in db_chunks:
                if c.file in unloaded:
                    by_file[c.file].append(c)
            for rel in unloaded:
                file_chunks = sorted(by_file.get(rel, []),
                                     key=lambda c: c.start)
                if file_chunks:
                    self._by_file[rel] = file_chunks
                    self._cache_chunks(file_chunks)
                    self._cache_chunk_defs(file_chunks)
                self._loaded_files.add(rel)
        self._chunks = [
            c for rel in sorted(self._by_file) for c in self._by_file[rel]
        ]
        self._all_chunks_loaded = True
        self._build_initial_edges()

    def _ensure_file_loaded(self, rel: str) -> None:
        """Load one file's chunks from ``.pedacito/index.db`` on demand."""
        if (self._all_chunks_loaded or rel in self._loaded_files
                or rel not in self._known_files):
            return
        db_path = state_dir(self.root, index_store.INDEX_DB_FILE)
        if not db_path.exists():
            self._loaded_files.add(rel)
            return
        try:
            with index_store.IndexStore(self.root, read_only=True) as store:
                file_chunks = store.get_chunks_for_file(rel)
        except _BEST_EFFORT_ERRORS as exc:
            logger.debug("Could not lazy-load chunks for %s: %s", rel, exc)
            return
        file_chunks.sort(key=lambda c: c.start)
        if file_chunks:
            self._by_file[rel] = file_chunks
            self._cache_chunks(file_chunks)
            self._cache_chunk_defs(file_chunks)
        self._loaded_files.add(rel)

    # ------------------------------------------------------------- lookups
    def _build_symbol_caches(self) -> None:
        """Lookup dicts that keep find_symbol/callers_of off a linear scan."""
        self._by_qualname: dict[str, list[Chunk]] = {}
        self._by_suffix: dict[str, list[Chunk]] = {}
        self._by_call: dict[str, list[Chunk]] = {}
        if self._chunks:
            self._cache_chunks(self._chunks)

    def _cache_chunks(self, chunks) -> None:
        for c in chunks:
            self._by_qualname.setdefault(c.qualname, []).append(c)
            # every dotted suffix of the lower-cased qualname
            parts = c.qualname.lower().split(".")
            for i in range(len(parts)):
                self._by_suffix.setdefault(".".join(parts[i:]), []).append(c)
            for name in c.calls:
                self._by_call.setdefault(name, []).append(c)

    def _uncache_chunks(self, chunks) -> None:
        dead = {id(c) for c in chunks}
        touched: list[tuple[dict, str]] = []
        seen: set[tuple[int, str]] = set()

        def touch(table: dict, key: str) -> None:
            if (id(table), key) not in seen:
                seen.add((id(table), key))
                touched.append((table, key))

        for c in chunks:
            touch(self._by_qualname, c.qualname)
            parts = c.qualname.lower().split(".")
            for i in range(len(parts)):
                touch(self._by_suffix, ".".join(parts[i:]))
            for name in c.calls:
                touch(self._by_call, name)
        for table, key in touched:
            lst = table.get(key)
            if lst is None:
                continue
            lst[:] = [x for x in lst if id(x) not in dead]
            if not lst:
                del table[key]

    # ------------------------------------------------- incremental edges
    @staticmethod
    def _chunk_def_names(c: Chunk) -> tuple[str, list[str]]:
        """Return ``(base_qualname, [bare_or_member_names])`` for a defining chunk."""
        if c.kind in ("module", "reference") or c.qualname in ("module", "__trailing__"):
            return "", []
        base_q = c.qualname.split("#")[0]
        bare = base_q.split(".")[-1]
        names: list[str] = [bare] if bare else []
        if c.kind == "class" and c.members:
            for mem in c.members:
                if mem:
                    names.append(mem)
        return base_q, names

    def _cache_chunk_defs(self, chunks) -> None:
        for c in chunks:
            base_q, names = self._chunk_def_names(c)
            if not base_q:
                continue
            self._qual_def_files[base_q].add(c.file)
            for nm in names:
                self._def_files[nm].add(c.file)
            if c.kind == "class" and c.members:
                for mem in c.members:
                    if mem:
                        self._qual_def_files[f"{base_q}.{mem}"].add(c.file)

    def _rebuild_defs_for_file(self, rel: str) -> None:
        """Rebuild ``_def_files`` / ``_qual_def_files`` membership for ``rel``."""
        for tbl in (self._def_files, self._qual_def_files):
            empty_keys: list[str] = []
            for k, files in tbl.items():
                if rel in files:
                    files.discard(rel)
                    if not files:
                        empty_keys.append(k)
            for k in empty_keys:
                del tbl[k]
        chunks = self._by_file.get(rel)
        if chunks:
            self._cache_chunk_defs(chunks)

    def _uncache_file_defs(self, rel: str, old_chunks: list[Chunk]) -> None:
        """O(chunks in rel) removal of ``rel`` from ``_def_files``/``_qual_def_files``."""
        touched_bare: set[str] = set()
        touched_qual: set[str] = set()
        for c in old_chunks:
            base_q, names = self._chunk_def_names(c)
            if not base_q:
                continue
            touched_qual.add(base_q)
            touched_bare.update(names)
            if c.kind == "class" and c.members:
                for mem in c.members:
                    if mem:
                        touched_qual.add(f"{base_q}.{mem}")
        # Re-add any remaining chunks of rel if called mid-update; normally rel is popped first.
        for nm in touched_bare:
            s = self._def_files.get(nm)
            if s is not None:
                s.discard(rel)
                if not s:
                    del self._def_files[nm]
        for q in touched_qual:
            s = self._qual_def_files.get(q)
            if s is not None:
                s.discard(rel)
                if not s:
                    del self._qual_def_files[q]

    def _index_import_stems(self, rel: str, specs: list[str], *, remove: bool = False) -> None:
        for spec in specs:
            clean = spec.strip().lstrip(".")
            if not clean:
                continue
            tail = clean.replace("/", ".").split(".")[-1]
            if not tail:
                continue
            if remove:
                s = self._import_stem_index.get(tail)
                if s is not None:
                    s.discard(rel)
                    if not s:
                        del self._import_stem_index[tail]
            else:
                self._import_stem_index[tail].add(rel)

    def _invalidate_path_caches(self) -> None:
        self._file_set_cache = None
        self._py_suffix_cache = None
        self._test_maps_cache = None

    def _ensure_path_caches(self) -> tuple[imports_mod.FileSet, dict[str, list[str]]]:
        if self._file_set_cache is None or self._py_suffix_cache is None:
            files = self._known_files
            fs = imports_mod.FileSet(files)
            py_suf: dict[str, list[str]] = {}
            for f in files:
                _alias, bare = imports_mod.split_repo_key(f)
                low = bare.lower()
                if not (low.endswith(".py") or low.endswith(".pyi")):
                    continue
                stem = bare.rsplit(".", 1)[0]
                parts = stem.split("/")
                for i in range(len(parts)):
                    key = "/".join(parts[i:])
                    py_suf.setdefault(key, []).append(f)
            for k, lst in py_suf.items():
                if len(lst) > 1:
                    lst.sort()
            self._file_set_cache = fs
            self._py_suffix_cache = py_suf
        return self._file_set_cache, self._py_suffix_cache

    def _get_test_maps(self) -> tuple[dict, dict]:
        if self._test_maps_cache is None:
            self._test_maps_cache = testlinks.build_maps(self._known_files)
        return self._test_maps_cache

    def _resolve_import_fast(self, rel: str, spec: str) -> list[str]:
        """O(1)-amortized import resolution matching ``imports.resolve``."""
        fs, py_suf = self._ensure_path_caches()
        _alias, bare = imports_mod.split_repo_key(rel)
        ext = bare.rsplit(".", 1)[-1].lower() if "." in bare else ""
        if ext in ("py", "pyi") and not fs.package_map:
            level = len(spec) - len(spec.lstrip("."))
            name = spec.lstrip(".")
            if level:
                base = posixpath.dirname(bare)
                for _ in range(level - 1):
                    base = posixpath.dirname(base)
                path = posixpath.join(base, name.replace(".", "/")) if name else base
                return imports_mod._resolve_relative_file(
                    fs, posixpath.normpath(path), (".py",))
            path = name.replace(".", "/")
            exact = imports_mod._resolve_relative_file(fs, path, (".py",))
            if exact:
                return exact
            hits = py_suf.get(path)
            if not hits:
                hits = py_suf.get(path + "/__init__")
            return hits[:1] if hits else []
        return imports_mod.resolve(rel, spec, fs)

    def _set_file_edges(self, rel: str, new_edges: set[tuple[str, str, str]]) -> None:
        old_edges = self._edges_out.pop(rel, ())
        for dst, kind, sym in old_edges:
            in_set = self._edges_in.get(dst)
            if in_set is not None:
                in_set.discard((rel, kind, sym))
                if not in_set:
                    del self._edges_in[dst]
        if new_edges:
            self._edges_out[rel] = new_edges
            for dst, kind, sym in new_edges:
                self._edges_in[dst].add((rel, kind, sym))

    def _retire_edges_for(self, rel: str, *, include_incoming: bool = False) -> bool:
        """Retire in-memory edges for ``rel``; return True if anything was retired."""
        retired = False
        if rel in self._edges_out:
            self._set_file_edges(rel, set())
            retired = True
        if include_incoming and rel in self._edges_in:
            incoming = list(self._edges_in.pop(rel, ()))
            for src, kind, sym in incoming:
                out_set = self._edges_out.get(src)
                if out_set is not None:
                    out_set.discard((rel, kind, sym))
                    if not out_set:
                        del self._edges_out[src]
            retired = True
        if rel not in self._retired_edge_files:
            self._retired_edge_files.add(rel)
            retired = True
        return retired

    def _extract_edges_for_file(
        self,
        rel: str,
        *,
        db_defs: dict[str, set[str]] | None = None,
    ) -> set[tuple[str, str, str]]:
        """Compute outgoing ``(dst_file, edge_kind, symbol_name)`` edges for ``rel``."""
        if rel not in self._known_files:
            return set()
        edges: set[tuple[str, str, str]] = set()
        imp_targets: set[str] = set()
        for spec in self.file_imports.get(rel, ()):
            for dst in self._resolve_import_fast(rel, spec):
                if dst != rel and dst in self._known_files:
                    edges.add((dst, "import", spec))
                    imp_targets.add(dst)

        mods_by_stem, _tests_by_stem = self._get_test_maps()
        is_t, stem, fam = testlinks.classify(rel)
        if is_t and fam and stem:
            for mod_rel in mods_by_stem.get((stem, fam), ()):
                if mod_rel != rel and mod_rel in self._known_files:
                    edges.add((mod_rel, "test", stem))

        chunks = self._by_file.get(rel, ())
        for c in chunks:
            if c.kind == "reference" or not c.calls:
                continue
            for call_name in c.calls:
                if "." in call_name:
                    parts = call_name.split(".")
                    base = parts[-1]
                    owners = set(self._qual_def_files.get(call_name, ()))
                    if not owners and len(parts) >= 2:
                        owners = set(self._qual_def_files.get(".".join(parts[-2:]), ()))
                    if not owners:
                        owners = set(self._def_files.get(base, ()))
                    if not owners and db_defs:
                        owners = set(db_defs.get(call_name.lower(), ())) | set(
                            db_defs.get(base.lower(), ()))
                else:
                    base = call_name
                    owners = set(self._def_files.get(base, ()))
                    if not owners and db_defs:
                        owners = set(db_defs.get(base.lower(), ()))
                if not owners:
                    continue
                scoped = [o for o in owners if o != rel and o in imp_targets]
                if scoped:
                    targets = scoped
                elif len(owners) == 1 and len(base) > 2:
                    targets = [o for o in owners if o != rel]
                else:
                    targets = []
                for dst in targets:
                    edges.add((dst, "caller", call_name))
        return edges

    def _build_initial_edges(self) -> None:
        """Populate symbol/import/test edge tables in O(files + chunks) on eager init."""
        self._edges_out.clear()
        self._edges_in.clear()
        self._def_files.clear()
        self._qual_def_files.clear()
        self._import_stem_index.clear()
        if not self._all_chunks_loaded:
            for rel, imps in self.file_imports.items():
                if imps:
                    self._index_import_stems(rel, imps)
            return
        self._cache_chunk_defs(self._chunks)
        for rel in self._known_files:
            imps = self.file_imports.get(rel)
            if imps:
                self._index_import_stems(rel, imps)
        for rel in self._known_files:
            edges = self._extract_edges_for_file(rel)
            if edges:
                self._set_file_edges(rel, edges)

    def _update_edges_for_file(self, rel: str, old_chunks: list[Chunk],
                               new_chunks: list[Chunk], was_known: bool,
                               old_imports: list[str] | None) -> None:
        """Incremental O(degree) edge maintenance after ``replace_file``."""
        if old_imports:
            self._index_import_stems(rel, old_imports, remove=True)
        cur_imports = self.file_imports.get(rel)
        if cur_imports and new_chunks:
            self._index_import_stems(rel, cur_imports)

        if old_chunks:
            self._uncache_file_defs(rel, old_chunks)
        if new_chunks:
            self._cache_chunk_defs(new_chunks)

        if not new_chunks:
            # File deleted / forgotten: drop both outgoing and incoming edges.
            self._retire_edges_for(rel, include_incoming=True)
            self._dirty_edge_files.add(rel)
            return

        self._retired_edge_files.discard(rel)
        self._dirty_edge_files.add(rel)

        # Resolve calls via SQLite only for missing names when lazy (never get_all_chunks).
        db_defs: dict[str, set[str]] | None = None
        if not self._all_chunks_loaded:
            missing_names: list[str] = []
            for c in new_chunks:
                for call_name in c.calls:
                    base = call_name.split(".")[-1]
                    if base not in self._def_files and call_name not in self._qual_def_files:
                        missing_names.append(call_name)
                        if base != call_name:
                            missing_names.append(base)
            if missing_names:
                db_path = state_dir(self.root, index_store.INDEX_DB_FILE)
                if db_path.exists():
                    try:
                        with index_store.IndexStore(self.root, read_only=True) as store:
                            db_defs = store.find_files_defining(missing_names)
                    except _BEST_EFFORT_ERRORS:
                        db_defs = None

        new_edges = self._extract_edges_for_file(rel, db_defs=db_defs)
        self._set_file_edges(rel, new_edges)

        # Keep incoming test links in sync for modules/tests matching stem.
        mods_by_stem, tests_by_stem = self._get_test_maps()
        is_t, stem, fam = testlinks.classify(rel)
        if not is_t and fam and stem:
            for t_rel in tests_by_stem.get((stem, fam), ()):
                if t_rel != rel and t_rel in self._known_files:
                    t_edges = set(self._edges_out.get(t_rel, ()))
                    if (rel, "test", stem) not in t_edges:
                        t_edges.add((rel, "test", stem))
                        self._set_file_edges(t_rel, t_edges)
                        self._dirty_edge_files.add(t_rel)

        # If rel is newly added or its definitions changed, check known incoming files.
        if self._all_chunks_loaded:
            if not was_known:
                rel_stem = Path(rel).stem
                for imp_src in list(self._import_stem_index.get(rel_stem, ())):
                    if imp_src != rel and imp_src in self._known_files:
                        self._set_file_edges(
                            imp_src, self._extract_edges_for_file(imp_src))
            # Prune incoming caller edges whose symbol is no longer defined in rel.
            if rel in self._edges_in:
                for src, kind, sym in list(self._edges_in[rel]):
                    if kind == "caller":
                        base = sym.split(".")[-1]
                        still_defined = (
                            rel in self._qual_def_files.get(sym, ())
                            or rel in self._def_files.get(base, ())
                        )
                        if not still_defined:
                            src_out = self._edges_out.get(src)
                            if src_out is not None:
                                src_out.discard((rel, kind, sym))
                            self._edges_in[rel].discard((src, kind, sym))
                            if not self._edges_in[rel]:
                                del self._edges_in[rel]
                                break
            # Add incoming caller edges from already-loaded callers for newly defined symbols.
            old_def_names: set[str] = set()
            for c in old_chunks:
                base_q, names = self._chunk_def_names(c)
                if base_q:
                    old_def_names.add(base_q)
                    old_def_names.update(names)
            new_def_names: set[str] = set()
            for c in new_chunks:
                base_q, names = self._chunk_def_names(c)
                if base_q:
                    new_def_names.add(base_q)
                    new_def_names.update(names)
            added_def_names = new_def_names - old_def_names
            if added_def_names:
                caller_files: set[str] = set()
                for nm in added_def_names:
                    for caller_chunk in self._by_call.get(nm, ()):
                        if caller_chunk.file != rel:
                            caller_files.add(caller_chunk.file)
                for cf in caller_files:
                    if cf in self._known_files:
                        self._set_file_edges(cf, self._extract_edges_for_file(cf))

    @property
    def files(self) -> list[str]:
        """All indexed file paths (relative to root), sorted. The cached list
        is shared: callers must not mutate it."""
        with self._lock:
            if self._files_sorted is None:
                self._files_sorted = sorted(self._known_files)
            return self._files_sorted

    @property
    def file_count(self) -> int:
        """Number of indexed files without taking ``_lock``.

        ``files`` itself is cheap, but ``_lock`` is also held across full lazy
        chunk hydration, so status/snapshot polling must use this lock-free
        count to stay responsive while a background load is in progress.
        """
        return len(self._known_files)

    def in_file(self, rel: str) -> list[Chunk]:
        """All chunks belonging to one file, in line order."""
        with self._lock:
            self._ensure_file_loaded(rel)
            return self._by_file.get(rel, [])

    def chunks_for(self, rel: str) -> list[Chunk]:
        """Alias of :meth:`in_file`."""
        return self.in_file(rel)

    def top_level(self, rel: str) -> list[Chunk]:
        """A file's top-level definitions (never methods), as named on a file
        card."""
        with self._lock:
            self._ensure_file_loaded(rel)
            return [c for c in self._by_file.get(rel, [])
                    if c.kind in ("function", "class", "classheader")]

    # ----------------------------------------------------------- mutation
    def replace_file(self, rel: str, new_chunks: list[Chunk],
                     imports: list[str] | None = None) -> None:
        """Swap one file's chunks for `new_chunks` in place (O(that file),
        plus one pass over the chunk list), keeping every lookup table, the
        BM25 index, incremental edge maps and the generation counter in step."""
        with self._lock:
            was_known = rel in self._known_files
            old_imports = list(self.file_imports.get(rel, ()))
            old = self._by_file.pop(rel, [])
            if old:
                self._uncache_chunks(old)
                if self._all_chunks_loaded:
                    dead = {id(c) for c in old}
                    self._chunks[:] = [c for c in self._chunks
                                       if id(c) not in dead]
            if self._bm25 is not None:
                self._bm25.remove_file(rel)
            if new_chunks:
                if self._all_chunks_loaded:
                    self._chunks.extend(new_chunks)
                self._by_file[rel] = sorted(new_chunks, key=lambda c: c.start)
                self._cache_chunks(new_chunks)
                self._known_files.add(rel)
                self._loaded_files.add(rel)
                self._file_is_ref[rel] = all(
                    c.kind == "reference" for c in new_chunks)
                if self._bm25 is not None:
                    self._bm25.add(new_chunks)
            else:
                self._known_files.discard(rel)
                self._loaded_files.add(rel)
                self._file_is_ref.pop(rel, None)
            if imports is not None:
                self.file_imports[rel] = imports
            elif not new_chunks:
                self.file_imports.pop(rel, None)
            now_known = rel in self._known_files
            if was_known != now_known:
                self._invalidate_path_caches()
            self._update_edges_for_file(
                rel, old, list(new_chunks), was_known, old_imports
            )
            self.file_summaries.pop(rel, None)
            self._last_staleness_sig = None
            self._files_sorted = None
            self._chunk_count_cache = None
            self.generation += 1

    def forget(self, rel: str) -> None:
        """Remove a file from the index (chunks, summary, hash, stat, edges)."""
        with self._lock:
            self.replace_file(rel, [])
            self.file_summaries.pop(rel, None)
            self.file_hashes.pop(rel, None)
            self.file_stats.pop(rel, None)
            prefix = f"{rel}::"
            self.stale_summaries = {
                k for k in self.stale_summaries if not k.startswith(prefix)
            }

    def _scan_added_and_renamed(
        self,
        known: set[str],
        missing: list[str],
        hashes: dict[str, str],
        exts: set[str],
        scan_roots: list[Path],
    ) -> tuple[list[str], list[tuple[str, str]]]:
        """Detect newly created and renamed indexable files on disk."""
        try:
            root_resolved = Path(self.root).resolve()
        except OSError:
            return [], []
        if not root_resolved.is_dir():
            return [], []
        try:
            from . import security
            matcher = Matcher.from_files(root_resolved)
            roots_str = [str(p) for p in scan_roots if p.exists()]
            if not roots_str:
                return [], []
            on_disk: set[str] = set()
            for f in select(roots_str, root_resolved, matcher, exts):
                try:
                    rel = f.resolve().relative_to(root_resolved).as_posix()
                except ValueError:
                    continue
                if security.is_sensitive_path(rel):
                    continue
                on_disk.add(rel)
            added = sorted(on_disk - known)
        except _BEST_EFFORT_ERRORS:
            return [], []

        renamed: list[tuple[str, str]] = []
        if added and missing:
            by_hash: dict[str, list[str]] = defaultdict(list)
            for old_rel in missing:
                h = hashes.get(old_rel)
                if h:
                    by_hash[h].append(old_rel)
            if by_hash:
                used_old: set[str] = set()
                for new_rel in added:
                    p = root_resolved / new_rel
                    try:
                        if p.stat().st_size > 2_000_000:
                            continue
                        new_h = hashlib.sha256(p.read_bytes()).hexdigest()[:16]
                    except OSError:
                        continue
                    cands = [o for o in by_hash.get(new_h, ()) if o not in used_old]
                    if cands:
                        used_old.add(cands[0])
                        renamed.append((cands[0], new_rel))
        return added, renamed

    def _apply_staleness_retirements(
        self,
        changed: list[str],
        missing: list[str],
        added: list[str],
        renamed: list[tuple[str, str]],
        curr_head: tuple[str, str] | None = None,
    ) -> bool:
        """Retire stale edges/summaries and bump generation when drift occurred."""
        head_changed = (
            curr_head is not None and curr_head != self._git_head
        )
        retired_any = False
        for rel in missing:
            if self._retire_edges_for(rel, include_incoming=True):
                retired_any = True
            self.file_summaries.pop(rel, None)
            prefix = f"{rel}::"
            self.stale_summaries = {
                k for k in self.stale_summaries if not k.startswith(prefix)
            }
        for rel in changed:
            if self._retire_edges_for(rel, include_incoming=False):
                retired_any = True
            self.file_summaries.pop(rel, None)
            for c in self._by_file.get(rel, ()):
                if c.summary:
                    self.stale_summaries.add(c.key)
        self.added_files = list(added)
        self.renamed_files = list(renamed)
        if head_changed and curr_head is not None:
            self._git_head = curr_head
        sig = (tuple(changed), tuple(missing), tuple(added))
        drift_changed = sig != self._last_staleness_sig
        if changed or missing or added or head_changed:
            self._map_cache.clear()
            self._graph = None
            if head_changed or retired_any or (drift_changed and (changed or missing or added)):
                self.generation += 1
        self._last_staleness_sig = sig if (changed or missing or added) else None
        return head_changed

    def stale(self, cfg=None) -> tuple[list[str], list[str]]:
        """Return (changed, missing): files whose content hash no longer
        matches what was indexed, and files deleted since.

        Also detects newly created/renamed files (recorded on ``added_files``
        and ``renamed_files``) and ``git HEAD`` switches, retiring stale
        edges/summaries and bumping ``generation`` when drift is observed.

        A file whose recorded [mtime_ns, size] still matches is skipped
        without hashing. When only the stat differs (a touch) the file is
        hashed and, if unchanged, its stat entry is refreshed: the exact path
        is recorded in `refreshed_stat_files` (and the `stats_refreshed`
        flag is set) so the caller persists just those entries.

        WP-9004: the exists/stat/hash I/O runs OUTSIDE `self._lock` (a
        full-repo SHA pass must not block every reader and mutation); the
        lock guards only the snapshot and the final stat refresh, which is
        applied only where the entry is unchanged since the snapshot."""
        with self._lock:
            rels = list(self.files)
            stats = dict(self.file_stats)
            hashes = dict(self.file_hashes)
            known = set(self._known_files)
            exts = (
                indexable_exts(cfg) if cfg is not None
                else set(self._exts) if self._exts is not None
                else (set(CODE_EXTS) | set(REFERENCE_EXTS))
            )
            scan_roots = list(self._scan_roots or [Path(self.root)])
        changed, missing = [], []
        refreshed: dict[str, list] = {}
        for rel in rels:
            p = self.root / rel
            if not p.exists():
                missing.append(rel)
                continue
            stat_now = file_stat(p)
            if stat_now is not None and stats.get(rel) == stat_now:
                continue                    # untouched since indexing
            known_h = hashes.get(rel)
            if known_h and file_hash(p) != known_h:
                changed.append(rel)
            elif stat_now is not None and stats.get(rel) != stat_now:
                refreshed[rel] = stat_now
        added, renamed = self._scan_added_and_renamed(
            known, missing, hashes, exts, scan_roots
        )
        curr_head = _read_git_head_sig(Path(self.root))
        with self._lock:
            self.stats_refreshed = False
            self.refreshed_stat_files = []
            for rel, stat_now in refreshed.items():
                # Skip entries re-indexed since the snapshot: their fresh
                # stat must not be overwritten with the older reading.
                if self.file_stats.get(rel) == stats.get(rel):
                    self.file_stats[rel] = stat_now
                    self.stats_refreshed = True
                    self.refreshed_stat_files.append(rel)
            self._apply_staleness_retirements(
                changed, missing, added, renamed, curr_head=curr_head
            )
        return changed, missing

    def reconcile_git_head(self, root: Path | str | None = None,
                           cfg=None) -> dict:
        """Detect ``git HEAD`` branch switches / commit changes as well as
        created/renamed/deleted files, bumping ``generation`` and retiring
        stale edges/summaries."""
        repo_root = (
            Path(root).resolve() if root is not None
            else Path(self.root).resolve()
        )
        curr_head = _read_git_head_sig(repo_root)
        with self._lock:
            prev_head = self._git_head
            rels = list(self.files)
            stats = dict(self.file_stats)
            hashes = dict(self.file_hashes)
            known = set(self._known_files)
            exts = (
                indexable_exts(cfg) if cfg is not None
                else set(self._exts) if self._exts is not None
                else (set(CODE_EXTS) | set(REFERENCE_EXTS))
            )
            scan_roots = list(self._scan_roots or [repo_root])
        changed, missing = [], []
        for rel in rels:
            p = repo_root / rel
            if not p.exists():
                missing.append(rel)
                continue
            stat_now = file_stat(p)
            if stat_now is not None and stats.get(rel) == stat_now:
                continue
            known_h = hashes.get(rel)
            if known_h and file_hash(p) != known_h:
                changed.append(rel)
        added, renamed = self._scan_added_and_renamed(
            known, missing, hashes, exts, scan_roots
        )
        with self._lock:
            head_changed = self._apply_staleness_retirements(
                changed, missing, added, renamed, curr_head=curr_head
            )
        return {
            "changed_head": head_changed,
            "previous": prev_head,
            "current": curr_head,
            "changed": changed,
            "missing": missing,
            "added": added,
            "renamed": renamed,
        }

    def related_files(self, rel_path: str, *, max_results: int = 12) -> list[dict]:
        """Return ranked callers, dependencies, and matching test files for
        ``rel_path``, with explicit lexical fallback (filename/identifier match)
        when AST/edge data is incomplete."""
        limit = max(0, int(max_results or 0))
        if limit <= 0:
            return []
        norm = fileio.normalise_rel(rel_path or "")
        if not norm:
            return []
        with self._lock:
            target = self.resolve_file(norm) or norm
            known = set(self._known_files)
            dirty = set(self._dirty_edge_files)
            retired = set(self._retired_edge_files)
            all_loaded = self._all_chunks_loaded
            out_edges = list(self._edges_out.get(target, ()))
            in_edges = list(self._edges_in.get(target, ()))
            target_chunks = list(self._by_file.get(target, ()))
            target_imports = list(self.file_imports.get(target, ()))
            all_imports = {f: list(v) for f, v in self.file_imports.items()} if not all_loaded else {}

        # Aggregate structural candidates: other -> metadata
        # Entry tuple: [score, primary_rank, primary_rel, edge_kind, direction, symbols_set, reasons_list, source]
        agg: dict[str, dict] = {}
        _KIND_PRIORITY = {
            "test": (3.0, "test"),
            "caller_in": (2.8, "caller"),
            "import_in": (2.4, "importer"),
            "import_out": (2.2, "dependency"),
            "caller_out": (1.8, "callee"),
        }

        def _add_edge(other: str, kind_key: str, edge_kind: str,
                      direction: str, symbol: str, reason: str) -> None:
            if not other or other == target or other in retired:
                return
            if known and other not in known:
                return
            base_w, rel_label = _KIND_PRIORITY[kind_key]
            rec = agg.get(other)
            if rec is None:
                rec = {
                    "file": other,
                    "relation": rel_label,
                    "edge_kind": edge_kind,
                    "direction": direction,
                    "score": 0.0,
                    "_pri": -1.0,
                    "_seen_kinds": set(),
                    "symbols": set(),
                    "reasons": [],
                    "source": "edge",
                }
                agg[other] = rec
            if kind_key not in rec["_seen_kinds"]:
                rec["_seen_kinds"].add(kind_key)
                rec["score"] += base_w
            elif symbol and symbol not in rec["symbols"]:
                rec["score"] += 0.2
            if base_w > rec["_pri"]:
                rec["_pri"] = base_w
                rec["relation"] = rel_label
                rec["edge_kind"] = edge_kind
                rec["direction"] = direction
            if symbol:
                rec["symbols"].add(symbol)
            if reason and reason not in rec["reasons"]:
                rec["reasons"].append(reason)

        # 1. In-memory edges (loaded index, or dirty files in a lazy index)
        for dst, kind, sym in out_edges:
            if target in retired:
                continue
            if kind == "test":
                _add_edge(dst, "test", "test", "outgoing", sym, f"tests {Path(dst).name}")
            elif kind == "import":
                _add_edge(dst, "import_out", "import", "outgoing", sym, f"imported by {Path(target).name}")
            elif kind == "caller":
                _add_edge(dst, "caller_out", "caller", "outgoing", sym, f"called by {Path(target).name}" + (f" ({sym})" if sym else ""))

        for src, kind, sym in in_edges:
            if src in retired:
                continue
            if kind == "test":
                _add_edge(src, "test", "test", "incoming", sym, f"tested by {Path(src).name}")
            elif kind == "import":
                _add_edge(src, "import_in", "import", "incoming", sym, f"imports {Path(target).name}")
            elif kind == "caller":
                _add_edge(src, "caller_in", "caller", "incoming", sym, f"calls {sym}" if sym else f"calls {Path(target).name}")

        # 2. Lazy SQLite edge lookup (plus graceful fallback on v0.9.2 DBs)
        db_path = state_dir(self.root, index_store.INDEX_DB_FILE)
        db_edges: list[tuple[str, str, str, str]] = []
        if not all_loaded and target not in retired and db_path.exists():
            try:
                with index_store.IndexStore(self.root, read_only=True) as store:
                    db_edges = store.get_edges_for_file(target)
                    if not target_chunks:
                        target_chunks = store.get_chunks_for_file(target)
            except _BEST_EFFORT_ERRORS as exc:
                logger.debug("SQLite edge lookup failed for %s: %s", target, exc)

            for src, dst, kind, sym in db_edges:
                if src in dirty or src in retired or dst in retired:
                    continue
                if src == target:
                    if kind == "test":
                        _add_edge(dst, "test", "test", "outgoing", sym, f"tests {Path(dst).name}")
                    elif kind == "import":
                        _add_edge(dst, "import_out", "import", "outgoing", sym, f"imported by {Path(target).name}")
                    elif kind == "caller":
                        _add_edge(dst, "caller_out", "caller", "outgoing", sym, f"called by {Path(target).name}" + (f" ({sym})" if sym else ""))
                elif dst == target:
                    if kind == "test":
                        _add_edge(src, "test", "test", "incoming", sym, f"tested by {Path(src).name}")
                    elif kind == "import":
                        _add_edge(src, "import_in", "import", "incoming", sym, f"imports {Path(target).name}")
                    elif kind == "caller":
                        _add_edge(src, "caller_in", "caller", "incoming", sym, f"calls {sym}" if sym else f"calls {Path(target).name}")

            # If symbol_edges was absent/empty (e.g. v0.9.2 DB opened read-only),
            # resolve testlinks, file_imports and chunk_calls without get_all_chunks.
            if not db_edges:
                with self._lock:
                    mods_map, tests_map = self._get_test_maps()
                    is_t, stem, fam = testlinks.classify(target)
                    if fam and stem:
                        if is_t:
                            for m in mods_map.get((stem, fam), ()):
                                _add_edge(m, "test", "test", "outgoing", stem, f"tests {Path(m).name}")
                        else:
                            for t in tests_map.get((stem, fam), ()):
                                _add_edge(t, "test", "test", "incoming", stem, f"tested by {Path(t).name}")
                    for spec in target_imports:
                        for dst in self._resolve_import_fast(target, spec):
                            _add_edge(dst, "import_out", "import", "outgoing", spec, f"imported by {Path(target).name}")
                    target_stem = Path(target).stem
                    for src_rel, specs in all_imports.items():
                        if src_rel == target or src_rel in dirty or src_rel in retired:
                            continue
                        if any(target_stem in sp for sp in specs):
                            for spec in specs:
                                if target in self._resolve_import_fast(src_rel, spec):
                                    _add_edge(src_rel, "import_in", "import", "incoming", spec, f"imports {Path(target).name}")
                if target_chunks and db_path.exists():
                    def_names: list[str] = []
                    for c in target_chunks:
                        base_q, names = self._chunk_def_names(c)
                        if base_q:
                            def_names.append(base_q)
                            def_names.extend(names)
                    if def_names:
                        try:
                            with index_store.IndexStore(self.root, read_only=True) as store:
                                call_map = store.find_files_calling(def_names)
                            for sym_nm, callers in call_map.items():
                                for cf in callers:
                                    _add_edge(cf, "caller_in", "caller", "incoming", sym_nm, f"calls {sym_nm}")
                        except _BEST_EFFORT_ERRORS:
                            pass

        # 3. Lexical fallback when AST/edge data is incomplete or results < limit
        if len(agg) < limit:
            target_toks = _path_tokens(target)
            # 3a. Filename / stem lexical matching across known files
            for cand in sorted(known):
                if cand == target or cand in retired:
                    continue
                cand_toks = _path_tokens(cand)
                overlap = target_toks & cand_toks
                if not overlap:
                    continue
                union = target_toks | cand_toks
                jaccard = len(overlap) / max(1, len(union))
                lex_score = 0.55 + 0.65 * jaccard
                if posixpath.dirname(cand) == posixpath.dirname(target):
                    lex_score += 0.1
                reason = f"filename match ({', '.join(sorted(overlap)[:4])})"
                if cand in agg:
                    agg[cand]["score"] += 0.1
                    if reason not in agg[cand]["reasons"]:
                        agg[cand]["reasons"].append(reason)
                else:
                    agg[cand] = {
                        "file": cand,
                        "relation": "lexical",
                        "edge_kind": "lexical",
                        "direction": "lexical",
                        "score": lex_score,
                        "_pri": 0.0,
                        "_seen_kinds": {"lexical"},
                        "symbols": set(overlap),
                        "reasons": [reason],
                        "source": "lexical",
                    }

            # 3b. Identifier / FTS5 / BM25 lexical match
            sym_terms: list[str] = []
            seen_terms: set[str] = set()
            for c in target_chunks:
                base_q, names = self._chunk_def_names(c)
                for nm in ([base_q] if base_q else []) + names:
                    clean_nm = nm.split(".")[-1]
                    if (len(clean_nm) >= 3
                            and clean_nm.lower() not in _STOP_LEX_TOKENS
                            and clean_nm not in seen_terms):
                        seen_terms.add(clean_nm)
                        sym_terms.append(clean_nm)
            if not sym_terms:
                # Target has no parsed AST chunks (e.g. syntax error / reference):
                # extract identifiers directly from disk for that single file.
                try:
                    p = self.root / target
                    if p.is_file() and p.stat().st_size <= 250_000:
                        raw_txt = p.read_text(encoding="utf-8", errors="replace")[:8192]
                        for tok in _IDENT_TOKEN_RE.findall(raw_txt):
                            if (tok.lower() not in _STOP_LEX_TOKENS
                                    and tok not in seen_terms):
                                seen_terms.add(tok)
                                sym_terms.append(tok)
                                if len(sym_terms) >= 8:
                                    break
                except OSError:
                    pass
            for tok in sorted(target_toks):
                if tok not in seen_terms:
                    seen_terms.add(tok)
                    sym_terms.append(tok)

            if sym_terms:
                lex_hits: list[tuple[float, Chunk]] = []
                if not all_loaded and db_path.exists():
                    try:
                        with index_store.IndexStore(self.root, read_only=True) as store:
                            for term in sym_terms[:6]:
                                lex_hits.extend(
                                    store.search_fts(term, limit=max(limit, 8))
                                )
                    except _BEST_EFFORT_ERRORS:
                        lex_hits = []
                elif all_loaded:
                    query = " ".join(sym_terms[:10])
                    try:
                        lex_hits = self.bm25.query(query, limit=max(limit * 2, 16))
                    except _BEST_EFFORT_ERRORS:
                        lex_hits = []

                per_file: dict[str, tuple[float, list[str]]] = {}
                for sc, chunk in lex_hits:
                    if (not chunk.file or chunk.file == target
                            or chunk.file in retired
                            or (known and chunk.file not in known)):
                        continue
                    prev = per_file.get(chunk.file)
                    if prev is None:
                        per_file[chunk.file] = (float(sc), [chunk.qualname])
                    else:
                        best_sc, qnames = prev
                        if chunk.qualname not in qnames:
                            qnames.append(chunk.qualname)
                        per_file[chunk.file] = (max(best_sc, float(sc)), qnames)
                top_lex = max((v[0] for v in per_file.values()), default=0.0)
                for cf, (raw_sc, qnames) in per_file.items():
                    norm_sc = 0.35 + 0.9 * (raw_sc / top_lex if top_lex > 0 else 0.0)
                    reason = f"lexical identifier match ({', '.join(qnames[:3])})"
                    if cf in agg:
                        agg[cf]["score"] += 0.1
                        if reason not in agg[cf]["reasons"]:
                            agg[cf]["reasons"].append(reason)
                    else:
                        agg[cf] = {
                            "file": cf,
                            "relation": "lexical",
                            "edge_kind": "lexical",
                            "direction": "lexical",
                            "score": norm_sc,
                            "_pri": 0.0,
                            "_seen_kinds": {"lexical"},
                            "symbols": set(qnames[:4]),
                            "reasons": [reason],
                            "source": "lexical",
                        }

        out: list[dict] = []
        for item in sorted(agg.values(), key=lambda d: (-round(d["score"], 6), d["file"])):
            out.append({
                "file": item["file"],
                "relation": item["relation"],
                "edge_kind": item["edge_kind"],
                "direction": item["direction"],
                "score": round(float(item["score"]), 4),
                "symbols": sorted(item["symbols"]),
                "reasons": list(item["reasons"]),
                "source": item["source"],
            })
            if len(out) >= limit:
                break
        return out

    def is_reference(self, rel: str) -> bool:
        """Whether a file was indexed structurally (reference file) rather
        than as parsed code."""
        with self._lock:
            if rel in self._file_is_ref:
                return self._file_is_ref[rel]
            if rel in self._by_file:
                return all(c.kind == "reference" for c in self._by_file[rel])
            return False

    @property
    def code_files(self) -> list[str]:
        """Indexed files that were parsed as code, sorted."""
        with self._lock:
            return [f for f in self.files if not self.is_reference(f)]

    @property
    def reference_files(self) -> list[str]:
        """Indexed files that are reference material, sorted."""
        with self._lock:
            return [f for f in self.files if self.is_reference(f)]

    def resolve_file(self, name: str) -> str | None:
        """Resolve a user- or model-typed file reference ('db.py',
        'src/db.py', 'src\\db.py', or the exact indexed path) to the exact
        path stored in the index, or None if no match."""
        with self._lock:
            n = fileio.normalise_rel(name)
            if not n:
                return None
            if n in self._known_files:
                return n
            for f in self.files:
                if f.endswith("/" + n) or Path(f).name == n:
                    return f
            return None

    def find_symbol(self, symbol: str) -> list[Chunk]:
        """Find chunk(s) matching a symbol name: exact qualname match first,
        then case-insensitive qualname/suffix match, then (for methods of a
        class that was indexed whole) the owning class. Lookups hit the
        prebuilt dicts from _build_symbol_caches, or SQLite when lazy."""
        s = symbol.strip()
        if not s:
            return []
        with self._lock:
            if self._all_chunks_loaded:
                hits = self._by_qualname.get(s)
                if hits:
                    return list(hits)
                # suffix map: every dotted suffix of every lower-cased qualname.
                # Small classes are indexed whole, so a bare method name won't match
                # a qualname; fall back to the class that declares it.
                hits = self._by_suffix.get(s.lower())
                if hits:
                    return list(hits)
                base = s.split(".")[-1]
                return [c for c in self._chunks if base in c.members]

            unloaded = self._known_files - self._loaded_files
            db_hits: list[Chunk] = []
            if unloaded and (state_dir(self.root, index_store.INDEX_DB_FILE)).exists():
                try:
                    with index_store.IndexStore(self.root, read_only=True) as store:
                        db_hits = [
                            c for c in store.find_by_qualname(s)
                            if c.file in unloaded
                        ]
                except _BEST_EFFORT_ERRORS as exc:
                    logger.debug("SQLite find_symbol failed: %s", exc)
            mem_hits = (
                list(self._by_qualname.get(s) or ())
                or list(self._by_suffix.get(s.lower()) or ())
            )
            if not mem_hits and self._loaded_files:
                base = s.split(".")[-1]
                mem_hits = [
                    c for rel in self._loaded_files
                    for c in self._by_file.get(rel, [])
                    if base in c.members
                ]
            return mem_hits + db_hits

    def callers_of(self, symbol: str) -> list[Chunk]:
        """Chunks whose call list contains this symbol's bare name. An
        approximate cross-reference (names, not resolved bindings).

        A qualified query (`Class.method`) ranks the chunks that recorded the
        exact qualified entry first -- the ones where the receiver IS that
        class (self/constructor/annotation/static evidence at chunk time) --
        then the bare-name matches that carry no qualification either way.
        Sites explicitly qualified to a DIFFERENT class still appear in the
        bare list (the chunker keeps the bare name alongside, so unqualified
        `d.load()` stays findable); `tools.callers` drops the different-class
        ones after reading the actual call line."""
        s = symbol.strip()
        if not s:
            return []
        base = s.split(".")[-1]
        with self._lock:
            if self._all_chunks_loaded:
                bare = list(self._by_call.get(base, []))
                if "." not in s:
                    return bare
                exact = list(self._by_call.get(s, []))
                seen = {id(c) for c in exact}
                return exact + [c for c in bare if id(c) not in seen]

            unloaded = self._known_files - self._loaded_files
            db_hits: list[Chunk] = []
            if unloaded and (state_dir(self.root, index_store.INDEX_DB_FILE)).exists():
                try:
                    with index_store.IndexStore(self.root, read_only=True) as store:
                        db_hits = [
                            c for c in store.find_by_call(s)
                            if c.file in unloaded
                        ]
                except _BEST_EFFORT_ERRORS as exc:
                    logger.debug("SQLite callers_of failed: %s", exc)
            bare_mem = list(self._by_call.get(base, []))
            if "." not in s:
                return bare_mem + db_hits
            exact_mem = list(self._by_call.get(s, []))
            seen_mem = {id(c) for c in exact_mem}
            mem_hits = exact_mem + [c for c in bare_mem if id(c) not in seen_mem]
            return mem_hits + db_hits

    def search(
        self,
        query: str,
        *,
        limit: int = 20,
        kinds: set[str] | None = None,
        files: set[str] | None = None,
    ) -> list[tuple[float, Chunk]]:
        """Search indexed units via SQLite FTS5 when unmodified and lazy, or
        via the in-memory BM25 index otherwise."""
        with self._lock:
            if (
                not self._all_chunks_loaded
                and self.generation == 0
                and (state_dir(self.root, index_store.INDEX_DB_FILE)).exists()
            ):
                try:
                    with index_store.IndexStore(self.root, read_only=True) as store:
                        return store.search_fts(
                            query, limit=limit, kinds=kinds, files=files)
                except _BEST_EFFORT_ERRORS as exc:
                    logger.debug("SQLite search_fts failed: %s", exc)
            return self.bm25.query(query, limit=limit, kinds=kinds, files=files)

    # ------------------------------------------------- derived structures
    def imports_of(self, rel: str) -> list[str]:
        """Full import specifiers of one file (lazy for older indexes)."""
        with self._lock:
            got = self.file_imports.get(rel)
            if got is None:
                try:
                    got = raw_imports(rel, fileio.read_text(self.root / rel))
                except OSError:
                    got = []
                self.file_imports[rel] = got
            return got

    @property
    def bm25(self):
        """BM25 over the units, built on first use and kept in step."""
        with self._lock:
            if self._bm25 is None:
                from .search import BM25Index
                self._bm25 = BM25Index(self.chunks)
            return self._bm25

    @property
    def graph(self):
        """The import/call graph, rebuilt only when the index changed."""
        with self._lock:
            if self._graph is None or self._graph_gen != self.generation:
                from .graph import Graph
                self._graph = Graph(self)
                self._graph_gen = self.generation
            return self._graph

    def callers_ranked(self, symbol: str, def_file: str | None
                       ) -> tuple[list[Chunk], list[Chunk]]:
        """(confident, approximate) callers of `symbol`. A call is confident
        when its file is the definition's own file or imports it (so the bare
        name can really refer to it); a bare-name match from an unrelated file
        is approximate -- two different `run()` methods look identical by name."""
        with self._lock:
            callers = self.callers_of(symbol)
            if not def_file:
                return callers, []
            try:
                near = set(self.graph.importers_of(def_file)) | {def_file}
            except (AttributeError, TypeError, ValueError, RuntimeError) as exc:
                logger.debug("Could not read importers for %s: %s", def_file, exc)
                return callers, []
            sure = [c for c in callers if c.file in near]
            return sure, [c for c in callers if c.file not in near]

    def importers_of(self, rel: str) -> list[str]:
        """Indexed files that import `rel`, from the resolved import graph
        (evidence, not proof: dynamic imports never name the file)."""
        return self.graph.importers_of(rel)

    def hydrate(self, c: Chunk) -> Chunk:
        """Fill a chunk's source from disk on demand (loaded indexes keep only
        signatures and summaries in memory)."""
        with self._lock:
            if c.source or c.kind == "reference":
                return c
            try:
                lines = fileio.read_lines_cached(self.root / c.file)
            except OSError:
                return c
            c.source = "\n".join(lines[c.start - 1: c.end])
            return c

    # ----------------------------------------------------------- rendering
    def render_files(self, line_ranges: bool = True) -> str:
        """Tier-0 map: one card per file naming what it is, imports, and
        definitions (with line ranges so the model can go straight to `read`)."""
        return self.render_cards(self.code_files + self.reference_files,
                                 line_ranges)

    def _test_maps(self) -> tuple[dict, dict]:
        """({(stem, family): [modules]}, {(stem, family): [tests]}) for the
        cards' `tested by:` / `tests:` links, across languages."""
        with self._lock:
            key = ("tests", self.generation)
            hit = self._map_cache.get(key)
            if hit is None:
                hit = testlinks.build_maps(self.files)
                self._map_cache[key] = hit
            return hit

    @staticmethod
    def _test_link(rel: str, mods: dict, tests: dict) -> tuple[str, str] | None:
        """('tested by', test paths) for a module, ('tests', module path) for
        a test file, when the stem match is unambiguous. Advisory map hint:
        it saves a grep for the obvious naming conventions."""
        return testlinks.link_for(rel, mods, tests)

    def _blast_note(self, f: str) -> str:
        """`imported by: N files (a, b)` for a file card, or the labelled
        'no importers found' hint for a code file nothing visibly loads."""
        g = self.graph
        imp = sorted(g.importers.get(f, ()))
        if imp:
            names = ", ".join(Path(x).name for x in imp[:2])
            more = f", +{len(imp) - 2}" if len(imp) > 2 else ""
            return f"imported by: {len(imp)} file(s) ({names}{more})"
        stem = Path(f).stem.lower()
        is_test, _s, _fam = testlinks.classify(f)
        if (g.import_reliable(f) and not is_test and not self.is_reference(f)
                and stem not in _ENTRY_STEMS and f not in g.called_files):
            return ("no importers or callers found (evidence, not proof: "
                    "an entry point or dynamically loaded?)")
        return ""

    def render_cards(self, rels: list[str], line_ranges: bool = True,
                     max_names: int = 60) -> str:
        """File cards for any subset of files: the tier-0 map's body, and what
        `outline` renders for a directory."""
        out: list[str] = []
        mods_by_stem, tests_by_stem = self._test_maps()
        for f in rels:
            out.append(self._card(f, line_ranges, max_names, mods_by_stem,
                                  tests_by_stem))
        return "\n\n".join(out)

    def _card(self, f: str, line_ranges: bool, max_names: int,
              mods_by_stem: dict, tests_by_stem: dict) -> str:
        units = self.in_file(f)
        if self.is_reference(f):
            return self._reference_card(f, units, line_ranges)
        # a class header split into windows (`Name#2`...) overlaps its first
        # part, which already spans the whole class: list it once
        top = [c for c in self.top_level(f)
               if not (c.kind == "classheader" and "#" in c.qualname)]
        nlines = max((c.end for c in units), default=0)
        imports = sorted({i.split(".")[0].lstrip(".") for c in units[:3]
                          for i in c.imports} - {"", "__future__"})
        card = [f"### {f}  ({nlines} lines, {len(units)} units)"]
        if imports:
            card.append(f"  imports: {', '.join(imports[:14])}")
        blast = self._blast_note(f)
        if blast:
            card.append(f"  {blast}")
        summary = self.file_summaries.get(f)
        if summary:
            card.append(f"  {summary}")
        link = self._test_link(f, mods_by_stem, tests_by_stem)
        if link:
            card.append(f"  {link[0]}: {link[1]}")
        if top:
            scores = None
            if len(top) > max_names:
                scores = self._symbol_scores_for_file(f, units)
            shown, hidden = _cap(top, max_names, scores=scores)
            names = []
            for c in shown:
                end = c.scope_end or c.end   # full class span, not the header
                names.append(f"{c.qualname}:L{c.start}-{end}" if line_ranges
                             else c.qualname)
            extra = f" (+{hidden} hidden; use outline)" if hidden else ""
            card.append(f"  defines: {', '.join(names)}{extra}")
        return "\n".join(card)

    def _symbol_scores_for_file(self, f: str, units: list[Chunk]
                                ) -> dict[str, float]:
        """Per-symbol centrality scores in `f` from symbol-level PageRank,
        rolling method scores up to their enclosing top-level class."""
        from .graph import symbol_pagerank
        spr = symbol_pagerank(self)
        scores: dict[str, float] = {}
        prefix = f"{f}::"
        for c in units:
            base = c.qualname.split("#")[0]
            sc = spr.get(prefix + base, 0.0)
            if sc > scores.get(base, 0.0):
                scores[base] = sc
            if "." in base:
                owner = base.split(".", 1)[0]
                if sc > scores.get(owner, 0.0):
                    scores[owner] = sc
        return scores

    def render_dirs(self) -> str:
        """Directory-tier map: one card per top-level directory naming its
        files, for projects whose file cards don't fit the prompt budget. The
        model descends with `outline <dir>` (see tools.tool_outline)."""
        max_dirs, max_files, summary_chars = 80, 12, 100
        groups: dict[str, list[str]] = {}
        for f in self.files:
            top = f.split("/", 1)[0] + "/" if "/" in f else "(root)"
            groups.setdefault(top, []).append(f)
        out: list[str] = []
        names = sorted(groups)
        for d in names[:max_dirs]:
            rels = groups[d]
            card = [f"### {d}  ({len(rels)} files)"]
            for f in rels[:max_files]:
                summ = self.file_summaries.get(f) or ""
                if len(summ) > summary_chars:
                    summ = summ[:summary_chars - 1].rstrip() + "..."
                card.append(f"  {f}" + (f"  -- {summ}" if summ else ""))
            if len(rels) > max_files:
                where = ("`outline` '.' to list every file" if d == "(root)"
                         else "`outline` this directory")
                card.append(f"  (+{len(rels) - max_files} more files; {where})")
            out.append("\n".join(card))
        if len(names) > max_dirs:
            out.append(f"### ...  (+{len(names) - max_dirs} more directories; "
                       f"`grep` or `outline` one to descend)")
        return "\n\n".join(out)

    def render_tree(self, budget_tokens: int, order: list[str] | None = None
                    ) -> str:
        """Hierarchical directory skeleton within `budget_tokens`: top-level
        directories first, then the biggest ones expanded into subdirectories
        while the budget lasts. Each line names a directory's file count and
        its best-ranked files; the model descends with `outline <dir>`."""
        files = self.files
        rank_pos = {f: i for i, f in enumerate(order)} if order else {}
        pr = self.graph.pagerank()
        tree: dict[str, list[str]] = defaultdict(list)    # dir -> files below
        for f in files:
            parts = f.split("/")[:-1]
            if not parts:
                tree["."].append(f)
            for i in range(len(parts)):
                tree["/".join(parts[:i + 1])].append(f)

        def best(fl: list[str], n: int = 3) -> str:
            key = (lambda f: rank_pos.get(f, 10 ** 6)) if rank_pos \
                else (lambda f: -pr.get(f, 0.0))
            return ", ".join(Path(x).name for x in sorted(fl, key=key)[:n])

        def line(d: str) -> str:
            fl = tree[d]
            label = "(root files)" if d == "." else d + "/"
            return f"  {label} {len(fl)} files: {best(fl)}"

        depth_of = lambda d: 0 if d == "." else d.count("/") + 1
        shown = [d for d in tree if depth_of(d) <= 1]
        shown.sort(key=lambda d: (d != ".", d))
        used = sum(estimate_tokens(line(d)) for d in shown)
        # expand the largest directories into their children while budget allows
        frontier = sorted((d for d in shown if d != "." and len(tree[d]) > 8),
                          key=lambda d: -len(tree[d]))
        seen = set(shown)
        while frontier and used < budget_tokens:
            d = frontier.pop(0)
            kids = sorted((k for k in tree if k.startswith(d + "/")
                           and k.count("/") == d.count("/") + 1
                           and k not in seen),
                          key=lambda k: -len(tree[k]))[:10]
            for k in kids:
                cost = estimate_tokens(line(k))
                if used + cost > budget_tokens:
                    break
                shown.append(k)
                seen.add(k)
                used += cost
                if len(tree[k]) > 8:
                    frontier.append(k)
        shown.sort(key=lambda d: (d != ".", d))
        out: list[str] = []
        cap = budget_tokens
        used = 0
        for d in shown:
            ln = line(d)
            used += estimate_tokens(ln)
            if used > cap and out:
                out.append("  ... (more directories; `outline .` lists them)")
                break
            out.append(ln)
        return "\n".join(out)

    def _reference_card(self, f: str, units: list[Chunk], line_ranges: bool) -> str:
        """Tier-0 card for a non-code file: shape, not contents."""
        nlines = max((c.end for c in units), default=0)
        card = [f"### {f}  ({nlines} lines, reference)"]
        summary = self.file_summaries.get(f)
        if summary:
            card.append(f"  {summary}")
        for c in units[:20]:
            bit = f"  {c.signature}"
            if line_ranges and c.end:
                bit += f"  L{c.start}-{c.end}"
            if c.docline:
                bit += f"\n      {c.docline}"
            card.append(bit)
        if len(units) > 20:
            card.append(f"  (+{len(units) - 20} more sections; use outline)")
        return "\n".join(card)

    def render_outline(self, rel: str, header: bool = True) -> str:
        """Every unit in one file with signature, line range, and
        summary/docline: the `outline` tool's output and the flat map's body."""
        rows: list[str] = [f"### {rel}"] if header else []
        for c in self.in_file(rel):
            loc = f"L{c.start}-{c.end}"
            if c.kind == "module":
                label = "module preamble" if c.qualname == "module" else "top-level code"
                imps = ", ".join(c.imports[:12])
                head = f"  {loc:<12} {label}" + (f"  [imports: {imps}]" if imps else "")
            elif c.kind == "classheader":
                span = f"L{c.start}-{c.scope_end or c.end}"
                head = (f"  {span:<12} {c.signature}  "
                        f"(header {c.start}-{c.end}; methods below)")
            else:
                indent = "    " if c.kind == "method" else "  "
                head = f"{indent}{loc:<12} {c.signature}"
                if c.decorators:
                    head += "  " + " ".join(c.decorators[:2])
            text = c.summary or c.docline
            if text:
                head += f"\n{' ' * 16}-- {text}"
            if c.kind == "class" and c.members:
                head += f"\n{' ' * 16}   methods: {', '.join(c.members)}"
            rows.append(head)
        return "\n".join(rows)

    def render(self) -> str:
        """The flat map: every unit in every file, code before reference
        files. Only used when it fits the token budget (see `map_for_prompt`)."""
        out: list[str] = []
        for f in self.code_files + self.reference_files:
            out.append(f"### {f}")
            out.append(self.render_outline(f, header=False))
            out.append("")
        return "\n".join(out)

    def estimate_flat_tokens(self) -> int:
        """Cheap upper-ish estimate of the flat map's size, without building
        its (potentially multi-megabyte) text."""
        chars = 0
        for c in self.chunks:
            chars += 28 + len(c.signature) + len(c.summary or c.docline)
        return int(chars / 3.6)

    def map_for_prompt(self, cfg, task: str = "") -> tuple[str, str]:
        """Render the map at the richest tier that fits: flat within
        cfg.flat_map_token_budget, else file cards (up to twice the budget),
        else -- for large projects -- a RANKED block (the files most likely
        relevant to `task`, as cards) over a hierarchical directory skeleton,
        else plain directory cards. Returns (map_text, tier_name).

        When the whole map fits it is listed in a stable (alphabetical) order
        so the server's prefix cache survives across tasks; ranking only
        decides WHAT to show when something must be left out."""
        budget = int(cfg.flat_map_token_budget)
        ranked_on = bool(getattr(cfg, "rank_map", True))
        git_on = bool(getattr(cfg, "git_context", True))
        git_sig: tuple = ()
        if git_on:
            from . import gitinfo
            if gitinfo.is_repo(self.root):
                st = gitinfo.status(self.root)
                git_sig = (
                    gitinfo.head(self.root),
                    tuple(sorted(st.get("dirty") or ())),
                    tuple(sorted(st.get("untracked") or ())),
                )
        key = (self.generation, budget, bool(cfg.file_card_line_ranges),
               ranked_on, git_on, git_sig,
               hashlib.sha1((task or "").encode()).hexdigest()[:10])
        # WP-9004: `_map_cache` is shared state -- guard the get/set with the
        # index lock. The (potentially expensive) render runs unlocked; two
        # concurrent renders of the same key are harmless (last write wins).
        with self._lock:
            hit = self._map_cache.get(("map",) + key)
        if hit is not None:
            return hit
        result = self._render_tier(cfg, task, budget, ranked_on)
        with self._lock:
            self._map_cache = {k: v for k, v in self._map_cache.items()
                               if not (isinstance(k, tuple) and k and k[0] == "map")}
            self._map_cache[("map",) + key] = result
        return result

    def _render_tier(self, cfg, task: str, budget: int, ranked_on: bool
                     ) -> tuple[str, str]:
        if self.estimate_flat_tokens() <= budget * 1.3:
            flat = self.render()
            if estimate_tokens(flat) <= budget:
                return flat, "flat"
        cards = self.render_files(line_ranges=cfg.file_card_line_ranges)
        if estimate_tokens(cards) <= budget * 2:
            return cards, "cards"
        if ranked_on and budget >= 400:
            return self.render_ranked(cfg, task, budget), "ranked"
        return self.render_dirs(), "dirs"

    def render_ranked(self, cfg, task: str, budget: int) -> str:
        """The large-project map: file cards for the files most likely
        relevant to `task` (best first, each with why it was listed), then a
        hierarchical skeleton of the whole tree."""
        from .rank import rank_files
        ranked = rank_files(self, task, cfg)
        order = [r.file for r in ranked]
        block_budget = int(budget * 1.1)
        skeleton_budget = max(200, int(budget * 0.7))
        mods, tests = self._test_maps()
        cards_out: list[str] = []
        used = 0
        listed = 0
        for r in ranked:
            card = self._card(r.file, cfg.file_card_line_ranges, 12, mods, tests)
            if r.reasons and r.score > 0:
                card += f"\n  why listed: {r.why}"
            cost = estimate_tokens(card)
            if used + cost > block_budget and listed:
                break
            cards_out.append(card)
            used += cost
            listed += 1
        tree = self.render_tree(skeleton_budget, order)
        return (f"LIKELY RELEVANT FILES ({listed} of {len(self.files)}, "
                f"best first)\n\n" + "\n\n".join(cards_out)
                + f"\n\nDIRECTORY SKELETON (all {len(self.files)} files)\n"
                + tree)

    # --------------------------------------------------------- persistence
    def close(self) -> None:
        """Release an open SQLite backing store, if any (idempotent)."""
        with self._lock:
            store = getattr(self, "_store", None)
            if store is not None:
                try:
                    store.close()
                finally:
                    self._store = None

    def _record_for(self, rel: str) -> dict:
        """One ``IndexStore.upsert_files_batch`` record (call under lock)."""
        self._ensure_file_loaded(rel)
        st = self.file_stats.get(rel) or [0, 0]
        return {
            "rel": rel,
            "chunks": self._by_file.get(rel, []),
            "file_hash": self.file_hashes.get(rel, ""),
            "mtime_ns": st[0],
            "size": st[1],
            "imports": self.file_imports.get(rel, []),
            "file_summary": self.file_summaries.get(rel, ""),
            "is_reference": self.is_reference(rel),
            "edges": sorted(self._edges_out.get(rel, ())),
        }

    def _store_records(self) -> "list[dict]":
        """One ``IndexStore.upsert_files_batch`` record per indexed file."""
        with self._lock:
            if not self._all_chunks_loaded:
                self._ensure_all_chunks_loaded()
            return [self._record_for(rel) for rel in self.files]

    def save(self) -> Path:
        """Write the index to ``.pedacito/index.db`` (SQLite WAL + FTS5) under
        the project root. The legacy ``.pedacito/index.json`` blob is retired:
        SQLite is now the sole persistence format, so a store failure must
        propagate (there is no JSON fallback to lean on)."""
        with self._lock:
            records = self._store_records()
            current_files = {r["rel"] for r in records}
            git_head_enc = _encode_git_head(self._git_head)
        # WP-9101: release Index._lock before SQLite I/O (matching save_files)
        # so concurrent readers (/api/state, find_symbol) never block on disk
        # writes. The snapshot (`records` / `current_files`) is taken under the
        # lock; the store write below runs unlocked.
        with index_store.IndexStore(self.root) as store:
            for old_rel in store.list_files():
                if old_rel not in current_files:
                    store.remove_file(old_rel)
            store.upsert_files_batch(records,
                                     cancel_event=getattr(self, "cancel_event",
                                                          None))
            if git_head_enc:
                store.set_meta("git_head", git_head_enc)
        with self._lock:
            self._dirty_edge_files.clear()
            self._retired_edge_files.clear()
        try:
            state_dir(self.root, INDEX_FILE).unlink(missing_ok=True)
        except OSError:
            pass
        return state_dir(self.root, index_store.INDEX_DB_FILE)

    def save_files(self, rels) -> Path:
        """Incremental persistence (WP-9004 / ARCH-20): write ONLY the given
        files' records to ``.pedacito/index.db`` -- O(changed), not a
        full-index rewrite per edit. A requested file no longer in the index
        is deleted from the store. When the requested set covers every
        indexed file this delegates to :meth:`save` (which also prunes store
        rows for files dropped from memory)."""
        wanted = sorted({str(r).replace("\\", "/") for r in rels})
        with self._lock:
            present = set(self.files)
            if present and present <= set(wanted):
                full = True
            else:
                full = False
                records = [self._record_for(rel) for rel in wanted
                           if rel in present]
                removed = [rel for rel in wanted if rel not in present]
                git_head_enc = _encode_git_head(self._git_head)
        if full:
            return self.save()
        with index_store.IndexStore(self.root) as store:
            if records:
                store.upsert_files_batch(
                    records, cancel_event=getattr(self, "cancel_event", None))
            for rel in removed:
                store.delete_file(rel)
            if git_head_enc:
                store.set_meta("git_head", git_head_enc)
        with self._lock:
            wanted_set = set(wanted)
            self._dirty_edge_files -= wanted_set
            self._retired_edge_files -= wanted_set
        try:
            state_dir(self.root, INDEX_FILE).unlink(missing_ok=True)
        except OSError:
            pass
        return state_dir(self.root, index_store.INDEX_DB_FILE)

    @classmethod
    def load(cls, root: Path) -> "Index | None":
        """Load the index under `root` from ``.pedacito/index.db`` (SQLite).
        Chunk source is NOT read here -- it is hydrated lazily (`hydrate`) for
        the few units a task touches. Returns None when there is no usable
        index (missing or corrupt).

        A legacy ``.pedacito/index.json`` left by a pre-FTS5 build triggers a
        one-line upgrade notice; the caller rebuilds into ``index.db``."""
        db = state_dir(Path(root), index_store.INDEX_DB_FILE)
        if db.exists():
            return cls._load_store(root)
        legacy = state_dir(Path(root), INDEX_FILE)
        if legacy.exists():
            print("[index] legacy index.json detected; rebuilding into SQLite "
                  "FTS5 index.db", file=sys.stderr)
        return None

    @classmethod
    def _load_store(cls, root: Path) -> "Index | None":
        """Reconstruct an Index from .pedacito/index.db (lazy chunks).

        WP-9004 / ARCH-11: the store opens READ-ONLY -- loading the index
        runs no DDL, no FTS backfill and no meta/user_version writes, so a
        dry inspection never dirties the database bytes."""
        try:
            with index_store.IndexStore(root, read_only=True) as store:
                meta = store.get_all_file_meta()
                raw_git_head = store.get_meta("git_head", "")
        except _BEST_EFFORT_ERRORS as exc:
            logger.debug("Could not load index from %s: %s", root, exc)
            return None
        git_head = (
            _decode_git_head(raw_git_head)
            if raw_git_head else _read_git_head_sig(Path(root))
        )
        return cls(
            root,
            [],
            {rel: m["summary"] for rel, m in meta.items()},
            {rel: m["hash"] for rel, m in meta.items()},
            {rel: [m["mtime_ns"], m["size"]] for rel, m in meta.items()},
            {rel: list(m["imports"]) for rel, m in meta.items()},
            _lazy_store=True,
            _file_is_ref={rel: bool(m.get("is_reference"))
                          for rel, m in meta.items()},
            _git_head=git_head,
        )


# Entry-point style stems that legitimately have no importers.
_ENTRY_STEMS = {
    "main", "__main__", "__init__", "cli", "app", "server", "index", "manage",
    "run", "wsgi", "asgi", "setup", "conftest", "config", "settings", "mod",
    "lib", "build", "gulpfile", "webpack", "rollup", "vite", "program",
}


def _cap(units: list[Chunk], max_names: int,
         scores: dict[str, float] | None = None) -> tuple[list[Chunk], int]:
    """Fit a file's definitions into a card's name limit, dropping private
    (underscore-prefixed) helpers before public ones. When centrality `scores`
    are provided and the file exceeds `max_names`, order by centrality
    descending with deterministic tie-breaks by `(start, qualname)`."""
    if len(units) <= max_names:
        return units, 0
    public = [c for c in units if not c.qualname.startswith("_")]
    if scores is not None:
        def _rank_key(c: Chunk) -> tuple[float, int, str]:
            return (-round(scores.get(c.qualname.split("#")[0], 0.0), 9),
                    c.start, c.qualname)
        if len(public) <= max_names:
            return sorted(public, key=_rank_key), len(units) - len(public)
        return sorted(public, key=_rank_key)[:max_names], len(units) - max_names
    if len(public) <= max_names:
        return public, len(units) - len(public)
    return public[:max_names], len(units) - max_names


def _entry(value) -> tuple[str, str]:
    """Read one summary-cache entry (legacy plain string or {"text", "model"}
    dict). Returns (text, model_id)."""
    if isinstance(value, dict):
        return value.get("text", ""), value.get("model", "?")
    return value or "", "?"


def _put(cache: dict, key: str, text: str, model: str) -> None:
    """Write one cache entry, recording which model produced the summary."""
    from . import safety
    cache[key] = {"text": safety.scrub(str(text or "")), "model": model}


def cache_models(cache: dict) -> dict[str, int]:
    """Count cache entries by the model that produced them."""
    counts: dict[str, int] = {}
    for v in cache.values():
        _, m = _entry(v)
        counts[m] = counts.get(m, 0) + 1
    return counts


# (path, mtime_ns, size) -> parsed cache. `reindex_file` runs per file in hot
# loops; re-reading and re-parsing summaries.json each time was quadratic.
# WP-8102: the process-global memo is capped so a long-running daemon/GUI that
# opens many projects never leaks one parsed summary dict per project.
_cache_memo: dict[str, tuple[tuple, dict]] = {}
_cache_lock = threading.Lock()
_CACHE_MEMO_MAX = 64


def _cache_path(root: Path) -> Path:
    return state_dir(Path(root), CACHE_FILE)


def _evict_cache_memo(path: Path | None = None) -> None:
    """Drop one memoised summary cache (or all of them) from the process
    global. Called on project/session close so a long-lived process does not
    hold every project's parsed summaries.json in memory."""
    with _cache_lock:
        if path is None:
            _cache_memo.clear()
            return
        _cache_memo.pop(str(path), None)


def close_cache(root: Path) -> None:
    """Release the memoised summary cache for `root` (session/project close)."""
    _evict_cache_memo(_cache_path(root))


def _load_cache(root: Path) -> dict:
    """Load the persisted summary cache from .pedacito/summaries.json (memoised
    by file stamp). The returned dict is shared: mutate it only through
    `_put`/`_save_cache`.

    WP-9004: stat + read + memoise are ONE critical section -- the old
    stat-outside/read-outside sequence let two threads both miss the memo,
    read different file versions and clobber each other's memo entry."""
    p = _cache_path(root)
    with _cache_lock:
        try:
            st = p.stat()
        except OSError:
            return {}
        stamp = (st.st_mtime_ns, st.st_size)
        hit = _cache_memo.get(str(p))
        if hit and hit[0] == stamp:
            return hit[1]
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                data = {}
        except (json.JSONDecodeError, OSError):
            data = {}
        # Bound growth: when the memo is full, evict the first (oldest) entry.
        if len(_cache_memo) >= _CACHE_MEMO_MAX and str(p) not in _cache_memo:
            try:
                _cache_memo.pop(next(iter(_cache_memo)))
            except (StopIteration, KeyError):
                pass
        _cache_memo[str(p)] = (stamp, data)
        return data


def _save_cache(root: Path, cache: dict) -> None:
    """Persist the summary cache to .pedacito/summaries.json (atomic, no lost
    updates across concurrent summarisation workers).

    WP-9004: the snapshot, the atomic write and the memo refresh run under
    `_cache_lock`, so a concurrent `_load_cache` can never memoise a stale
    stamp over the fresh write (the workspace file lock serialises processes;
    this lock serialises threads -- workspace never calls back into index,
    so the ordering cannot cycle)."""
    p = _cache_path(root)
    p.parent.mkdir(parents=True, exist_ok=True)
    from . import workspace
    with _cache_lock:
        snapshot = dict(cache)
        merged = workspace.atomic_update_json(
            p, lambda old: {**(old if isinstance(old, dict) else {}), **snapshot})
        try:
            st = p.stat()
            _cache_memo[str(p)] = ((st.st_mtime_ns, st.st_size), merged)
        except OSError:
            pass


def needs_summary(c: Chunk, cfg) -> bool:
    """Whether a chunk is worth an LLM call: too short, a method covered by
    its class, or already documented are excluded by default."""
    if c.kind == "reference":
        return False   # shape is already extracted; prose adds nothing
    if c.nlines < cfg.min_lines_to_summarise:
        return False
    if c.kind not in TOP_KINDS and not cfg.summarise_methods:
        return False
    if c.docline and not cfg.summarise_documented:
        return False
    return True


def summary_plan(idx: "Index", cfg) -> dict:
    """Counts of eligible/skipped/to-summarise chunks and files, without
    calling the model. Used by `pedacito cost`."""
    eligible = [c for c in idx.chunks if c.nlines >= cfg.min_lines_to_summarise]
    todo = [c for c in idx.chunks if needs_summary(c, cfg)]
    by_doc = sum(1 for c in eligible if c.docline and not cfg.summarise_documented)
    by_kind = sum(1 for c in eligible
                  if c.kind not in TOP_KINDS and not cfg.summarise_methods)
    files = idx.files if cfg.summarise_references else idx.code_files
    return {
        "units": len(idx.chunks),
        "eligible": len(eligible),
        "skipped_documented": by_doc,
        "skipped_methods": by_kind,
        "skipped_references": sum(1 for c in idx.chunks if c.kind == "reference"),
        "unit_calls": len(todo),
        "file_calls": len(files),
    }


def _skeleton(idx: Index, rel: str, limit: int = 4000) -> str:
    """Compact stand-in for a file when summarising it: imports plus every
    top-level signature (with docstring first lines and class members)."""
    units = idx.in_file(rel)
    if idx.is_reference(rel):
        rows = [f"file: {rel}"] + [f"  {c.signature} {c.docline}".rstrip() for c in units[:40]]
        return "\n".join(rows)[:limit]
    imports = sorted({i for c in units for i in c.imports})
    lines = [f"module: {rel}", f"imports: {', '.join(imports[:40])}"]
    for c in units:
        if c.kind in ("function", "class", "classheader"):
            line = f"  {c.signature or c.qualname}"
            if c.docline:
                line += f"  # {c.docline[:100]}"
            if c.members:
                line += f"  [methods: {', '.join(c.members[:20])}]"
            lines.append(line)
    return "\n".join(lines)[:limit]


class _Breaker:
    """Aborts an indexing batch after repeated consecutive failures (a model
    that cannot load fails identically for every chunk)."""

    def __init__(self, limit: int):
        """Track failures against `limit` consecutive occurrences."""
        self.limit = limit
        self.consecutive = 0
        self.total = 0
        self._lock = threading.Lock()

    def ok(self) -> None:
        """Reset the consecutive-failure counter after a successful call."""
        with self._lock:
            self.consecutive = 0

    def fail(self, label: str, err: Exception) -> None:
        """Record one failure; raises SystemExit if the batch should stop
        (a model-load error, or `limit` consecutive failures reached)."""
        with self._lock:
            self.consecutive += 1
            self.total += 1
            consecutive = self.consecutive
        print(f"[warn] summary failed for {label}: {err}", file=sys.stderr)
        if isinstance(err, ModelLoadError) or consecutive >= self.limit:
            raise SystemExit(
                f"\nStopping: {consecutive} summaries in a row failed.\n"
                f"{err}\n\n"
                "Progress so far is cached, so fixing the problem and re-running\n"
                "`pedacito index` will resume rather than start over."
            )


def _ask(client, cfg, system: str, prompt: str, label: str,
         breaker: _Breaker, max_tokens: int | None = None,
         trip_circuit: bool = True) -> str:
    """Request one summary from the model, truncated to 400 chars (a batched
    reply, `max_tokens` given, keeps its lines and is parsed by the caller).
    Failures go to `breaker` (which may raise SystemExit); returns "" on
    failure. ``trip_circuit=False`` makes the call best-effort for the shared
    circuit breaker, so a summary-refresh drop does not open it."""
    try:
        s = client.chat(
            [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
            max_tokens=max_tokens or cfg.max_tokens_summary,
            trip_circuit=trip_circuit,
        ).strip()
    except LLMError as e:
        breaker.fail(label, e)
        return ""
    breaker.ok()
    if max_tokens:
        # A batched reply is parsed by the caller; still refuse a whole-reply
        # prompt echo up front.
        return "" if _is_prompt_echo_summary(s) else s
    s = s.replace("\n", " ")
    if len(s) > 400:
        s = s[:400].rsplit(" ", 1)[0] + "..."
    # BUG-10: never store a prompt echo as a summary.
    if _is_prompt_echo_summary(s):
        return ""
    return s


def _unique_qualnames(chunks: list[Chunk]) -> list[Chunk]:
    """Make every chunk's (file, qualname) key unique by suffixing later
    duplicates (`vram#2`): property getter/setter pairs, TS overloads, and
    conditional redefinitions share a name but are all real bodies."""
    used: set[str] = set()
    for c in chunks:
        base = c.qualname
        name = base
        n = 2
        while name in used:
            name = f"{base}#{n}"
            n += 1
        if name != base:
            c.qualname = name
        used.add(name)
    return chunks


def _chunk_file(rel: str, path: Path, cfg) -> list[Chunk]:
    """Chunk one file by extension: AST for Python, tree-sitter for the
    languages in LANG_BY_EXT (when importable), else structural
    reference-chunking (also the fallback when tree-sitter is missing, so the
    file stays visible to `read`/`grep`)."""
    return _chunk_with_imports(rel, path, cfg)[0]


def _ts_available_for(suffix: str) -> bool:
    """True when `suffix` is a tree-sitter language this build can chunk.

    Importing `chunker_ts` (and probing tree-sitter) is deferred until a
    non-Python extension is actually encountered, so a Python-only project
    never loads tree-sitter while indexing."""
    from . import chunker_ts
    return suffix in chunker_ts.LANG_BY_EXT and chunker_ts.TS_AVAILABLE


def _decode_bytes(raw: bytes) -> str:
    """LF-normalised text from raw file bytes (matches `fileio.read`)."""
    enc, _bom, payload = fileio._detect_bom_encoding(raw)
    text = payload.decode(enc, "replace")
    if text.startswith(fileio.BOM):
        text = text[1:]
    if "\r" in text:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text


DEFAULT_MAX_CODE_BYTES = 1_000_000


def _max_code_bytes(cfg) -> int:
    try:
        val = int(getattr(cfg, "max_code_bytes", 0) or 0)
    except (TypeError, ValueError):
        val = 0
    return val if val > 0 else DEFAULT_MAX_CODE_BYTES


def _oversized_code_chunks(rel: str, path: Path, size: int, suffix: str) -> list[Chunk]:
    """Bounded header chunk for multi-megabyte generated code files so AST /
    tree-sitter parsing never stalls or OOMs."""
    preview = ""
    try:
        with path.open("rb") as fh:
            head = _decode_bytes(fh.read(1024))
        lines = head.splitlines()
        if lines:
            preview = lines[0][:160]
    except OSError:
        pass
    ext_label = suffix.lstrip(".") or "file"
    sig = f"{ext_label}, {size // 1024}KB (too large to index; use grep or read)"
    digest = hashlib.sha256(f"{rel}:{size}:{sig}".encode("utf-8", "replace")).hexdigest()[:16]
    return [Chunk(
        file=rel,
        qualname="content",
        kind="reference",
        start=1,
        end=0,
        signature=sig,
        docline=preview,
        source="",
        sha=digest,
    )]


def _chunk_with_imports(rel: str, path: Path, cfg, raw: bytes | None = None
                        ) -> tuple[list[Chunk], list[str]]:
    """(chunks, full import specifiers) for one file; one read and one AST
    parse of the file."""
    suffix = path.suffix.lower()
    if suffix in UNITY_TEXT_EXTS:
        max_ref = int(getattr(cfg, "max_reference_bytes", 2_000_000) or 2_000_000)
        if not is_text_unity_asset(path, max_ref):
            return [], []
    if raw is not None and fileio.is_git_lfs_pointer_bytes(raw):
        return [], []
    if raw is None and fileio.is_git_lfs_pointer(path):
        return [], []
    is_code_ast = suffix in PY_EXTS or _ts_available_for(suffix)
    if is_code_ast:
        max_code = _max_code_bytes(cfg)
        if raw is not None:
            size = len(raw)
        else:
            try:
                size = path.stat().st_size
            except OSError:
                size = 0
        if size > max_code:
            return _oversized_code_chunks(rel, path, size, suffix), []
    if suffix in PY_EXTS:
        src = _decode_bytes(raw) if raw is not None else fileio.read_text(path)
        tree = ast.parse(src)
        return (_unique_qualnames(chunk_source(
            rel, src, cfg.class_split_lines,
            cfg.max_unit_lines, cfg.max_unit_chars,
            cfg.max_unit_tokens, cfg.unit_overlap_lines,
            tree=tree)),
            raw_imports(rel, src, tree=tree))
    if _ts_available_for(suffix):
        from . import chunker_ts
        src = _decode_bytes(raw) if raw is not None else fileio.read_text(path)
        try:
            return (_unique_qualnames(chunker_ts.chunk_file_ts(
                rel, src, suffix, cfg.class_split_lines,
                cfg.max_unit_lines, cfg.max_unit_chars,
                cfg.max_unit_tokens, cfg.unit_overlap_lines)),
                raw_imports(rel, src))
        except _BEST_EFFORT_ERRORS as exc:
            # A missing grammar / failed download / unsafe tree-sitter version
            # must not crash `pedacito index` or `pedacito new`: degrade to
            # whole-file reference chunking (one concise warning per language).
            logger.debug("Structural chunking failed for %s: %s", suffix, exc)
            _ts_fallback_warn(suffix)
    return _unique_qualnames(chunk_reference(rel, path,
                                             cfg.max_reference_bytes)), []


_TS_FALLBACK_WARNED: set[str] = set()


def _ts_fallback_warn(suffix: str) -> None:
    """One concise stderr warning per language when tree-sitter chunking
    falls back to whole-file reference chunking (never per file)."""
    if suffix in _TS_FALLBACK_WARNED:
        return
    _TS_FALLBACK_WARNED.add(suffix)
    try:
        print(f"[warn] tree-sitter is unavailable for {suffix} files; "
              f"chunking them as whole-file references (install "
              f"tree-sitter-language-pack to restore structural chunking)",
              file=sys.stderr)
    except (OSError, ValueError, RuntimeError) as exc:
        logger.debug("Could not emit tree-sitter fallback warning: %s", exc)
        pass


def _unit_prompt(c: Chunk, cfg) -> str:
    lang = Path(c.file).suffix.lstrip(".") or "text"
    return (f"File: {c.file}\nUnit: {c.qualname} ({c.kind}), "
            f"lines {c.start}-{c.end}\n\n"
            f"```{lang}\n{c.source[:cfg.max_chunk_chars]}\n```")


def _summary_workers(cfg) -> int:
    """Concurrent summary requests: `summary_workers` if set, else 4 for a
    hosted API (which serves requests in parallel) and 1 for a local server
    (a single GPU queue gains nothing, and a half-loaded model could stall)."""
    n = int(getattr(cfg, "summary_workers", 0) or 0)
    if n > 0:
        from .config import is_local_moe
        if is_local_moe(cfg):
            return 1        # a tiered MoE server is single-stream by design
        return min(n, 8)
    from .config import is_hosted
    return 4 if is_hosted(cfg) else 1


_BATCH_SYSTEM = (
    "You summarise source code for a lookup index. You get N numbered units. "
    "Reply with EXACTLY N lines, one per unit, in order, each formatted as "
    "`<number>: <one sentence starting with a verb>`. No markdown, no preamble, "
    "no blank lines.")


def _parse_batch(text: str, n: int) -> list[str]:
    """Per-unit summaries from a batched reply ('' for any unit that did not
    come back as `k: sentence`)."""
    out = [""] * n
    for line in (text or "").splitlines():
        m = re.match(r"^\s*(\d+)\s*[:.)-]\s*(.+?)\s*$", line)
        if m and 1 <= int(m.group(1)) <= n and not out[int(m.group(1)) - 1]:
            s = m.group(2).strip()
            out[int(m.group(1)) - 1] = (s[:400].rsplit(" ", 1)[0] + "...") \
                if len(s) > 400 else s
    return out


def _summarise_units(idx: "Index", todo: list[Chunk], client, cfg, cache: dict,
                     breaker: "_Breaker", verbose: bool,
                     save: bool = True, trip_circuit: bool = True) -> int:
    """Summarise `todo` through a bounded worker pool (sequential for one
    worker), storing results in the content-hash cache. With
    `summary_batch` > 1, short units share one request (fewer round-trips and
    prompt prefills; unparsed lines fall back to single requests). Returns how
    many summaries landed. A tripped breaker saves progress and re-raises."""
    root = idx.root
    batch_n = max(1, int(getattr(cfg, "summary_batch", 1) or 1))
    small = [c for c in todo if batch_n > 1 and c.nlines <= 25
             and len(c.source) <= 1500]
    small_ids = {id(c) for c in small}
    big = [c for c in todo if id(c) not in small_ids]
    groups: list[list[Chunk]] = [[c] for c in big]
    for i in range(0, len(small), batch_n):
        groups.append(small[i:i + batch_n])
    workers = max(1, min(_summary_workers(cfg), len(groups) or 1))
    done = 0
    lock = threading.Lock()

    def work(group: list[Chunk]) -> list[str]:
        if _cancel_set(cfg):
            raise CancelledError("index build cancelled (Stop pressed)")
        if len(group) == 1:
            c = group[0]
            return [_ask(client, cfg, SUMMARY_SYSTEM, _unit_prompt(c, cfg),
                         c.key, breaker, trip_circuit=trip_circuit)]
        body = "\n\n".join(
            f"### {k}. {c.file} :: {c.qualname}\n{c.source[:600]}"
            for k, c in enumerate(group, 1))
        text = _ask(client, cfg, _BATCH_SYSTEM, f"N = {len(group)}\n\n{body}",
                    group[0].key + f" (+{len(group) - 1})", breaker,
                    max_tokens=cfg.max_tokens_summary * len(group),
                    trip_circuit=trip_circuit)
        got = _parse_batch(text, len(group))
        # whatever the batch did not return is asked for singly
        return [g or _ask(client, cfg, SUMMARY_SYSTEM, _unit_prompt(c, cfg),
                          c.key, breaker, trip_circuit=trip_circuit)
                for g, c in zip(got, group)]

    def land(i: int, group: list[Chunk], texts: list[str]) -> None:
        nonlocal done
        for c, text in zip(group, texts):
            # BUG-10: a prompt-echo summary (or an empty one) is rejected and
            # falls back to the deterministic AST/docline fallback -- it is
            # never cached in summaries.json or the index.
            if text and not _is_prompt_echo_summary(text):
                c.summary = text
                idx.stale_summaries.discard(c.key)
                _put(cache, c.sha, text, cfg.model)
                with lock:
                    done += 1
        if save and i % 10 == 0:
            _save_cache(root, cache)

    try:
        if workers == 1:
            for i, group in enumerate(groups, 1):
                if _cancel_set(cfg):
                    raise CancelledError(
                        "index build cancelled (Stop pressed)")
                if verbose:
                    print(f"  [{i}/{len(groups)}] {group[0].key}"
                          + (f" (+{len(group) - 1})" if len(group) > 1 else ""),
                          file=sys.stderr)
                land(i, group, work(group))
        else:
            from concurrent.futures import as_completed
            from .session_ctx import ContextThreadPoolExecutor
            with ContextThreadPoolExecutor(max_workers=workers) as pool:
                futs = {pool.submit(work, g): (i, g)
                        for i, g in enumerate(groups, 1)}
                for fut in as_completed(futs):
                    i, g = futs[fut]
                    if verbose:
                        print(f"  [{i}/{len(groups)}] {g[0].key}", file=sys.stderr)
                    land(i, g, fut.result())
    except SystemExit:
        if save:
            _save_cache(root, cache)   # keep what we already paid for
            idx.save()
        raise
    if save:
        _save_cache(root, cache)
    return done


def indexable_exts(cfg) -> set[str]:
    """The file extensions `build` selects: code, plus reference material and
    any extra extensions (or extensionless filenames) the config enables."""
    exts = set(CODE_EXTS)
    if cfg.include_references:
        exts |= set(REFERENCE_EXTS)
    for raw_ext in cfg.extra_extensions:
        item = str(raw_ext or "").strip()
        if not item:
            continue
        low = item.lower()
        if item.startswith("."):
            exts.add(low)
        elif low in EXTENSIONLESS_NAMES or "." in item or item[:1].isupper():
            exts.add(low)
        else:
            exts.add("." + low)
    return exts


def _cancel_set(cfg) -> bool:
    """True when the run's cancellation token is set (read off the config)."""
    source = getattr(cfg, "_cancel_event", None)
    if source is None:
        return False
    checker = getattr(source, "is_set", None)
    try:
        if callable(checker):
            return bool(checker())
        if callable(source):
            return bool(source())
        return bool(source)
    except Exception:
        return False


def build(paths: list[str], cfg, client=None, root: Path | None = None,
          summarise: bool = True, verbose: bool = True,
          matcher: Matcher | None = None, resummarise: bool = False) -> Index:
    """Build a full Index from scratch: select files, chunk each, and
    optionally generate LLM summaries (file summaries first, then rationed
    unit summaries) through the on-disk summary cache. Saves to
    .pedacito/index.db before returning.

    With `client` None or `summarise` False only the static index is built
    (`pedacito map`/`files`/`cost`), still reusing cached summaries.

    A workspace with no indexable files (e.g. a folder the user just wiped to
    start fresh) is a valid state: a valid empty index is written and returned
    rather than raising, so the project is marked indexed and a Task/Auto run
    can create the first files.
    """
    root = (root or Path.cwd()).resolve()
    matcher = matcher if matcher is not None else Matcher.from_files(root)

    def _cancel():
        # Checked between files so a Stop aborts a long build promptly.
        if _cancel_set(cfg):
            raise CancelledError("index build cancelled (Stop pressed)")

    exts = indexable_exts(cfg)
    scan_roots = [Path(p).resolve() for p in (paths or [str(root)])]
    files = select(paths, root, matcher, exts)
    # BUG-03: `select()` already drops sensitive files, but `build` re-checks
    # so a caller passing a hand-built file list (or an explicitly named path)
    # can never fold a secret into `.pedacito/index.db`.
    from . import security
    kept: list[tuple[Path, str]] = []
    for f in files:
        try:
            rel = f.resolve().relative_to(root).as_posix()
        except ValueError:
            # BUG-02: an out-of-root file must never be indexed under a fake
            # root-relative basename (`f.name`) -- that would leak foreign CWD
            # files into root/.pedacito/index.db. Skip it cleanly.
            if verbose:
                print(f"  [skip] {f.name}: outside project root (not indexed)",
                      file=sys.stderr)
            continue
        if security.is_sensitive_path(rel):
            if verbose:
                print(f"  [skip] {rel}: sensitive file (never indexed)",
                      file=sys.stderr)
            continue
        if fileio.is_git_lfs_pointer(f):
            if verbose:
                print(f"  [skip] {fileio.git_lfs_pointer_skip_reason(rel)}",
                      file=sys.stderr)
            continue
        kept.append((f, rel))
    if not kept:
        if verbose:
            print("  no indexable files yet; writing an empty index "
                  "(run a task to create files)", file=sys.stderr)
        idx = Index(root, [], _exts=exts, _scan_roots=scan_roots)
        idx.save()
        return idx

    chunks: list[Chunk] = []
    imports_by_file: dict[str, list[str]] = {}
    hashes_by_rel: dict[str, str] = {}
    stats_by_rel: dict[str, list] = {}
    max_code = _max_code_bytes(cfg)
    for f, rel in kept:
        _cancel()
        raw: bytes | None = None
        st = file_stat(f)
        try:
            # One read per code file: Python and tree-sitter files are fully
            # read anyway, so read them once here and reuse the bytes for both
            # chunking and the content hash (the reference path hashes on
            # demand). Matches `reindex_file`'s single-read pattern.
            suffix = f.suffix.lower()
            if (suffix in PY_EXTS or _ts_available_for(suffix)) and (
                    st is None or st[1] <= max_code):
                raw = f.read_bytes()
            got, imps = _chunk_with_imports(rel, f, cfg, raw=raw)
            chunks.extend(got)
            imports_by_file[rel] = imps
        except SyntaxError as e:
            print(f"[skip] {rel}: syntax error line {e.lineno}", file=sys.stderr)
        except (OSError, UnicodeError) as e:
            # WP-8102: one locked (Windows sharing violation) or undecodable
            # file must skip with a warning, never abort the entire build.
            print(f"[skip] {rel}: could not be read ({e})", file=sys.stderr)
        hashes_by_rel[rel] = (
            hashlib.sha256(raw).hexdigest()[:16] if raw is not None
            else file_hash(f)
        )
        if st is not None:
            stats_by_rel[rel] = st

    idx = Index(root, chunks, file_imports=imports_by_file,
                file_hashes=hashes_by_rel, file_stats=stats_by_rel,
                _exts=exts, _scan_roots=scan_roots)

    # apply cached summaries even when summarise=False, so static rebuilds
    # don't write an index.db with blank summaries
    cache = {} if resummarise else _load_cache(root)
    for c in chunks:
        if c.sha in cache:
            text = _entry(cache[c.sha])[0]
            if text and not _is_prompt_echo_summary(text):
                c.summary = text
    skeletons: dict[str, tuple[str, str]] = {}   # rel -> (skeleton, cache key)
    for rel in idx.files:
        # same skip condition as the summarise loop below
        if idx.is_reference(rel) and not cfg.summarise_references:
            continue
        skel = _skeleton(idx, rel)
        key = "file:" + hashlib.sha256(skel.encode()).hexdigest()[:16]
        skeletons[rel] = (skel, key)
        if key in cache:
            text = _entry(cache[key])[0]
            if text and not _is_prompt_echo_summary(text):
                idx.file_summaries[rel] = text

    if not (summarise and client is not None):
        idx.save()
        return idx

    if verbose and cache:
        counts = cache_models(cache)
        foreign = {m: n for m, n in counts.items() if m not in ("?", cfg.model)}
        if foreign:
            listed = ", ".join(f"{n} from {m}" for m, n in sorted(foreign.items()))
            print(f"  reusing cached summaries ({listed}); "
                  f"--resummarise to regenerate with {cfg.model}", file=sys.stderr)

    breaker = _Breaker(cfg.max_consecutive_failures)

    # prove the model can generate before committing to a long batch
    if verbose:
        print("  checking the model responds...", file=sys.stderr)
    try:
        client.warmup()
    except LLMError as e:
        _save_cache(root, cache)
        raise SystemExit(f"\n{e}\n\nNothing was indexed.")

    # file summaries first: they carry the tier-0 map
    for rel in idx.files:
        _cancel()
        if rel not in skeletons or rel in idx.file_summaries:
            continue   # skipped reference file, or already loaded from the cache
        skel, key = skeletons[rel]
        if verbose:
            print(f"  [file] {rel}", file=sys.stderr)
        s = _ask(client, cfg, FILE_SUMMARY_SYSTEM, skel, rel, breaker)
        if s:
            idx.file_summaries[rel] = s
            _put(cache, key, s, cfg.model)
    _save_cache(root, cache)

    # unit summaries, rationed
    todo = [c for c in chunks if not c.summary and needs_summary(c, cfg)]
    if verbose:
        plan = summary_plan(idx, cfg)
        print(f"  {len(todo)} units to summarise "
              f"({plan['skipped_documented']} have docstrings, "
              f"{plan['skipped_methods']} are methods covered by their class)",
              file=sys.stderr)

    _summarise_units(idx, todo, client, cfg, cache, breaker, verbose)
    _save_cache(root, cache)

    idx.save()
    return idx


def _reindex_file_into(index: Index, rel: str, cfg) -> bool:
    """Re-chunk one file into `index` IN PLACE, returning True on success.

    Summaries carry over by content hash; a changed unit that has no cached
    summary keeps its OLD summary (matched by qualname) flagged stale until
    `refresh_summaries` replaces it, instead of going blank. Returns False
    (and leaves the index stale) when the file cannot be read/parsed or is a
    sensitive path, so callers like ``IndexWatcher`` can skip persisting a
    stale entry as fresh.

    Secret/credential files (`security.is_sensitive_path`) are NEVER folded
    in -- an explicitly approved read may show a file to the model for this
    step, but its contents must not persist into `.pedacito/index.db`."""
    root = index.root
    from . import security
    if security.is_sensitive_path(Path(root) / rel):
        if rel in index.files:            # an older index leaked one in: drop it
            index.forget(rel)
        return False
    path = root / rel
    if fileio.is_git_lfs_pointer(path):
        if rel in index.files:
            index.forget(rel)
        print(f"[skip] {fileio.git_lfs_pointer_skip_reason(rel)}",
              file=sys.stderr)
        return False
    suffix = path.suffix.lower()
    raw: bytes | None = None
    st = file_stat(path)
    try:
        if (suffix in PY_EXTS or _ts_available_for(suffix)) and (
                st is None or st[1] <= _max_code_bytes(cfg)):
            raw = path.read_bytes()
        new, imports = _chunk_with_imports(rel, path, cfg, raw=raw)
    except (SyntaxError, OSError, UnicodeError) as e:
        print(f"[warn] {rel} could not be re-indexed ({e}); index left stale",
              file=sys.stderr)
        return False
    cache = _load_cache(root)
    old_by_name = {c.qualname: c.summary for c in index.in_file(rel)
                   if c.summary}
    digest = (hashlib.sha256(raw).hexdigest()[:16] if raw is not None
              else file_hash(path))
    # WP-8102: the whole in-memory mutation is one critical section so a
    # concurrent reader/watcher never observes a half-updated file.
    with index._lock:
        for c in new:
            if c.sha in cache:
                c.summary = _entry(cache[c.sha])[0]
                index.stale_summaries.discard(c.key)
            else:
                inherited = old_by_name.get(c.qualname, "")
                c.summary = inherited
                if inherited and needs_summary(c, cfg):
                    index.stale_summaries.add(c.key)
        index.replace_file(rel, new, imports)
        index.file_hashes[rel] = digest
        if st is not None:
            index.file_stats[rel] = st
        else:
            index.file_stats.pop(rel, None)
    return True


def reindex_file(index: Index, rel: str, cfg, save: bool = True) -> Index:
    """Re-chunk one changed file and update `index` IN PLACE (returned for
    call-site compatibility). Pass save=False when batching several reindexes
    and saving once (see ``reindex_files``). Persistence is incremental
    (WP-9004): only this file's record is rewritten, not the whole index."""
    ok = _reindex_file_into(index, rel, cfg)
    if ok and save:
        index.save_files([rel])
    return index


def reindex_files(index: Index, rels, cfg, *, save: bool = True) -> Index:
    """Re-chunk several changed files and save ONCE (O(total files), not O(N)
    full-index rewrites). Each file re-indexes in place with ``save=False``;
    files that fail to parse or read are skipped with a warning (their stale
    entries are left as-is, exactly like ``reindex_file``) and are NOT
    persisted. The single save is incremental (WP-9004): only the files that
    actually re-indexed are written. Returns the index for call-site
    compatibility."""
    rels = list(rels or [])
    ok_rels: list[str] = []
    for rel in rels:
        try:
            if _reindex_file_into(index, rel, cfg):
                ok_rels.append(rel)
        except _BEST_EFFORT_ERRORS as exc:
            # A transient read/parse failure leaves one file stale but must
            # never abort the batch.
            logger.debug("Could not reindex %s: %s", rel, exc)
            continue
    if save and ok_rels:
        index.save_files(ok_rels)
    return index


def pending_summaries(index: Index, cfg) -> list[Chunk]:
    """Units that should be (re)summarised: eligible, and either blank or
    carrying a summary from before their last edit."""
    return [c for c in index.chunks
            if needs_summary(c, cfg)
            and (not c.summary or c.key in index.stale_summaries)]


def refresh_summaries(index: Index, client, cfg, limit: int = 12,
                      verbose: bool = True) -> int:
    """Regenerate up to `limit` pending unit summaries (changed or new code)
    so a file the user edited does not lose its map text until the next
    manual `pedacito index`. Bounded by `limit` so a big pull never stalls a
    task; the rest wait for `pedacito index`. Returns how many landed."""
    if client is None or limit <= 0:
        return 0
    todo = pending_summaries(index, cfg)[:limit]
    if not todo:
        return 0
    for c in todo:
        index.hydrate(c)
    cache = _load_cache(index.root)
    breaker = _Breaker(cfg.max_consecutive_failures)
    if verbose:
        print(f"  refreshing {len(todo)} unit summar"
              f"{'y' if len(todo) == 1 else 'ies'} for changed code...",
              file=sys.stderr)
    try:
        n = _summarise_units(index, todo, client, cfg, cache, breaker, False,
                             trip_circuit=False)
    except SystemExit:
        return 0
    if n:
        index.generation += 1
        # WP-9004: persist only the files whose summaries actually changed.
        index.save_files({c.file for c in todo})
    return n
