"""Unified capability-decision policy engine (WP-4005, §1.2).

`PolicyEngine.evaluate()` is the single place every capability decision --
`run`, `hooks`, `mcp`, `write`, `network`, and subagent inheritance -- is
resolved. It implements the normative five-mode matrix over
`permission_mode`, the `approval_policy` post-processing, the trust-gated
`.pedacito/policy.toml` allow/deny rules, the budget ledger, and strict
subagent intersection (a child can only ever narrow its parent).

The engine is *inactive* for the historical defaults (`permission_mode =
"ask"`, `approval_policy = "ask"`, no session policy, no trusted policy file):
in that case `enforce()` returns `None` and the legacy `allow_*` /
`security.request_permission()` paths keep their exact behaviour, so the
hundreds of existing tool/loop tests are untouched.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import posixpath
import re
import threading
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import proc, security, session_ctx

PERMISSION_MODES = ("plan", "ask", "accept-edits", "workspace-write", "danger")
APPROVAL_POLICIES = ("ask", "never", "auto-safe", "auto-classified")

# Sandbox strength is ORTHOGONAL to `permission_mode` and `approval_policy`:
# the latter decide HOW a capability request is approved, `sandbox_mode`
# decides WHAT the OS sandbox lets the command do. Ordered strictest -> loosest
# so a managed team policy can only ever narrow (never widen) the ceiling.
SANDBOX_MODES = ("read-only", "workspace-write", "danger-full-access", "off")
SANDBOX_MODE_ORDER = SANDBOX_MODES
_SANDBOX_MODE_STRICTNESS = {
    "read-only": 0, "workspace-write": 1, "danger-full-access": 2, "off": 3,
}

# Capabilities that mutate state or execute something: the budget gate and the
# `plan` mode hard-deny apply to exactly these. `external_write` (WP-8501)
# writes outside the project root and `local_service` (WP-8502b) reaches a
# local admin CLI / loopback service, so both are mutating too.
_MUTATING_CAPABILITIES = (
    "write", "delete", "run", "hook", "mcp", "network", "subagent",
    "sensitive_write", "external_write", "external_move", "external_delete",
    "local_service",
)

# Workspace-mutating capabilities denied outright by `sandbox_mode =
# "read-only"` (edit/move/codemod funnel into `write`/`delete`). An external
# write or a local-service reach is refused by the same read-only ceiling.
_WORKSPACE_MUTATING = ("write", "delete", "sensitive_write",
                       "external_write", "external_move", "external_delete",
                       "local_service")

# Every capability the engine knows. Anything else is refused outright
# (`policy:unknown_capability`) -- never silently downgraded to "read".
_KNOWN_CAPABILITIES = (
    "read", "write", "delete", "run", "hook", "mcp", "network", "subagent",
    "sensitive_write", "sensitive_read",
    "external_read", "external_write", "external_move", "external_delete",
    "local_service",
)

# Subagent roles that are read-only by construction.
_READ_ONLY_ROLES = ("explore", "verifier")

_SAFE_COMMAND_PREFIXES = ("pytest", "ruff", "git status", "git diff")

_STRICTNESS = {"deny": 3, "ask": 2, "allow": 1}

# Strictness order for `permission_mode` and `approval_policy`: a lower rank is
# STRICTER. `policy.toml` can only ever move the effective value to a stricter
# rank, never loosen what the CLI/config explicitly chose.
_MODE_STRICTNESS = {
    "plan": 0, "ask": 1, "accept-edits": 2, "workspace-write": 3, "danger": 4,
}
_APPROVAL_STRICTNESS = {"never": 0, "ask": 1, "auto-safe": 2, "auto-classified": 3}

# The `[policy]`, `[paths]`, `[commands]`, `[network]`, `[mcp]` and `[budget]`
# tables must each be a dict; these list fields must be lists of strings.
_POLICY_TABLES = ("policy", "paths", "commands", "network", "mcp", "budget",
                  "capabilities", "permissions")
_LIST_FIELDS_BY_TABLE = {
    "paths": ("allow", "deny"),
    "commands": ("allow", "deny"),
    "network": ("allow_domains", "deny_domains"),
    "mcp": ("allow_servers", "deny_servers"),
}

# Shell metacharacters that mean a command is never a safe, auto-allowed one.
_SHELL_META_CHARS = frozenset(";|&`$<>\n\r")


@dataclass(frozen=True)
class PolicyRequest:
    """One capability decision to resolve."""

    capability: str
    target: str
    session_id: str = ""
    is_subagent: bool = False
    is_background: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PolicyDecision:
    """The engine's verdict."""

    decision: str          # "allow" | "ask" | "deny"
    matched_rule: str
    reason: str
    requires_sandbox: bool = False


# --------------------------------------------------------------------------- #
# policy file loading (trust-gated)                                          #
# --------------------------------------------------------------------------- #

def policy_path(root: Path | str, cfg: Any = None) -> Path:
    """The resolved path of the policy file for `root`."""
    rel = str(getattr(cfg, "policy_file", ".pedacito/policy.toml")
              or ".pedacito/policy.toml")
    return Path(root) / rel


def policy_file_exists(root: Path | str, cfg: Any = None) -> bool:
    try:
        return policy_path(root, cfg).is_file()
    except (OSError, ValueError):
        return False


def _policy_file_stamp(path: Path) -> tuple[Any, ...]:
    """Return `(kind, path, mtime_ns, size, sha256)` for a policy file.

    Detects mtime, size, content hash, symlink replacement, and read/stat
    errors so `PolicyEngine` revalidates accurately and fails closed.
    """
    p_str = str(path)
    try:
        if path.is_symlink() or security.is_junction_or_reparse(path):
            return ("symlink", p_str)
    except OSError as exc:
        return ("error", p_str, type(exc).__name__, str(exc))
    try:
        st = path.lstat()
    except FileNotFoundError:
        return ("missing", p_str)
    except OSError as exc:
        return ("error", p_str, type(exc).__name__, str(exc))
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return ("missing", p_str)
    except OSError as exc:
        return ("error", p_str, type(exc).__name__, str(exc))
    mtime_ns = getattr(st, "st_mtime_ns", int(st.st_mtime * 1_000_000_000))
    return ("file", p_str, int(mtime_ns), int(st.st_size),
            hashlib.sha256(raw).hexdigest())


def _canonical_doc_hash(doc: dict[str, Any] | None) -> str:
    try:
        encoded = json.dumps(doc or {}, sort_keys=True, default=str).encode("utf-8")
    except Exception:
        encoded = repr(doc).encode("utf-8", errors="replace")
    return hashlib.sha256(encoded).hexdigest()


def _managed_policy_stamp_and_doc() -> tuple[tuple[Any, ...], dict[str, Any]]:
    try:
        from . import team_policy
        mpath = team_policy.managed_policy_path()
        stamp = _policy_file_stamp(mpath)
        doc = team_policy.load_managed_policy()
    except Exception as exc:
        return (("error", "managed_policy", type(exc).__name__, str(exc)),
                {"_schema_error": f"managed policy could not be loaded: {exc}"})
    if not isinstance(doc, dict):
        doc = {"_schema_error": "managed policy root must be a table"}
    if stamp[0] in ("error", "symlink") and "_schema_error" not in doc and not doc:
        doc = {"_schema_error": f"cannot read managed policy: {stamp[2] if len(stamp) > 2 else stamp[0]}"}
    return stamp, doc


def load_policy_file(root: Path | str, cfg: Any = None) -> dict[str, Any]:
    """The parsed `.pedacito/policy.toml`, or `{}`.

    Returns `{}` when the file does not exist or is NOT trusted
    (`config.is_trusted`). A trusted policy file that cannot be read or
    parsed fails CLOSED via `_schema_error`.
    """
    path = policy_path(root, cfg)
    try:
        is_sym = path.is_symlink() or security.is_junction_or_reparse(path)
        exists = is_sym or path.exists()
    except OSError as exc:
        return {"_schema_error": f"cannot inspect {path.name}: {exc}"}
    if not exists:
        return {}
    if is_sym:
        # Symlinked project policy is never trusted.
        return {}
    try:
        from . import config as config_mod
        if not config_mod.is_trusted(path):
            return {}
    except Exception:
        return {}
    try:
        raw = path.read_bytes()
    except OSError as exc:
        return {"_schema_error": f"cannot read {path.name}: {exc}"}
    # A UTF-16 file (the PowerShell `Out-File -Encoding Unicode` default) is
    # refused cleanly rather than trusted; a UTF-8 BOM (PowerShell
    # `Out-File -Encoding UTF8` / `Set-Content -Encoding utf8`) is stripped so
    # a valid trusted policy still parses (R2-BUG-01).
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return {"_schema_error": f"{path.name} appears to be UTF-16 (not UTF-8); "
                "re-save as UTF-8"}
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        return {"_schema_error": f"invalid UTF-8 in {path.name}: {exc}"}
    try:
        data = tomllib.loads(text)
    except ValueError as exc:
        # A *trusted* policy.toml with a syntax error must fail closed rather
        # than silently dropping its deny rules.
        return {"_schema_error": f"invalid TOML in {path.name}: {exc}"}
    return data if isinstance(data, dict) else {"_schema_error": "policy root must be a table"}


def _effective(root: Path | str | None, cfg: Any) -> tuple[str, str]:
    """(permission_mode, approval_policy) from cfg, defensively validated."""
    mode = str(getattr(cfg, "permission_mode", "ask") or "ask").strip().lower()
    approval = str(getattr(cfg, "approval_policy", "ask") or "ask") \
        .strip().lower()
    if mode not in PERMISSION_MODES:
        mode = "ask"
    if approval not in APPROVAL_POLICIES:
        approval = "ask"
    return mode, approval


