"""Text file I/O that preserves a file's on-disk encoding.

Every read or write of a project file goes through this module:

    text, style = fileio.read(path)      # text is always LF-normalised
    fileio.write(path, new_text, style)  # written back in the original style

`Path.read_text()` / `write_text()` would silently convert line endings (and
break search/replace matching against what the model read). Here the raw bytes
are read, the line-ending style and BOM detected, all processing happens on
LF text, and writes restore the original style.
"""

from __future__ import annotations

import difflib
import os
import re
import shutil
import stat
import sys
import tempfile
import threading
import time
from collections import OrderedDict
from pathlib import Path

BOM = "\ufeff"

# Windows transient `os.replace` failures (ERROR_ACCESS_DENIED=5 /
# ERROR_SHARING_VIOLATION=32) come from an antivirus indexer or another
# process holding a brief handle; a bounded exponential backoff retries them
# instead of failing a write that would otherwise land cleanly.
_OS_REPLACE_DELAYS = (0.01, 0.02, 0.04, 0.08, 0.08)


def _is_transient_replace_error(exc: OSError) -> bool:
    winerror = getattr(exc, "winerror", 0) or 0
    # A WinError-tagged exception is a real Windows sharing/access denial;
    # recognising it by attribute also lets controlled fixtures inject the
    # exact Windows failure on POSIX without global platform spoofing.
    if winerror in (5, 32):
        return True
    if os.name != "nt":
        return False
    return exc.errno in (5, 32)


def _os_replace(src: str | os.PathLike, dst: str | os.PathLike) -> None:
    """``os.replace`` with a bounded retry on transient Windows errors."""
    for delay in _OS_REPLACE_DELAYS:
        try:
            os.replace(src, dst)
            return
        except PermissionError as exc:
            if not _is_transient_replace_error(exc):
                raise
            time.sleep(delay)
    os.replace(src, dst)   # final attempt; a real error propagates


def resolve_path(path: Path | str) -> Path:
    """``Path.resolve()`` with a bounded retry on transient Windows errors.

    On Windows, ``Path.resolve()`` calls ``nt._getfinalpathname``, which can
    transiently raise ``PermissionError`` (WinError 5 / 32) while another
    thread or process is atomically replacing the target via ``os.replace``.
    """
    # Lock identity also accepts wrappers with resolve() but no __fspath__.
    p = path if hasattr(path, "resolve") else Path(path)
    for delay in _OS_REPLACE_DELAYS:
        try:
            return p.resolve()
        except PermissionError as exc:
            if not _is_transient_replace_error(exc):
                raise
            time.sleep(delay)
    return p.resolve()


_BOM_FOR_ENCODING = {
    "utf-8": b"\xef\xbb\xbf",
    "utf-16-le": b"\xff\xfe",
    "utf-16-be": b"\xfe\xff",
}
_EOL_RE = re.compile(r"\r\n|\n|\r")


def _has_nul_code_unit(payload: bytes) -> bool:
    return any(payload[i] == 0 and payload[i + 1] == 0
               for i in range(0, len(payload) - 1, 2))


def _is_plausible_utf16(payload: bytes, *, little_endian: bool) -> bool:
    if len(payload) % 2 != 0:
        return False
    if _has_nul_code_unit(payload):
        return False
    if not payload:
        return True
    if little_endian:
        low_zeros = payload[0::2].count(0)
        high_zeros = payload[1::2].count(0)
        if low_zeros > 0 and high_zeros == 0 and payload[0] == 0 and all(
                b in (9, 10, 13) or 32 <= b < 127 for b in payload[1:]):
            return False
    else:
        high_zeros = payload[0::2].count(0)
        low_zeros = payload[1::2].count(0)
        if low_zeros > 0 and high_zeros == 0 and all(
                b in (9, 10, 13) or 32 <= b < 127 or b == 0 for b in payload):
            return False
    return True


def _detect_bom_encoding(raw: bytes) -> tuple[str, bool, bytes]:
    if raw.startswith(b"\xef\xbb\xbf"):
        return "utf-8", True, raw[3:]
    if raw.startswith(b"\xff\xfe") and not raw.startswith(b"\xff\xfe\x00\x00"):
        payload = raw[2:]
        if _is_plausible_utf16(payload, little_endian=True):
            return "utf-16-le", True, payload
        return "utf-8", False, raw
    if raw.startswith(b"\xfe\xff"):
        payload = raw[2:]
        if _is_plausible_utf16(payload, little_endian=False):
            return "utf-16-be", True, payload
        return "utf-8", False, raw
    return "utf-8", False, raw