def policy_active(cfg: Any, root: Path | str | None = None) -> bool:
    """True when the policy engine should govern this config/root.

    The engine is consulted only when something explicitly opts in: a policy
    attached to `cfg` or the session, `permission_mode`/`approval_policy`
    differing from their defaults, a `sandbox_mode = "read-only"` ceiling
    (which must deny workspace writes/deletes), or a *trusted* policy file
    under `root`.
    """
    if getattr(cfg, "policy", None) is not None:
        return True
    sess = session_ctx.current_session()
    if sess is not None and getattr(sess, "policy", None) is not None:
        return True
    mode, approval = _effective(root, cfg)
    if mode != "ask" or approval != "ask":
        return True
    # `sandbox_mode = "read-only"` (explicit or managed) must activate the
    # engine so `write`/`delete`/`sensitive_write` are denied even under the
    # default `ask`/`ask` permission/approval settings.
    if effective_sandbox_mode(cfg, root=root) == "read-only":
        return True
    # A taint-quarantined turn must activate the engine even under the legacy
    # `ask`/`ask` default: otherwise mutating capabilities bypass the
    # quarantine entirely instead of prompting the broker / failing closed.
    try:
        from . import taint
        if taint.current_tracker().quarantined:
            return True
    except Exception:
        pass
    try:
        from .team_policy import managed_policy_path
        mp = managed_policy_path()
        if (mp.is_symlink() or security.is_junction_or_reparse(mp)
                or mp.exists()):
            return True
    except (OSError, ValueError):
        return True
    if root is not None:
        try:
            from . import config as config_mod
            if policy_file_exists(root, cfg) and \
                    config_mod.is_trusted(policy_path(root, cfg)):
                return True
        except Exception:
            pass
    return False


def engine_for(cfg: Any, root: Path | str | None = None):
    """The active `PolicyEngine` for this config/root, or None (legacy)."""
    if not policy_active(cfg, root):
        return None
    attached = getattr(cfg, "policy", None)
    if attached is not None and hasattr(attached, "evaluate"):
        if hasattr(attached, "revalidate"):
            attached.revalidate()
        return attached
    sess = session_ctx.current_session()
    if sess is not None and getattr(sess, "policy", None) is not None:
        if hasattr(sess.policy, "revalidate"):
            sess.policy.revalidate()
        return sess.policy
    return PolicyEngine(cfg, root=root)


def policy_fingerprint(cfg: Any, root: Path | str | None = None) -> str:
    """Stable fingerprint of the active managed policy, trusted project policy,
    and effective mode/approval/sandbox settings.

    Used by GUI/TUI/CLI/daemon/ACP grant caches to expire session-scoped grants
    immediately whenever policy narrows or changes.
    """
    try:
        root_path = Path(root) if root is not None else None
        m_stamp, m_doc = _managed_policy_stamp_and_doc()
        p_stamp: tuple[Any, ...] = ("none",)
        p_doc: dict[str, Any] = {}
        trusted = False
        if root_path is not None:
            p_path = policy_path(root_path, cfg)
            p_stamp = _policy_file_stamp(p_path)
            try:
                from . import config as config_mod
                trusted = bool(config_mod.is_trusted(p_path))
            except Exception:
                trusted = False
            p_doc = load_policy_file(root_path, cfg)
        cfg_mode, cfg_approval = _effective(root_path, cfg)
        cfg_sandbox = (
            bool(getattr(cfg, "sandbox", True)),
            str(getattr(cfg, "sandbox_mode", "workspace-write")
                or "workspace-write").strip().lower(),
        )
        engine_doc = getattr(getattr(cfg, "policy", None), "policy_doc", None)
        if not isinstance(engine_doc, dict):
            engine_doc = None
        payload = (
            m_stamp,
            _canonical_doc_hash(m_doc),
            p_stamp,
            trusted,
            _canonical_doc_hash(p_doc),
            _canonical_doc_hash(engine_doc) if engine_doc is not None else "",
            cfg_mode,
            cfg_approval,
            cfg_sandbox,
        )
        return hashlib.sha256(repr(payload).encode("utf-8")).hexdigest()
    except Exception as exc:
        return f"error:{type(exc).__name__}:{exc}"


def enforce(cfg: Any, capability: str, target: str, *,
            root: Path | str | None = None, is_subagent: bool = False,
            is_background: bool = False, metadata: dict[str, Any] | None = None,
            session_id: str = "") -> PolicyDecision | None:
    """Resolve one capability, or None when the policy engine is inactive.

    Returns `None` for the legacy default configuration (no policy), so the
    caller's existing `allow_*` / `security.request_permission()` flow is
    unchanged. Otherwise returns the normative `PolicyDecision`.
    """
    engine = engine_for(cfg, root)
    if engine is None:
        return None
    req = PolicyRequest(capability, target, session_id=session_id,
                        is_subagent=is_subagent, is_background=is_background,
                        metadata=metadata or {})
    return engine.evaluate(req)


# --------------------------------------------------------------------------- #
# matching helpers                                                            #
# --------------------------------------------------------------------------- #

_DRIVE_RE = re.compile(r"^([A-Za-z]):(.*)$")


def _strip_drive(p: str) -> str:
    """Remove a leading Windows drive letter and any leading slashes."""
    m = _DRIVE_RE.match(p)
    if m:
        return m.group(2).lstrip("/")
    return p.lstrip("/")


def _strip_ntfs_tricks_path(raw: str) -> str:
    """Strip Windows NTFS Alternate Data Stream suffixes (`file::$DATA`) and
    trailing spaces/dots from every *non-drive* path component, matching
    `security._strip_ntfs_tricks` so `env::$DATA` and `server.pem ` cannot slip
    past a lexical `[paths].deny`. A leading drive letter and any `.`/empty
    components are preserved."""
    drive = ""
    m = _DRIVE_RE.match(raw)
    if m:
        drive = m.group(1) + ":"
        raw = m.group(2)
    out: list[str] = []
    for part in raw.split("/"):
        if part in ("", ".", ".."):
            out.append(part)
            continue
        s = part
        if ":" in s:
            s = s.split(":", 1)[0]
        s = s.rstrip(" .")
        out.append(s)
    tail = "/".join(out)
    if drive:
        return drive + "/" + tail.lstrip("/")
    return tail


def _norm_path(target: str, root: Path | str | None = None) -> str | None:
    """Canonical root-relative POSIX path for `target`, or None when it escapes
    `root` (a leading `..`, an absolute path not under `root`, or a symlink
    inside `root` that resolves outside it).

    Windows spellings (`C:\\proj\\a`) are folded to POSIX, `\\` becomes `/`,
    leading `./` is stripped, NTFS ADS/trailing-space-dot tricks are removed,
    and the result is `posixpath.normpath`-cleaned. When `root` is given the
    path is also resolved through symlinks, so an in-repo link (`notes.txt ->
    .env`) is matched under its real target rather than its lexical spelling.
    An empty target normalises to "" (the project root itself)."""
    raw = str(target or "").strip().strip("`\"'").replace("\\", "/")
    raw = raw.strip()
    raw = _strip_ntfs_tricks_path(raw)
    while raw.startswith("./"):
        raw = raw[2:]
    if not raw:
        return ""
    is_abs = raw.startswith("/") or bool(_DRIVE_RE.match(raw))
    if is_abs:
        if root is not None:
            root_str = str(root).replace("\\", "/").rstrip("/")
            # Compare drive letters (if any) case-insensitively, then the tail.
            r_drive, r_tail = _split_drive(raw)
            rr_drive, rr_tail = _split_drive(root_str)
            if r_drive and rr_drive and r_drive.lower() != rr_drive.lower():
                return None                      # a different drive escapes
            if r_drive and not rr_drive:
                return None
            if r_tail == rr_tail:
                raw = "."
            elif rr_tail and r_tail.startswith(rr_tail.rstrip("/") + "/"):
                raw = r_tail[len(rr_tail.rstrip("/")):].lstrip("/")
            else:
                return None                      # absolute path outside the root
        else:
            raw = _strip_drive(raw)
    norm = posixpath.normpath(raw).replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    if norm == ".":
        norm = ""
    norm = norm.lstrip("/")
    if norm == ".." or norm.startswith("../"):
        return None                              # escapes the root
    # Resolve symlinks under `root` so an in-repo link cannot bypass a lexical
    # `[paths].deny` (or escape the root without a `..` in its spelling).
    if root is not None and norm:
        try:
            root_path = Path(str(root)).expanduser()
            resolved_root = root_path.resolve()
            resolved = (root_path / norm).resolve()
            try:
                norm = resolved.relative_to(resolved_root).as_posix()
            except ValueError:
                return None                      # a symlink escapes the root
        except OSError:
            pass        # unresolved (missing dir / unreadable): keep lexical
    if norm == ".." or norm.startswith("../"):
        return None                              # escapes the root
    return norm


def _split_drive(p: str) -> tuple[str, str]:
    """(drive-letter-without-colon, rest-after-slash) for a POSIX path."""
    m = _DRIVE_RE.match(p)
    if m:
        return m.group(1), m.group(2).lstrip("/")
    return "", p.lstrip("/")


def _path_match(rel: str, pattern: str, root: Path | str | None = None) -> bool:
    norm = _norm_path(rel, root)
    if norm is None:
        return False
    p = str(pattern or "").strip().strip("/")
    if not p:
        return False
    nf = norm.casefold()
    pf = p.casefold()
    if fnmatch.fnmatchcase(nf, pf):
        return True
    # A leading "**/" also matches a top-level file.
    if p.startswith("**/") and fnmatch.fnmatchcase(nf, p[3:].casefold()):
        return True
    # A bare name glob (".env*", "*.pem") matches the basename anywhere in the
    # tree, so `deny = [".env*"]` covers `sub/.env` and `keys/x.pem` alike.
    if "/" not in p:
        basename = nf.rsplit("/", 1)[-1]
        if fnmatch.fnmatchcase(basename, pf):
            return True
    return False