def _split_lines_with_eols(text: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    lines: list[str] = []
    eols: list[str] = []
    pos = 0
    for m in _EOL_RE.finditer(text):
        lines.append(text[pos:m.start()])
        eols.append(m.group(0))
        pos = m.end()
    lines.append(text[pos:])
    eols.append("")
    return tuple(lines), tuple(eols)


def _apply_mixed_eols(text: str, style: TextStyle) -> str:
    norm = text.replace("\r\n", "\n").replace("\r", "\n")
    new_lines = norm.split("\n")
    orig_lines = style._orig_lines
    orig_eols = style._orig_eols
    if orig_lines is None or orig_eols is None:
        return norm.replace("\n", style.newline) if style.newline != "\n" else norm
    sm = difflib.SequenceMatcher(None, orig_lines, new_lines, autojunk=False)
    out_parts: list[str] = []
    last_idx = len(new_lines) - 1
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            for offset in range(j2 - j1):
                j = j1 + offset
                i = i1 + offset
                out_parts.append(new_lines[j])
                if j < last_idx:
                    out_parts.append(orig_eols[i] or style.newline)
        elif tag == "replace":
            for offset in range(j2 - j1):
                j = j1 + offset
                i = i1 + offset
                out_parts.append(new_lines[j])
                if j < last_idx:
                    eol = orig_eols[i] if i < i2 and orig_eols[i] else style.newline
                    out_parts.append(eol)
        elif tag == "insert":
            for j in range(j1, j2):
                out_parts.append(new_lines[j])
                if j < last_idx:
                    out_parts.append(style.newline)
    return "".join(out_parts)


class TextStyle:
    """Records a file's line-ending convention, BOM presence, and encoding."""

    __slots__ = ("bom", "newline", "encoding", "_orig_lines", "_orig_eols")

    def __init__(self, newline: str = "\n", bom: bool = False,
                 encoding: str = "utf-8",
                 _orig_lines: tuple[str, ...] | None = None,
                 _orig_eols: tuple[str, ...] | None = None):
        self.newline = newline      # "\n", "\r\n" or "\r"
        self.bom = bom              # a BOM led the file
        self.encoding = encoding    # "utf-8", "utf-16-le", or "utf-16-be"
        self._orig_lines = _orig_lines
        self._orig_eols = _orig_eols

    def __repr__(self) -> str:
        nl = {"\r\n": "CRLF", "\n": "LF", "\r": "CR"}.get(self.newline, repr(self.newline))
        enc = f" {self.encoding}" if self.encoding != "utf-8" else ""
        return f"<{nl}{' +BOM' if self.bom else ''}{enc}>"


def detect(raw: bytes) -> TextStyle:
    """Inspect raw file bytes and return their line-ending style, BOM, and encoding."""
    encoding, bom, payload = _detect_bom_encoding(raw)
    decoded = payload.decode(encoding, "replace")
    orig_lines, orig_eols = _split_lines_with_eols(decoded)
    crlf = orig_eols.count("\r\n")
    lf = orig_eols.count("\n")
    cr = orig_eols.count("\r")
    if crlf and crlf >= lf and crlf >= cr:
        nl = "\r\n"
    elif cr and cr > lf:
        nl = "\r"
    else:
        nl = "\n"
    distinct_eols = {e for e in orig_eols if e}
    if len(distinct_eols) > 1:
        return TextStyle(nl, bom, encoding=encoding,
                         _orig_lines=orig_lines, _orig_eols=orig_eols)
    return TextStyle(nl, bom, encoding=encoding)


def read(path: Path, errors: str = "replace") -> tuple[str, TextStyle]:
    """Read a file and return (text normalised to LF, its original style)."""
    try:
        from . import isolation as _isolation
        if _isolation.protected_config_blocked(path):
            raise _isolation.ProtectedConfigError(
                _isolation.protected_read_refusal(path).removeprefix("ERROR: "))
    except ImportError:
        pass
    raw = Path(path).read_bytes()
    style = detect(raw)
    _enc, _bom, payload = _detect_bom_encoding(raw)
    text = payload.decode(style.encoding, errors)
    if text.startswith(BOM):
        text = text[1:]
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text, style


def read_text(path: Path, errors: str = "replace") -> str:
    """Read a file's LF-normalised text when the caller won't write it back."""
    return read(path, errors)[0]


def read_lines(path: Path) -> list[str]:
    """Read a file and split its LF-normalised text into lines."""
    return read_text(path).split("\n")


# Bounded LRU keyed by (normcase(path), st_dev, st_ino, mtime_ns, size) for
# scan-heavy paths (grep sweeps, call-site peeks) that re-read the same files
# step after step. Including (st_dev, st_ino) ensures case-sensitive names
# (`Foo` vs `foo`) never collide even across mixed-sensitivity volumes.
# Callers that must see the newest bytes (tool_read, the edit path) use
# read_lines() directly.
_LINE_CACHE: OrderedDict[tuple, tuple[list[str], int]] = OrderedDict()
_LINE_CACHE_BYTES = 0
_LINE_CACHE_MAX_BYTES = 8_000_000
_LINE_CACHE_LOCK = threading.Lock()


def read_lines_cached(path: Path) -> list[str]:
    """read_lines() backed by the LRU cache. The returned list is SHARED with
    the cache -- callers must not mutate it."""
    global _LINE_CACHE_BYTES
    p = Path(path)
    try:
        st = p.stat()
    except OSError:
        return read_lines(p)          # let the caller see the real error
    key = (
        os.path.normcase(str(p)),
        getattr(st, "st_dev", 0),
        getattr(st, "st_ino", 0),
        st.st_mtime_ns,
        st.st_size,
    )
    with _LINE_CACHE_LOCK:
        hit = _LINE_CACHE.get(key)
        if hit is not None:
            _LINE_CACHE.move_to_end(key)
            return hit[0]
        lines = read_lines(p)
        _LINE_CACHE[key] = (lines, st.st_size)
        _LINE_CACHE_BYTES += st.st_size
        while _LINE_CACHE_BYTES > _LINE_CACHE_MAX_BYTES and len(_LINE_CACHE) > 1:
            _, (_, size) = _LINE_CACHE.popitem(last=False)
            _LINE_CACHE_BYTES -= size
        return lines


# The process umask, read exactly once under a lock: `os.umask` is
# process-global, so toggling it on every write would race other threads
# (and another process's umask is never the one we should honour here).
_UMASK_LOCK = threading.Lock()
_DEFAULT_UMASK: int | None = None


def _process_umask() -> int:
    global _DEFAULT_UMASK
    with _UMASK_LOCK:
        if _DEFAULT_UMASK is None:
            current = os.umask(0)
            os.umask(current)
            _DEFAULT_UMASK = current
        return _DEFAULT_UMASK


def write_bytes(path: Path, data: bytes, *, follow_symlinks: bool = False,
                mode: int | None = None) -> None:
    """Atomically replace `path` with `data`, never rewriting in place.

    Ratchet checkpoints are HARD LINKS to earlier inodes of the same file.
    An in-place `open(path, "wb")` truncates every link sharing that inode,
    quietly rewriting checkpoint history. A temp file plus `os.replace`
    swaps the path onto a fresh inode and leaves the old one (and its links)
    untouched; the original permission bits are preserved.

    By default the path itself is replaced even when it is a symlink (the
    link is swapped for a regular file, never written through). Pass
    `follow_symlinks=True` to resolve a symlink and replace its target
    instead. `mode` sets the permission bits of a newly created file; when
    it is None the process umask is honoured (`0o666 & ~umask`)."""
    p = Path(path)
    # Protected configuration (--protect-config): unauthorized writes from
    # tools/helpers fail closed; authorized owner writes go through the
    # out-of-sandbox owner broker when the OS boundary is active.
    try:
        from . import isolation as _isolation
        if _isolation.before_file_write(p, data, mode=mode):
            return
    except ImportError:
        pass
    if follow_symlinks and p.is_symlink():
        p = p.resolve()          # replace through the link, not the link itself
    try:
        perm = stat.S_IMODE(p.stat().st_mode)
    except OSError:
        perm = int(mode) if mode is not None else (0o666 & ~_process_umask())
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=p.name + ".", suffix=".pedacito-tmp",
                               dir=str(p.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.chmod(tmp, perm)
        _os_replace(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write(path: Path, text: str, style: TextStyle | None = None, *,
          follow_symlinks: bool = False) -> None:
    """Write LF-normalised text to disk, restoring the given encoding style.

    The actual replacement is `write_bytes`: an atomic temp-file + rename,
    never an in-place rewrite, so a hardlinked checkpoint keeps its bytes.
    `follow_symlinks` is forwarded to `write_bytes` (default: replace a
    symlink itself rather than writing through it)."""
    style = style or TextStyle()
    if getattr(style, "_orig_lines", None) is not None \
            and getattr(style, "_orig_eols", None) is not None:
        out = _apply_mixed_eols(text, style)
    else:
        out = text
        if style.newline != "\n":
            out = out.replace("\n", style.newline)
    enc = getattr(style, "encoding", "utf-8") or "utf-8"
    data = out.encode(enc)
    if style.bom:
        data = _BOM_FOR_ENCODING.get(enc, b"\xef\xbb\xbf") + data
    write_bytes(path, data, follow_symlinks=follow_symlinks)


def copy_file_atomic(src: Path, dest: Path, *, follow_symlinks: bool = False) -> None:
    """Copy `src` to `dest` through a temp file, preserving mode and mtime.

    Restores (undo, `pedacito restore`) must never copy into an existing
    inode: the destination may be hardlinked to a ratchet checkpoint, and an
    in-place `shutil.copy2` would rewrite that checkpoint too.

    By default `dest` is replaced even when it is a symlink (the link itself
    is swapped for the copied file, never written through); pass
    `follow_symlinks=True` to resolve a symlink and copy into its target."""
    src = Path(src)
    p = Path(dest)
    if follow_symlinks and p.is_symlink():
        p = p.resolve()          # replace through the link, not the link itself
    try:
        from . import isolation as _isolation
        if _isolation.is_protected_config_path(p):
            data = src.read_bytes()
            if not _isolation.in_owner_config_change():
                _isolation.guard_config_write(p, verb="copy")
            _isolation.owner_write_bytes(p, data)
            return
    except ImportError:
        pass
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=p.name + ".", suffix=".pedacito-tmp",
                               dir=str(p.parent))
    os.close(fd)
    try:
        shutil.copy2(str(src), tmp)
        _os_replace(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def backup_copy(src: Path, dest: Path, keep_existing: bool = True) -> bool:
    """Copy `src`'s exact bytes to `dest`, creating parent directories.

    With `keep_existing`, an existing `dest` is left alone: backup snapshot
    directories are shared by every write of a run, and the FIRST copy of a
    file is the original that `restore` must bring back. Replacement is
    atomic, so this is also safe for the reverse direction (`undo` restoring
    a working file that may share an inode with a checkpoint).

    Sensitive sources (`.env`, `*.pem`, `id_rsa`, `credentials.json`, ...) are
    NEVER copied: the backup store must stay free of secret bytes. Returns
    False when the source is sensitive (no file is created), True otherwise."""
    try:
        # Lazy import: security imports fileio at module load, so a top-level
        # import here would be circular.
        from . import security
        if security.is_sensitive_path(Path(src)):
            return False
    except Exception:
        # WP-9003 (ARCH-02): fail CLOSED.  A sensitivity check that raises must
        # not be treated as "not sensitive" -- that would back up bytes the
        # guard could not vouch for.  Refuse to copy instead.
        return False
    if keep_existing and Path(dest).exists():
        return True
    copy_file_atomic(src, dest)
    return True


def created_manifest(backup_dir) -> Path:
    """Where a snapshot lists the files its run CREATED (a sibling file, so a
    restore of the snapshot's own tree never copies it back)."""
    d = Path(backup_dir)
    return d.parent / f"{d.name}.created"


def note_created(backup_dir, rel: str) -> None:
    """Record that this run created `rel` (so `restore --delete-created` can
    remove it). Best effort."""
    try:
        m = created_manifest(backup_dir)
        m.parent.mkdir(parents=True, exist_ok=True)
        have = m.read_text(encoding="utf-8").splitlines() if m.exists() else []
        if rel not in have:
            with m.open("a", encoding="utf-8") as fh:
                fh.write(rel + "\n")
    except OSError:
        pass


# --- minimal Git-LFS pointer non-corruption guard (W024) -------------------
_GIT_LFS_VERSION = "version https://git-lfs.github.com/spec/v1"
_GIT_LFS_GUIDANCE = (
    "This is a Git-LFS pointer file, not source text. Fetch the real content "
    "with `git lfs pull`, manage the asset with `git lfs track`, or edit it "
    "outside Pedacito; it is never rewritten as plain text."
)


def is_git_lfs_pointer_bytes(data: bytes) -> bool:
    """True when `data` is a standard Git-LFS pointer document.

    A pointer is a tiny text file whose header is the LFS version line plus an
    ``oid sha256:...`` line and a ``size N`` line (optional ``ext-*`` lines
    are allowed). Treating it as ordinary source would corrupt the pointer on
    save (W024)."""
    if not data:
        return False
    head = bytes(data[:4096])
    try:
        text = head.decode("utf-8")
    except UnicodeDecodeError:
        return False
    if text.startswith(BOM):
        text = text[1:]
    lines = [line.rstrip("\r") for line in text.split("\n")]
    if not lines or lines[0] != _GIT_LFS_VERSION:
        return False
    fields: dict[str, str] = {}
    for raw in lines[1:]:
        if not raw.strip():
            continue
        if " " not in raw:
            return False
        key, value = raw.split(" ", 1)
        key, value = key.strip(), value.strip()
        if key in fields:
            return False
        fields[key] = value
    if any(not (key.startswith("ext-") or key in ("version", "oid", "size"))
           for key in fields):
        return False
    oid = fields.get("oid", "")
    size = fields.get("size", "")
    return oid.startswith("sha256:") and bool(oid.split(":", 1)[1].strip()) \
        and size.isdigit()


def is_git_lfs_pointer(path_or_bytes) -> bool:
    """True when a path's header (or raw bytes) is a Git-LFS pointer."""
    if isinstance(path_or_bytes, (bytes, bytearray, memoryview)):
        return is_git_lfs_pointer_bytes(bytes(path_or_bytes))
    try:
        p = Path(path_or_bytes)
        if not p.is_file():
            return False
        with p.open("rb") as fh:
            head = fh.read(4096)
    except OSError:
        return False
    return is_git_lfs_pointer_bytes(head)


def git_lfs_pointer_refusal(rel: str, action: str = "edit") -> str:
    """Actionable refusal text for an attempt to mutate/index an LFS pointer."""
    return (f"refusing to {action} '{rel}': it is a Git-LFS pointer file, not "
            "source text. Fetch the real content with `git lfs pull`, manage "
            "the asset with `git lfs track`, or edit it outside Pedacito.")


def git_lfs_pointer_skip_reason(rel: str, action: str = "index") -> str:
    """Clear skip/indexing reason naming the `git lfs` remediation."""
    return (f"{rel}: Git-LFS pointer file skipped from {action}; fetch the "
            "real content with `git lfs pull` (or track/manage the asset with "
            "`git lfs`)")


def normalise_rel(name: str) -> str:
    """Turn a user- or model-typed path (backslashes, quotes, backticks) into
    the forward-slash relative path the index stores. Leading `./` segments
    are dropped, so `./src/a.py`, `.\\src\\a.py`, and `src/a.py` are one key."""
    p = (name or "").strip().strip("`\"'").replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p


_CASE_CACHE_LOCK = threading.Lock()
_CASE_SENSITIVE_CACHE: dict[tuple, bool] = {}
_CASE_CACHE_MAX = 256


def _default_case_sensitive() -> bool:
    """Platform default when no existing directory can be probed."""
    return os.name != "nt" and sys.platform != "darwin"


def _same_dir_entry(p1: Path, p2: Path, st1, st2) -> bool:
    if os.name == "nt" or (st1.st_ino == 0 and st2.st_ino == 0):
        return os.path.samefile(p1, p2)
    return os.path.samestat(st1, st2)


def _probe_dir_case_sensitive(d: Path) -> bool:
    """Probe `d` using existing directory entries (read-only, zero writes)."""
    try:
        with os.scandir(d) as it:
            checked = 0
            for entry in it:
                name = entry.name
                if not any(("A" <= c <= "Z" or "a" <= c <= "z") for c in name):
                    continue
                swapped = name.swapcase()
                if swapped == name:
                    continue
                p1 = d / name
                p2 = d / swapped
                try:
                    st1 = os.lstat(p1)
                except OSError:
                    continue
                try:
                    st2 = os.lstat(p2)
                except FileNotFoundError:
                    return True
                except OSError:
                    continue
                try:
                    return not _same_dir_entry(p1, p2, st1, st2)
                except OSError:
                    pass
                checked += 1
                if checked >= 8:
                    break
    except OSError:
        pass

    parent = d.parent
    if parent != d and any(("A" <= c <= "Z" or "a" <= c <= "z") for c in d.name):
        swapped = d.name.swapcase()
        if swapped != d.name:
            p2 = parent / swapped
            try:
                st1 = os.lstat(d)
            except OSError:
                return _default_case_sensitive()
            try:
                st2 = os.lstat(p2)
            except FileNotFoundError:
                return True
            except OSError:
                return _default_case_sensitive()
            try:
                return not _same_dir_entry(d, p2, st1, st2)
            except OSError:
                pass
    return _default_case_sensitive()


def is_path_case_sensitive(path: Path | str | None = None) -> bool:
    """True when `path`'s filesystem distinguishes case (e.g. Linux ext4,
    case-sensitive APFS); False on case-insensitive volumes (Windows NTFS,
    default macOS APFS, FAT/SMB mounts).

    Probes an existing directory entry without creating any files on disk."""
    if path is None:
        return _default_case_sensitive()
    try:
        p = Path(path)
    except (TypeError, ValueError):
        return _default_case_sensitive()

    probe_dir: Path | None = None
    cur = p
    for _ in range(32):
        try:
            if cur.is_dir():
                probe_dir = cur
                break
        except OSError:
            pass
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    if probe_dir is None:
        return _default_case_sensitive()

    try:
        st = probe_dir.stat()
        cache_key: tuple = (
            ("dev_ino", st.st_dev, st.st_ino) if st.st_ino
            else ("path", os.path.normcase(str(probe_dir)))
        )
    except OSError:
        cache_key = ("path", os.path.normcase(str(probe_dir)))

    with _CASE_CACHE_LOCK:
        hit = _CASE_SENSITIVE_CACHE.get(cache_key)
        if hit is not None:
            return hit

    result = _probe_dir_case_sensitive(probe_dir)
    with _CASE_CACHE_LOCK:
        if len(_CASE_SENSITIVE_CACHE) >= _CASE_CACHE_MAX:
            try:
                _CASE_SENSITIVE_CACHE.pop(next(iter(_CASE_SENSITIVE_CACHE)))
            except (StopIteration, KeyError):
                _CASE_SENSITIVE_CACHE.clear()
        _CASE_SENSITIVE_CACHE[cache_key] = result
    return result


def path_key(name: str, *, root: Path | str | None = None,
             case_sensitive: bool | None = None) -> str:
    """Filesystem-aware comparison key for a project path (W052).

    Normalises backslashes to forward slashes and strips leading `./` segments
    (without mangling `.hidden/` or `../`). Preserves case on case-sensitive
    filesystems and case-folds on case-insensitive filesystems."""
    p = normalise_rel(name)
    while p.startswith("./"):
        p = p[2:]
    if case_sensitive is None:
        case_sensitive = is_path_case_sensitive(root)
    if not case_sensitive:
        p = p.lower()
    return p


def norm_abs_path_key(path: Path | str, *,
                      case_sensitive: bool | None = None) -> str:
    """Stable, filesystem-aware identity key for an OS path.

    Resolves the path, strips the Windows ``\\\\?\\`` extended-length prefix,
    applies ``os.path.normcase``, and folds case when the enclosing directory
    is on a case-insensitive filesystem (e.g. Windows NTFS or default macOS
    APFS)."""
    try:
        resolved = str(resolve_path(path))
    except OSError:
        resolved = str(Path(path) if isinstance(path, str) else path)
    if resolved.startswith("\\\\?\\"):
        resolved = resolved[4:]
    if case_sensitive is None:
        try:
            probe = Path(resolved).parent
        except (TypeError, ValueError):
            probe = None
        case_sensitive = is_path_case_sensitive(probe)
    normed = os.path.normcase(resolved)
    return normed if case_sensitive else normed.lower()