def _external_pattern_match(target: str, pattern: str,
                            root: Path | str | None = None) -> bool:
    """Match an external absolute path against a policy path pattern.

    `_path_match` requires a root-relative path, so external targets outside
    the project root would never match `[paths].deny` / managed deny rules.
    This matcher compares against the normalized absolute path AND suffix
    segments / basename globs, preserving the same case-insensitive fnmatch
    semantics without weakening containment (the capability is already
    external-broker gated).
    """
    raw = str(target or "").strip().strip("`\"'")
    p = str(pattern or "").strip().replace("\\", "/")
    if not raw or not p:
        return False
    norm = posixpath.normpath(raw.replace("\\", "/"))
    candidates = [norm.casefold()]
    rel = _norm_path(raw, root)
    if rel is not None:
        candidates.append(rel.casefold())
    pf = p.lstrip("/").casefold()
    for cand in candidates:
        if fnmatch.fnmatchcase(cand, pf) or fnmatch.fnmatchcase(cand, p.casefold()):
            return True
        if p.startswith("**/") and fnmatch.fnmatchcase(cand, p[3:].casefold()):
            return True
        if "/" not in p:
            if fnmatch.fnmatchcase(cand.rsplit("/", 1)[-1], pf):
                return True
        else:
            parts = cand.split("/")
            for i in range(len(parts)):
                if fnmatch.fnmatchcase("/".join(parts[i:]), pf):
                    return True
    return False


def _command_tokens(command: str) -> list[str]:
    """argv for a command string, or [] when unsplittable/empty."""
    cmd = str(command or "").strip()
    if not cmd:
        return []
    try:
        argv = proc.split_command(cmd)
    except ValueError:
        argv = cmd.split()
    return [str(a) for a in argv if str(a) != ""]


def _argv0_exe(name: str) -> str:
    """Bare lower-case executable name of argv[0] (path, `.exe` and version
    suffix dropped): `/usr/bin/git` -> `git`, `git.exe` -> `git`."""
    base = str(name or "").replace("\\", "/").rsplit("/", 1)[-1].lower()
    if base.endswith(".exe"):
        base = base[:-4]
    return base


def _norm_command(command: str) -> tuple[list[str], str, str]:
    """`(tokens, exe, basename_form)` for `command`.

    `tokens` is the argv with a leading wrapper executable unwrapped (`env`,
    `sudo`, `nohup`, `nice`, `timeout`, `command`); `exe` is argv[0] reduced to
    its bare basename; `basename_form` is the whitespace-normalised command
    with argv[0] already reduced (so `/usr/bin/git push` and `git  push` both
    compare as `git push`)."""
    tokens = _command_tokens(command)
    if not tokens:
        return [], "", ""
    tokens = _unwrap_wrapper(tokens)
    if not tokens:
        return [], "", ""
    exe = _argv0_exe(tokens[0])
    basename_form = " ".join([exe] + tokens[1:]).casefold()
    return tokens, exe, basename_form


# Executables that wrap the real command without changing what it does, so a
# `[commands].deny = ["git push"]` rule still matches `sudo git push`,
# `env FOO=1 git push`, `nohup git push`, etc. (ARCH-05 wrapper bypass).
_WRAPPER_EXES = frozenset({"env", "sudo", "nohup", "nice", "timeout",
                           "command"})

_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _is_env_assignment(token: str) -> bool:
    """`KEY=VAL` (a leading environment assignment), never an `--opt=value`
    flag, so `env git push --flag=a=b` keeps its `--flag=a=b` argument."""
    return bool(_ENV_ASSIGN_RE.match(token))


def _is_duration(token: str) -> bool:
    """A bare numeric `timeout` duration / `nice` adjustment (`5`, `5s`,
    `1.5m`, `-5`), so a positional argument is skipped, never the command."""
    return bool(re.fullmatch(r"[-+]?\d+(\.\d+)?[smhd]?", token or ""))


def _unwrap_wrapper(tokens: list[str]) -> list[str]:
    """Strip a leading wrapper executable (and its own arguments) so the inner
    command is what a `[commands]` rule matches. Chained wrappers
    (`sudo env FOO=1 git ...`) are unwrapped repeatedly. Only the LEADING
    `KEY=VAL` assignments after `env` are dropped -- never an arbitrary later
    argument that happens to contain `=`."""
    result = list(tokens)
    while result and _argv0_exe(result[0]) in _WRAPPER_EXES:
        wrapper = _argv0_exe(result[0])
        rest = result[1:]
        i = 0
        n = len(rest)
        if wrapper == "env":
            # Skip only leading `KEY=VAL` assignments and `env`'s own options
            # (options that take a value consume the following token).
            while i < n:
                tok = rest[i]
                if _is_env_assignment(tok) or tok in (
                        "-i", "--ignore-environment", "-0", "--null", "-",
                        "-S", "--split-string"):
                    i += 1
                    continue
                if tok in ("-C", "--chdir", "-u", "--unset"):
                    i += 2
                    continue
                break
        elif wrapper == "command":
            while i < n and rest[i] in ("-p", "-v", "-V"):
                i += 1
        elif wrapper == "sudo":
            while i < n and rest[i].startswith("-") and rest[i] != "-":
                if rest[i] in ("-u", "--user", "-g", "--group", "-h", "--host",
                               "-p", "--prompt", "-C", "--chdir", "-D",
                               "--chdir", "-T", "--command-timeout",
                               "--close-from"):
                    i += 2
                else:
                    i += 1
        elif wrapper == "nice":
            while i < n and rest[i].startswith("-") and rest[i] != "-":
                if rest[i] in ("-n", "--adjustment"):
                    i += 2
                else:
                    i += 1
            if i < n and _is_duration(rest[i]):
                i += 1                     # a bare positional adjustment
        elif wrapper == "timeout":
            while i < n and rest[i].startswith("-") and rest[i] != "-":
                if rest[i] in ("-k", "--kill-after", "-s", "--signal"):
                    i += 2
                else:
                    i += 1
            if i < n and _is_duration(rest[i]):
                i += 1                     # the positional duration
        else:  # nohup
            while i < n and rest[i].startswith("-") and rest[i] != "-":
                i += 1
        if i >= n:
            return []
        result = rest[i:]
    return result


def _word_token_match(got: str, want: str) -> bool:
    """True when a single command token `got` matches glob `want`.

    A glob with no wildcard requires an exact token match, so `ls` never
    matches `lsof` and `pytest` never matches `pytest-evil`; a wildcard uses
    fnmatch."""
    if "*" in want or "?" in want or "[" in want:
        return fnmatch.fnmatchcase(got, want)
    return got == want


def _command_match(command: str, pattern: str) -> bool:
    cmd = str(command or "").strip()
    p = str(pattern or "").strip()
    if not p:
        return False
    tokens, exe, basename_form = _norm_command(cmd)
    if not tokens:
        return False
    pf = " ".join(p.split()).casefold()
    if not pf:
        return False
    # Whole normalized-string globs (`rm -rf *`, `git push*`, `git status`).
    if fnmatch.fnmatchcase(basename_form, pf):
        return True
    if fnmatch.fnmatchcase(" ".join(tokens).casefold(), pf):
        return True
    ptoks = pf.split()
    # A bare single-token pattern with no wildcard names the EXECUTABLE: it
    # matches exactly argv[0]'s basename (arguments ignored), never a longer
    # name like `lsof` or `pytest-evil`.
    if len(ptoks) == 1 and not any(ch in ptoks[0] for ch in "*?["):
        return exe == ptoks[0]
    # Tokenized matching: argv[0] reduced to its bare basename, with a
    # trailing `*` covering the rest of the arguments and no-prefix overmatch.
    trailing = ptoks[-1] == "*"
    core = ptoks[:-1] if trailing else ptoks
    if not core:
        return False
    b_toks = basename_form.split()
    if len(b_toks) < len(core):
        return False
    if not trailing and len(b_toks) != len(core):
        return False
    for want, got in zip(core, b_toks):
        if not _word_token_match(got, want):
            return False
    return True


def _has_shell_meta(command: str) -> bool:
    return any(ch in _SHELL_META_CHARS for ch in str(command or ""))


def _validate_policy_doc(doc: dict[str, Any]) -> list[str]:
    """Schema errors in a trusted `policy.toml`, or []. A malformed table or a
    non-list-of-strings field is an error the engine must fail closed on."""
    errors: list[str] = []
    if "_schema_error" in doc and doc["_schema_error"]:
        errors.append(str(doc["_schema_error"]))
    for table in _POLICY_TABLES:
        if table not in doc:
            continue
        value = doc[table]
        if not isinstance(value, dict):
            errors.append(f"[{table}] must be a table, not {type(value).__name__}")
            continue
        for field_name in _LIST_FIELDS_BY_TABLE.get(table, ()):
            if field_name not in value:
                continue
            items = value[field_name]
            if not isinstance(items, list):
                errors.append(f"[{table}].{field_name} must be a list of strings")
                continue
            for i, item in enumerate(items):
                if not isinstance(item, str):
                    errors.append(
                        f"[{table}].{field_name}[{i}] must be a string")
        if table in ("policy", "capabilities", "permissions"):
            for key, value in doc[table].items():
                if (str(key).startswith(("allow_", "enable_"))
                        and not isinstance(value, bool)):
                    errors.append(f"[{table}].{key} must be true or false")
    return errors


def _stricter_mode(a: str, b: str) -> str:
    return a if _MODE_STRICTNESS[a] <= _MODE_STRICTNESS[b] else b


def _stricter_approval(a: str, b: str) -> str:
    return a if _APPROVAL_STRICTNESS[a] <= _APPROVAL_STRICTNESS[b] else b


def narrow_permission_mode(current: str, requested: str = "") -> str:
    """The stricter of two permission modes (a lower rank is stricter).

    An empty/invalid `requested` inherits `current`; an invalid `current`
    falls back to ``"ask"``. Personas and per-package policies use this so
    they can only narrow the workspace's effective mode.
    """
    base = str(current or "ask").strip().lower()
    if base not in PERMISSION_MODES:
        base = "ask"
    want = str(requested or "").strip().lower()
    if want not in PERMISSION_MODES:
        return base
    return _stricter_mode(base, want)


def narrow_approval_policy(current: str, requested: str = "") -> str:
    """The stricter of two approval policies (``never`` is strictest)."""
    base = str(current or "ask").strip().lower()
    if base not in APPROVAL_POLICIES:
        base = "ask"
    want = str(requested or "").strip().lower()
    if want not in APPROVAL_POLICIES:
        return base
    return _stricter_approval(base, want)


def narrow_sandbox_mode(current: str, requested: str = "") -> str:
    """The stricter of two sandbox modes (``read-only`` is strictest, ``off``
    loosest). Managed team policy uses this so it can only narrow (never
    loosen) the effective `sandbox_mode`."""
    base = str(current or "workspace-write").strip().lower()
    if base not in SANDBOX_MODES:
        base = "workspace-write"
    want = str(requested or "").strip().lower()
    if want not in SANDBOX_MODES:
        return base
    if _SANDBOX_MODE_STRICTNESS[base] <= _SANDBOX_MODE_STRICTNESS[want]:
        return base
    return want


def _narrowed_sandbox_mode(cfg: Any, policy_doc: dict[str, Any],
                           managed_policy_doc: dict[str, Any]) -> str:
    """`cfg`'s sandbox mode narrowed by a policy doc and the managed policy.

    `sandbox = false` reads as "off"; a trusted policy.toml or the managed
    team policy can only NARROW the result (`read-only` is strictest)."""
    if not getattr(cfg, "sandbox", True):
        mode = "off"
    else:
        mode = str(getattr(cfg, "sandbox_mode", "workspace-write")
                   or "workspace-write").strip().lower()
        if mode not in SANDBOX_MODES:
            mode = "workspace-write"
    doc = policy_doc.get("policy") if isinstance(policy_doc, dict) else None
    doc = doc if isinstance(doc, dict) else {}
    doc_sandbox = str(doc.get("sandbox_mode") or "").strip().lower()
    if doc_sandbox not in SANDBOX_MODES:
        doc_sandbox = ""
    managed = managed_policy_doc.get("policy") \
        if isinstance(managed_policy_doc, dict) else None
    managed = managed if isinstance(managed, dict) else {}
    managed_sandbox = str(
        managed.get("sandbox_mode")
        or managed_policy_doc.get("sandbox_mode") or ""
    ).strip().lower()
    if managed_sandbox not in SANDBOX_MODES:
        managed_sandbox = ""
    if doc_sandbox:
        mode = narrow_sandbox_mode(mode, doc_sandbox)
    if managed_sandbox:
        mode = narrow_sandbox_mode(mode, managed_sandbox)
    return mode


def effective_sandbox_mode(cfg: Any, root: Path | str | None = None) -> str:
    """The effective `sandbox_mode` for `cfg`, narrowed by the trusted
    policy.toml (when `root` is given) and the managed team policy.

    This is the single source of truth both the `PolicyEngine` and
    `sandbox.effective_sandbox_mode` share, so a managed ``sandbox_mode =
    "read-only"`` ceiling is enforced at OS execution time even when
    `cfg.sandbox_mode` is looser or `cfg.sandbox = False`.
    """
    if root is not None:
        try:
            policy_doc = load_policy_file(root, cfg)
        except Exception:
            policy_doc = {}
    else:
        policy_doc = {}
    try:
        from .team_policy import load_managed_policy
        managed_policy_doc = load_managed_policy()
    except Exception:
        managed_policy_doc = {}
    if not isinstance(managed_policy_doc, dict):
        managed_policy_doc = {}
    return _narrowed_sandbox_mode(cfg, policy_doc, managed_policy_doc)


def _tool_set(value: Any) -> tuple[str, ...]:
    out: list[str] = []
    for item in tuple(value or ()):
        text = str(item or "").strip()
        if text and text not in out:
            out.append(text)
    return tuple(out)


def _domain_match(domain: str, pattern: str) -> bool:
    d = str(domain or "").strip().lower().rstrip(".")
    p = str(pattern or "").strip().lower().rstrip(".")
    if p == "*":
        return True
    if not p:
        return False
    return d == p or d.endswith("." + p) or fnmatch.fnmatch(d, p)


def _mcp_server(target: str) -> str:
    return str(target or "").strip().split("/", 1)[0]


def _server_match(server: str, pattern: str) -> bool:
    s = str(server or "").strip().lower()
    p = str(pattern or "").strip().lower()
    if not p:
        return False
    if p == "*":
        return True
    return fnmatch.fnmatch(s, p)


# --------------------------------------------------------------------------- #
# the engine                                                                  #
# --------------------------------------------------------------------------- #

class PolicyEngine:
    """The single capability-decision engine for one session/config."""

    def __init__(
        self,
        cfg: Any,
        root: Path | None = None,
        *,
        policy_doc: dict[str, Any] | None = None,
        parent_policy: "PolicyEngine | None" = None,
        budget_ledger: Any = None,
        event_bus: Any = None,
        _forced_mode: str = "",
        _forced_approval: str = "",
    ) -> None:
        self.cfg = cfg
        self.root = Path(root) if root is not None else None
        self.parent_policy = parent_policy
        self.budget_ledger = budget_ledger
        self.event_bus = event_bus
        # Persona / per-package narrowing (WP-6003): a child engine may carry
        # a tool allowlist, a tool denylist and a lower cost cap. Empty tuples
        # mean "inherit the parent", never "allow nothing".
        self.allowed_tools: tuple[str, ...] = ()
        self.denied_tools: tuple[str, ...] = ()
        self.max_cost_usd: float = 0.0
        self._forced_mode = str(_forced_mode or "").strip().lower()
        forced_approval = str(_forced_approval or "").strip().lower()
        self._forced_approval = (forced_approval
                                 if forced_approval in APPROVAL_POLICIES else "")
        self._explicit_policy_doc = policy_doc is not None
        self._explicit_policy_raw = (dict(policy_doc)
                                     if isinstance(policy_doc, dict) else {})
        self._had_trusted_project_policy = False
        self._reload_lock = threading.RLock()
        self._last_state_key: Any = None
        self.fingerprint = ""
        self.policy_doc: dict[str, Any] = {}
        self.managed_policy_doc: dict[str, Any] = {}
        self.schema_errors: list[str] = []
        self.managed_schema_errors: list[str] = []
        self.mode = "ask"
        self.approval_policy = "ask"
        self.sandbox_mode = "workspace-write"
        self._reload_locked()

    def _reload_locked(self) -> bool:
        """Reload managed policy and trusted project policy, recomputing
        effective mode/approval/sandbox. Returns True when policy state changed."""
        parent_fp = ""
        if self.parent_policy is not None:
            if hasattr(self.parent_policy, "revalidate"):
                self.parent_policy.revalidate()
            parent_fp = str(getattr(self.parent_policy, "fingerprint", "") or "")

        managed_stamp, managed_policy_doc = _managed_policy_stamp_and_doc()

        if self._explicit_policy_doc:
            loaded_policy = self._explicit_policy_raw
            proj_stamp: tuple[Any, ...] = (
                "explicit", _canonical_doc_hash(loaded_policy))
        elif self.root is not None:
            p_path = policy_path(self.root, self.cfg)
            disk_stamp = _policy_file_stamp(p_path)
            trusted = False
            try:
                from . import config as config_mod
                trusted = bool(config_mod.is_trusted(p_path))
            except Exception:
                trusted = False
            loaded_policy = load_policy_file(self.root, self.cfg)
            if loaded_policy and "_schema_error" not in loaded_policy:
                self._had_trusted_project_policy = True
            elif (self._had_trusted_project_policy
                  and disk_stamp[0] in ("error", "symlink")):
                why = disk_stamp[2] if len(disk_stamp) > 2 else disk_stamp[0]
                loaded_policy = {
                    "_schema_error": f"cannot read trusted {p_path.name}: {why}"
                }
            proj_stamp = (disk_stamp, trusted)
        else:
            loaded_policy = {}
            proj_stamp = ("none",)

        cfg_mode, cfg_approval = _effective(self.root, self.cfg)
        cfg_sandbox = (
            bool(getattr(self.cfg, "sandbox", True)),
            str(getattr(self.cfg, "sandbox_mode", "workspace-write")
                or "workspace-write").strip().lower(),
        )
        state_key = (
            managed_stamp,
            _canonical_doc_hash(managed_policy_doc),
            proj_stamp,
            _canonical_doc_hash(loaded_policy),
            cfg_mode,
            cfg_approval,
            cfg_sandbox,
            self._forced_mode,
            self._forced_approval,
            parent_fp,
        )
        if state_key == self._last_state_key:
            return False

        self.policy_doc = loaded_policy if isinstance(loaded_policy, dict) else {}
        self.managed_policy_doc = (managed_policy_doc
                                   if isinstance(managed_policy_doc, dict)
                                   else {})
        self.schema_errors = _validate_policy_doc(self.policy_doc)
        self.managed_schema_errors = _validate_policy_doc(
            self.managed_policy_doc)
        all_schema_errors = list(self.schema_errors)
        all_schema_errors.extend(
            "managed policy: " + error
            for error in self.managed_schema_errors)
        self.schema_errors = all_schema_errors

        doc = self.policy_doc.get("policy")
        doc = doc if isinstance(doc, dict) else {}
        doc_mode = str(doc.get("permission_mode") or "").strip().lower()
        doc_approval = str(doc.get("approval_policy") or "").strip().lower()
        if doc_mode not in PERMISSION_MODES:
            doc_mode = ""
        if doc_approval not in APPROVAL_POLICIES:
            doc_approval = ""

        managed_policy = self.managed_policy_doc.get("policy")
        managed_policy = (managed_policy
                          if isinstance(managed_policy, dict) else {})
        managed_mode = str(
            managed_policy.get("permission_mode")
            or self.managed_policy_doc.get("permission_mode") or ""
        ).strip().lower()
        managed_approval = str(
            managed_policy.get("approval_policy")
            or self.managed_policy_doc.get("approval_policy") or ""
        ).strip().lower()
        if managed_mode not in PERMISSION_MODES:
            managed_mode = ""
        if managed_approval not in APPROVAL_POLICIES:
            managed_approval = ""

        # MEDIUM 7: the stricter of cfg and policy.toml wins; a trusted policy
        # or managed team policy can only ever narrow, never loosen, what the
        # config chose. Managed policy is always included in this intersection.
        if self._forced_mode:
            mode = self._forced_mode
        elif doc_mode:
            mode = _stricter_mode(cfg_mode, doc_mode)
        else:
            mode = cfg_mode
        if managed_mode:
            mode = _stricter_mode(mode, managed_mode)
        if self.parent_policy is not None:
            mode = _stricter_mode(mode, self.parent_policy.mode)

        if self._forced_approval:
            approval = _stricter_approval(
                _stricter_approval(cfg_approval, doc_approval)
                if doc_approval else cfg_approval,
                self._forced_approval)
        elif doc_approval:
            approval = _stricter_approval(cfg_approval, doc_approval)
        else:
            approval = cfg_approval
        if managed_approval:
            approval = _stricter_approval(approval, managed_approval)
        if self.parent_policy is not None:
            approval = _stricter_approval(
                approval, self.parent_policy.approval_policy)
        self.mode = mode
        self.approval_policy = approval

        # `sandbox_mode` is orthogonal to `permission_mode`/`approval_policy`.
        # It inherits `sandbox = false` as "off", and a trusted policy.toml or
        # managed team policy can only NARROW it (read-only is strictest).
        sandbox_mode = _narrowed_sandbox_mode(
            self.cfg, self.policy_doc, self.managed_policy_doc)
        if self.parent_policy is not None:
            sandbox_mode = narrow_sandbox_mode(
                sandbox_mode, self.parent_policy.sandbox_mode)
        self.sandbox_mode = sandbox_mode

        self._last_state_key = state_key
        self.fingerprint = hashlib.sha256(
            repr(state_key).encode("utf-8")).hexdigest()
        # A policy change (including a narrowing revalidation) invalidates any
        # inherited subagent workspace grant. The child must re-derive it from
        # the current parent policy rather than keep a stale allowance.
        _child_cfg = getattr(self, "_subagent_child_cfg", None)
        for _grant_attr in ("_subagent_inherited_workspace_write",
                            "_subagent_inherited_workspace_shell"):
            for _target in (self, self.cfg, _child_cfg):
                if _target is None:
                    continue
                if bool(getattr(_target, _grant_attr, False)):
                    try:
                        setattr(_target, _grant_attr, False)
                    except Exception:
                        pass
        return True

    def revalidate(self) -> bool:
        """Revalidate managed & trusted project policies from disk.

        Returns True when the effective policy fingerprint changed.
        """
        with self._reload_lock:
            return self._reload_locked()

    # -- public API ----------------------------------------------------------
    def evaluate(self, req: PolicyRequest | str | None = None,
                 *args: Any, **kwargs: Any) -> PolicyDecision:
        """Resolve one capability. Accepts a `PolicyRequest`, a bare
        capability string, `(capability, target)` positionally, or keyword
        form (`capability=..., target=.../path=...`), for callers such as
        `security.check_sensitive_write`."""
        self.revalidate()
        request = self._coerce_request(req, args, kwargs)
        decision = self._evaluate_self(request)
        managed = self._evaluate_managed(request)
        if managed is not None:
            decision = _stricter(decision, managed)
        if self.parent_policy is not None:
            parent = self.parent_policy.evaluate(request)
            inherited_shell_ask = (
                parent.decision == "ask"
                and decision.decision == "allow"
                and parent.matched_rule != "taint:quarantined"
                and self._inherited_workspace_shell_allowed(request)
            )
            if not (
                parent.matched_rule == "taint:quarantined"
                and parent.decision in ("ask", "deny")
                and self._inherited_workspace_write_allowed(request)
            ) and not inherited_shell_ask:
                decision = _stricter(parent, decision)
        self._emit(request, decision)
        return decision

    def evaluate_escalation(
        self,
        *,
        from_route: str,
        to_route: str,
        prompt_preview: str = "",
    ) -> PolicyDecision:
        """Enforce `permission_mode` on a unified-chat read-only -> mutating turn.

        Called by the orchestrator, GUI jobs and TUI composer before a turn
        that escalates from read-only Q&A (`ask`) to edits or shell execution
        (`task`/`auto`). A `plan` permission mode is a hard deny; `ask` needs
        explicit confirmation/broker approval; `accept-edits`,
        `workspace-write` and `danger` allow the escalation only when the
        managed team policy, taint quarantine and read-only sandbox ceiling
        also allow it.
        """
        self.revalidate()
        source = str(from_route or "").strip().lower()
        target = str(to_route or "").strip().lower()
        preview = str(prompt_preview or "").strip()

        if target not in ("task", "auto"):
            decision = PolicyDecision(
                "allow", "escalation:none",
                "destination route is read-only; no escalation needed", False)
            self._emit(PolicyRequest("write", preview), decision)
            return decision

        # `plan` is the harness-enforced read-only ceiling: never mutate.
        if self.mode == "plan":
            decision = PolicyDecision(
                "deny", "escalation:plan",
                "permission_mode=plan keeps unified chat strictly read-only",
                False)
            self._emit(PolicyRequest("write", preview), decision)
            return decision

        # A malformed trusted policy (project or managed) fails closed.
        if self.schema_errors:
            decision = PolicyDecision(
                "deny", "escalation:policy_schema_error",
                "trusted policy is malformed", False)
            self._emit(PolicyRequest("write", preview), decision)
            return decision
        capabilities = self._managed_capabilities()
        if capabilities.get("allow_write") is False:
            decision = PolicyDecision(
                "deny", "escalation:managed_write_disabled",
                "managed team policy disables workspace writes", False)
            self._emit(PolicyRequest("write", preview), decision)
            return decision

        # OS sandbox ceiling: read-only refuses workspace-mutating turns.
        if self.sandbox_mode == "read-only":
            decision = PolicyDecision(
                "deny", "escalation:sandbox_read_only",
                "sandbox_mode=read-only refuses mutating unified-chat turns",
                False)
            self._emit(PolicyRequest("write", preview), decision)
            return decision

        # Taint quarantine: a poisoned observation may not auto-approve edits.
        taint_need, taint_reason = self._taint_gate(
            PolicyRequest("write", preview))
        if taint_need:
            if self.approval_policy == "never":
                decision = PolicyDecision(
                    "deny", "escalation:taint_quarantined", taint_reason,
                    False)
            else:
                decision = PolicyDecision(
                    "ask", "escalation:taint_quarantined", taint_reason,
                    False)
            if self.parent_policy is not None:
                parent = self.parent_policy.evaluate_escalation(
                    from_route=source, to_route=target,
                    prompt_preview=preview)
                decision = _stricter(parent, decision)
            self._emit(PolicyRequest("write", preview), decision)
            return decision

        if source == "ask" and self.mode == "ask":
            if self.approval_policy == "never":
                decision = PolicyDecision(
                    "deny", "escalation:never",
                    "approval_policy=never refuses an unattended escalation",
                    False)
            else:
                decision = PolicyDecision(
                    "ask", "escalation:ask",
                    "read-only Q&A -> edits needs explicit confirmation",
                    False)
        elif source == "ask":
            decision = PolicyDecision(
                "allow", "escalation:allowed",
                f"permission_mode={self.mode} allows the escalation", False)
        else:
            decision = PolicyDecision(
                "allow", "escalation:allowed",
                "no read-only -> mutating transition", False)

        if self.parent_policy is not None:
            parent = self.parent_policy.evaluate_escalation(
                from_route=source, to_route=target, prompt_preview=preview)
            decision = _stricter(parent, decision)
        self._emit(PolicyRequest("write", preview), decision)
        return decision

    def child_policy(
        self,
        *,
        role: str = "explore",
        permission_mode: str = "",
        approval_policy: str = "",
        allowed_tools: Any = (),
        denied_tools: Any = (),
        max_cost_usd: float = 0.0,
    ) -> "PolicyEngine":
        """A child policy that can only INTERSECT (never widen) this one.

        `explore`/`verifier` roles are forced read-only (`plan`) regardless of
        the parent's mode. The optional narrowing parameters (WP-6003) are
        applied after that: a requested mode/approval is intersected with the
        parent's effective value, tool allowlists are intersected, denylists
        are unioned, and a cost cap is only ever lowered.
        """
        self.revalidate()
        mode = self.mode
        if permission_mode:
            mode = narrow_permission_mode(mode, permission_mode)
        if role in _READ_ONLY_ROLES:
            mode = "plan"
        approval = self.approval_policy
        if approval_policy:
            approval = narrow_approval_policy(approval, approval_policy)
        child = PolicyEngine(
            self.cfg, self.root,
            policy_doc=self.policy_doc,
            parent_policy=self,
            budget_ledger=self.budget_ledger,
            event_bus=self.event_bus,
            _forced_mode=mode,
            _forced_approval=approval if approval_policy else "",
        )
        parent_allowed = _tool_set(self.allowed_tools)
        requested_allowed = _tool_set(allowed_tools)
        if parent_allowed and requested_allowed:
            child.allowed_tools = tuple(
                t for t in requested_allowed if t in parent_allowed)
        else:
            child.allowed_tools = requested_allowed or parent_allowed
        child.denied_tools = _tool_set(
            (*self.denied_tools, *tuple(denied_tools or ())))
        parent_cost = float(self.max_cost_usd or 0.0)
        requested_cost = max(0.0, float(max_cost_usd or 0.0))
        if parent_cost > 0.0 and requested_cost > 0.0:
            child.max_cost_usd = min(parent_cost, requested_cost)
        else:
            child.max_cost_usd = requested_cost or parent_cost
        return child

    def attach_policy_doc(self, doc: dict[str, Any]) -> "PolicyEngine":
        """Replace this engine's policy document with `doc` and recompute its
        schema errors (preserving managed-policy errors).

        Used by per-package policies so a root's trusted ``policy_file``
        applies in FULL (its ``[paths]``, ``[commands]``, ``[network]``,
        ``[mcp]``, ``[capabilities]``, ``[budget]`` rules and any
        ``_schema_error`` fail-closed state) on top of the parent
        intersection, instead of being silently discarded (BUG-R2-07).
        """
        with self._reload_lock:
            self._explicit_policy_doc = True
            self._explicit_policy_raw = dict(doc) if isinstance(doc, dict) else {}
            self._last_state_key = None
            self._reload_locked()
        return self

    def _managed_table(self, name: str) -> dict:
        value = self.managed_policy_doc.get(name)
        return value if isinstance(value, dict) else {}

    def _managed_capabilities(self) -> dict[str, bool]:
        """Only explicit false values are meaningful: true can never widen."""
        out: dict[str, bool] = {}
        for source in (self.managed_policy_doc,
                       self.managed_policy_doc.get("capabilities"),
                       self.managed_policy_doc.get("permissions"),
                       self.managed_policy_doc.get("policy")):
            if not isinstance(source, dict):
                continue
            for key, value in source.items():
                if str(key).startswith("allow_") or str(key).startswith("enable_"):
                    if value is False:
                        out[str(key)] = False
        return out

    def _evaluate_managed(self, req: PolicyRequest) -> PolicyDecision | None:
        """Apply administrator denies/allow-lists as hard upper bounds."""
        if req.capability not in _KNOWN_CAPABILITIES:
            return None
        if self.managed_schema_errors and req.capability != "read":
            return PolicyDecision(
                "deny", "managed_policy:schema_error",
                "managed team policy is malformed", False)

        capabilities = self._managed_capabilities()
        denied_capabilities = {
            "write": ("allow_write",),
            "delete": ("allow_write",),
            "external_write": ("allow_write",),
            "external_move": ("allow_write",),
            "external_delete": ("allow_write",),
            "sensitive_write": ("allow_write",),
            "run": ("allow_shell",),
            "hook": ("allow_package_hooks",),
            "subagent": ("allow_subagents",),
            "mcp": ("allow_mcp", "enable_mcp"),
            "network": ("allow_fetch", "enable_web", "allow_browser",
                        "allow_image_gen"),
        }
        if any(capabilities.get(flag) is False
               for flag in denied_capabilities.get(req.capability, ())):
            return PolicyDecision(
                "deny", "managed_policy:capability",
                f"managed team policy disables {req.capability}", False)

        if req.capability in ("write", "delete", "sensitive_write",
                              "sensitive_read", "external_write",
                              "external_move", "external_delete"):
            paths = self._managed_table("paths")
            denied = tuple(paths.get("deny") or ())
            allowed = tuple(paths.get("allow") or ())
            is_external = req.capability in (
                "external_write", "external_move", "external_delete")
            matcher = _external_pattern_match if is_external else _path_match
            for i, pattern in enumerate(denied):
                if isinstance(pattern, str) and matcher(
                        req.target, pattern, root=self.root):
                    return PolicyDecision(
                        "deny", f"managed_policy:paths.deny[{i}]",
                        "path denied by managed team policy", False)
            if allowed and not any(
                    isinstance(pattern, str) and matcher(
                        req.target, pattern, root=self.root)
                    for pattern in allowed):
                return PolicyDecision(
                    "deny", "managed_policy:paths.allow",
                    "path is outside the managed team allow-list", False)

        if req.capability == "run":
            commands = self._managed_table("commands")
            denied = tuple(commands.get("deny") or ())
            allowed = tuple(commands.get("allow") or ())
            for i, pattern in enumerate(denied):
                if isinstance(pattern, str) and _command_match(req.target, pattern):
                    return PolicyDecision(
                        "deny", f"managed_policy:commands.deny[{i}]",
                        "command denied by managed team policy", False)
            if allowed and not any(
                    isinstance(pattern, str)
                    and _command_match(req.target, pattern)
                    for pattern in allowed):
                return PolicyDecision(
                    "deny", "managed_policy:commands.allow",
                    "command is outside the managed team allow-list", False)

        if req.capability == "network":
            network = self._managed_table("network")
            denied = tuple(network.get("deny_domains") or ())
            allowed = tuple(network.get("allow_domains") or ())
            for i, pattern in enumerate(denied):
                if isinstance(pattern, str) and pattern != "*" \
                        and _domain_match(req.target, pattern):
                    return PolicyDecision(
                        "deny", f"managed_policy:network.deny_domains[{i}]",
                        "network target denied by managed team policy", False)
            if allowed and not any(
                    isinstance(pattern, str)
                    and _domain_match(req.target, pattern)
                    for pattern in allowed):
                return PolicyDecision(
                    "deny", "managed_policy:network.allow_domains",
                    "network target is outside the managed team allow-list",
                    False)
            if "*" in denied:
                return PolicyDecision(
                    "deny", "managed_policy:network.deny_domains[wildcard]",
                    "network is disabled by managed team policy", False)

        if req.capability == "mcp":
            mcp = self._managed_table("mcp")
            server = _mcp_server(req.target)
            denied = tuple(mcp.get("deny_servers") or ())
            allowed = tuple(mcp.get("allow_servers") or ())
            for i, pattern in enumerate(denied):
                if isinstance(pattern, str) and pattern != "*" \
                        and _server_match(server, pattern):
                    return PolicyDecision(
                        "deny", f"managed_policy:mcp.deny_servers[{i}]",
                        "MCP server denied by managed team policy", False)
            if allowed and not any(
                    isinstance(pattern, str) and _server_match(server, pattern)
                    for pattern in allowed):
                return PolicyDecision(
                    "deny", "managed_policy:mcp.allow_servers",
                    "MCP server is outside the managed team allow-list", False)
            if "*" in denied:
                return PolicyDecision(
                    "deny", "managed_policy:mcp.deny_servers[wildcard]",
                    "MCP is disabled by managed team policy", False)

        if req.capability in _MUTATING_CAPABILITIES:
            budget = self._managed_table("budget")
            ledger = self.budget_ledger
            for key, attr in (("max_cost_usd", "spent_cost_usd"),
                              ("max_tokens", "spent_tokens"),
                              ("max_steps", "spent_steps")):
                raw = budget.get(key)
                try:
                    cap = float(raw)
                    spent = float(getattr(ledger, attr, 0.0) or 0.0)
                except (TypeError, ValueError):
                    continue
                if cap > 0 and spent >= cap:
                    return PolicyDecision(
                        "deny", f"managed_policy:budget.{key}",
                        f"managed team {key} budget exceeded", False)
        return None

    # -- input coercion ------------------------------------------------------
    @staticmethod
    def _coerce_request(req, args, kwargs) -> PolicyRequest:
        if isinstance(req, PolicyRequest):
            return req
        capability = str(kwargs.get("capability")
                         or (req if isinstance(req, str) else "") or "")
        if not capability and args and isinstance(args[0], str):
            capability = args[0]
        target = str(kwargs.get("target") or kwargs.get("path")
                     or kwargs.get("command") or kwargs.get("domain")
                     or kwargs.get("server") or "")
        if not target and args:
            if isinstance(req, str):
                if args and isinstance(args[0], str) and args[0] != capability:
                    target = args[0]
            elif len(args) >= 2 and isinstance(args[1], str):
                target = args[1]
        metadata = dict(kwargs.get("metadata") or {})
        for extra in ("action", "root"):
            if kwargs.get(extra) is not None:
                metadata.setdefault(extra, kwargs[extra])
        return PolicyRequest(
            capability=capability,
            target=target,
            session_id=str(kwargs.get("session_id") or ""),
            is_subagent=bool(kwargs.get("is_subagent", False)),
            is_background=bool(kwargs.get("is_background", False)),
            metadata=metadata,
        )

    # -- evaluation steps ----------------------------------------------------
    def _evaluate_self(self, req: PolicyRequest) -> PolicyDecision:
        # An unknown or empty capability is refused -- never defaulted to
        # "read" (a guessed grant is a silent privilege escalation).
        if not req.capability or req.capability not in _KNOWN_CAPABILITIES:
            return PolicyDecision(
                "deny", "policy:unknown_capability",
                f"unknown or empty capability {req.capability!r}", False)
        # A malformed trusted policy.toml fails CLOSED: no non-read capability
        # is granted while the schema is broken.
        if self.schema_errors and req.capability != "read":
            return PolicyDecision(
                "deny", "policy.toml:schema_error",
                "trusted policy.toml is malformed ("
                + "; ".join(self.schema_errors[:3])
                + ("; …" if len(self.schema_errors) > 3 else "")
                + ")", False)
        # `sandbox_mode = "read-only"` refuses workspace-mutating capabilities
        # outright (write/edit/move/delete/codemod), independent of the
        # permission mode and approval policy.
        if (self.sandbox_mode == "read-only"
                and req.capability in _WORKSPACE_MUTATING):
            return PolicyDecision(
                "deny", "sandbox_mode:read-only",
                f"capability {req.capability!r} is refused in "
                "sandbox_mode=read-only", False)
        d = self._tool_policy_denied(req)
        if d is not None:
            return d
        d = self._budget_denied(req)
        if d is not None:
            return d
        if req.capability == "sensitive_write":
            return self._sensitive_write(req)
        if req.capability == "sensitive_read":
            return self._sensitive_read(req)
        d = self._explicit_deny(req)
        if d is not None:
            return d
        d = self._mode_decision(req)
        return self._apply_approval_policy(req, d)

    def _tool_policy_denied(self, req: PolicyRequest) -> PolicyDecision | None:
        """Persona/per-package tool narrowing (WP-6003).

        A tool named in `denied_tools` is refused; when `allowed_tools` is
        non-empty, a request that carries an explicit tool name must name one
        of them. A capability that exactly matches a denied tool is refused
        too, so `denied_tools = ("run",)` blocks shell execution even when the
        caller does not tag a tool.
        """
        tool = str(req.metadata.get("tool")
                   or req.metadata.get("action") or "").strip()
        if req.capability in self.denied_tools:
            return PolicyDecision(
                "deny", "policy:tool_denied",
                f"capability {req.capability!r} is denied for this persona",
                False)
        if tool and tool in self.denied_tools:
            return PolicyDecision(
                "deny", "policy:tool_denied",
                f"tool {tool!r} is denied for this persona", False)
        if tool and self.allowed_tools and tool not in self.allowed_tools:
            return PolicyDecision(
                "deny", "policy:tool_not_allowed",
                f"tool {tool!r} is not in this persona's allowlist", False)
        return None

    def _budget_denied(self, req: PolicyRequest) -> PolicyDecision | None:
        if req.capability not in _MUTATING_CAPABILITIES:
            return None
        ledger = self.budget_ledger
        if ledger is None:
            return None
        persona_cap = float(self.max_cost_usd or 0.0)
        if persona_cap > 0.0:
            try:
                spent = float(getattr(ledger, "spent_cost_usd", 0.0) or 0.0)
            except (TypeError, ValueError):
                spent = 0.0
            if spent >= persona_cap:
                return PolicyDecision(
                    "deny", "budget:persona_max_cost_usd",
                    f"persona max_cost_usd exceeded ({spent} / {persona_cap})",
                    False)
        if hasattr(ledger, "check"):
            try:
                ok, reason = ledger.check()
            except Exception as exc:
                # A ledger error fails CLOSED: an unreadable budget must never
                # read as "plenty left".
                return PolicyDecision(
                    "deny", "budget:error",
                    f"budget check failed: {exc}", False)
            if not ok:
                return PolicyDecision("deny", "budget:ledger",
                                      reason or "budget exceeded", False)
        caps = self.policy_doc.get("budget")
        caps = caps if isinstance(caps, dict) else {}
        for key, attr, label in (
                ("max_cost_usd", "spent_cost_usd", "max_cost_usd"),
                ("max_tokens", "spent_tokens", "max_tokens"),
                ("max_steps", "spent_steps", "max_steps")):
            raw = caps.get(key)
            if raw is None:
                continue
            try:
                cap = float(raw)
            except (TypeError, ValueError):
                continue
            if cap <= 0:
                continue
            try:
                spent = float(getattr(ledger, attr, 0.0) or 0.0)
            except (TypeError, ValueError):
                spent = 0.0
            if spent >= cap:
                return PolicyDecision(
                    "deny", f"budget:{label}",
                    f"{label} budget exceeded ({spent} / {cap})", False)
        return None

    def _sensitive_write(self, req: PolicyRequest) -> PolicyDecision:
        reason = ("sensitive writes are always refused in plan/ask, "
                  "background, subagent or unattended (approval_policy="
                  "never) modes")
        if (self.mode in ("plan", "ask") or req.is_subagent
                or req.is_background or self.approval_policy == "never"):
            return PolicyDecision("deny", "policy:sensitive_write", reason,
                                  False)
        if self._paths_allowed(req.target)[0] and \
                not self._paths_denied(req.target)[0]:
            return PolicyDecision(
                "allow", "policy.toml:paths.allow",
                "explicitly allowed sensitive write (interactive human "
                "approval is still required)", False)
        return PolicyDecision(
            "deny", "policy:sensitive_write",
            "sensitive write not in trusted [paths].allow", False)

    def _sensitive_read(self, req: PolicyRequest) -> PolicyDecision:
        if self._paths_allowed(req.target)[0] and \
                not self._paths_denied(req.target)[0]:
            return PolicyDecision(
                "allow", "policy.toml:paths.allow",
                "explicitly allowed sensitive read", False)
        return PolicyDecision(
            "deny", "policy:sensitive_read",
            "sensitive read not allowed by trusted policy", False)

    def _explicit_deny(self, req: PolicyRequest) -> PolicyDecision | None:
        cap = req.capability
        if cap in ("external_write", "external_move", "external_delete"):
            # External targets live outside the project root; apply explicit
            # `[paths].deny` patterns only (never the workspace path_escape
            # rule, which is the expected shape for this capability).
            for i, pattern in enumerate(self._paths_deny):
                if isinstance(pattern, str) and _external_pattern_match(
                        req.target, pattern, root=self.root):
                    return PolicyDecision(
                        "deny", f"policy.toml:paths.deny[{i}]",
                        f"path denied by policy: {req.target}", False)
        if cap in ("write", "delete"):
            denied, rule = self._paths_denied(req.target)
            if denied:
                return PolicyDecision("deny", rule,
                                      f"path denied by policy: {req.target}",
                                      False)
        if cap == "run":
            denied, rule = self._commands_denied(req.target)
            if denied:
                return PolicyDecision("deny", rule,
                                      f"command denied by policy: {req.target}",
                                      False)
        if cap == "network":
            denied, rule = self._network_denied(req.target)
            if denied:
                return PolicyDecision("deny", rule,
                                      f"network denied by policy: {req.target}",
                                      False)
        if cap == "mcp":
            denied, rule = self._mcp_denied(req.target)
            if denied:
                return PolicyDecision("deny", rule,
                                      f"MCP denied by policy: {req.target}",
                                      False)
        return None

    def _mode_decision(self, req: PolicyRequest) -> PolicyDecision:
        cap = req.capability
        role = str(req.metadata.get("role") or req.target or "")
        read_only_sub = cap == "subagent" and role in _READ_ONLY_ROLES

        # `external_read` widens WHERE the model may read from, but it is still
        # a read: it is never budget-gated and never denied by `plan`/`read-only`
        # (the external-read broker gate governs the actual approval).
        if cap in ("read", "external_read"):
            return PolicyDecision("allow", f"mode:{self.mode}",
                                  "non-sensitive reads are always allowed",
                                  False)

        mode = self.mode
        if mode == "plan":
            if read_only_sub:
                return PolicyDecision("allow", "mode:plan",
                                      "read-only subagent allowed in plan mode",
                                      False)
            return PolicyDecision("deny", "mode:plan",
                                  f"capability {cap!r} is refused in plan mode",
                                  False)

        if mode == "ask":
            if cap == "subagent" and read_only_sub:
                return PolicyDecision("allow", "mode:ask",
                                      "read-only subagent allowed", False)
            if cap in _MUTATING_CAPABILITIES:
                return PolicyDecision("ask", "mode:ask",
                                      f"capability {cap!r} needs approval",
                                      False)
            return PolicyDecision("allow", "mode:ask",
                                  f"capability {cap!r} allowed", False)

        if mode == "accept-edits":
            if cap in ("write", "delete"):
                return PolicyDecision("allow", "mode:accept-edits",
                                      "workspace write/delete auto-approved",
                                      False)
            if cap == "subagent" and read_only_sub:
                return PolicyDecision("allow", "mode:accept-edits",
                                      "read-only subagent allowed", False)
            if cap in _MUTATING_CAPABILITIES:
                return PolicyDecision("ask", "mode:accept-edits",
                                      f"capability {cap!r} needs approval",
                                      False)
            return PolicyDecision("allow", "mode:accept-edits",
                                  f"capability {cap!r} allowed", False)

        if mode == "workspace-write":
            if cap in ("write", "delete"):
                return PolicyDecision("allow", "mode:workspace-write",
                                      "workspace write/delete auto-approved",
                                      False)
            if cap == "run":
                # A sandboxed run in workspace-write mode needs an active OS
                # sandbox only when the sandbox is enabled (`sandbox_mode`
                # read-only or workspace-write); `off` / `danger-full-access`
                # are the explicit no-sandbox opt-out.
                return PolicyDecision(
                    "allow", "mode:workspace-write", "sandboxed run allowed",
                    requires_sandbox=self.sandbox_mode in (
                        "read-only", "workspace-write"))
            if cap == "hook":
                return PolicyDecision("allow", "mode:workspace-write",
                                      "configured hooks allowed", False)
            if cap == "subagent":
                return PolicyDecision("allow", "mode:workspace-write",
                                      "configured subagent allowed", False)
            if cap == "network":
                allowed, rule = self._network_allowed(req.target)
                if allowed:
                    return PolicyDecision("allow", rule,
                                          "network target allowlisted", False)
                return PolicyDecision("ask", "mode:workspace-write",
                                      "network needs an allowlist or approval",
                                      False)
            if cap == "mcp":
                allowed, rule = self._mcp_allowed(req.target)
                if allowed:
                    return PolicyDecision("allow", rule,
                                          "MCP server allowlisted", False)
                return PolicyDecision("ask", "mode:workspace-write",
                                      "MCP needs an allowlist or approval",
                                      False)
            return PolicyDecision("ask", "mode:workspace-write",
                                  f"capability {cap!r} needs approval", False)

        # mode == "danger"
        if cap == "run":
            # A run in danger mode still needs a sandbox behind it when the
            # sandbox is enabled (`sandbox_mode` read-only or workspace-write);
            # `off` / `danger-full-access` are the explicit no-sandbox opt-out.
            sandbox = self.sandbox_mode in ("read-only", "workspace-write")
            return PolicyDecision("allow", "mode:danger",
                                  "run allowed in danger mode",
                                  requires_sandbox=sandbox)
        return PolicyDecision("allow", "mode:danger",
                              f"capability {cap!r} allowed in danger mode",
                              False)

    def _taint_gate(self, req: PolicyRequest) -> tuple[bool, str]:
        """A quarantined turn may not auto-approve a mutating capability."""
        if req.capability not in _MUTATING_CAPABILITIES:
            return False, ""
        try:
            from . import taint
            return taint.quarantine_gate(req.capability, req.target)
        except Exception:
            return False, ""

    def _emit_taint(self, req: PolicyRequest, reason: str) -> None:
        """Surface a `taint_quarantined` event on the session event bus."""
        bus = self.event_bus
        if bus is None:
            sess = session_ctx.current_session()
            if sess is not None:
                bus = getattr(sess, "event_bus", None)
        if bus is None:
            return
        emit = getattr(bus, "emit", None)
        if not callable(emit):
            return
        try:
            emit("taint_quarantined",
                 session_id=req.session_id or "",
                 capability=req.capability,
                 target=req.target,
                 reason=reason)
        except Exception:
            pass

    def _inherited_workspace_write_allowed(self, req: PolicyRequest) -> bool:
        """True when a child general worker inherits the parent's safe
        in-workspace write grant for this exact write target.

        This never broadens out-of-worktree, protected-config, sensitive or
        destructive capabilities: only ``write`` inside the child's own
        root/worktree, validated by the shared broker workspace-scope guard.
        """
        if str(getattr(req, "capability", "") or "") != "write":
            return False
        cfg = self.cfg
        if not bool(getattr(self, "_subagent_inherited_workspace_write", False)
                   or getattr(cfg, "_subagent_inherited_workspace_write", False)):
            return False
        root = getattr(self, "root", None) or getattr(cfg, "_root", None)
        if not root:
            return False
        try:
            from . import security
            return bool(security.workspace_write_scope_allowed(
                raw_key="allow_write", setting_key="allow_write",
                detail=str(req.target or ""),
                target_path=str(req.target or ""),
                project_root=str(root)))
        except Exception:
            return False

    def _inherited_workspace_shell_allowed(self, req: PolicyRequest) -> bool:
        """True when a general child inherits the parent's safe workspace shell.

        Only a plain workspace-scoped command (``sandbox_workspace_shell_allowed``)
        is covered: destructive commands, package installers, git push/remote,
        out-of-tree paths and protected-config targets stay refused. Explore and
        verifier children and safe_mode/read-only sandboxes never qualify.
        """
        if str(getattr(req, "capability", "") or "") != "run":
            return False
        cfg = self.cfg
        if not bool(getattr(self, "_subagent_inherited_workspace_shell", False)
                    or getattr(cfg, "_subagent_inherited_workspace_shell", False)):
            return False
        if (bool(getattr(cfg, "safe_mode", False))
                or bool(getattr(cfg, "_subagent_readonly", False))):
            return False
        mode = str(getattr(self, "mode", "") or "").strip().lower()
        if mode in ("plan", "read_only", "readonly"):
            return False
        if str(getattr(self, "sandbox_mode", "") or "").strip().lower() == "read-only":
            return False
        root = getattr(self, "root", None) or getattr(cfg, "_root", None)
        target = str(getattr(req, "target", "") or "").strip()
        if not root or not target:
            return False
        try:
            from . import security
            return bool(security.sandbox_workspace_shell_allowed(
                target, root=str(root)))
        except Exception:
            return False

    def _apply_approval_policy(self, req: PolicyRequest,
                               d: PolicyDecision) -> PolicyDecision:
        # The taint gate runs FIRST, before any early return on `allow`: in
        # accept-edits / workspace-write / danger modes a mutating capability
        # is `allow` straight out of `_mode_decision`, and a quarantined turn
        # must still downgrade it to `ask` (or `deny` in unattended/never
        # mode) rather than silently auto-approving.
        if d.decision == "deny":
            return d
        taint_need, taint_reason = self._taint_gate(req)
        if taint_need and self._inherited_workspace_write_allowed(req):
            # A write-capable general subagent inside its own worktree inherits
            # the parent session's already-granted in-workspace write scope.
            taint_need = False
        if taint_need and self._inherited_workspace_shell_allowed(req):
            # The inherited shell grant is already narrowed to plain,
            # workspace-scoped commands by sandbox_workspace_shell_allowed.
            taint_need = False
        if taint_need:
            if self.approval_policy == "never" or req.is_background:
                self._emit_taint(req, taint_reason)
                return PolicyDecision("deny", "taint:quarantined", taint_reason,
                                      d.requires_sandbox)
            self._emit_taint(req, taint_reason)
            return PolicyDecision("ask", "taint:quarantined", taint_reason,
                                  d.requires_sandbox)
        if d.decision != "ask":
            return d
        if (str(getattr(req, "capability", "") or "") == "run"
                and bool(getattr(self, "_subagent_inherited_workspace_shell", False)
                         or getattr(self.cfg,
                                    "_subagent_inherited_workspace_shell",
                                    False))):
            if self._inherited_workspace_shell_allowed(req):
                return PolicyDecision(
                    "allow", "subagent:inherited_workspace_shell",
                    "workspace-scoped shell inherited from parent session grant",
                    requires_sandbox=self.sandbox_mode in (
                        "read-only", "workspace-write"))
            return PolicyDecision(
                "deny", "subagent:inherited_workspace_shell",
                "command is outside the inherited sandboxed workspace-shell "
                "grant (denylist, out-of-tree paths and protected config "
                "stay blocked)", False)
        if self.approval_policy == "never" or req.is_background:
            return PolicyDecision("deny", "approval_policy:never",
                                  "unattended/never policy refuses any ask",
                                  d.requires_sandbox)
        if self.approval_policy == "auto-safe" and req.capability == "run":
            if self._is_safe_command(req.target):
                return PolicyDecision("allow", "approval_policy:auto-safe",
                                      "known safe read-only/test command",
                                      True)
        if self.approval_policy == "auto-classified":
            from . import auto_classifier
            verdict = auto_classifier.classify_action_output(
                req.capability, req.target, cfg=self.cfg)
            sandbox_needed = (req.capability == "run"
                              or self.mode == "workspace-write"
                              or d.requires_sandbox)
            if verdict.allow:
                return PolicyDecision(
                    "allow", "auto-classified:safe", verdict.reason,
                    requires_sandbox=sandbox_needed)
            return PolicyDecision(
                "deny", "auto-classified:blocked",
                verdict.reason
                + (f" — {verdict.redirect_hint}" if verdict.redirect_hint else ""),
                requires_sandbox=sandbox_needed)
        return d

    def _is_safe_command(self, command: str) -> bool:
        if self._commands_allowed(command)[0]:
            return True
        if _has_shell_meta(command):
            return False
        tokens = _command_tokens(command)
        # A "read-only" command that writes somewhere (`git diff --output=...`)
        # is not safe to auto-approve.
        if tokens and any(t == "--output" or t.startswith("--output=")
                          for t in tokens[1:]):
            return False
        cmd = str(command or "").strip().lower()
        for prefix in _SAFE_COMMAND_PREFIXES:
            if cmd == prefix or cmd.startswith(prefix + " "):
                return True
        return False

    # -- policy.toml allow/deny helpers --------------------------------------
    def _table(self, name: str) -> dict:
        value = self.policy_doc.get(name)
        return value if isinstance(value, dict) else {}

    @property
    def _paths_deny(self) -> tuple[str, ...]:
        return tuple(self._table("paths").get("deny") or ())

    @property
    def _paths_allow(self) -> tuple[str, ...]:
        return tuple(self._table("paths").get("allow") or ())

    @property
    def _commands_deny(self) -> tuple[str, ...]:
        return tuple(self._table("commands").get("deny") or ())

    @property
    def _commands_allow(self) -> tuple[str, ...]:
        return tuple(self._table("commands").get("allow") or ())

    def _paths_denied(self, rel: str) -> tuple[bool, str]:
        if _norm_path(rel, self.root) is None:
            return True, "policy:path_escape"
        for i, pat in enumerate(self._paths_deny):
            if _path_match(rel, pat, root=self.root):
                return True, f"policy.toml:paths.deny[{i}]"
        return False, ""

    def _paths_allowed(self, rel: str) -> tuple[bool, str]:
        if _norm_path(rel, self.root) is None:
            return False, ""
        for i, pat in enumerate(self._paths_allow):
            if _path_match(rel, pat, root=self.root):
                return True, f"policy.toml:paths.allow[{i}]"
        return False, ""

    def _commands_denied(self, command: str) -> tuple[bool, str]:
        for i, pat in enumerate(self._commands_deny):
            if _command_match(command, pat):
                return True, f"policy.toml:commands.deny[{i}]"
        return False, ""

    def _commands_allowed(self, command: str) -> tuple[bool, str]:
        for i, pat in enumerate(self._commands_allow):
            if _command_match(command, pat):
                return True, f"policy.toml:commands.allow[{i}]"
        return False, ""

    def _network_denied(self, domain: str) -> tuple[bool, str]:
        deny = tuple(self._table("network").get("deny_domains") or ())
        allow = tuple(self._table("network").get("allow_domains") or ())
        for i, d in enumerate(deny):
            if d != "*" and _domain_match(domain, d):
                return True, f"policy.toml:network.deny_domains[{i}]"
        if allow and any(_domain_match(domain, a) for a in allow):
            return False, ""
        if allow:
            return True, "policy.toml:network.allow_domains"
        if "*" in deny:
            return True, "policy.toml:network.deny_domains[wildcard]"
        return False, ""

    def _network_allowed(self, domain: str) -> tuple[bool, str]:
        allow = tuple(self._table("network").get("allow_domains") or ())
        for i, a in enumerate(allow):
            if _domain_match(domain, a):
                return True, f"policy.toml:network.allow_domains[{i}]"
        return False, ""

    def _mcp_denied(self, target: str) -> tuple[bool, str]:
        server = _mcp_server(target)
        deny = tuple(self._table("mcp").get("deny_servers") or ())
        allow = tuple(self._table("mcp").get("allow_servers") or ())
        for i, d in enumerate(deny):
            if d != "*" and _server_match(server, d):
                return True, f"policy.toml:mcp.deny_servers[{i}]"
        if allow and any(_server_match(server, a) for a in allow):
            return False, ""
        if allow:
            return True, "policy.toml:mcp.allow_servers"
        if "*" in deny:
            return True, "policy.toml:mcp.deny_servers[wildcard]"
        return False, ""

    def _mcp_allowed(self, target: str) -> tuple[bool, str]:
        server = _mcp_server(target)
        allow = tuple(self._table("mcp").get("allow_servers") or ())
        for i, a in enumerate(allow):
            if _server_match(server, a):
                return True, f"policy.toml:mcp.allow_servers[{i}]"
        return False, ""

    # -- events --------------------------------------------------------------
    def _emit(self, req: PolicyRequest, decision: PolicyDecision) -> None:
        bus = self.event_bus
        if bus is None:
            sess = session_ctx.current_session()
            if sess is not None:
                bus = getattr(sess, "event_bus", None)
        if bus is None:
            return
        emit = getattr(bus, "emit", None)
        if not callable(emit):
            return
        try:
            emit(
                "permission_decision",
                session_id=req.session_id or "",
                capability=req.capability,
                target=req.target,
                decision=decision.decision,
                matched_rule=decision.matched_rule,
                reason=decision.reason,
                requires_sandbox=decision.requires_sandbox,
            )
        except Exception:
            pass


def _stricter(a: PolicyDecision, b: PolicyDecision) -> PolicyDecision:
    """The stricter of two decisions (deny > ask > allow). A child policy can
    only ever narrow its parent, so the stricter verdict wins; `requires_sandbox`
    is OR-ed so a sandbox requirement is never dropped."""
    base = a if _STRICTNESS[a.decision] >= _STRICTNESS[b.decision] else b
    if base.requires_sandbox or a.requires_sandbox or b.requires_sandbox:
        if not base.requires_sandbox:
            return PolicyDecision(base.decision, base.matched_rule,
                                  base.reason, True)
    return base
