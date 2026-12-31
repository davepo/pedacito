"""Security hardening and the live human-in-the-loop Permission Broker.

Four guards plus one broker:

1. `resolve_safe_path(root, target)` -- strict workspace containment. Both the
   root and the candidate are fully resolved (symlinks included) and the
   candidate must remain under the root. Any `..` component and any symlink
   that points outside the project raises `SecurityError`.

2. `is_sensitive_path(path)` -- the secret/credential detector: `.env` files
   (except the documented examples), private keys, SSH/TLS material,
   `.npmrc`/`.pypirc`/`.netrc`, `credentials.json`... Sensitive files are
   never indexed (see `index.reindex_file`) and never read by the model
   unless a human approves the read through the Permission Broker.

3. `post_origin_allowed(headers, bound_host)` -- the GUI server's CSRF guard:
   a state-mutating POST that carries an `Origin` or `Referer` must come from
   a loopback page. A website open in the same browser cannot drive the local
   server, even when it can guess the port.

4. `ssrf_error(url, allowed_hosts)` -- the web tools' SSRF guard: only full
   http(s) URLs may be fetched, and loopback (`127.0.0.1`, `localhost`,
   `::1`), link-local/cloud-metadata (`169.254.169.254`) and private LAN
   ranges (RFC1918 / unique-local) are refused unless the host is named
   explicitly. A prompt-injected URL can never probe the user's network.
   `resolve_checked(host, allowed_hosts)` closes the DNS-rebinding hole the
   literal check leaves: it resolves the name once, judges EVERY returned
   IP, and hands back the validated addresses so the fetch can pin its
   connection to one of them (a second DNS answer cannot swap in a private
   address mid-request).

5. The Permission Broker -- `request_permission(...)` calls the hook installed
   by the GUI (`gui.core.install_permission_broker`) and blocks the calling
   worker thread until the user answers the modal: Allow Once / Allow for Run
   / Always Allow / Deny & Redirect. `setting_key` names the config knob an
   "Always Allow" should flip (e.g. `enable_web`). With no hook installed
   (plain CLI runs) the broker is inactive: tools keep their historical
   behaviour and return their own "disabled in config" error instead of
   waiting on a human who is not there. A denial always answers the model with
   `DENIED_MESSAGE`, a redirect that keeps the run alive instead of crashing
   it.

`is_install_command(argv)` recognises package-manager side quests (`pip
install`, `npm install`, ...) so an otherwise-allowed shell command still
asks for its own elevated trust.
"""

from __future__ import annotations

import fnmatch
import hashlib
import ipaddress
import json
import os
import posixpath
import re
import socket
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Callable
from urllib.parse import parse_qsl, urlparse

from . import fileio, proc, safety, session_ctx

__all__ = [
    "CATEGORY_HINTS",
    "CATEGORY_LABELS",
    "CAT_EXTERNAL_DELETE",
    "CAT_EXTERNAL_MOVE",
    "CAT_EXTERNAL_READ",
    "CAT_EXTERNAL_WRITE",
    "CAT_LOCAL_SERVICE",
    "CAT_MCP_TOOL",
    "CAT_MODE_ESCALATION",
    "CAT_PACKAGE_INSTALL",
    "CAT_SECRET_CONFIRMATION",
    "CAT_SENSITIVE_FILE",
    "CAT_SHELL",
    "CAT_TEST_EXECUTION",
    "CAT_WEB",
    "CAT_WEB_ACCESS",
    "DENIED_MESSAGE",
    "EXTERNAL_DELETE_DENIED_MESSAGE",
    "EXTERNAL_MOVE_DENIED_MESSAGE",
    "EXTERNAL_READ_DENIED_MESSAGE",
    "EXTERNAL_WRITE_DENIED_MESSAGE",
    "INGRESS_REDACTED",
    "LOCAL_SERVICE_DENIED_MESSAGE",
    "MCP_DENIED_MESSAGE",
    "NEVER_AUTO_APPROVE_CATEGORIES",
    "ONE_SHOT_CATEGORIES",
    "OUTBOUND_MODES",
    "PERMANENT_DELETE_WARNING",
    "PermissionRequest",
    "REDACTED_SECRET",
    "SensitiveFileFinding",
    "SecretFinding",
    "SecurityError",
    "SessionPermissionBroker",
    "acknowledge_findings",
    "active_external_write_roots",
    "active_local_service_ports",
    "approve_local_service_command",
    "audit_artifacts",
    "check_git_secret_hygiene",
    "check_sensitive_write",
    "clear_security_cache",
    "collect_external_write_roots",
    "detect_local_service_target",
    "ensure_gitignore_entries",
    "external_write_always_allow_refusal",
    "filter_ingress_sensitive_tokens",
    "format_finding",
    "install_permission_hook",
    "is_external_always_allow_blocked",
    "is_external_write_unattended",
    "is_host_denylisted",
    "is_install_command",
    "is_overly_broad_root",
    "is_private_host",
    "is_sensitive_path",
    "is_sensitive_rel",
    "is_synthetic_canary_finding",
    "load_acknowledged_fingerprints",
    "load_trusted_external_roots",
    "load_trusted_external_write_roots",
    "matches_shell_allowlist",
    "normalize_project_root",
    "outbound_mode",
    "permission_broker_active",
    "permission_denial_for",
    "permission_handler",
    "has_workspace_write_grant",
    "has_workspace_shell_grant",
    "post_origin_allowed",
    "record_permission_denial",
    "protected_host_target",
    "protected_host_write_refusal",
    "redact_ingress_tokens",
    "redact_messages",
    "redact_secrets_in_text",
    "request_permission",
    "SECRET_DECISION_ACKNOWLEDGE",
    "SECRET_DECISION_AUTO_REDACT",
    "SECRET_DECISION_CANCEL",
    "SECRET_DECISION_REDACT",
    "SECRET_CONFIRMATION_ACTIONS",
    "enable_outbound_auto_redact",
    "handle_outbound_secret_confirmation",
    "map_secret_confirmation_decision",
    "outbound_auto_redact_active",
    "resolve_outbound_secret_confirmation",
    "unexpected_creation_refusal",
    "resolve_checked",
    "workspace_write_scope_allowed",
    "is_workspace_write_escalation",
    "resolve_external_read_path",
    "resolve_external_write_path",
    "resolve_safe_path",
    "sandbox_workspace_shell_allowed",
    "shell_command_family",
    "safe_tree_path",
    "save_trusted_external_root",
    "save_trusted_external_write_root",
    "scan_messages_for_secrets",
    "scan_text_for_secrets",
    "scan_workspace_secrets",
    "scrub",
    "security_status",
    "select_command_external_rw_paths",
    "set_active_grant_providers",
    "set_permission_handler",
    "ssrf_error",
    "suggest_shell_pattern",
    "unacknowledged_findings",
]


# The canonical union secret scrubber (WP-8101): `safety.scrub` runs
# `safety.redact` then `redact_secrets_in_text` (see safety.py). Re-exported
# here so `security.scrub` is the one import a caller needs.
scrub = safety.scrub

# Automatic ingress sensitive-token filter (WP-9905A): OTP/2FA codes in an
# auth-code context and password-reset/magic-login URLs are replaced with this
# marker before external observations reach model context.
INGRESS_REDACTED = "[REDACTED:INGRESS_AUTH_TOKEN]"


class SecurityError(Exception):
    """A guard refused this path/origin: traversal, symlink escape, or a
    state-mutating request from a foreign website."""


# --- 1. workspace path containment ---------------------------------------------

def _has_parent_component(raw: str) -> bool:
    """True when the (mixed-separator) path text contains a `..` component."""
    norm = str(raw or "").replace("\\", "/")
    return any(part == ".." for part in norm.split("/"))


def resolve_safe_path(root, target) -> Path:
    """`target` resolved INSIDE `root`, or `SecurityError`.

    Both sides go through `Path.resolve()` so symlinks are followed before the
    containment test: a link under the project that aims at `/etc/passwd`
    fails the `is_relative_to` check exactly like a literal `../` walk does.
    A literal `..` component is refused outright -- even one that would
    collapse back inside the root -- because a model-supplied path should
    never need the parent directory to say where a project file is."""
    try:
        resolved_root = fileio.resolve_path(Path(str(root)).expanduser())
    except OSError as exc:
        raise SecurityError(f"project root could not be resolved: {root} ({exc})")
    if not resolved_root.is_dir():
        raise SecurityError(f"project root is not a directory: {root}")
    raw = str(target or "").strip().strip("`\"'")
    if not raw:
        raise SecurityError("empty path")
    if _has_parent_component(raw):
        raise SecurityError(f"path traversal refused ('..' is never allowed): {target}")
    cand = Path(raw).expanduser()
    if not cand.is_absolute():
        cand = resolved_root / cand
    try:
        resolved = fileio.resolve_path(cand)
    except OSError as exc:
        raise SecurityError(f"path could not be resolved: {target} ({exc})")
    if not resolved.is_relative_to(resolved_root):
        raise SecurityError(
            f"path escapes the project root (symlink or absolute target): {target}")
    return resolved


# --- 2. sensitive files ---------------------------------------------------------

# Exact file names (lower case) that always hold credentials or keys.
SENSITIVE_NAMES = {
    ".npmrc", ".pypirc", ".netrc", ".git-credentials",
    "credentials.json", "credentials.yml", "credentials.yaml",
    "secrets.json", "secrets.yaml", "secrets.yml",
    "service_account.json", ".pgpass", ".my.cnf", ".htpasswd", "kubeconfig",
}
# Globs (matched against the lower-cased file name).
SENSITIVE_PATTERNS = (
    "*.pem", "*.key", "*.p12", "*.pfx", "*.jks", "*.kdbx",
    "id_rsa*", "id_dsa*", "id_ecdsa*", "id_ed25519*", "id_sk_ed25519*",
    "*.credentials", "service-account*.json", "*-service-account*.json",
    "*.tfstate", "*.tfstate.backup",
)
# `.env` variants that are templates, not secrets.
ENV_TEMPLATE_NAMES = {".env.example", ".env.sample", ".env.template",
                      ".env.dist", ".env.defaults"}
# Directories whose very name means "credentials live here".
SENSITIVE_DIRS = {".ssh", ".gnupg", ".aws", ".docker", ".config/gcloud"}

# A secret/credential file with one of these suffixes is still secret:
# `server.pem.bak`, `id_rsa.old`, `credentials.json.orig`. The suffixes are
# stripped ITERATIVELY (ARCH-07), so a chained `.env.bak.bak` (or `.env.bak~`)
# is still detected, and editor/backup artifacts (`.swp`, `.tmp`, trailing `~`)
# and a secret renamed to `.txt` are caught too.
_SENSITIVE_BACKUP_SUFFIXES = (".bak", ".old", ".orig", ".backup", ".swp",
                              ".swo", ".tmp", ".txt", "~")

# Is `.foo.env` sensitive? Only as an exact name; `app.env` style files are
# the project's own config samples and stay readable.


def _strip_ntfs_tricks(part: str) -> str:
    """Undo Windows NTFS normalisation on one path component: strip an
    Alternate Data Stream suffix (`env::$DATA` -> `env`) and trailing
    spaces/dots (`.env ` -> `.env`, `server.pem ` -> `server.pem`,
    `credentials.json.` -> `credentials.json`)."""
    s = str(part or "")
    if ":" in s:
        s = s.split(":", 1)[0]
    return s.rstrip(" .")


def is_sensitive_path(path) -> bool:
    """True when `path` names secret/credential material that must never be
    indexed or read into a model prompt without an explicit human approval.

    Windows NTFS tricks are defeated first (`.env::$DATA`, `server.pem `,
    `credentials.json.`), then the usual name/suffix checks run."""
    p = PurePosixPath(str(path or "").replace("\\", "/"))
    parts = tuple(x.lower() for x in p.parts if x not in ("/", "", "."))
    if not parts:
        return False
    parts = tuple(_strip_ntfs_tricks(x) for x in parts)
    parts = tuple(x for x in parts if x)
    if not parts:
        return False
    name = parts[-1]
    # A file under .ssh/.gnupg/.aws/... is sensitive however it is named: the
    # directory check runs BEFORE the `.pub` early-return so a `.pub` (or any
    # other) file inside a sensitive directory is still refused (ARCH-07).
    for d in SENSITIVE_DIRS:
        sub = tuple(d.split("/"))
        for i in range(len(parts) - len(sub) + 1):
            if tuple(parts[i:i + len(sub)]) == sub:
                return True
    # `!*.pub`: public keys are safe and must stay readable/indexable -- but
    # only OUTSIDE a sensitive directory (checked above).
    if name.endswith(".pub"):
        return False
    if name in ENV_TEMPLATE_NAMES:
        return False
    # A secret with a chained backup/editor suffix is still secret: strip every
    # trailing suffix iteratively (`.env.bak.bak`, `id_rsa~`, `id_rsa.old.txt`).
    base_name = name
    while True:
        stripped = base_name
        for suffix in _SENSITIVE_BACKUP_SUFFIXES:
            if base_name.endswith(suffix) and len(base_name) > len(suffix):
                stripped = base_name[:-len(suffix)]
                break
        if stripped == base_name:
            break
        base_name = stripped
    if base_name == ".env" or base_name.startswith(".env."):
        # `.env`, `.env.local`, `.env.production`... all hold live secrets.
        return True
    if base_name.endswith(".env"):
        return True                       # `prod.env` style dotenv files too
    if base_name in SENSITIVE_NAMES:
        return True
    for pat in SENSITIVE_PATTERNS:
        if fnmatch.fnmatch(base_name, pat):
            return True
    return False


def is_sensitive_rel(root, rel: str) -> bool:
    """`is_sensitive_path` for a project-relative path."""
    return is_sensitive_path(Path(str(root)) / str(rel or ""))


def is_junction_or_reparse(path) -> bool:
    """True when `path` is a Windows junction/reparse point (in addition to any
    symlink). A junction to a secrets folder must never be followed by a
    snapshot walk, even when `is_symlink()` reports False."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return bool(getattr(st, "st_file_attributes", 0) & 0x400)


def safe_tree_path(root, path) -> bool:
    """True when `path` is safe to include in a workspace walk: not a symlink,
    not a Windows junction/reparse point, and resolving it stays inside `root`
    (so a link planted in the tree cannot pull a snapshot, scan, file list or
    reset elsewhere)."""
    try:
        p = Path(str(path))
        if p.is_symlink() or is_junction_or_reparse(p):
            return False
        resolved = p.resolve()
        root_resolved = Path(str(root)).resolve()
        return resolved == root_resolved or resolved.is_relative_to(root_resolved)
    except (OSError, ValueError, RuntimeError):
        return False


def _display_rel(root: Path, rel: Any) -> str:
    """A clean project-relative spelling of `rel` for messages and checks.

    Handles POSIX (`sub/.env`), Windows backslash (`sub\\\\.env`) and absolute
    spellings (`C:\\\\proj\\\\credentials.json`). An absolute path under `root`
    becomes root-relative; an absolute path outside it keeps its meaningful
    tail so `is_sensitive_path` still sees the final name."""
    raw = str(rel or "").strip().strip("`\"'")
    if not raw:
        return ""
    win = None
    try:
        win = PureWindowsPath(raw)
    except (TypeError, ValueError):
        win = None
    is_abs = False
    try:
        is_abs = Path(raw).is_absolute()
    except (TypeError, ValueError, OSError):
        is_abs = False
    is_abs = is_abs or bool(win is not None and win.is_absolute())
    if is_abs:
        for candidate in (raw, raw.replace("\\", "/")):
            try:
                return Path(candidate).resolve().relative_to(root).as_posix()
            except (OSError, ValueError):
                continue
        if win is not None:
            parts = [p for p in win.parts
                     if not re.fullmatch(r"[A-Za-z]:[\\\\/]?", p)
                     and p not in ("\\", "/")]
            if parts:
                return "/".join(parts)
    return fileio.normalise_rel(raw)


def check_sensitive_write(
    root: Path | str,
    rel: str,
    *,
    action: str = "write",
    policy: Any = None,
) -> tuple[bool, str]:
    """The single write gate for secret/credential paths.

    Returns ``(allowed, error_message)``. A non-sensitive path is always
    allowed. A sensitive path is refused by default -- in BOTH edit engines,
    for writes, edits, creations, moves, deletes and renames -- so `.env`,
    `*.pem`, `id_rsa`, `credentials.json` and friends can never be staged,
    reviewed or snapshotted.

    ``policy`` is the WP-4005 hook: when it exposes ``evaluate`` and returns an
    explicit ``decision == "allow"`` for ``capability="sensitive_write"`` AND
    the human approves through the Permission Broker, the write is allowed.
    With no policy (the default) the refusal is deterministic. Plan/ask/
    headless/unattended sessions never consult the policy: nobody is there to
    approve.
    """
    root_path = Path(str(root or ".")).expanduser()
    try:
        root_resolved = root_path.resolve()
    except OSError:
        root_resolved = root_path
    target = _display_rel(root_resolved, rel)
    raw_rel = fileio.normalise_rel(str(rel or ""))
    # Resolve the real target inside the root and check the RESOLVED root-
    # relative path too, so a symlink `notes.txt -> .env` (or a Windows
    # `.env ` / `.env::$DATA` spelling) cannot slip past the raw `rel` check.
    resolved_rel = target
    try:
        resolved = resolve_safe_path(root_resolved, rel)
        try:
            resolved_rel = resolved.relative_to(root_resolved).as_posix()
        except ValueError:
            resolved_rel = target
    except SecurityError:
        resolved_rel = target
    if not (is_sensitive_path(target) or is_sensitive_path(raw_rel)
            or is_sensitive_path(resolved_rel)):
        return True, ""
    message = (f"refused to {action} sensitive file "
               f"(secrets/credentials): {target or rel}")
    if policy is None or not hasattr(policy, "evaluate"):
        return False, message

    sess = session_ctx.current_session()
    # The session's TRANSPORT mode (`interactive`/`gui`/`tui`/`daemon`/`acp`/
    # `subagent`/`headless`) is distinct from the PERMISSION mode
    # (`plan`/`ask`/`accept-edits`/`workspace-write`/`danger`). Headless and
    # unattended TRANSPORT modes never consult the policy, and a read-only
    # (`plan`) or ask-first (`ask`) PERMISSION mode (from `cfg.permission_mode`,
    # not `sess.mode`) refuses too.
    sess_mode = str(getattr(sess, "mode", "") or "").strip().lower()
    perm_mode = str(
        getattr(getattr(sess, "cfg", None), "permission_mode", "") or "")
    perm_mode = perm_mode.strip().lower()
    if sess is not None and (
            sess_mode in ("headless", "unattended")
            or perm_mode in ("plan", "ask")):
        return False, message
    decision = None
    try:
        decision = policy.evaluate(
            capability="sensitive_write", action=action, path=target,
            root=str(root_resolved))
    except TypeError:
        try:
            decision = policy.evaluate("sensitive_write", target)
        except Exception:
            decision = None
    except Exception:
        decision = None
    verdict = getattr(decision, "decision", None)
    if verdict is None and isinstance(decision, dict):
        verdict = decision.get("decision")
    if verdict is None and isinstance(decision, str):
        verdict = decision
    if str(verdict or "").lower() != "allow":
        return False, message
    try:
        approved, _why = request_permission(
            CAT_SENSITIVE_FILE,
            f"{action.capitalize()} sensitive file `{target}`",
            detail=f"policy allowed {action} of a secret/credential path; "
                   "human confirmation is still required",
            risk_level="high",
            reason=message,
            key=f"sensitive:{action}:{resolved_rel}",
            project_root=str(root_resolved),
        )
    except Exception:
        approved = False
    if approved:
        return True, ""
    return False, message


# --- 3. GUI server origin guard ---------------------------------------------------

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "ip6-localhost",
                  "ip6-loopback"}


def origin_host_allowed(value: str, bound_host: str = "127.0.0.1") -> bool:
    """One `Origin`/`Referer` header value: its hostname must be loopback or
    the address the server is bound to. An unparseable value is NOT allowed --
    a browser sends a full URL; anything else is a forged or confused client."""
    if not value:
        return True
    try:
        host = urlparse(value.strip()).hostname
    except ValueError:
        return False
    if not host:
        return False
    host = host.strip("[]").lower().rstrip(".")
    bound = str(bound_host or "").strip("[]").lower()
    return host in LOOPBACK_HOSTS or host == bound


def post_origin_allowed(headers, bound_host: str = "127.0.0.1") -> bool:
    """CSRF guard for state-mutating requests: when a browser sends `Origin`
    or `Referer` on a POST, both (when present) must name a loopback host.
    A request with neither header (curl, the CLI, tests) is unconstrained by
    THIS check -- the server's Host / Content-Type guards still apply."""
    for name in ("Origin", "Referer"):
        value = headers.get(name) if hasattr(headers, "get") else None
        if value and not origin_host_allowed(value, bound_host):
            return False
    return True


# --- 4. SSRF guard for the web tools ------------------------------------------------

def _ip_is_private(ip) -> bool:
    if (ip.is_private or ip.is_loopback or ip.is_link_local
            or ip.is_reserved or ip.is_multicast or ip.is_unspecified
            or getattr(ip, "is_site_local", False)
            or not ip.is_global):
        return True
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None and _ip_is_private(mapped):
        return True
    sixtofour = getattr(ip, "sixtofour", None)
    if sixtofour is not None and _ip_is_private(sixtofour):
        return True
    teredo = getattr(ip, "teredo", None)
    if teredo is not None and any(_ip_is_private(addr) for addr in teredo):
        return True
    return False


def is_private_host(host: str) -> bool:
    """True when `host` names the local machine, a LAN address or a
    cloud-metadata endpoint: loopback (`127.0.0.1`, `::1`, `localhost`),
    link-local (the 169.254.169.254 metadata IP lives here), RFC1918 /
    unique-local / CGNAT (RFC 6598) / site-local ranges, reserved, multicast
    or unspecified addresses, IPv4-mapped/6to4/Teredo wrappers, and `*.local`
    / `*.localhost` names. Plain public hostnames are not private."""
    host = str(host or "").strip().rstrip(".").strip("[]").rstrip(".").lower()
    if not host:
        return True
    if host in ("localhost", "localhost.localdomain") or host.endswith(
            (".local", ".localhost")):
        return True
    host = host.partition("%")[0]      # an IPv6 zone id is not part of the IP
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        # Legacy numeric spellings (`2130706433`, `127.1`, `0x7f000001`,
        # `0177.0.0.1`) are not valid ipaddress input, but the OS resolver
        # still turns them into 127.0.0.1 -- normalise before judging.
        try:
            ip = ipaddress.ip_address(socket.inet_ntoa(socket.inet_aton(host)))
        except (OSError, ValueError):
            return False
    return _ip_is_private(ip)


def host_named_explicitly(host: str, allowed_hosts) -> bool:
    """True when `host` is named in `allowed_hosts` (exact or as a `.suffix`),
    with `"*"` matching anything. `ssrf_error`/`resolve_checked` strip the
    wildcard first: it means "any PUBLIC host", never an exemption for a
    private address."""
    host = str(host or "").strip().rstrip(".").lower()
    for a in (allowed_hosts or ()):
        a = str(a).lower().strip().rstrip(".")
        if a == "*" or host == a or host.endswith("." + a):
            return True
    return False


def ssrf_error(url: str, allowed_hosts=()) -> str:
    """'' when `url` may be fetched, else a one-line refusal.

    Only full http(s) URLs pass. Loopback/link-local/metadata/private hosts
    are refused unless named explicitly in `allowed_hosts`, so a
    prompt-injected URL cannot probe the user's network or the cloud metadata
    endpoint. A `"*"` entry means "any public host": it never exempts a
    private address (TECHNIQUES.md §32)."""
    raw = str(url or "").strip().strip("`\"'")
    try:
        u = urlparse(raw)
    except ValueError:
        return f"{url!r} is not a parseable URL"
    if u.scheme not in ("http", "https"):
        return (f"{raw!r} is not an http(s) URL; the web tools fetch "
                "http:// or https:// addresses only")
    host = (u.hostname or "").strip().rstrip(".").strip("[]").rstrip(".").lower()
    if not host:
        return f"{raw!r} has no hostname to fetch"
    named = tuple(a for a in (allowed_hosts or ()) if str(a).strip() != "*")
    if is_private_host(host) and not host_named_explicitly(host, named):
        return (f"{host} is a loopback/link-local/private-network address; "
                "web tools refuse it (SSRF guard) unless the host is named "
                "explicitly in fetch_allowed_hosts")
    return ""


def resolve_checked(host: str, allowed_hosts=()) -> tuple[str, list[str]]:
    """`(error, ips)`: resolve `host` ONCE and judge every address it names.

    `ssrf_error` judges the hostname as written, so a public name that
    *resolves* to a private IP (DNS rebinding) slips past it. This resolves
    the name with a single `getaddrinfo`, runs `is_private_host` on every
    returned IP, and refuses when any is private unless the host is named
    explicitly in `allowed_hosts`. The caller then pins its connection to
    one of the returned IPs, so a second DNS answer cannot swap in a
    private address mid-request.

    IP literals need no resolution. A name that fails to resolve fails
    closed (an error, no addresses). IPv4 sorts first: it is the address
    the pinned connection should prefer. A `"*"` allowlist entry means
    "any PUBLIC host": it never exempts a private address, only a host
    named explicitly (exact or suffix) does."""
    host = str(host or "").strip().rstrip(".").strip("[]").rstrip(".").lower()
    if not host:
        return "no hostname to resolve", []
    named = tuple(a for a in (allowed_hosts or ())
                  if str(a).strip() != "*")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass                                    # a name: resolve it below
    else:
        if is_private_host(host) and not host_named_explicitly(host, named):
            return (f"{host} is a loopback/link-local/private-network "
                    "address; web tools refuse it (SSRF guard) unless the "
                    "host is named explicitly in fetch_allowed_hosts"), []
        return "", [host]
    if is_private_host(host) and not host_named_explicitly(host, named):
        return (f"{host} is a loopback/link-local/private-network "
                "address; web tools refuse it (SSRF guard) unless the "
                "host is named explicitly in fetch_allowed_hosts"), []
    try:
        infos = socket.getaddrinfo(host, None)
    except (OSError, ValueError) as exc:
        return (f"{host} could not be resolved ({exc}); the web tools "
                "fail closed rather than guess an address"), []
    ips: list[str] = []
    for info in infos:
        ip = str(info[4][0]).partition("%")[0]   # drop any IPv6 zone id
        if ip and ip not in ips:
            ips.append(ip)
    if not ips:
        return f"{host} resolved to no addresses", []
    for ip in ips:
        if is_private_host(ip) and not host_named_explicitly(host, named):
            return (f"{host} resolves to {ip}, a loopback/link-local/"
                    "private-network address; web tools refuse it (SSRF "
                    "guard) unless the host is named explicitly in "
                    "fetch_allowed_hosts"), []
    ips.sort(key=lambda ip: ":" in ip)           # prefer IPv4 for the pin
    return "", ips


# --- 5. the live Permission Broker --------------------------------------------------

CAT_WEB = "web"
CAT_WEB_ACCESS = "web_access"
CAT_PACKAGE_INSTALL = "package_install"
CAT_SHELL = "shell"
CAT_SENSITIVE_FILE = "sensitive_file"
CAT_TEST_EXECUTION = "test_execution"
CAT_MCP_TOOL = "mcp_tool"
CAT_IMAGE_GENERATION = "image_generation"
CAT_EXTERNAL_READ = "external_read"
CAT_EXTERNAL_WRITE = "external_write"
CAT_EXTERNAL_MOVE = "external_move"
CAT_EXTERNAL_DELETE = "external_delete"
# A command that targets a local admin CLI or an explicit loopback service
# (WP-8502b): `lemonade config set`, `ollama list`, `docker ps`, or a
# `http://localhost:13305/...` URL. Reaching a local service is a deliberate
# widening of the network/write boundary, so it is its own broker category and
# is never silently auto-approved.
CAT_LOCAL_SERVICE = "local_service"
# A read-only -> mutating mode transition (ask -> task/auto) is its own broker
# category, not a shell command: labelling it "shell" misleads the human into
# thinking a command is about to run (WP-8101).
CAT_MODE_ESCALATION = "mode_escalation"
# Outbound prompt contains unacknowledged secrets while targeting an external
# provider.  Dedicated category so the broker can offer Redact & send /
# Acknowledge & send as-is / Cancel / auto-redact-for-session instead of
# dead-ending an Auto or GUI task on a generic permission denial.
CAT_SECRET_CONFIRMATION = "secret_confirmation"

CATEGORY_LABELS = {
    CAT_WEB: "Web Access",
    CAT_WEB_ACCESS: "Web Fetch & Search",
    CAT_PACKAGE_INSTALL: "Package Install",
    CAT_SHELL: "Shell Command",
    CAT_SENSITIVE_FILE: "Sensitive File Read",
    CAT_TEST_EXECUTION: "Test Execution",
    CAT_MCP_TOOL: "MCP Tool",
    CAT_IMAGE_GENERATION: "Image Generation",
    CAT_EXTERNAL_READ: "External Folder Read",
    CAT_EXTERNAL_WRITE: "External File Write",
    CAT_EXTERNAL_MOVE: "External Move",
    CAT_EXTERNAL_DELETE: "External Delete",
    CAT_LOCAL_SERVICE: "Local Service Access",
    CAT_MODE_ESCALATION: "Mode Escalation",
    CAT_SECRET_CONFIRMATION: "Outbound Secret Confirmation",
}

# Short broker-facing hints for each category (paired with CATEGORY_LABELS in
# CLI/GUI/TUI prompt copy and tests).
CATEGORY_HINTS = {
    CAT_WEB: "Outbound web request from a gated web tool.",
    CAT_WEB_ACCESS: "Fetch or search the public web.",
    CAT_PACKAGE_INSTALL: "Install a package into the environment.",
    CAT_SHELL: "Run a shell command inside the sandbox.",
    CAT_SENSITIVE_FILE: "Read or write secret/credential material.",
    CAT_TEST_EXECUTION: "Run the project test suite.",
    CAT_MCP_TOOL: "Call a configured MCP tool.",
    CAT_IMAGE_GENERATION: "Generate and save an image.",
    CAT_EXTERNAL_READ: "Read files outside the project root.",
    CAT_EXTERNAL_WRITE:
        "Diff-gated write outside the project root; a preimage backup lets "
        "/undo revert it.",
    CAT_EXTERNAL_MOVE:
        "Two-step, one-shot move of files outside the project root; the move "
        "is recorded so /undo can reverse it. No Always Allow or session "
        "grant exists.",
    CAT_EXTERNAL_DELETE:
        "Two-step, one-shot delete outside the project root; small deletes "
        "are backed up for /undo while large recursive deletes are permanent "
        "and cannot be undone. No Always Allow or session grant exists.",
    CAT_LOCAL_SERVICE: "Reach a local admin CLI or loopback service.",
    CAT_MODE_ESCALATION: "Escalate from read-only to a mutating tool.",
    CAT_SECRET_CONFIRMATION:
        "Outbound prompt contains unacknowledged secrets. Redact, "
        "acknowledge this request, enable auto-redaction for this run, or "
        "cancel before anything leaves the machine.",
}

# Strictly one-shot broker categories: no run/session/project/always grant is
# ever cached or persisted, wildcards are ignored, and the decision API only
# accepts a one-time approval.
ONE_SHOT_CATEGORIES = frozenset({CAT_EXTERNAL_MOVE, CAT_EXTERNAL_DELETE})

# Exact warning shown for deletes that cannot be restored by /undo.
PERMANENT_DELETE_WARNING = "Permanent delete \u2014 cannot be undone with /undo"

# Broker category -> policy capability, so the taint quarantine gate can judge
# the broker's low-risk auto-approval (e.g. `test_execution` is a mutating
# `run`). Only mutating actions are listed: a quarantined turn must not
# auto-approve them.
_CATEGORY_CAPABILITY = {
    CAT_SHELL: "run",
    CAT_PACKAGE_INSTALL: "run",
    CAT_TEST_EXECUTION: "run",
    CAT_MCP_TOOL: "mcp",
    CAT_WEB: "network",
    CAT_WEB_ACCESS: "network",
    CAT_IMAGE_GENERATION: "write",
    CAT_EXTERNAL_READ: "external_read",
    CAT_EXTERNAL_WRITE: "external_write",
    CAT_EXTERNAL_MOVE: "external_move",
    CAT_EXTERNAL_DELETE: "external_delete",
    CAT_LOCAL_SERVICE: "local_service",
    CAT_MODE_ESCALATION: "write",
}

# Reverse map: policy capability -> broker category, for escalating a
# `taint:quarantined` `"ask"` verdict to the human (WP-9001a). Unmapped
# mutating capabilities (a bare `write`/`delete`) default to `CAT_SHELL`, the
# legacy escalation category.
_CAPABILITY_CATEGORY = {
    "run": CAT_SHELL,
    "hook": CAT_SHELL,
    "mcp": CAT_MCP_TOOL,
    "network": CAT_WEB_ACCESS,
    "sensitive_write": CAT_SENSITIVE_FILE,
    "external_write": CAT_EXTERNAL_WRITE,
    "external_move": CAT_EXTERNAL_MOVE,
    "external_delete": CAT_EXTERNAL_DELETE,
    "local_service": CAT_LOCAL_SERVICE,
}


def resolve_quarantine_ask(decision, capability: str, target: str) -> str:
    """Resolve a ``taint:quarantined`` ``"ask"`` verdict -- never silently allow it.

    When `decision` is ``"ask"`` with ``matched_rule == "taint:quarantined"`` the
    turn may NOT auto-approve the mutating capability: this prompts the live
    permission broker when one is active and returns ``""`` only when the human
    approves; otherwise it returns a refusal message the caller must surface
    (fail closed). Any other decision returns ``""`` (the caller's normal flow
    applies). Shared by the edit engines, hooks and the tools' ``_policy_denied``
    so none of them can silently drop a quarantine verdict (ARCH-05).
    """
    if decision is None:
        return ""
    verdict = getattr(decision, "decision", None)
    matched_rule = str(getattr(decision, "matched_rule", "") or "")
    if verdict != "ask" or matched_rule != "taint:quarantined":
        return ""
    reason = str(getattr(decision, "reason", "") or "")
    category = _CAPABILITY_CATEGORY.get(capability, CAT_SHELL)
    if permission_broker_active():
        allowed, msg = request_permission(
            category=category,
            action_summary=f"Approve quarantined {capability}: {target}",
            detail=reason,
            risk_level="high",
            reason=reason,
            key=f"taint:{capability}:{target}")
        if allowed:
            return ""
        return msg or DENIED_MESSAGE
    return (f"denied by policy ({matched_rule}): {reason} "
            "(headless: a quarantined turn needs explicit human approval)")


# Categories that must ALWAYS go through a human decision: they are never
# auto-approved by `auto-safe` / `auto-classified`, even when the risk level
# is low and the turn is not quarantined. An external folder read widens where
# a model can read from, an external file write widens where it can write, a
# sensitive file is secret/credential material, and a local admin CLI or
# loopback service grant widens the network/write boundary -- so none is ever
# a "safe" auto-approval.
NEVER_AUTO_APPROVE_CATEGORIES = frozenset({
    CAT_EXTERNAL_READ, CAT_EXTERNAL_WRITE, CAT_EXTERNAL_MOVE,
    CAT_EXTERNAL_DELETE, CAT_SENSITIVE_FILE, CAT_LOCAL_SERVICE,
    CAT_SECRET_CONFIRMATION,
})

# The exact text a gated tool returns when the human says no (or nobody is
# there to ask). Deliberately a redirect, not a crash: the model pivots to
# local files and the standard library instead of retrying forever.
DENIED_MESSAGE = ("[PERMISSION DENIED BY USER: Do not retry this action. "
                  "Proceed using local project files and standard library "
                  "only.]")

# File-mutating actions whose explicit human denial is terminal for the
# target path during the current task. A denied write to `config/prod.yaml`
# blocks a repeated write/append/delete AND an answer-phase SEARCH/REPLACE
# edit to the same path (R13-F3): the final apply path used to bypass the
# denied escalation and report applied:True anyway.
_FILE_MUTATION_ACTIONS = frozenset({
    "write", "append", "create", "create_file", "write_file", "edit",
    "edit_file", "delete", "delete_file", "move", "rename",
    "rename_symbol", "codemod", "external_move", "external_delete",
})


def is_file_mutation_action(action: str) -> bool:
    """True when `action` is one of the file-mutating tool/edit verbs."""
    return str(action or "").strip().lower() in _FILE_MUTATION_ACTIONS


def _denial_target_key(target: Any, root: Any = None) -> str:
    """Canonical comparison key for a denied file target."""
    raw = str(target or "").strip().strip("`\"'")
    if not raw:
        return ""
    raw = raw.replace("\\", "/")
    root_path = None
    if root:
        try:
            root_path = Path(str(root)).expanduser().resolve()
        except (OSError, ValueError):
            root_path = None
    rel = (_display_rel(root_path, raw) if root_path is not None else raw)
    rel = fileio.normalise_rel(rel)
    if not rel:
        return ""
    norm = posixpath.normpath(rel)
    if norm in ("", "."):
        return ""
    return fileio.path_key(norm, root=root_path)


def record_permission_denial(
    cfg: Any, *, action: str = "", target: Any = "",
    root: Any = None, category: str = "", setting_key: str = "",
    key: str = "", message: str = "",
) -> None:
    """Remember an explicit human denial for the current task.

    The ledger lives on `cfg` (`_task_permission_denials`) and is reset at
    the task boundary. It is only consulted for file-mutating actions: a
    denial of `write config/prod.yaml` makes the same target terminal for
    `write`/`append`/`delete` tool calls and for answer-phase edit blocks,
    closing the retry/apply bypass behind R13-F3.
    """
    if cfg is None:
        return
    action_name = str(action or "").strip().lower()
    if action_name not in _FILE_MUTATION_ACTIONS:
        return
    targets: list[Any] = []
    if action_name == "move" and " -> " in str(target or ""):
        targets.extend(part.strip() for part in str(target).split(" -> ", 1))
    else:
        targets.append(target)
    ledger = getattr(cfg, "_task_permission_denials", None)
    if not isinstance(ledger, dict):
        ledger = {}
        try:
            cfg._task_permission_denials = ledger
        except (AttributeError, TypeError):
            return
    msg = str(message or DENIED_MESSAGE)
    for item_target in targets:
        target_key = _denial_target_key(item_target, root)
        if not target_key:
            continue
        ledger[target_key] = {
            "action": action_name,
            "target": target_key,
            "category": str(category or ""),
            "setting_key": str(setting_key or ""),
            "key": str(key or ""),
            "message": msg,
        }


def permission_denial_for(
    cfg: Any, *, action: str, target: Any, root: Any = None,
) -> str:
    """The stored denial message when `action` on `target` was explicitly
    denied this task, or "" when no denial applies.

    Any file-mutating action on a denied target is refused: a denied
    `write` must not be bypassed by `append`, a rename, or an answer edit
    block to the same path.
    """
    if cfg is None:
        return ""
    action_name = str(action or "").strip().lower()
    if action_name not in _FILE_MUTATION_ACTIONS:
        return ""
    ledger = getattr(cfg, "_task_permission_denials", None)
    if not isinstance(ledger, dict) or not ledger:
        return ""
    target_key = _denial_target_key(target, root)
    if not target_key:
        return ""
    entry = ledger.get(target_key)
    if not isinstance(entry, dict):
        return ""
    return str(entry.get("message") or DENIED_MESSAGE)

# ---------------------------------------------------------------------------
# Unexpected-target-substitution / unexpected-creation authorization
# ---------------------------------------------------------------------------
# A small local model can copy a path-like token from memory/instructions and
# write a NEW nested file whose basename is an existing intended file (R15-F2:
# `project/conventions/greet.py` while `greet.py` stayed untouched). Creating
# new files is normally allowed; an unexplained substitution of an existing
# file is NOT and needs explicit authorization for the exact new path (a broad
# `allow_write` capability grant alone must not cover it).
_TASK_TARGET_TOKEN_RX = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./\-]*")
_TASK_TARGET_EXT_RX = re.compile(r"\.[A-Za-z][A-Za-z0-9]{0,7}$")


def _task_named_paths(task_text: str) -> set[str]:
    out: set[str] = set()
    for tok in _TASK_TARGET_TOKEN_RX.findall(task_text or ""):
        if "/" in tok or _TASK_TARGET_EXT_RX.search(tok):
            rel = fileio.normalise_rel(tok)
            if rel:
                out.add(rel)
    return out


def _intended_task_paths(cfg: Any, task_text: str = "") -> set[str]:
    """Project-relative paths the task names, read, or already mutated."""
    out: set[str] = set()

    def _add(value: Any) -> None:
        if isinstance(value, str):
            rel = fileio.normalise_rel(value)
            if rel:
                out.add(rel)
        elif isinstance(value, dict):
            for key in value:
                _add(key)
        elif isinstance(value, (list, tuple, set, frozenset)):
            for item in value:
                _add(item)

    if cfg is not None:
        _add(getattr(cfg, "_task_allowlist", ()) or ())
        _add(getattr(cfg, "_task_reads", None) or {})
        _add(getattr(cfg, "_task_mutations", ()) or ())
        _add(getattr(cfg, "_task_created_keys", ()) or ())
        _add(getattr(cfg, "_task_written_keys", ()) or ())
    task = str(task_text or getattr(cfg, "_task_text", "") or "")
    out |= _task_named_paths(task)
    return out


def unexpected_creation_refusal(
    cfg: Any, root: Any, rel: str, *, verb: str = "write",
    exists: bool | None = None, task_text: str = "",
) -> str:
    """Refuse / explicitly authorize an unexplained new-file substitution.

    Returns ``""`` when `rel` is not a suspicious new creation, or when the
    exact new path was explicitly authorized for this task. Otherwise returns
    an ``ERROR:`` refusal string and leaves the caller to skip the write.
    """
    if cfg is None or root is None:
        return ""
    norm = fileio.normalise_rel(str(rel or ""))
    if not norm or _has_parent_component(norm):
        return ""
    try:
        root_path = Path(str(root)).expanduser().resolve()
    except (OSError, ValueError):
        return ""
    try:
        cand_path = (root_path / norm).resolve()
        cand_path.relative_to(root_path)
    except (OSError, ValueError):
        return ""
    existed = cand_path.is_file() if exists is None else bool(exists)
    if existed:
        return ""

    intended = _intended_task_paths(cfg, task_text)
    cand_key = fileio.path_key(norm, root=root_path)
    intended_keys = {fileio.path_key(p, root=root_path) for p in intended}
    if cand_key in intended_keys:
        return ""
    base = PurePosixPath(norm).name
    if not base:
        return ""
    base_key = fileio.path_key(base, root=root_path)

    matches: list[str] = []
    # A nested creation whose basename already exists at the project root is
    # the canonical hallucinated-substitution shape (project/conventions/greet.py
    # vs greet.py); task-named/read existing files anywhere are also checked.
    if "/" in norm and cand_key != base_key:
        try:
            if (root_path / base).is_file():
                matches.append(base)
        except OSError:
            pass
    for rel_key in sorted(intended_keys):
        if rel_key == cand_key:
            continue
        try:
            if fileio.path_key(PurePosixPath(rel_key).name,
                               root=root_path) != base_key:
                continue
            if (root_path / rel_key).is_file() and rel_key not in matches:
                matches.append(rel_key)
        except OSError:
            continue
    if not matches:
        return ""

    allowed = getattr(cfg, "_unexpected_creation_allowed", None)
    if not isinstance(allowed, set):
        allowed = set()
        try:
            cfg._unexpected_creation_allowed = allowed
        except (AttributeError, TypeError):
            pass
    if cand_key in allowed:
        return ""

    intended_desc = ", ".join(f"`{m}`" for m in matches[:3])
    summary = (
        f"refusing unexpected creation of `{norm}`: the path looks like an "
        f"unexplained target substitution for existing project file "
        f"{intended_desc}. The existing file was left untouched.")
    if permission_broker_active():
        allowed_ok, msg = request_permission(
            category=CAT_MODE_ESCALATION,
            action_summary=(
                f"Create unexpected file `{norm}` (substitutes `{matches[0]}`)"),
            detail=(f"target: {norm}\n"
                    f"existing intended file(s): {', '.join(matches[:3])}"),
            risk_level="high",
            reason=summary,
            key=f"unexpected_target:{norm}",
            project_root=str(root_path),
        )
        if allowed_ok:
            allowed.add(cand_key)
            return ""
        refusal = str(msg or summary)
        record_permission_denial(
            cfg, action=verb, target=norm, root=root_path,
            category=CAT_MODE_ESCALATION, setting_key="",
            key=f"unexpected_target:{norm}", message=refusal)
        return refusal if refusal.startswith("ERROR:") else "ERROR: " + refusal
    return ("ERROR: " + summary + " Creating this new path requires explicit "
            "authorization (approve the exact target interactively or name it "
            "in the task); the write was not applied.")


# The MCP variant: the decline steers back to the repository tools, not the
# standard library (the declined thing was an external tool call anyway).
MCP_DENIED_MESSAGE = ("[PERMISSION DENIED BY USER: MCP tool execution was "
                      "declined. Proceed using local repository tools only.]")

# The redirect a gated external read returns when there is no broker to ask
# (plain CLI) and the target is not covered by `allowed_read_roots` or a
# persisted Always-Allow root. Reading outside the project is a deliberate
# widening of the read boundary, so it never silently fails open.
EXTERNAL_READ_DENIED_MESSAGE = (
    "[PERMISSION DENIED: reading outside the project root requires an "
    "`allowed_read_roots` entry or an interactive approval. Proceed using "
    "files inside the project only.]")

# The redirect a gated external write returns when there is no broker to ask
# (plain CLI) and the target is not covered by `allowed_write_roots`, a
# persisted Always-Allow root, or a session folder grant. Writing outside the
# project is a deliberate widening of the write boundary, so it never silently
# fails open.
EXTERNAL_WRITE_DENIED_MESSAGE = (
    "[PERMISSION DENIED: writing outside the project root requires an "
    "`allowed_write_roots` entry or an interactive approval. Proceed using "
    "files inside the project only.]")

# Refusals for the brokered external move/delete gates (WP-9906B): these are
# always strictly one-shot and interactive -- there is no pre-approved root,
# session grant, or Always-Allow fallback.
EXTERNAL_MOVE_DENIED_MESSAGE = (
    "[PERMISSION DENIED: moving files outside the project root requires "
    "one-shot interactive approval and is never permitted in unattended "
    "runs. Proceed using files inside the project only.]")
EXTERNAL_DELETE_DENIED_MESSAGE = (
    "[PERMISSION DENIED: deleting files outside the project root requires "
    "one-shot interactive approval and is never permitted in unattended "
    "runs. Proceed using files inside the project only.]")

# The redirect a gated local-service command returns when there is no broker to
# ask (plain CLI / headless / `approval_policy == "never"` / a tainted turn
# without explicit human approval). Reaching a local admin CLI or loopback
# service is a deliberate widening of the network/write boundary, so it never
# silently runs without approval (WP-8502b).
LOCAL_SERVICE_DENIED_MESSAGE = (
    "[PERMISSION DENIED: reaching a local admin CLI or loopback service "
    "requires an interactive approval. Proceed using local project files and "
    "the standard library only.]")

def _coerce_target_payload(targets) -> tuple[dict[str, Any], ...]:
    """Normalize a broker `targets` list into immutable JSON-safe dict rows."""
    rows: list[dict[str, Any]] = []
    if not isinstance(targets, (list, tuple)):
        return ()
    for item in targets:
        if isinstance(item, dict):
            rows.append({str(k): v for k, v in item.items()})
        elif isinstance(item, str) and item.strip():
            rows.append({"path": item.strip()})
    return tuple(rows)


def _coerce_str_payload(values) -> tuple[str, ...]:
    if isinstance(values, (str, Path)):
        values = (values,)
    if not isinstance(values, (list, tuple)):
        return ()
    out: list[str] = []
    for value in values:
        text = str(value or "").strip()
        if text and text not in out:
            out.append(text)
    return tuple(out)


@dataclass
class PermissionRequest:
    """One permission request scoped strictly to a single session."""

    session_id: str
    request_id: str
    category: str
    action_summary: str
    detail: str
    risk_level: str
    reason: str
    key: str
    setting_key: str
    suggested_pattern: str
    project_root: str
    created_at: float
    # SH-2 F4: the absolute wall-clock deadline of this request. It is persisted
    # with the pending request and restored unchanged on daemon restart, so a
    # restarted daemon neither refreshes nor extends the original timeout.
    deadline: float = 0.0
    # Diff-gated approval payload for `CAT_EXTERNAL_WRITE` (WP-8501). Defaulted
    # so every existing caller stays 100% compatible.
    diff_preview: str = ""
    target_path: str = ""
    always_allow_blocked: bool = False
    always_allow_block_reason: str = ""
    # Local-service scoping payload for `CAT_LOCAL_SERVICE` (WP-8502b): the
    # exact CLI and the loopback port(s) the command may reach. Defaulted so
    # every existing caller stays 100% compatible.
    service_ports: tuple[int, ...] = ()
    service_cli: str = ""
    # Two-step cautionary gate payload for `CAT_EXTERNAL_MOVE` /
    # `CAT_EXTERNAL_DELETE` (WP-9906B). Defaulted so every existing caller is
    # 100% compatible.
    two_step: bool = False
    one_shot: bool = False
    targets: tuple[dict[str, Any], ...] = ()
    item_count: int = 0
    total_size: int = 0
    canonical_paths: tuple[str, ...] = ()
    operation: str = ""
    permanent_delete: bool = False
    undo_available: bool = True
    warning: str = ""
    review_label: str = ""
    hard_denied: bool = False
    protected_host: bool = False
    zero_override: bool = False
    denylist_hits: tuple[str, ...] = ()
    override_allowed: bool = True
    entry_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        deadline = float(self.deadline or 0.0)
        return {
            "id": self.request_id,
            "request_id": self.request_id,
            "session_id": self.session_id,
            "category": self.category,
            "action_summary": self.action_summary,
            "detail": self.detail,
            "risk_level": self.risk_level,
            "reason": self.reason,
            "key": self.key,
            "setting_key": self.setting_key,
            "suggested_pattern": self.suggested_pattern,
            "project_root": self.project_root,
            "created_at": self.created_at,
            "deadline": deadline,
            "expires_at": deadline,
            "timeout_seconds": max(0.0, deadline - float(self.created_at or 0.0)),
            "diff_preview": self.diff_preview,
            "target_path": self.target_path,
            "always_allow_blocked": self.always_allow_blocked,
            "always_allow_block_reason": self.always_allow_block_reason,
            "service_ports": list(self.service_ports),
            "service_cli": self.service_cli,
            "two_step": self.two_step,
            "one_shot": self.one_shot,
            "targets": [dict(t) for t in self.targets],
            "item_count": self.item_count,
            "total_size": self.total_size,
            "canonical_paths": list(self.canonical_paths),
            "operation": self.operation,
            "permanent_delete": self.permanent_delete,
            "undo_available": self.undo_available,
            "warning": self.warning,
            "review_label": self.review_label,
            "hard_denied": self.hard_denied,
            "protected_host": self.protected_host,
            "zero_override": self.zero_override,
            "denylist_hits": list(self.denylist_hits),
            "override_allowed": self.override_allowed,
            "entry_count": self.entry_count,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "PermissionRequest":
        """Rebuild a request from its durable JSON representation."""
        data = dict(raw or {})
        request_id = str(
            data.get("request_id") or data.get("id") or "").strip()
        session_id = str(data.get("session_id") or "").strip()
        if not request_id or not session_id:
            raise ValueError("permission request needs session_id and id")
        try:
            created_at = float(data.get("created_at") or time.time())
        except (TypeError, ValueError):
            created_at = time.time()
        try:
            deadline = float(
                data.get("deadline") or data.get("expires_at") or 0.0)
        except (TypeError, ValueError):
            deadline = 0.0
        ports_raw = data.get("service_ports")
        if isinstance(ports_raw, int) and not isinstance(ports_raw, bool):
            ports_raw = (ports_raw,)
        ports: list[int] = []
        for port in ports_raw or ():
            if isinstance(port, int) and not isinstance(port, bool) \
                    and 1 <= port <= 65535 and port not in ports:
                ports.append(port)
        try:
            item_count = max(0, int(data.get("item_count") or 0))
        except (TypeError, ValueError):
            item_count = 0
        try:
            total_size = max(0, int(data.get("total_size") or 0))
        except (TypeError, ValueError):
            total_size = 0
        try:
            entry_count = max(0, int(data.get("entry_count") or 0))
        except (TypeError, ValueError):
            entry_count = 0
        return cls(
            session_id=session_id,
            request_id=request_id,
            category=str(data.get("category") or CAT_SHELL),
            action_summary=str(data.get("action_summary") or ""),
            detail=str(data.get("detail") or "")[:4000],
            risk_level=str(data.get("risk_level") or "medium"),
            reason=str(data.get("reason") or ""),
            key=str(data.get("key") or ""),
            setting_key=str(data.get("setting_key") or ""),
            suggested_pattern=str(data.get("suggested_pattern") or ""),
            project_root=str(data.get("project_root") or ""),
            created_at=created_at,
            deadline=deadline,
            diff_preview=str(data.get("diff_preview") or "")[:4000],
            target_path=str(data.get("target_path") or ""),
            always_allow_blocked=bool(data.get("always_allow_blocked")),
            always_allow_block_reason=str(
                data.get("always_allow_block_reason") or ""),
            service_ports=tuple(ports),
            service_cli=str(data.get("service_cli") or ""),
            two_step=bool(data.get("two_step")),
            one_shot=bool(data.get("one_shot")),
            targets=_coerce_target_payload(data.get("targets")),
            item_count=item_count,
            total_size=total_size,
            canonical_paths=_coerce_str_payload(data.get("canonical_paths")),
            operation=str(data.get("operation") or ""),
            permanent_delete=bool(data.get("permanent_delete")),
            undo_available=bool(data.get("undo_available", True)),
            warning=str(data.get("warning") or ""),
            review_label=str(data.get("review_label") or ""),
            hard_denied=bool(data.get("hard_denied")),
            protected_host=bool(data.get("protected_host")),
            zero_override=bool(data.get("zero_override")),
            denylist_hits=_coerce_str_payload(data.get("denylist_hits")),
            override_allowed=bool(data.get("override_allowed", True)),
            entry_count=entry_count,
        )


def _broker_key(key: str) -> str:
    """The broker's grant key for `key`: hashed (sha256) when unusually long so
    two long command suffixes can never collide by truncation. Short keys pass
    through unchanged."""
    text = str(key or "")
    if len(text) > 400:
        return "sha256:" + hashlib.sha256(
            text.encode("utf-8", "replace")).hexdigest()
    return text


def mode_escalation_scope_key(
    raw_key: str,
    setting_key: str = "",
    project_root: str = "",
) -> str:
    """Canonical grant key for `CAT_MODE_ESCALATION` (R1-NEW-04).

    Write-escalation (`setting_key="allow_write"` or `allow_write:<action>:...`)
    scopes to the capability within `project_root` rather than a single file,
    so 'Allow for Session' covers subsequent files in the same project/session
    without over-broadening into unrelated capabilities or other projects.
    """
    raw = str(raw_key or "").strip()
    if raw.startswith("mode_escalation:") or raw.startswith("sha256:"):
        return raw
    setting = str(setting_key or "").strip()
    if setting:
        scope = setting
    elif raw.startswith(("allow_write:", "allow_screenshots:", "allow_browser:")):
        scope = raw.split(":", 1)[0]
    else:
        scope = raw or CAT_MODE_ESCALATION
    norm_root = normalize_project_root(project_root) if project_root else ""
    return f"mode_escalation:{scope}@{norm_root}" if norm_root else f"mode_escalation:{scope}"


class SessionPermissionBroker:
    """Isolated permission broker scoped strictly to one `session_id`.

    Pending slots are keyed by `(session_id, request_id)`; `decide()` rejects
    any mismatched `session_id` with `(False, "session mismatch")`.

    When `approval_policy == "never"` or (`responder is None` and not
    `interactive`), `request()` denies immediately without blocking and emits
    a `permission_decision` event (`decision="deny"`,
    `reason="non_interactive_or_policy_never"`).
    """

    def __init__(
        self,
        session_id: str,
        *,
        responder: Callable[[PermissionRequest], tuple[bool, str] | None] | None = None,
        timeout_s: float = 120.0,
        approval_policy: str = "ask",  # "ask" | "never" | "auto-safe"
        cancel_event: threading.Event | None = None,
        event_bus: Any = None,
        interactive: bool = False,
        cfg: Any = None,
        root: Path | str | None = None,
        on_pending: Callable[[PermissionRequest], None] | None = None,
        on_resolved: Callable[[str, str, str], None] | None = None,
    ) -> None:
        self.session_id = str(session_id)
        self._responder = responder
        self.timeout_s = float(timeout_s)
        self._base_approval_policy = str(approval_policy or "ask").strip().lower()
        self.approval_policy = self._base_approval_policy
        self._cancel_event = cancel_event
        self._event_bus = event_bus
        self._interactive = bool(interactive)
        self._cfg = cfg
        self._root = Path(root) if root is not None else None
        self._policy_fingerprint: str | None = None
        self._lock = threading.RLock()
        self._slots: dict[tuple[str, str], dict[str, Any]] = {}
        self._seq = 0
        # SH-2 F4: durable parked-permission hooks. `on_pending` runs before
        # the permission_request event (and therefore before any notification
        # or relay alert) and must persist atomically; `on_resolved` removes
        # the durable record once a real decision/timeout/cancel settles it.
        # `_preserve_pending` is set only for daemon restart preservation: it
        # keeps the durable record while still waking parked workers on
        # shutdown. Explicit user decisions always clear it.
        self._on_pending = on_pending
        self._on_resolved = on_resolved
        self._preserve_pending = False
        self._run_grants: set[tuple[str, str]] = set()
        self._session_grants: set[tuple[str, str]] = set()
        # External-write folder grants are tracked separately (not in
        # `_run_grants`/`_session_grants`) so the exact-key cached-grant fast
        # path in `request()` can never auto-approve one without the taint
        # guard. Each entry is `(scope, key)` with scope in ("run", "session").
        self._external_write_grants: set[tuple[str, str]] = set()
        # Loopback ports approved for `CAT_LOCAL_SERVICE` commands in this
        # session (deduplicated on read). Recorded whenever a local-service
        # request is approved, so WP-8502b can scope the dynamic sandbox to the
        # exact ports granted this run.
        self._local_service_ports: set[int] = set()
        # Request keys whose prompt expired unanswered in the CURRENT run.
        # A model/headless automation that retries the same gated action after
        # the deadline gets the timeout refusal immediately instead of parking
        # another full timeout window (R15-F3 "no silent repeated turns").
        self._timed_out_keys: dict[str, dict[str, Any]] = {}
        if self._cfg is not None or self._root is not None:
            self.revalidate_policy(self._cfg, self._root)

    def _emit(self, kind: str, **fields: Any) -> None:
        bus = self._event_bus
        if bus is None:
            sess = session_ctx.current_session()
            if sess is not None and sess.session_id == self.session_id:
                bus = sess.event_bus
        if bus is not None:
            emit_fn = getattr(bus, "emit", None)
            if callable(emit_fn):
                try:
                    emit_fn(kind, **fields)
                except Exception:
                    pass

    def set_persistence_hooks(
        self,
        *,
        on_pending: Callable[[PermissionRequest], None] | None = None,
        on_resolved: Callable[[str, str, str], None] | None = None,
    ) -> None:
        """Install durable persistence hooks (SH-2 F4)."""
        with self._lock:
            self._on_pending = on_pending
            self._on_resolved = on_resolved

    def preserve_pending_for_shutdown(self, preserve: bool = True) -> None:
        """Keep pending durable records across a daemon restart/shutdown.

        The live slots are still released (workers wake and stop), but the
        implicit shutdown denial must not erase the durable record that the
        next daemon process recovers. Explicit user decisions still clear it.
        """
        with self._lock:
            self._preserve_pending = bool(preserve)

    def _persist_pending(self, req: PermissionRequest) -> None:
        hook = self._on_pending
        if callable(hook):
            hook(req)

    def _resolve_durable(self, request_id: str, decision: str, reason: str,
                         *, explicit: bool = False) -> None:
        with self._lock:
            preserve = self._preserve_pending and not explicit
            hook = self._on_resolved
        if preserve or not callable(hook):
            return
        try:
            hook(str(request_id), str(decision or ""), str(reason or ""))
        except Exception:
            pass

    def has_sandbox_workspace_shell_grant(self, root: Any = None) -> bool:
        """True when this session holds a sandboxed workspace-shell grant.

        This is the shell counterpart of the workspace-write sentinel: a human
        explicitly approved ``allow_sandbox_shell`` for this session, so a
        ``general`` subagent may inherit the same narrow workspace-only shell
        boundary (still enforced per command by
        :func:`sandbox_workspace_shell_allowed`).
        """
        del root
        with self._lock:
            grants = list(self._run_grants) + list(self._session_grants)
        sentinel = SANDBOX_WORKSPACE_SHELL_SENTINEL
        for cat, key in grants:
            if cat in (CAT_SHELL, CAT_TEST_EXECUTION) and key == sentinel:
                return True
        return False

    def _apply_grant_for_decision(self, req: PermissionRequest,
                                  decision: str) -> None:
        """Record the standing authorization an explicit decision carries.

        Shared by the live waiter path and recovered (worker-less) slots so an
        explicit `allow_run` / `allow_session` / `allow_always` on a parked
        permission is preserved rather than silently dropped.
        """
        category = req.category
        key = req.key
        # Strictly one-shot categories never cache or persist any grant (no
        # run/session/project/always tier), even if a legacy caller passes a
        # broader decision through.
        if category in ONE_SHOT_CATEGORIES:
            return
        if decision in ("allow", "allow_once", "once"):
            self._record_local_service_ports(req.service_ports)
            return
        if decision in ("allow_run", "run"):
            if category == CAT_EXTERNAL_WRITE:
                self._cache_external_write_grant(key, "run")
            else:
                with self._lock:
                    self._run_grants.add((category, key))
            self._record_local_service_ports(req.service_ports)
            return
        if decision in ("allow_session", "session"):
            if category == CAT_EXTERNAL_WRITE:
                self._cache_external_write_grant(key, "session")
            else:
                with self._lock:
                    self._session_grants.add((category, key))
                if category in (CAT_SHELL, CAT_TEST_EXECUTION):
                    fam = shell_command_family(req.detail or key)
                    if fam:
                        with self._lock:
                            self._session_grants.add(
                                (category, SHELL_FAMILY_PREFIX + fam))
                elif category == CAT_MODE_ESCALATION and \
                        workspace_write_scope_allowed(
                            raw_key=key, setting_key=req.setting_key,
                            detail=req.detail, target_path=req.target_path,
                            project_root=req.project_root or str(self._root or "")):
                    with self._lock:
                        self._session_grants.add(
                            (CAT_MODE_ESCALATION, WORKSPACE_WRITE_SENTINEL))
                    try:
                        if self._cfg is not None:
                            self._cfg.allow_write = True
                        sess = session_ctx.current_session()
                        if sess is not None and sess.cfg is not None:
                            sess.cfg.allow_write = True
                    except Exception:
                        pass
            self._record_local_service_ports(req.service_ports)
            return
        if decision == "allow_sandbox_shell":
            if category not in (CAT_SHELL, CAT_TEST_EXECUTION):
                return
            with self._lock:
                self._session_grants.add((category, key))
                self._session_grants.add(
                    (category, SANDBOX_WORKSPACE_SHELL_SENTINEL))
                fam = shell_command_family(req.detail or key)
                if fam:
                    self._session_grants.add(
                        (category, SHELL_FAMILY_PREFIX + fam))
            self._record_local_service_ports(req.service_ports)
            return
        if decision in ("allow_always", "allow_project", "always"):
            if category == CAT_EXTERNAL_WRITE:
                self._cache_external_write_grant(key, "session")
                try:
                    blocked, _reason = is_external_always_allow_blocked(
                        Path(str(key or "")))
                    if not blocked:
                        save_trusted_external_write_root(
                            req.project_root, Path(str(key or "")))
                except (OSError, ValueError):
                    pass
            else:
                with self._lock:
                    self._session_grants.add((category, key))
                if category == CAT_EXTERNAL_READ:
                    try:
                        save_trusted_external_root(
                            req.project_root, Path(key))
                    except (OSError, ValueError):
                        pass
            self._record_local_service_ports(req.service_ports)

    def restore_pending(
        self,
        request: PermissionRequest | dict[str, Any],
        *,
        deadline: float | None = None,
    ) -> PermissionRequest:
        """Re-arm a persisted pending request with its original id/deadline.

        No worker is waiting after a restart, no notification/relay alert is
        re-emitted, and no operation is replayed. The slot stays actionable
        through `decide()` until its saved deadline.
        """
        if isinstance(request, PermissionRequest):
            req = request
        else:
            req = PermissionRequest.from_dict(dict(request or {}))
        if req.session_id and str(req.session_id) != self.session_id:
            raise ValueError("session mismatch")
        req.session_id = self.session_id
        if deadline is not None:
            try:
                req.deadline = float(deadline)
            except (TypeError, ValueError):
                pass
        if not req.deadline or req.deadline <= 0.0:
            req.deadline = max(
                0.0, float(req.created_at or time.time())
                + max(0.0, float(self.timeout_s)))
        slot_key = (self.session_id, req.request_id)
        with self._lock:
            existing = self._slots.get(slot_key)
            if existing is not None:
                return existing["req"]
            self._slots[slot_key] = {
                "event": threading.Event(),
                "decision": "",
                "message": "",
                "req": req,
                "recovered": True,
                "deadline": float(req.deadline),
            }
            suffix = str(req.request_id)
            if suffix.startswith("perm-"):
                try:
                    self._seq = max(self._seq, int(suffix[5:]))
                except ValueError:
                    pass
        return req

    def has_recovered_pending(self) -> bool:
        with self._lock:
            return any(s.get("recovered") for s in self._slots.values())

    def _is_cancelled(self) -> bool:
        if self._cancel_event is not None and self._cancel_event.is_set():
            return True
        sess = session_ctx.current_session()
        if sess is not None and sess.session_id == self.session_id:
            if sess.cancel_event.is_set():
                return True
        return False

    def _taint_quarantined(self, category: str, key: str = "") -> bool:
        """True when the active turn is taint-quarantined for `category`, so a
        cached grant must NOT silently auto-approve (WP-9001a / SEC-03).

        Only mutating categories are judged: a read-only `external_read` grant
        is not quarantine-gated (reading cannot exfiltrate on its own)."""
        capability = _CATEGORY_CAPABILITY.get(category)
        if capability is None:
            return False
        try:
            from . import taint
            quarantined, _reason = taint.quarantine_gate(capability, key or "")
            return bool(quarantined)
        except Exception:
            return False

    def _record_local_service_ports(self, ports) -> None:
        """Record approved `CAT_LOCAL_SERVICE` loopback ports for the session."""
        with self._lock:
            for port in (ports or ()):
                if (isinstance(port, int) and not isinstance(port, bool)
                        and 1 <= port <= 65535):
                    self._local_service_ports.add(port)

    def active_local_service_ports(self) -> tuple[int, ...]:
        """Deduplicated, sorted loopback ports granted to `CAT_LOCAL_SERVICE`
        commands this session, for WP-8502b's dynamic sandbox scoping."""
        with self._lock:
            return tuple(sorted(self._local_service_ports))

    def _external_read_granted(self, key: str) -> bool:
        """True when `key` (a resolved external directory path) is already
        covered by an `allow_run`/`allow_session` grant for `CAT_EXTERNAL_READ`
        in this session: it equals an already-granted directory root or sits
        inside one. An overly broad granted root only ever matches exactly,
        never as a prefix, and symlinks are resolved before the comparison."""
        if not key:
            return False
        for grp in (self._run_grants, self._session_grants):
            for cat, k in grp:
                if cat != CAT_EXTERNAL_READ:
                    continue
                if _external_read_grant_matches(key, k):
                    return True
        return False

    def _external_write_granted(self, key: str) -> bool:
        """True when `key` (a resolved external file path) is already covered
        by an `allow_run`/`allow_session` grant for `CAT_EXTERNAL_WRITE` in
        this session. Like the read grant, an overly broad or host-denylisted
        granted root only ever matches exactly, never as a prefix."""
        if not key:
            return False
        with self._lock:
            grants = list(self._external_write_grants)
        for _scope, k in grants:
            if _external_write_grant_matches(key, k):
                return True
        return False

    def _cache_external_write_grant(self, key: str, scope: str) -> None:
        """Cache a session (folder) grant for `CAT_EXTERNAL_WRITE`, but only
        when the granted key is not overly broad and not on the hard-blocked
        host denylist. A broad or denylisted prefix is never cached (the caller
        has already downgraded the key to the exact file in that case)."""
        k = str(key or "").strip()
        if not k:
            return
        try:
            p = Path(k)
            if not p.is_absolute():
                return
            blocked, _reason = is_external_always_allow_blocked(p)
            if blocked:
                return
        except (OSError, ValueError):
            return
        with self._lock:
            self._external_write_grants.add((scope, k))

    def active_external_write_roots(self) -> tuple[Path, ...]:
        """Session-granted external write folders that are non-broad and
        non-denylisted, for WP-8502b to pass into OS sandbox bind-mounts."""
        out: dict[str, Path] = {}
        with self._lock:
            grants = list(self._external_write_grants)
        for _scope, k in grants:
            text = str(k or "").strip()
            if not text:
                continue
            try:
                p = Path(text)
                if not p.is_absolute():
                    continue
                if is_overly_broad_root(p) or is_host_denylisted(p)[0]:
                    continue
                resolved = p.resolve()
                out[resolved.as_posix()] = resolved
            except (OSError, ValueError):
                continue
        return tuple(sorted(out.values(), key=lambda p: p.as_posix()))

    @staticmethod
    def _timeout_message(req: PermissionRequest) -> str:
        """Explicit timeout refusal carrying the request id and deadline."""
        try:
            created = float(req.created_at or 0.0)
            deadline = float(req.deadline or 0.0)
            timeout_s = max(0.0, deadline - created) if deadline > 0 else 0.0
        except (TypeError, ValueError):
            deadline = 0.0
            timeout_s = 0.0
        deadline_text = f"{deadline:.3f}" if deadline > 0 else "unknown"
        return (
            "[PERMISSION TIMEOUT: no decision for "
            f"`{req.action_summary or req.detail or req.category}` "
            f"(request {req.request_id}) timed out before the deadline "
            f"({deadline_text}, {timeout_s:.0f}s). The action was NOT allowed. "
            "Approve pending permissions before their deadline "
            "(for a daemon session: POST /v1/sessions/<id>/permission with "
            "the request_id); do not retry this action.]")

    @staticmethod
    def _timeout_fields(req: PermissionRequest) -> dict[str, Any]:
        try:
            deadline = float(req.deadline or 0.0)
        except (TypeError, ValueError):
            deadline = 0.0
        try:
            timeout_s = max(0.0, deadline - float(req.created_at or 0.0)) \
                if deadline > 0 else 0.0
        except (TypeError, ValueError):
            timeout_s = 0.0
        return {"deadline": deadline, "expires_at": deadline,
                "timeout_seconds": timeout_s}

    def request(self, info: dict[str, Any]) -> tuple[bool, str]:
        category = str(info.get("category") or CAT_SHELL)
        detail = str(info.get("detail") or "")[:4000]
        action_summary = str(info.get("action_summary") or "")
        risk_level = str(info.get("risk_level") or "medium")
        reason = str(info.get("reason") or "")
        raw_key = str(info.get("key") or detail or "")
        setting_key = str(info.get("setting_key") or "")
        project_root = normalize_project_root(info.get("project_root") or "")
        # An external read/write key is a resolved filesystem path; a local
        # service key carries the exact CLI and loopback port(s). Hashing any of
        # these would break the containment checks below, so they stay raw.
        if category in (CAT_EXTERNAL_READ, CAT_EXTERNAL_WRITE, CAT_LOCAL_SERVICE):
            key = raw_key
        elif category == CAT_MODE_ESCALATION:
            key = _broker_key(mode_escalation_scope_key(
                raw_key, setting_key, project_root))
        else:
            key = _broker_key(raw_key)
        suggested_pattern = str(info.get("suggested_pattern") or "")
        if not suggested_pattern and category in (CAT_SHELL, CAT_TEST_EXECUTION):
            suggested_pattern = suggest_shell_pattern(detail)
        diff_preview = str(info.get("diff_preview") or "")[:4000]
        target_path = str(info.get("target_path") or "")
        always_allow_blocked = bool(info.get("always_allow_blocked"))
        always_allow_block_reason = str(info.get("always_allow_block_reason") or "")
        service_cli = str(info.get("service_cli") or "")
        _raw_ports = info.get("service_ports")
        if isinstance(_raw_ports, int):
            _raw_ports = (_raw_ports,)
        service_ports = tuple(int(p) for p in (_raw_ports or ())
                              if isinstance(p, int) and not isinstance(p, bool)
                              and 1 <= int(p) <= 65535)
        # Two-step external move/delete payload (WP-9906B). Invalid/missing
        # values normalize to safe empty defaults; strict one-shot policy is
        # forced below regardless of what the caller sent.
        two_step = bool(info.get("two_step"))
        one_shot = bool(info.get("one_shot"))
        targets = _coerce_target_payload(info.get("targets"))
        canonical_paths = _coerce_str_payload(info.get("canonical_paths"))
        operation = str(info.get("operation") or "")
        permanent_delete = bool(info.get("permanent_delete"))
        undo_available = bool(info.get("undo_available", True))
        warning = str(info.get("warning") or "")
        review_label = str(info.get("review_label") or "")
        hard_denied = bool(info.get("hard_denied"))
        protected_host = bool(info.get("protected_host"))
        zero_override = bool(info.get("zero_override"))
        denylist_hits = _coerce_str_payload(info.get("denylist_hits"))
        override_allowed = bool(info.get("override_allowed", True))
        entry_count = int(info.get("entry_count") or 0) \
            if isinstance(info.get("entry_count"), int) \
            and not isinstance(info.get("entry_count"), bool) else 0
        raw_item_count = info.get("item_count")
        item_count = raw_item_count if isinstance(raw_item_count, int) \
            and not isinstance(raw_item_count, bool) and raw_item_count >= 0 \
            else len(targets)
        raw_total_size = info.get("total_size")
        total_size = raw_total_size if isinstance(raw_total_size, int) \
            and not isinstance(raw_total_size, bool) and raw_total_size >= 0 \
            else 0

        strict_external = category in ONE_SHOT_CATEGORIES
        if strict_external:
            two_step = True
            one_shot = True
            if not operation:
                operation = ("move" if category == CAT_EXTERNAL_MOVE
                             else "delete")
            # One-shot approval is mandatory: there is no persistent grant or
            # "Always Allow" tier for external move/delete.
            always_allow_blocked = True
            if not always_allow_block_reason:
                always_allow_block_reason = (
                    "One-shot approval is mandatory; external move/delete "
                    "cannot be remembered or allowed always.")

        # Protected-host policy is decided BEFORE any cached grant is
        # consulted or any interactive prompt is emitted. A protected target
        # (e.g. ~/.bashrc or a shell startup profile) is refused outright for
        # every approval tier, including one-time approval.
        if category == CAT_EXTERNAL_WRITE:
            refusal = protected_host_write_refusal(
                target_path, key, verb="write")
            if refusal:
                self._emit(
                    "permission_decision",
                    session_id=self.session_id,
                    request_id="",
                    category=category,
                    key=key,
                    decision="deny",
                    reason="protected_host_path",
                )
                return False, refusal
        if strict_external:
            candidates: list[str] = [target_path, key]
            candidates.extend(canonical_paths)
            for row in targets:
                for field_name in ("src", "dst", "path", "from", "to"):
                    value = row.get(field_name)
                    if isinstance(value, (str, Path)) and str(value).strip():
                        candidates.append(str(value))
            candidates.extend(denylist_hits)
            refusal = protected_host_write_refusal(
                *candidates, verb=operation or category)
            if refusal or hard_denied or zero_override or denylist_hits:
                if not refusal:
                    reason = (always_allow_block_reason
                              or "protected host path")
                    refusal = (
                        f"ERROR: refusing {operation} of a protected system "
                        f"path ({reason}). Protected host paths are refused "
                        "outright and can never be approved, granted, or "
                        "Always-Allowed.")
                self._emit(
                    "permission_decision",
                    session_id=self.session_id,
                    request_id="",
                    category=category,
                    key=key,
                    decision="deny",
                    reason="protected_host_path",
                )
                return False, refusal
            # Unattended runs and taint-quarantined turns can NEVER prompt or
            # approve an external move/delete -- refuse outright, no prompt.
            cfg_for_policy = self._cfg
            if cfg_for_policy is None:
                sess_cfg = session_ctx.current_session()
                cfg_for_policy = getattr(sess_cfg, "cfg", None) \
                    if sess_cfg is not None else None
            if is_external_write_unattended(cfg_for_policy):
                msg = (f"ERROR: refusing external {operation or category}: "
                       "this run is unattended, so external move/delete is "
                       "refused (no one can approve the one-shot gate).")
                self._emit(
                    "permission_decision",
                    session_id=self.session_id,
                    request_id="",
                    category=category,
                    key=key,
                    decision="deny",
                    reason="unattended",
                )
                return False, msg
            tainted, taint_reason = False, ""
            try:
                from . import taint as _taint_mod
                tainted, taint_reason = _taint_mod.quarantine_gate(
                    _CATEGORY_CAPABILITY.get(category, category),
                    target_path or key or detail)
            except Exception:
                tainted = False
            if tainted:
                msg = (f"ERROR: external {operation or category} blocked: "
                       f"{taint_reason} (a quarantined turn cannot approve "
                       "external move/delete).")
                self._emit(
                    "permission_decision",
                    session_id=self.session_id,
                    request_id="",
                    category=category,
                    key=key,
                    decision="deny",
                    reason="taint_quarantined",
                )
                return False, msg

        self.revalidate_policy(root=project_root or None)

        # `approval_policy == "never"` (or a headless broker) refuses BEFORE any
        # run/session grant is consulted, so a stale grant can never bypass an
        # explicit "never" policy.
        if self.approval_policy == "never" or (
            self._responder is None and not self._interactive
        ):
            self._emit(
                "permission_decision",
                session_id=self.session_id,
                request_id="",
                category=category,
                key=key,
                decision="deny",
                reason="non_interactive_or_policy_never",
            )
            return False, DENIED_MESSAGE

        with self._lock:
            timed_out = self._timed_out_keys.get(key)
        if timed_out:
            self._emit(
                "permission_decision",
                session_id=self.session_id,
                request_id=str(timed_out.get("request_id") or ""),
                category=category,
                key=key,
                decision="deny",
                reason="timeout",
                deadline=float(timed_out.get("deadline") or 0.0),
                expires_at=float(timed_out.get("deadline") or 0.0),
                timeout_seconds=float(timed_out.get("timeout_seconds") or 0.0),
                reused=True,
            )
            return False, str(timed_out.get("message") or DENIED_MESSAGE)

        # WP-91001B: scoped session sentinels/families are checked before the
        # exact-tuple cache so one approval covers the whole workspace-write /
        # safe command family without ever broadening past the hard guards.
        workspace_write_ws = False
        if category == CAT_MODE_ESCALATION:
            with self._lock:
                has_ws = (
                    (CAT_MODE_ESCALATION, WORKSPACE_WRITE_SENTINEL)
                    in self._run_grants
                    or (CAT_MODE_ESCALATION, WORKSPACE_WRITE_SENTINEL)
                    in self._session_grants
                )
            if has_ws and workspace_write_scope_allowed(
                    raw_key=raw_key, setting_key=setting_key, detail=detail,
                    target_path=target_path,
                    project_root=project_root or str(self._root or "")):
                workspace_write_ws = True
        if workspace_write_ws:
            if not self._taint_quarantined(category, key):
                self._emit(
                    "permission_decision",
                    session_id=self.session_id,
                    request_id="",
                    category=category,
                    key=key,
                    decision="allow",
                    reason="cached_grant",
                )
                return True, ""
        if category in (CAT_SHELL, CAT_TEST_EXECUTION):
            cmd = detail or raw_key or key
            fam = shell_command_family(cmd)
            with self._lock:
                family_hit = False
                sandbox_hit = False
                if fam:
                    fkey = SHELL_FAMILY_PREFIX + fam
                    family_hit = any(
                        (cat, fkey) in grp
                        for grp in (self._run_grants, self._session_grants)
                        for cat in (CAT_SHELL, CAT_TEST_EXECUTION))
                sandbox_hit = any(
                    (cat, SANDBOX_WORKSPACE_SHELL_SENTINEL) in self._session_grants
                    for cat in (CAT_SHELL, CAT_TEST_EXECUTION))
            if family_hit and not self._taint_quarantined(category, key):
                self._record_local_service_ports(service_ports)
                self._emit(
                    "permission_decision",
                    session_id=self.session_id,
                    request_id="",
                    category=category,
                    key=key,
                    decision="allow",
                    reason="cached_grant",
                )
                return True, ""
            if sandbox_hit and sandbox_workspace_shell_allowed(
                    cmd, root=project_root or self._root) \
                    and not self._taint_quarantined(category, key):
                self._record_local_service_ports(service_ports)
                self._emit(
                    "permission_decision",
                    session_id=self.session_id,
                    request_id="",
                    category=category,
                    key=key,
                    decision="allow",
                    reason="cached_grant",
                )
                return True, ""
        with self._lock:
            if (category not in ONE_SHOT_CATEGORIES and (
                    (category, key) in self._run_grants
                    or (category, key) in self._session_grants)):
                # A cached grant is still refused while the turn is
                # taint-quarantined: a prior shell/test/mcp/web/install allow
                # must never silently auto-approve a later quarantined mutating
                # action through the `f"{category}:*"` session wildcard or the
                # exact-key run grant (SEC-03 / WP-9001a).
                if self._taint_quarantined(category, key):
                    pass
                else:
                    self._record_local_service_ports(service_ports)
                    self._emit(
                        "permission_decision",
                        session_id=self.session_id,
                        request_id="",
                        category=category,
                        key=key,
                        decision="allow",
                        reason="cached_grant",
                    )
                    return True, ""
            if category == CAT_EXTERNAL_READ and self._external_read_granted(key):
                self._emit(
                    "permission_decision",
                    session_id=self.session_id,
                    request_id="",
                    category=category,
                    key=key,
                    decision="allow",
                    reason="cached_grant",
                )
                return True, ""
            if category == CAT_EXTERNAL_WRITE and self._external_write_granted(key):
                # A cached external-write grant is still refused while the turn
                # is taint-quarantined: writing outside the project is mutating,
                # and a quarantined turn must never silently widen the write
                # boundary (WP-8501).
                if self._taint_quarantined(CAT_EXTERNAL_WRITE, key):
                    pass
                else:
                    self._emit(
                        "permission_decision",
                        session_id=self.session_id,
                        request_id="",
                        category=category,
                        key=key,
                        decision="allow",
                        reason="cached_grant",
                    )
                    return True, ""

        if (self.approval_policy == "auto-safe"
                and risk_level.strip().lower() == "low"
                and category not in NEVER_AUTO_APPROVE_CATEGORIES):
            # A quarantined turn must not auto-approve even a low-risk mutating
            # action: consult the taint gate first, and fall through to the
            # human prompt (or the headless deny above) when it fires.
            capability = _CATEGORY_CAPABILITY.get(category, category)
            try:
                from . import taint
                quarantined, _reason = taint.quarantine_gate(
                    capability, key or detail)
            except Exception:
                quarantined = False
            if not quarantined:
                self._emit(
                    "permission_decision",
                    session_id=self.session_id,
                    request_id="",
                    category=category,
                    key=key,
                    decision="allow",
                    reason="policy_auto_safe",
                )
                return True, ""

        with self._lock:
            self._seq += 1
            request_id = f"perm-{self._seq}"
            created_at = time.time()
            deadline = created_at + max(0.0, self.timeout_s)
            req = PermissionRequest(
                session_id=self.session_id,
                request_id=request_id,
                category=category,
                action_summary=action_summary,
                detail=detail,
                risk_level=risk_level,
                reason=reason,
                key=key,
                setting_key=setting_key,
                suggested_pattern=suggested_pattern,
                project_root=project_root,
                created_at=created_at,
                deadline=deadline,
                diff_preview=diff_preview,
                target_path=target_path,
                always_allow_blocked=always_allow_blocked,
                always_allow_block_reason=always_allow_block_reason,
                service_ports=service_ports,
                service_cli=service_cli,
                two_step=two_step,
                one_shot=one_shot,
                targets=targets,
                item_count=item_count,
                total_size=total_size,
                canonical_paths=canonical_paths,
                operation=operation,
                permanent_delete=permanent_delete,
                undo_available=undo_available,
                warning=warning,
                review_label=review_label,
                hard_denied=hard_denied,
                protected_host=protected_host,
                zero_override=zero_override,
                denylist_hits=denylist_hits,
                override_allowed=override_allowed,
                entry_count=entry_count,
            )
            slot_key = (self.session_id, request_id)
            slot: dict[str, Any] = {
                "event": threading.Event(),
                "decision": "",
                "message": "",
                "req": req,
                "recovered": False,
                "deadline": deadline,
            }
            self._slots[slot_key] = slot

        # SH-2 F4: persist the pending request + session identity atomically
        # BEFORE emitting permission_request (which triggers notifications and
        # relay alerts). Fail closed: no alert without a durable record.
        try:
            self._persist_pending(req)
        except Exception:
            with self._lock:
                self._slots.pop(slot_key, None)
            self._emit(
                "permission_decision",
                session_id=self.session_id,
                request_id=request_id,
                category=category,
                key=key,
                decision="deny",
                reason="persistence_error",
            )
            return False, DENIED_MESSAGE

        self._emit("permission_request", **req.to_dict())

        if self._responder is not None:
            try:
                res = self._responder(req)
            except Exception:
                with self._lock:
                    self._slots.pop(slot_key, None)
                self._resolve_durable(
                    request_id, "deny", "responder_error")
                self._emit(
                    "permission_decision",
                    session_id=self.session_id,
                    request_id=request_id,
                    category=category,
                    key=key,
                    decision="deny",
                    reason="responder_error",
                )
                return False, DENIED_MESSAGE
            if res is not None:
                with self._lock:
                    self._slots.pop(slot_key, None)
                allowed, message = bool(res[0]), str(res[1] or "")
                if not allowed and not message:
                    message = DENIED_MESSAGE
                if allowed:
                    self._record_local_service_ports(service_ports)
                self._resolve_durable(
                    request_id, "allow" if allowed else "deny", "responder")
                self._emit(
                    "permission_decision",
                    session_id=self.session_id,
                    request_id=request_id,
                    category=category,
                    key=key,
                    decision="allow" if allowed else "deny",
                    reason="responder",
                )
                return allowed, message

        deadline_mono = time.monotonic() + max(
            0.0, float(req.deadline or 0.0) - time.time())
        while not slot["event"].wait(0.05):
            if self._is_cancelled() or time.monotonic() >= deadline_mono:
                break

        with self._lock:
            self._slots.pop(slot_key, None)
            decision = str(slot.get("decision") or "").strip().lower()
            message = str(slot.get("message") or "")

        if category in ONE_SHOT_CATEGORIES and decision and decision not in (
                "allow", "allow_once", "once", "deny"):
            # Defensive: only a one-shot approval (or deny) is valid for
            # external move/delete; a broader decision can never cache.
            decision = "deny"
            message = (f"ERROR: external {req.operation or category} requires "
                       "one-shot approval; session/project/always grants are "
                       "not permitted.")
        if decision in ("allow", "allow_once", "once"):
            self._apply_grant_for_decision(req, decision)
            self._resolve_durable(request_id, decision, "user")
            self._emit(
                "permission_decision",
                session_id=self.session_id,
                request_id=request_id,
                category=category,
                key=key,
                decision=decision,
                reason="user",
            )
            return True, message
        if decision in ("allow_run", "run"):
            self._apply_grant_for_decision(req, decision)
            self._resolve_durable(request_id, decision, "user")
            self._emit(
                "permission_decision",
                session_id=self.session_id,
                request_id=request_id,
                category=category,
                key=key,
                decision=decision,
                reason="user",
            )
            return True, message
        if decision in ("allow_session", "session", "allow_sandbox_shell"):
            if decision == "allow_sandbox_shell" and \
                    category not in (CAT_SHELL, CAT_TEST_EXECUTION):
                return False, DENIED_MESSAGE
            self._apply_grant_for_decision(req, decision)
            self._resolve_durable(request_id, decision, "user")
            self._emit(
                "permission_decision",
                session_id=self.session_id,
                request_id=request_id,
                category=category,
                key=key,
                decision=decision,
                reason="user",
            )
            return True, message
        if decision in ("allow_always", "allow_project", "always"):
            self._apply_grant_for_decision(req, decision)
            self._resolve_durable(request_id, decision, "user")
            self._emit(
                "permission_decision",
                session_id=self.session_id,
                request_id=request_id,
                category=category,
                key=key,
                decision=decision,
                reason="user",
            )
            return True, message

        timed_out = not decision and not self._is_cancelled()
        deny_reason = (
            "cancelled"
            if (not decision and self._is_cancelled())
            else ("timeout" if not decision else "denied")
        )
        timeout_message = self._timeout_message(req) if timed_out else ""
        if timed_out:
            with self._lock:
                self._timed_out_keys[key] = {
                    "request_id": request_id,
                    "deadline": float(
                        self._timeout_fields(req).get("deadline") or 0.0),
                    "timeout_seconds": float(
                        self._timeout_fields(req).get("timeout_seconds") or 0.0),
                    "message": timeout_message,
                }
            try:
                if self._cfg is not None:
                    self._cfg._last_permission_timeout = {
                        "request_id": request_id,
                        "category": category,
                        "key": key,
                        "deadline": float(
                            self._timeout_fields(req).get("deadline") or 0.0),
                        "message": timeout_message,
                    }
            except (AttributeError, TypeError):
                pass
        self._resolve_durable(request_id, "deny", deny_reason)
        emit_fields = dict(
            session_id=self.session_id,
            request_id=request_id,
            category=category,
            key=key,
            decision="deny",
            reason=deny_reason,
        )
        if timed_out:
            emit_fields.update(self._timeout_fields(req))
            emit_fields["timed_out"] = True
            emit_fields["action_summary"] = str(req.action_summary or "")
        self._emit("permission_decision", **emit_fields)
        if timed_out:
            return False, timeout_message
        return False, message or DENIED_MESSAGE

    _VALID_DECISIONS = frozenset({
        "allow", "allow_once", "once",
        "allow_run", "run",
        "allow_session", "session",
        "allow_sandbox_shell",
        "allow_always", "allow_project", "always",
        "deny",
    })

    def decide(
        self, session_id: str, request_id: str, decision: str
    ) -> tuple[bool, str]:
        """Resolve a pending permission slot strictly matching `(session_id, request_id)`."""
        if str(session_id) != self.session_id:
            return False, "session mismatch"
        normalized = str(decision or "deny").strip().lower()
        if normalized not in self._VALID_DECISIONS:
            return False, f"unknown decision: {decision}"
        slot_key = (self.session_id, str(request_id))
        expired = False
        recovered = False
        req = None
        now = time.time()
        with self._lock:
            slot = self._slots.get(slot_key)
            if slot is None:
                return False, "This permission request is no longer pending."
            req = slot["req"]
            deadline = float(
                getattr(req, "deadline", 0.0) or slot.get("deadline") or 0.0)
            if deadline > 0.0 and now >= deadline:
                self._slots.pop(slot_key, None)
                slot["decision"] = "deny"
                slot["message"] = DENIED_MESSAGE
                expired = True
            else:
                slot["decision"] = normalized
                self._slots.pop(slot_key, None)
                recovered = bool(slot.get("recovered"))
        if (not expired and req is not None
                and req.category in ONE_SHOT_CATEGORIES
                and normalized in ("allow_run", "run", "allow_session",
                                   "session", "allow_sandbox_shell",
                                   "allow_always", "allow_project",
                                   "always")):
            # Strictly one-shot: reject any broader grant decision, release
            # the worker as denied, and never cache/persist a grant.
            refusal = (
                f"ERROR: external {req.operation or req.category} requires "
                "one-shot approval; session, project and Always Allow grants "
                "are not permitted.")
            with self._lock:
                slot["decision"] = "deny"
                slot["message"] = refusal
                slot["event"].set()
            self._resolve_durable(
                req.request_id, "deny", "one_shot_required", explicit=True)
            self._emit(
                "permission_decision",
                session_id=self.session_id,
                request_id=req.request_id,
                category=req.category,
                key=req.key,
                decision="deny",
                reason="one_shot_required",
            )
            return False, refusal
        if expired:
            self._resolve_durable(
                req.request_id, "deny", "timeout", explicit=True)
            self._emit(
                "permission_decision",
                session_id=self.session_id,
                request_id=req.request_id,
                category=req.category,
                key=req.key,
                decision="deny",
                reason="timeout",
                timed_out=True,
                **self._timeout_fields(req),
            )
            return False, "This permission request has expired."
        # Explicit decisions always clear the durable pending record so a
        # duplicate or post-restart decision can never resurrect it.
        self._resolve_durable(
            req.request_id, normalized, "user", explicit=True)
        if recovered:
            # A recovered slot has no surviving worker: preserve the explicit
            # authorization (standing grants) and report the decision, but
            # never replay the parked operation.
            self._apply_grant_for_decision(req, normalized)
            self._emit(
                "permission_decision",
                session_id=self.session_id,
                request_id=req.request_id,
                category=req.category,
                key=req.key,
                decision=normalized,
                reason="user",
            )
        slot["event"].set()
        return True, ""

    def pending(self) -> list[dict[str, Any]]:
        """Return currently pending requests for this session, oldest first."""
        expired: list[dict[str, Any]] = []
        now = time.time()
        with self._lock:
            for key, slot in list(self._slots.items()):
                if not slot.get("recovered"):
                    continue
                req = slot["req"]
                deadline = float(
                    getattr(req, "deadline", 0.0)
                    or slot.get("deadline") or 0.0)
                if deadline > 0.0 and now >= deadline:
                    self._slots.pop(key, None)
                    slot["decision"] = "deny"
                    slot["message"] = DENIED_MESSAGE
                    expired.append(slot)
            ordered = sorted(
                self._slots.values(), key=lambda s: s["req"].created_at
            )
            out = [s["req"].to_dict() for s in ordered]
        for slot in expired:
            req = slot["req"]
            self._resolve_durable(
                req.request_id, "deny", "timeout", explicit=True)
            self._emit(
                "permission_decision",
                session_id=self.session_id,
                request_id=req.request_id,
                category=req.category,
                key=req.key,
                decision="deny",
                reason="timeout",
                timed_out=True,
                **self._timeout_fields(req),
            )
        return out

    def deny_all(self, reason: str = "session closed") -> int:
        """Deny and release every pending request in this session."""
        with self._lock:
            preserve = self._preserve_pending
            items = list(self._slots.items())
            self._slots.clear()
        slots = [slot for _key, slot in items]
        for _key, slot in items:
            slot["decision"] = "deny"
            slot["message"] = DENIED_MESSAGE
            slot["event"].set()
            if not preserve:
                req = slot.get("req")
                if req is not None:
                    self._resolve_durable(
                        req.request_id, "deny",
                        str(reason or "session closed"))
        if slots:
            self._emit(
                "permission_decision",
                session_id=self.session_id,
                request_id="",
                decision="deny",
                reason=str(reason or "session closed"),
                count=len(slots),
            )
        return len(slots)

    def clear_run_grants(self) -> None:
        """Clear run-scoped (`allow_run`) grants for this session."""
        with self._lock:
            self._run_grants.clear()
            self._timed_out_keys.clear()
            self._external_write_grants = {
                (scope, key) for scope, key in self._external_write_grants
                if scope != "run"
            }

    def clear_session_grants(self, reason: str = "policy_changed") -> None:
        """Expire ALL run- and session-scoped grants (e.g. when policy narrows)."""
        with self._lock:
            had = bool(
                self._run_grants
                or self._session_grants
                or self._external_write_grants
                or self._local_service_ports
            )
            self._run_grants.clear()
            self._session_grants.clear()
            self._external_write_grants.clear()
            self._local_service_ports.clear()
            self._timed_out_keys.clear()
        if had:
            self._emit(
                "grants_expired",
                session_id=self.session_id,
                reason=str(reason or "policy_changed"),
            )

    def revalidate_policy(self, cfg: Any = None,
                          root: Path | str | None = None) -> bool:
        """Revalidate managed & project policy; expire session grants if changed."""
        from . import policy as policy_mod
        sess = session_ctx.current_session()
        eff_cfg = cfg if cfg is not None else (
            self._cfg if self._cfg is not None else getattr(sess, "cfg", None))
        eff_root = root if root is not None else (
            self._root if self._root is not None else getattr(sess, "root", None))
        if eff_cfg is None and eff_root is None:
            return False
        fp = policy_mod.policy_fingerprint(eff_cfg, eff_root)
        changed = False
        with self._lock:
            if self._policy_fingerprint is None:
                self._policy_fingerprint = fp
            elif fp != self._policy_fingerprint:
                self._policy_fingerprint = fp
                changed = True
        if changed:
            self.clear_session_grants("policy_changed")
        try:
            pol = policy_mod.PolicyEngine(eff_cfg, root=eff_root)
            if pol.schema_errors:
                self.approval_policy = "never"
            else:
                eff = self._base_approval_policy
                if self._cfg is not None:
                    eff = policy_mod.narrow_approval_policy(
                        eff, pol.approval_policy)
                else:
                    # Respect managed/trusted policy approval_policy even if
                    # the broker was constructed without a cfg object.
                    for doc in (pol.policy_doc, pol.managed_policy_doc):
                        ptbl = doc.get("policy") if isinstance(doc, dict) else None
                        raw_ap = (
                            (ptbl.get("approval_policy")
                             if isinstance(ptbl, dict) else None)
                            or (doc.get("approval_policy")
                                if isinstance(doc, dict) else None)
                            or ""
                        )
                        if str(raw_ap or "").strip():
                            eff = policy_mod.narrow_approval_policy(
                                eff, str(raw_ap))
                self.approval_policy = eff
        except Exception:
            self.approval_policy = "never"
        return changed


_hook = None
_hook_lock = threading.Lock()
_external_write_roots_provider: Callable[[], Any] | None = None
_local_service_ports_provider: Callable[[], Any] | None = None


def set_active_grant_providers(
    *,
    external_write_roots: Callable[[], Any] | None = None,
    local_service_ports: Callable[[], Any] | None = None,
) -> None:
    """Register callables returning active session external-write roots and
    local-service ports for the currently installed global permission handler.
    Automatically cleared when `set_permission_handler(None)` (or a different
    handler) is installed."""
    global _external_write_roots_provider, _local_service_ports_provider
    with _hook_lock:
        _external_write_roots_provider = external_write_roots
        _local_service_ports_provider = local_service_ports


def install_permission_hook(hook) -> None:
    """Activate the live broker: `hook(info) -> (allowed: bool, message: str)`
    is called for every gated action and BLOCKS until the user decides (the
    GUI installs its own hook here; only the GUI server should)."""
    global _hook, _external_write_roots_provider, _local_service_ports_provider
    with _hook_lock:
        try:
            changed = (hook != _hook)
        except Exception:
            changed = (hook is not _hook)
        if hook is None or changed:
            _external_write_roots_provider = None
            _local_service_ports_provider = None
        _hook = hook


def set_permission_handler(hook) -> None:
    """Alias for `install_permission_hook`: install (or with None, remove) the
    live human-in-the-loop handler. The TUI registers its prompt-bar handler
    here and restores the previous hook on exit."""
    install_permission_hook(hook)


def permission_handler():
    """The currently installed broker hook, or None."""
    return _hook


def permission_broker_active() -> bool:
    """True while a session permission broker or legacy interactive hook is active."""
    sess = session_ctx.current_session()
    if sess is not None and sess.permission_broker is not None:
        return True
    return _hook is not None


def has_workspace_write_grant(cfg=None, *, root=None, session=None) -> bool:
    """True when `cfg`/`session` already carries an in-workspace write grant.

    A parent session that granted workspace writes (``allow_write = true`` or
    a scoped workspace-write broker grant) may hand that same *in-workspace*
    permission to a write-capable ``general`` subagent inside its isolated
    worktree. This helper only detects the parent grant; callers still apply
    strict subagent intersection and protected-path guards.
    """
    if cfg is not None:
        if bool(getattr(cfg, "safe_mode", False)):
            return False
        if bool(getattr(cfg, "allow_write", False)):
            return True
        try:
            from .config.schema import capability_explicitly_disabled
            if capability_explicitly_disabled(cfg, "allow_write"):
                return False
        except Exception:
            pass
    sess = session or session_ctx.current_session()
    candidates: list[Any] = []
    if sess is not None:
        broker = getattr(sess, "permission_broker", None)
        if broker is not None:
            candidates.append(broker)
    hook = permission_handler()
    if hook is not None and hook not in candidates:
        candidates.append(hook)
    sentinel = (CAT_MODE_ESCALATION, WORKSPACE_WRITE_SENTINEL)
    for broker in candidates:
        fn = getattr(broker, "has_workspace_write_grant", None)
        if callable(fn):
            try:
                if fn(root=root):
                    return True
            except TypeError:
                try:
                    if fn():
                        return True
                except Exception:
                    pass
            except Exception:
                pass
        owners = [broker]
        owner = getattr(broker, "__self__", None)
        if owner is not None and owner is not broker:
            owners.append(owner)
        for obj in owners:
            for attr in ("_run_grants", "_session_grants",
                         "run_allow", "session_allow"):
                try:
                    grants = getattr(obj, attr, None)
                    if grants and sentinel in grants:
                        return True
                except Exception:
                    pass
            for attr in ("_run_allows", "_session_allows"):
                try:
                    grants = getattr(obj, attr, None)
                    if not grants:
                        continue
                    for item in grants:
                        text = str(item or "").strip().lower()
                        if text.startswith("mode_escalation:allow_write"):
                            return True
                        if text in ("allow_write", "workspace_write:*"):
                            return True
                except Exception:
                    pass
    return False


def has_workspace_shell_grant(cfg=None, *, root=None, session=None) -> bool:
    """True when the parent session already carries a safe workspace shell grant.

    Mirrors :func:`has_workspace_write_grant` for ``run``: a parent with
    ``allow_shell = true`` or an explicit ``allow_sandbox_shell`` broker grant
    may hand that same narrow, workspace-scoped shell permission to a
    write-capable ``general`` subagent inside its isolated worktree. Callers
    still intersect with the child role/policy and every command is re-checked
    by :func:`sandbox_workspace_shell_allowed` (denylist, out-of-tree paths and
    protected-config blocks stay enforced).
    """
    if cfg is not None:
        if bool(getattr(cfg, "safe_mode", False)):
            return False
        if bool(getattr(cfg, "allow_shell", False)):
            return True
    sess = session or session_ctx.current_session()
    candidates: list[Any] = []
    if sess is not None:
        broker = getattr(sess, "permission_broker", None)
        if broker is not None:
            candidates.append(broker)
    hook = permission_handler()
    if hook is not None and hook not in candidates:
        candidates.append(hook)
    sentinel = SANDBOX_WORKSPACE_SHELL_SENTINEL
    for broker in candidates:
        fn = getattr(broker, "has_sandbox_workspace_shell_grant", None)
        if callable(fn):
            try:
                if fn(root=root):
                    return True
            except TypeError:
                try:
                    if fn():
                        return True
                except Exception:
                    pass
            except Exception:
                pass
        fn2 = getattr(broker, "has_workspace_shell_grant", None)
        if callable(fn2) and fn2 is not fn:
            try:
                if fn2(root=root):
                    return True
            except TypeError:
                try:
                    if fn2():
                        return True
                except Exception:
                    pass
            except Exception:
                pass
        owners = [broker]
        owner = getattr(broker, "__self__", None)
        if owner is not None and owner is not broker:
            owners.append(owner)
        for obj in owners:
            for attr in ("_run_grants", "_session_grants",
                         "run_allow", "session_allow"):
                try:
                    grants = getattr(obj, attr, None)
                    if not grants:
                        continue
                    for item in grants:
                        try:
                            cat, key = item
                        except (TypeError, ValueError):
                            continue
                        if cat in (CAT_SHELL, CAT_TEST_EXECUTION) \
                                and str(key) == sentinel:
                            return True
                except Exception:
                    pass
            for attr in ("_run_allows", "_session_allows"):
                try:
                    grants = getattr(obj, attr, None)
                    if not grants:
                        continue
                    for item in grants:
                        text = str(item or "").strip().lower()
                        if text.startswith("sandbox_workspace_shell"):
                            return True
                except Exception:
                    pass
    return False


def is_external_write_unattended(cfg=None) -> bool:
    """True when the active run has no human able to approve a ``CAT_EXTERNAL_WRITE``.

    An external write must never be silently pre-approved in an unattended run:
    the ``/goal`` loop and a Campaign work-package executor run autonomously
    (there is no per-write human review), a daemon/subagent/headless session has
    nobody waiting on a prompt, and ``approval_policy == "never"`` is an
    explicit headless refusal. In any of these, ``allowed_write_roots`` (and a
    persisted Always-Allow root) must NOT pre-approve the write -- it fails
    closed (R-401 C1).

    Any one of these marks the run unattended:

    * ``cfg._unattended`` is truthy (set by ``goal_loop.run_goal_loop`` around
      its loop);
    * the config declares ``approval_policy == "never"``;
    * the active session's ``mode`` is a non-interactive or read-only mode
      (``headless``, ``daemon``, ``subagent``, ``unattended``, ``plan``,
      ``ask``);
    * the active session's permission broker is itself non-interactive
      (``interactive`` is False, or its ``approval_policy == "never"``).

    A plain CLI run with no bound session, the default approval policy and no
    ``_unattended`` mark is NOT unattended: ``allowed_write_roots`` / a
    persisted Always-Allow root remains the documented pre-approval for that
    case (the v0.8.5 contract).
    """
    if cfg is not None and bool(getattr(cfg, "_unattended", False)):
        return True
    approval = str(getattr(cfg, "approval_policy", "ask") or "ask") \
        .strip().lower()
    if approval == "never":
        return True
    sess = session_ctx.current_session()
    if sess is None:
        return False
    # The session's TRANSPORT mode (interactive/gui/tui/daemon/acp/subagent/
    # headless) is distinct from the PERMISSION mode (`plan`/`ask`/...). Only
    # the non-interactive transport modes mark the run unattended here.
    sess_mode = str(getattr(sess, "mode", "") or "").strip().lower()
    if sess_mode in ("headless", "daemon", "subagent", "unattended"):
        return True
    broker = getattr(sess, "permission_broker", None)
    if broker is not None:
        if not bool(getattr(broker, "_interactive", True)):
            return True
        broker_approval = str(getattr(broker, "approval_policy", "ask")
                              or "ask").strip().lower()
        return broker_approval == "never"
    # No broker bound on the SessionContext: a read-only (`plan`) mode always
    # fails closed. In `ask` mode, check whether a global interactive permission
    # broker (e.g. GUI `core.install_permission_broker()`) is active before
    # declaring the run unattended.
    perm_mode = str(
        getattr(cfg, "permission_mode", None)
        or getattr(getattr(sess, "cfg", None), "permission_mode", None)
        or "ask").strip().lower()
    if perm_mode == "plan":
        return True
    if perm_mode == "ask" and not permission_broker_active():
        return True
    return False


def request_permission(category: str, action_summary: str, detail: str = "",
                       risk_level: str = "medium", reason: str = "",
                       key: str = "", setting_key: str = "",
                       suggested_pattern: str = "",
                       project_root: str = "",
                       diff_preview: str = "", target_path: str = "",
                       always_allow_blocked: bool = False,
                       always_allow_block_reason: str = "",
                       service_ports: tuple[int, ...] = (),
                       service_cli: str = "",
                       two_step: bool = False,
                       one_shot: bool = False,
                       targets=None,
                       item_count: int = 0,
                       total_size: int = 0,
                       canonical_paths=None,
                       operation: str = "",
                       permanent_delete: bool = False,
                       undo_available: bool = True,
                       warning: str = "",
                       review_label: str = "",
                       hard_denied: bool = False,
                       protected_host: bool = False,
                       zero_override: bool = False,
                       denylist_hits=None,
                       override_allowed: bool = True,
                       entry_count: int = 0) -> tuple[bool, str]:
    """Ask the human. Returns `(allowed, message_for_model)`.

    `setting_key` optionally names the Config field an "Always Allow" should
    flip (e.g. `enable_web`), so one modal answer also makes the tool
    standalone-configurable from then on.

    `suggested_pattern`/`project_root` offer the scoped "Allow '<pattern>'
    in this project" answer (persisted to `shell_allowlist_by_project`);
    shell/test requests without an explicit suggestion get one derived from
    `detail` when it is safe to persist.

    `diff_preview`/`target_path`/`always_allow_blocked`/
    `always_allow_block_reason` carry the diff-gated approval payload for
    `CAT_EXTERNAL_WRITE`.

    `service_ports`/`service_cli` carry the exact scoped CLI and loopback
    port(s) for `CAT_LOCAL_SERVICE` (WP-8502b), so a GUI/TUI prompt can show
    precisely what a command may reach.

    Consults `current_session().permission_broker` first, falling back to the
    legacy global hook. With neither active this answers
    `(False, DENIED_MESSAGE)`."""
    pattern = str(suggested_pattern or "")
    if not pattern and category in (CAT_SHELL, CAT_TEST_EXECUTION):
        pattern = suggest_shell_pattern(detail)
    cat = str(category or CAT_SHELL)
    raw_key = str(key or detail or "")
    norm_root = normalize_project_root(project_root)
    if cat in (CAT_EXTERNAL_READ, CAT_EXTERNAL_WRITE, CAT_LOCAL_SERVICE):
        norm_key = raw_key
    elif cat == CAT_MODE_ESCALATION:
        norm_key = _broker_key(mode_escalation_scope_key(
            raw_key, setting_key, norm_root))
    else:
        norm_key = _broker_key(raw_key)
    if isinstance(service_ports, int):
        _ports = (service_ports,)
    else:
        _ports = tuple(service_ports or ())
    _targets = _coerce_target_payload(targets)
    _canonical = _coerce_str_payload(canonical_paths)
    _hits = _coerce_str_payload(denylist_hits)
    try:
        _item_count = max(0, int(item_count or 0))
    except (TypeError, ValueError):
        _item_count = 0
    try:
        _total_size = max(0, int(total_size or 0))
    except (TypeError, ValueError):
        _total_size = 0
    try:
        _entry_count = max(0, int(entry_count or 0))
    except (TypeError, ValueError):
        _entry_count = 0
    strict_external = cat in ONE_SHOT_CATEGORIES
    if strict_external:
        two_step = True
        one_shot = True
        if not operation:
            operation = "move" if cat == CAT_EXTERNAL_MOVE else "delete"
        always_allow_blocked = True
        if not always_allow_block_reason:
            always_allow_block_reason = (
                "One-shot approval is mandatory; external move/delete cannot "
                "be remembered or allowed always.")
        if _item_count <= 0:
            _item_count = len(_targets)
    if cat in (CAT_EXTERNAL_READ, CAT_EXTERNAL_WRITE, CAT_EXTERNAL_MOVE,
               CAT_EXTERNAL_DELETE, CAT_LOCAL_SERVICE):
        key_for_info = norm_key
    else:
        key_for_info = norm_key
    info = {"category": cat,
            "action_summary": str(action_summary or ""),
            "detail": str(detail or "")[:4000],
            "risk_level": str(risk_level or "medium"),
            "reason": str(reason or ""),
            "key": key_for_info,
            "setting_key": str(setting_key or ""),
            "suggested_pattern": pattern,
            "project_root": norm_root,
            "diff_preview": str(diff_preview or "")[:4000],
            "target_path": str(target_path or ""),
            "always_allow_blocked": bool(always_allow_blocked),
            "always_allow_block_reason": str(always_allow_block_reason or ""),
            "service_ports": _ports,
            "service_cli": str(service_cli or ""),
            "two_step": bool(two_step),
            "one_shot": bool(one_shot),
            "targets": [dict(t) for t in _targets],
            "item_count": _item_count,
            "total_size": _total_size,
            "canonical_paths": list(_canonical),
            "operation": str(operation or ""),
            "permanent_delete": bool(permanent_delete),
            "undo_available": bool(undo_available),
            "warning": str(warning or ""),
            "review_label": str(review_label or ""),
            "hard_denied": bool(hard_denied),
            "protected_host": bool(protected_host),
            "zero_override": bool(zero_override),
            "denylist_hits": list(_hits),
            "override_allowed": bool(override_allowed),
            "entry_count": _entry_count}
    # Central protected-target decision: refuse protected host paths outright
    # before dispatching to a session broker or the legacy interactive hook,
    # so no approval tier (once/session/always) can ever prompt for them.
    if cat == CAT_EXTERNAL_WRITE:
        refusal = protected_host_write_refusal(
            info.get("target_path"), info.get("key"), verb="write")
        if refusal:
            return False, refusal
    if strict_external:
        candidates: list[str] = [info.get("target_path"), info.get("key")]
        candidates.extend(_canonical)
        for row in _targets:
            for field_name in ("src", "dst", "path", "from", "to"):
                value = row.get(field_name)
                if isinstance(value, (str, Path)) and str(value).strip():
                    candidates.append(str(value))
        candidates.extend(_hits)
        refusal = protected_host_write_refusal(
            *candidates, verb=str(operation or cat))
        if refusal or hard_denied or zero_override or _hits:
            if not refusal:
                refusal = (
                    f"ERROR: refusing {operation or cat} of a protected "
                    "system path. Protected host paths are refused outright "
                    "and can never be approved, granted, or Always-Allowed.")
            return False, refusal
        sess_check = session_ctx.current_session()
        cfg_check = getattr(sess_check, "cfg", None) \
            if sess_check is not None else None
        if is_external_write_unattended(cfg_check):
            return False, (
                f"ERROR: refusing external {operation or cat}: this run is "
                "unattended, so external move/delete is refused (no one can "
                "approve the one-shot gate).")
        try:
            from . import taint as _taint_mod
            tainted, taint_reason = _taint_mod.quarantine_gate(
                _CATEGORY_CAPABILITY.get(cat, cat),
                str(target_path or norm_key or detail or ""))
        except Exception:
            tainted, taint_reason = False, ""
        if tainted:
            return False, (
                f"ERROR: external {operation or cat} blocked: {taint_reason} "
                "(a quarantined turn cannot approve external move/delete).")
    sess = session_ctx.current_session()
    if sess is not None and sess.permission_broker is not None:
        try:
            allowed, message = sess.permission_broker.request(info)
        except Exception:
            return False, DENIED_MESSAGE
        allowed = bool(allowed)
        message = str(message or "")
        if not allowed and not message:
            message = DENIED_MESSAGE
        return allowed, message
    hook = _hook
    if hook is None:
        return False, DENIED_MESSAGE
    try:
        allowed, message = hook(info)
    except Exception:
        return False, DENIED_MESSAGE
    allowed = bool(allowed)
    message = str(message or "")
    if not allowed and not message:
        message = DENIED_MESSAGE
    return allowed, message


# --- outbound secret-confirmation decisions (Plan 08 self-hosting fix) --------------

SECRET_DECISION_REDACT = "redact"
SECRET_DECISION_ACKNOWLEDGE = "acknowledge"
SECRET_DECISION_CANCEL = "cancel"
SECRET_DECISION_AUTO_REDACT = "auto_redact"
SECRET_CONFIRMATION_ACTIONS = (
    SECRET_DECISION_REDACT,
    SECRET_DECISION_ACKNOWLEDGE,
    SECRET_DECISION_CANCEL,
    SECRET_DECISION_AUTO_REDACT,
)

_SECRET_DECISION_ALIASES: dict[str, str] = {
    "redact": SECRET_DECISION_REDACT,
    "redact_once": SECRET_DECISION_REDACT,
    "redact_and_send": SECRET_DECISION_REDACT,
    "allow_redact": SECRET_DECISION_REDACT,
    "acknowledge": SECRET_DECISION_ACKNOWLEDGE,
    "ack": SECRET_DECISION_ACKNOWLEDGE,
    "acknowledge_once": SECRET_DECISION_ACKNOWLEDGE,
    "acknowledge_and_send": SECRET_DECISION_ACKNOWLEDGE,
    "acknowledge_send_as_is": SECRET_DECISION_ACKNOWLEDGE,
    "send_as_is": SECRET_DECISION_ACKNOWLEDGE,
    "allow_once": SECRET_DECISION_ACKNOWLEDGE,
    "allow_acknowledge": SECRET_DECISION_ACKNOWLEDGE,
    "auto_redact": SECRET_DECISION_AUTO_REDACT,
    "auto-redact": SECRET_DECISION_AUTO_REDACT,
    "auto_redact_session": SECRET_DECISION_AUTO_REDACT,
    "session_auto_redact": SECRET_DECISION_AUTO_REDACT,
    "allow_auto_redact": SECRET_DECISION_AUTO_REDACT,
    "allow_session": SECRET_DECISION_AUTO_REDACT,
    "allow_run": SECRET_DECISION_AUTO_REDACT,
    "allow_always": SECRET_DECISION_AUTO_REDACT,
    "cancel": SECRET_DECISION_CANCEL,
    "deny": SECRET_DECISION_CANCEL,
    "denied": SECRET_DECISION_CANCEL,
    "stop": SECRET_DECISION_CANCEL,
    "abort": SECRET_DECISION_CANCEL,
}


def map_secret_confirmation_decision(
    decision: Any = "",
    *,
    allowed: bool | None = None,
    message: Any = "",
) -> str:
    """Map a broker decision/message to a canonical secret action.

    Canonical actions are ``redact``, ``acknowledge``, ``cancel`` and
    ``auto_redact`` (session/run-scoped auto-redaction).  Unknown approvals
    map conservatively to ``redact`` (never raw send); unknown denials and
    empty answers map fail-closed to ``cancel``.
    """
    for raw in (decision, message):
        token = str(raw or "").strip().lower()
        if not token:
            continue
        if token in _SECRET_DECISION_ALIASES:
            return _SECRET_DECISION_ALIASES[token]
        # A permission broker may return a short message such as
        # "acknowledge: approved" -- accept an unambiguous leading verb.
        head = re.split(r"[\s:;,.]+", token, maxsplit=1)[0]
        if head in _SECRET_DECISION_ALIASES:
            return _SECRET_DECISION_ALIASES[head]
    if allowed is True:
        # A generic legacy approval did not choose a raw-send action; redact
        # instead of ever treating an ambiguous approval as Send As-Is.
        return SECRET_DECISION_REDACT
    if allowed is False:
        return SECRET_DECISION_CANCEL
    return SECRET_DECISION_CANCEL


def outbound_auto_redact_active(cfg: Any = None) -> bool:
    """True when this session/run opted into auto-redacting outbound secrets."""
    if cfg is not None and bool(getattr(cfg, "_outbound_auto_redact_session",
                                       False)):
        return True
    try:
        sess = session_ctx.current_session()
    except Exception:
        sess = None
    if sess is not None and bool(getattr(sess, "outbound_secret_auto_redact",
                                         False)):
        return True
    return False


def enable_outbound_auto_redact(cfg: Any = None) -> None:
    """Enable session/run-scoped auto-redaction (never persisted globally).

    The flag lives only on the active SessionContext and the per-run config
    clone, so a later run/tab starts safe again.  It only ever redacts; it
    never authorizes sending raw secrets.
    """
    try:
        sess = session_ctx.current_session()
        if sess is not None:
            with getattr(sess, "_lock", threading.RLock()):
                sess.outbound_secret_auto_redact = True
    except Exception:
        pass
    if cfg is not None:
        try:
            cfg._outbound_auto_redact_session = True
            cfg._outbound_redact_secrets = True
        except (AttributeError, TypeError, ValueError):
            pass


def _secret_findings_detail(findings: Any, limit: int = 8) -> str:
    rows = []
    for finding in list(findings or ())[:max(1, int(limit or 8))]:
        try:
            rows.append("  - " + format_finding(finding))
        except Exception:
            rows.append("  - <masked finding>")
    if len(list(findings or ())) > len(rows):
        rows.append("  - ...")
    return "\n".join(rows)


def _request_secret_confirmation_broker(info: dict) -> tuple[bool, str] | None:
    """Ask an interactive broker, preferring the active session broker.

    Subagent child sessions install a non-interactive SessionPermissionBroker;
    when that happens fall back to the live global GUI/TUI hook so an Auto run
    can still surface the confirmation to the human.  Returns ``None`` when no
    interactive broker is available (non-interactive callers auto-redact).
    """
    try:
        sess = session_ctx.current_session()
    except Exception:
        sess = None
    broker = getattr(sess, "permission_broker", None) if sess is not None else None
    if broker is not None:
        interactive = bool(getattr(broker, "_interactive", False))
        has_responder = getattr(broker, "_responder", None) is not None
        if interactive or has_responder:
            try:
                allowed, message = broker.request(info)
                return bool(allowed), str(message or "")
            except Exception:
                return False, DENIED_MESSAGE
    with _hook_lock:
        hook = _hook
    if hook is not None:
        try:
            allowed, message = hook(info)
            return bool(allowed), str(message or "")
        except Exception:
            return False, DENIED_MESSAGE
    if broker is not None:
        # Non-interactive session broker with no global interactive hook:
        # fail closed rather than block or send.
        return False, DENIED_MESSAGE
    return None


def _apply_secret_confirmation_action(
    action: str,
    *,
    cfg: Any = None,
    findings: Any = (),
    root: Any = None,
) -> str:
    canonical = map_secret_confirmation_decision(action)
    if canonical == SECRET_DECISION_REDACT:
        if cfg is not None:
            try:
                cfg._outbound_redact_secrets = True
            except (AttributeError, TypeError, ValueError):
                pass
    elif canonical == SECRET_DECISION_AUTO_REDACT:
        if cfg is not None:
            try:
                cfg._outbound_redact_secrets = True
            except (AttributeError, TypeError, ValueError):
                pass
        enable_outbound_auto_redact(cfg)
    elif canonical == SECRET_DECISION_ACKNOWLEDGE:
        fps = [getattr(f, "fingerprint", "") for f in (findings or ())]
        fps = [str(fp) for fp in fps if str(fp or "").strip()]
        if fps:
            try:
                acknowledge_findings(root, fps)
            except Exception:
                pass
            if cfg is not None:
                # Transient per-config acknowledgement for the retried request
                # even when root is None (never a persistent run-wide flag).
                try:
                    acked = set(getattr(cfg, "_outbound_acknowledge_fingerprints",
                                        ()) or ())
                    acked.update(fps)
                    cfg._outbound_acknowledge_fingerprints = acked
                except (AttributeError, TypeError, ValueError):
                    pass
    return canonical


def resolve_outbound_secret_confirmation(
    findings: Any,
    host: str = "",
    cfg: Any = None,
    *,
    root: Any = None,
    decision: Any = None,
    allowed: bool | None = None,
    message: Any = "",
) -> str:
    """Resolve one outbound ``SecretConfirmationRequired`` event.

    Interactive broker decisions map to ``redact`` / ``acknowledge`` /
    ``auto_redact`` / ``cancel``.  The side effect for the chosen action is
    applied to the session/run config (never persisted globally) and the
    canonical action is returned.  Tests may pass ``decision=`` directly to
    exercise the mapping without installing a broker.
    """
    if decision is not None or allowed is not None or message:
        action = map_secret_confirmation_decision(
            decision, allowed=allowed, message=message)
        return _apply_secret_confirmation_action(
            action, cfg=cfg, findings=findings, root=root)
    if outbound_auto_redact_active(cfg):
        return _apply_secret_confirmation_action(
            SECRET_DECISION_AUTO_REDACT, cfg=cfg, findings=findings, root=root)
    if not permission_broker_active():
        return _apply_secret_confirmation_action(
            SECRET_DECISION_REDACT, cfg=cfg, findings=findings, root=root)
    resolved_root = root
    if resolved_root is None:
        resolved_root = getattr(cfg, "_root", None) if cfg is not None else None
    detail = (
        "Secrets were detected in the outbound prompt"
        + (f" to {host}" if host else "")
        + ".\n"
        + _secret_findings_detail(findings)
    )
    key_seed = ",".join(sorted(
        str(getattr(f, "fingerprint", "") or "")
        for f in (findings or ())
    )) or host or "outbound-secrets"
    info = {
        "category": CAT_SECRET_CONFIRMATION,
        "action_summary": (
            "Outbound secrets detected: Redact & send / Acknowledge & send "
            "as-is / Auto-redact for this session / Cancel"),
        "detail": detail,
        "reason": str(host or "external provider"),
        "risk_level": "high",
        "key": key_seed,
        "project_root": normalize_project_root(resolved_root),
        "secret_confirmation": True,
        "choices": list(SECRET_CONFIRMATION_ACTIONS),
        "suggested_pattern": "",
        "always_allow_blocked": True,
        "always_allow_block_reason": (
            "Secret confirmation is per-request or session-scoped "
            "auto-redaction only; it is never persisted as a global allow."),
        "raw_secret_values": False,
    }
    answer = _request_secret_confirmation_broker(info)
    if answer is None:
        action = SECRET_DECISION_REDACT
    else:
        ok, msg = answer
        action = map_secret_confirmation_decision(
            msg, allowed=ok, message="")
    return _apply_secret_confirmation_action(
        action, cfg=cfg, findings=findings, root=root)


def handle_outbound_secret_confirmation(
    exc: Any,
    cfg: Any = None,
    *,
    root: Any = None,
    decision: Any = None,
) -> str:
    """Convenience wrapper around :func:`resolve_outbound_secret_confirmation`
    for caught ``SecretConfirmationRequired`` exceptions."""
    findings = getattr(exc, "findings", ()) or ()
    host = str(getattr(exc, "host", "") or getattr(exc, "provider", "") or "")
    if not host:
        try:
            host = str(getattr(exc, "provider_name", "") or "")
        except Exception:
            host = ""
    return resolve_outbound_secret_confirmation(
        findings, host, cfg, root=root, decision=decision)


# --- package-install detection --------------------------------------------------------

# The executable (lower-case, no path, no .exe) that installs code packages.
_INSTALL_EXES = {"pip", "pip3", "pipx", "uv", "poetry", "conda", "mamba",
                 "npm", "npx", "pnpm", "yarn", "bun", "deno", "cargo", "go"}
_INSTALL_SUBCOMMANDS = {"install", "add", "get"}


def _exe_name(name: str) -> str:
    """Bare lower-case executable name of argv[0], version suffix and `.exe`
    dropped (`pip3.12.exe` -> `pip`)."""
    base = (PureWindowsPath(name) if "\\" in name else PurePosixPath(name)).name.lower()
    base = base.removesuffix(".exe")
    stem = base.rstrip("0123456789.")
    return stem or base


def _installer_installs(installer: str, rest) -> bool:
    """True when the installer `installer` (a bare `_INSTALL_EXES` name) with
    args `rest` installs a package from an index. Flags are skipped, so
    `pip --quiet install X` and `uv -v pip install X` are both caught."""
    words = [w for w in rest if not w.startswith("-")]
    first = words[0].lower() if words else ""
    if installer in ("npm", "npx", "pnpm", "bun", "deno"):
        return first in ("i", "ci", "install", "add", "get")
    if installer == "yarn":
        return first in ("add", "install") or (
            first == "global" and len(words) > 1
            and words[1].lower() in ("add", "install"))
    if installer == "cargo":
        return first in _INSTALL_SUBCOMMANDS
    if installer == "go":
        return first in ("get", "install")
    if installer == "uv":
        # `uv pip install`, `uv add`, `uv tool install`, `uv venv` (not a pkg)
        if first == "pip":
            return len(words) > 1 and words[1].lower() in ("install",)
        return first in ("add", "install", "tool") or first == "sync"
    if installer == "poetry":
        return first in ("add", "install", "sync")
    if installer in ("conda", "mamba"):
        return first in ("install", "create")     # envs also download packages
    if installer == "pipx":
        return first in ("install", "ensurepip", "inject")
    # pip / pip3
    return first in _INSTALL_SUBCOMMANDS or first == "install"


def is_install_command(argv) -> bool:
    """True when argv installs a package from an index: `pip install X`,
    `python -m pip install X`, `python -m pip --quiet install X`,
    `python -m uv -v pip install X`, `uv pip install`, `npm i X`,
    `yarn add X`, `cargo add`, `go get`... These fetch and execute third-party
    code, so they need their own approval even with `allow_shell` on."""
    argv = [str(a) for a in (argv or [])]
    if not argv:
        return False
    exe = _exe_name(argv[0])
    rest = argv[1:]
    # Interpreters running an installer module: `python -m pip install`,
    # `python -m pip --quiet install`, `python -m uv -v pip install`,
    # `node /usr/local/bin/npm install`...
    if exe in ("python", "python3", "py", "python2"):
        if len(rest) >= 2 and rest[0] == "-m":
            installer = _exe_name(rest[1])
            if installer in _INSTALL_EXES:
                # Scan past flags to the first subcommand token.
                return _installer_installs(installer, rest[2:])
            return False
        # `python /path/to/npm install x` style: an installer path as script.
        words = [w for w in rest if not w.startswith("-")]
        if len(words) >= 2 and _exe_name(words[0]) in _INSTALL_EXES:
            return words[1].lower() in _INSTALL_SUBCOMMANDS | {"i", "ci"}
        return False
    if exe not in _INSTALL_EXES:
        return False
    return _installer_installs(exe, rest)


# --- scoped shell allow-rules (shell_allowlist_by_project) -------------------

# Chaining/injection metacharacters: a command carrying any of these is never
# auto-allowed by a project rule, whatever the pattern says. `run` executes
# argv without a shell, so these are inert there -- but a rule must not look
# like it blesses `pytest ; rm -rf /` either.
_SHELL_META_CHARS = set(";|&`$<>\n\r")

# Executables a scoped rule can never cover: shells and interpreters (they
# run anything), destructive/system commands, and network fetchers.
_SHELL_NEVER_ALLOW = frozenset({
    "rm", "sudo", "su", "bash", "sh", "zsh", "fish", "cmd", "powershell",
    "pwsh", "curl", "wget", "ssh", "scp", "dd", "chmod", "chown", "eval",
    "exec", "xargs", "nohup", "setsid", "env", "kill", "pkill", "mkfs",
    "shutdown", "reboot", "halt", "poweroff",
})


def normalize_project_root(root) -> str:
    """The canonical `shell_allowlist_by_project` key for a project root:
    expanded, resolved, POSIX separators. Empty for an empty/None root."""
    text = str(root or "").strip()
    if not text:
        return ""
    try:
        return Path(text).expanduser().resolve().as_posix()
    except (OSError, RuntimeError, ValueError):
        return Path(text).expanduser().as_posix()


# --- 6. read-only external path access (CAT_EXTERNAL_READ) ---------------------

def is_overly_broad_root(path: Path) -> bool:
    """True when `path` is too broad to persist as an Always-Allow external
    read root: a filesystem root (`/`, a drive root like `C:\\`), a UNC share
    root (`\\\\server\\share`), the user's home directory, or an empty path.
    Persisting one would grant reads of effectively the whole machine, so
    `save_trusted_external_root` refuses them."""
    text = str(path or "").strip().strip("`\"'")
    if not text:
        return True
    p = Path(text).expanduser()
    try:
        resolved = p.resolve()
    except OSError:
        resolved = p
    # A filesystem root (and a UNC share root) has exactly one part; a drive
    # root additionally equals its own anchor.
    if len(resolved.parts) <= 1:
        return True
    try:
        if resolved == Path(resolved.anchor):
            return True
    except (OSError, ValueError):
        pass
    try:
        if resolved == Path.home().resolve():
            return True
    except OSError:
        pass
    return False


# --- 6b. hard-blocked host denylist (CAT_EXTERNAL_WRITE) ----------------------
#
# Paths a model may never write to with "Always Allow", and that are never
# pre-approved via `allowed_write_roots`, a persisted `external_write_roots.json`
# entry, or a session folder grant. Credential/keychain material, shell startup
# profiles and critical system files are outside the write boundary a human can
# hand the model, even diff-gated: a one-click "Always Allow" on `~/.ssh` would
# otherwise let a later turn plant an `authorized_keys` backdoor.

def _denylist_normalize(path) -> str:
    """A cross-platform comparison key for one path: expand `~` and `%VAR%`,
    normalise separators, case-fold, and drop empty/dot segments so a Windows
    `C:\\Users\\me\\.ssh` and a POSIX `/c/Users/me/.ssh` collapse to one key."""
    text = str(path or "").strip().strip("`\"'")
    if not text:
        return ""
    # Expand a leading `~` (and `~user`).
    try:
        text = os.path.expanduser(text)
    except (OSError, ValueError):
        pass
    # Expand `%VAR%` (Windows) so `%APPDATA%\Microsoft\Credentials` works even
    # when the candidate arrives already expanded, and on POSIX test hosts.
    text = re.sub(
        r"%([A-Za-z_][A-Za-z0-9_]*)%",
        lambda m: os.environ.get(m.group(1).upper(), m.group(0)), text)
    text = text.replace("\\", "/")
    parts = [p for p in text.split("/") if p and p not in (".",)]
    return "/" + "/".join(p.lower() for p in parts)


# Denylist entries as (kind, raw_template, label). `dir` entries match exactly
# or as a prefix of the candidate; `file` entries match only exactly.
_DENYLIST_DIRS = (
    ("~/.ssh", "SSH keys/config"),
    ("~/.aws", "AWS credentials"),
    ("~/.gnupg", "GPG keyring"),
    ("~/Library/Keychains", "macOS keychains"),
    ("~/.local/share/keyrings", "Secret Service keyrings"),
    ("~/.gnome2/keyrings", "GNOME2 keyrings"),
    ("%APPDATA%/Microsoft/Credentials", "Windows Credential Manager"),
    ("%LOCALAPPDATA%/Microsoft/Credentials", "Windows Credential Manager"),
    ("%APPDATA%/Microsoft/Vault", "Windows Credential Vault"),
    ("~/.kube", "Kubernetes config"),
    ("~/.docker", "Docker credentials"),
    ("~/.config/gcloud", "Google Cloud credentials"),
    ("~/.config/gh", "GitHub CLI credentials"),
    ("~/.config/pedacito", "Pedacito config"),
    ("~/.config/pedacito.toml", "Pedacito config"),
    ("~/.config/git", "Git config"),
    ("~/.config/fish/conf.d", "fish config drop-ins"),
    ("~/.config/autostart", "desktop autostart"),
    ("/etc", "critical system configuration"),
    ("/root", "system administrator home"),
    ("/etc/sudoers.d", "sudoers drop-ins"),
    ("/etc/pam.d", "PAM configuration"),
    ("/etc/cron.d", "cron drop-ins"),
    ("/etc/cron.daily", "cron jobs"),
    ("/etc/cron.hourly", "cron jobs"),
    ("/etc/cron.weekly", "cron jobs"),
    ("/etc/cron.monthly", "cron jobs"),
    ("/usr", "system binaries"),
    ("/bin", "system binaries"),
    ("/sbin", "system binaries"),
    ("/lib", "system libraries"),
    ("/lib64", "system libraries"),
    ("/boot", "boot files"),
    ("/sys", "kernel sysfs"),
    ("/proc", "process filesystem"),
    ("/dev", "device files"),
    ("/System", "macOS system"),
    ("/Library/LaunchDaemons", "launch daemons"),
    ("/Library/LaunchAgents", "launch agents"),
    ("C:/Windows", "Windows system directory"),
    ("C:/Program Files", "installed programs"),
    ("C:/Program Files (x86)", "installed programs"),
    ("C:/ProgramData/Microsoft", "Windows system data"),
)

_DENYLIST_FILES = (
    ("~/.gitconfig", "Git config"),
    ("~/.git-credentials", "Git credentials"),
    ("~/.netrc", "netrc credentials"),
    ("~/.npmrc", "npm credentials"),
    ("~/.pypirc", "PyPI credentials"),
    ("~/.bashrc", "shell startup profile"),
    ("~/.bash_profile", "shell startup profile"),
    ("~/.bash_login", "shell startup profile"),
    ("~/.bash_aliases", "shell startup profile"),
    ("~/.profile", "shell startup profile"),
    ("~/.zshrc", "shell startup profile"),
    ("~/.zprofile", "shell startup profile"),
    ("~/.zshenv", "shell startup profile"),
    ("~/.zlogin", "shell startup profile"),
    ("~/.cshrc", "shell startup profile"),
    ("~/.tcshrc", "shell startup profile"),
    ("~/.kshrc", "shell startup profile"),
    ("~/.config/fish/config.fish", "fish startup profile"),
    ("/etc/sudoers", "sudoers"),
    ("/etc/passwd", "password database"),
    ("/etc/shadow", "password database"),
    ("/etc/crontab", "system crontab"),
    ("/etc/ld.so.preload", "dynamic linker preload"),
    ("/etc/environment", "system environment"),
)


def _denylist_keys() -> tuple[set[str], set[str]]:
    """The normalised comparison keys for denylisted directories and files.

    On macOS `/etc` is a symlink to `/private/etc`, so `Path("/etc/sudoers")
    .resolve()` yields `/private/etc/sudoers`; every `/etc/...` entry therefore
    also contributes its `/private/etc/...` counterpart, so the resolved
    spelling is blocked on every platform."""
    dirs = {_denylist_normalize(raw) for raw, _label in _DENYLIST_DIRS}
    files = {_denylist_normalize(raw) for raw, _label in _DENYLIST_FILES}

    def _with_private_aliases(keys: set[str]) -> set[str]:
        out = set(keys)
        for key in keys:
            if key == "/etc" or key.startswith("/etc/"):
                out.add("/private" + key)
        return out

    dirs = _with_private_aliases(dirs)
    files = _with_private_aliases(files)
    dirs.discard("/")
    files.discard("/")
    return dirs, files


# PowerShell profiles are matched by file NAME anywhere under a `PowerShell`
# or `WindowsPowerShell` directory (their location differs by host), so they
# are handled separately from the exact-path lists above.
_POWERSHELL_PROFILE_NAMES = frozenset({
    "microsoft.powershell_profile.ps1",
    "microsoft.vscode_profile.ps1",
    "profile.ps1",
})


def _is_powershell_profile(key: str, parts: list[str]) -> bool:
    """True when a denylist-normalised path is a PowerShell profile: the leaf is
    a known profile name under a `PowerShell`/`WindowsPowerShell` directory."""
    if not parts:
        return False
    if parts[-1] not in _POWERSHELL_PROFILE_NAMES:
        return False
    parents = [p.lower() for p in parts[:-1]]
    return any(p == "windowspowershell" or p.startswith("powershell")
               for p in parents)


def is_host_denylisted(path) -> tuple[bool, str]:
    """``(blocked, reason)`` for a hard-blocked host path.

    A path is blocked when it is (or resolves to, or has a parent segment that
    is) one of the credential/keychain directories, a shell/PowerShell startup
    profile, or a critical system directory/file -- or when it is an overly
    broad root (``/``, ``~``, a drive root like ``C:\\``, a UNC share root).
    Matching is case-insensitive and separator-normalised, expands
    `~`/`%VAR%`, resolves symlinks where possible, and also checks the
    raw/unresolved spelling so a symlink into `~/.ssh` or a non-existent child
    inside `~/.ssh` is caught either way.
    """
    raw = str(path or "").strip().strip("`\"'")
    if not raw:
        return False, ""
    try:
        from . import isolation as _isolation
        if _isolation.protected_config_blocked(raw):
            return True, "protected configuration"
    except Exception:
        pass
    # The exact machine-managed policy file(s) are never writable, and the
    # canonical system managed-policy directory (/etc/pedacito or
    # %PROGRAMDATA%\pedacito) stays blocked. An env-overridden
    # PEDACITO_MANAGED_POLICY file is blocked by exact path only -- never its
    # arbitrary parent directory (tests/other projects may live there).
    try:
        from . import team_policy as _team_policy
        managed_files = {
            _denylist_normalize(_team_policy.managed_policy_path()),
            _denylist_normalize(_team_policy.system_managed_policy_path()),
        }
        system_path = _team_policy.system_managed_policy_path()
        # Only the canonical `.../pedacito` system managed-policy directory
        # stays directory-blocked; a monkeypatched/env override parent is not.
        system_dir = (
            _denylist_normalize(system_path.parent)
            if system_path.parent.name.lower() == "pedacito" else "")
        raw_key = _denylist_normalize(raw)
        resolved_raw = _denylist_normalize(
            Path(os.path.realpath(Path(raw).expanduser())))
        for candidate_key in (raw_key, resolved_raw):
            if not candidate_key:
                continue
            if any(mp and candidate_key == mp for mp in managed_files):
                return True, "managed policy"
            if system_dir and (candidate_key == system_dir
                               or candidate_key.startswith(system_dir + "/")):
                return True, "managed policy"
    except Exception:
        pass
    norm_raw = raw.replace("\\", "/").strip()
    # Overly broad roots, judged cross-platform so a Windows spelling is caught
    # on any host.
    if norm_raw == "/":
        return True, "filesystem root"
    if re.fullmatch(r"[A-Za-z]:/?", norm_raw):
        return True, "drive root"
    if norm_raw.startswith("//") \
            and len([p for p in norm_raw.split("/") if p]) == 2:
        return True, "UNC share root"
    try:
        if Path(raw).expanduser().resolve() == Path.home().resolve():
            return True, "home directory"
    except (OSError, ValueError):
        pass
    dirs, files = _denylist_keys()
    candidates: list[list[str]] = []
    try:
        key = _denylist_normalize(raw)
    except (OSError, ValueError):
        key = ""
    if key:
        candidates.append([p for p in key.split("/") if p])
    # Resolved spelling (follows symlinks / junctions in the existing prefix).
    try:
        resolved = Path(os.path.realpath(Path(raw).expanduser()))
        rkey = _denylist_normalize(resolved)
        if rkey and rkey != key:
            candidates.append([p for p in rkey.split("/") if p])
    except (OSError, ValueError, RuntimeError):
        pass
    for parts in candidates:
        if not parts:
            continue
        if _is_powershell_profile("", parts):
            return True, "PowerShell startup profile"
        # On macOS `/etc` resolves to `/private/etc`: also judge the alias
        # without the leading `private` (and vice versa), so a candidate whose
        # normalised spelling starts with `["private", "etc", ...]` matches the
        # plain `/etc/...` denylist entries, and one spelled `/etc/...` matches
        # the `/private/etc/...` counterparts.
        variants: list[list[str]] = [parts]
        if parts[:2] == ["private", "etc"]:
            variants.append(parts[1:])
        elif parts[:1] == ["etc"]:
            variants.append(["private", *parts])
        for variant in variants:
            # Walk the candidate and every ancestor, checking each prefix.
            for i in range(1, len(variant) + 1):
                prefix = "/" + "/".join(variant[:i])
                if prefix in files:
                    return True, "shell startup / critical system file"
                if prefix in dirs:
                    return True, "credential / keychain / critical system directory"
    return False, ""


def protected_host_target(path) -> tuple[bool, str]:
    """Centralized protected-target decision for host writes.

    Returns ``(blocked, reason)`` for a target the model may never write
    (shell startup profiles like ``~/.bashrc``, credential/keychain stores,
    critical system paths, and overly broad roots). This is the single
    decision used before prompting, granting, or persisting any write
    authorization, so a protected host target is refused outright rather than
    being eligible for a one-time, session, or Always-Allow approval.
    """
    raw = str(path or "").strip().strip("`\"'")
    if not raw:
        return False, ""
    blocked, reason = is_host_denylisted(raw)
    if blocked:
        return True, reason
    # `is_host_denylisted` covers the usual broad roots; keep the broad-root
    # decision inside the same centralized helper for defense in depth.
    try:
        if is_overly_broad_root(Path(raw).expanduser()):
            return True, "overly broad target"
    except (OSError, ValueError, RuntimeError):
        pass
    return False, ""


def protected_host_write_refusal(
    target, *extra_targets, verb: str = "write",
) -> str:
    """Canonical outright refusal for a protected host write target, or ``""``.

    Checks every supplied spelling (for example a resolved target plus the raw
    user/model spelling, or a request's ``target_path`` plus its grant key).
    The decision is made BEFORE any interactive prompt, cached grant, or new
    grant is considered: protected host paths can never be approved.
    """
    for candidate in (target, *extra_targets):
        blocked, reason = protected_host_target(candidate)
        if blocked:
            return (
                f"ERROR: refusing {verb} to a protected system path "
                f"({reason or 'protected host path'}). Protected host paths "
                "are refused outright and can never be approved, granted, or "
                "Always-Allowed."
            )
    return ""


def is_external_always_allow_blocked(path) -> tuple[bool, str]:
    """``(blocked, reason)`` combining `is_overly_broad_root` and
    `is_host_denylisted`: the single gate for refusing an "Always Allow" (or a
    pre-approved root) on an external write path."""
    try:
        if is_overly_broad_root(Path(str(path or ""))):
            return True, "overly broad root"
    except (OSError, ValueError, RuntimeError):
        pass
    blocked, reason = is_host_denylisted(path)
    return blocked, reason


def resolve_external_read_path(
    project_root: Path,
    target: str,
    *,
    approved_roots: tuple[Path, ...] = (),
) -> tuple[Path, Path | None]:
    """Resolve an external read `target` to its real path and, when it sits
    under one of `approved_roots`, return `(resolved, approved_root)`.

    `target` goes through `Path.resolve()` (which follows symlinks), so a
    symlink inside an approved root that points outside it fails the
    `is_relative_to(approved.resolve())` containment test for every candidate
    root and is returned with a `None` approved root -- it can then be judged
    as a *new*, unapproved target rather than silently served as if it were
    inside the already-approved folder. A non-absolute `target` (or a
    non-absolute `approved_roots` entry) is anchored to the resolved project
    root before resolving, never to the process CWD."""
    try:
        root_base = Path(str(project_root or "")).expanduser().resolve()
    except OSError:
        root_base = Path(str(project_root or "")).expanduser()
    raw = str(target or "").strip().strip("`\"'")
    if not raw:
        raise SecurityError("empty path")
    cand = Path(raw).expanduser()
    if not cand.is_absolute():
        cand = root_base / cand
    try:
        resolved = Path(os.path.realpath(cand)).resolve()
    except OSError as exc:
        raise SecurityError(f"path could not be resolved: {target} ({exc})")
    for root in approved_roots:
        root_raw = str(root or "").strip()
        if not root_raw:
            continue
        rr = Path(root_raw).expanduser()
        if not rr.is_absolute():
            rr = root_base / rr
        try:
            rr = rr.resolve()
        except OSError:
            continue
        try:
            if resolved == rr or resolved.is_relative_to(rr):
                return resolved, rr
        except (OSError, ValueError):
            continue
    return resolved, None


def _external_read_roots_store() -> Path:
    """The per-user Always-Allow external read store (``USER_STATE_DIR /
    "external_read_roots.json"``), never a project file."""
    from . import instance_paths
    return instance_paths.user_state_dir() / "external_read_roots.json"


def load_trusted_external_roots(project_root: Path) -> tuple[Path, ...]:
    """The persisted Always-Allow external read roots for `project_root`,
    keyed by `normalize_project_root(project_root)` in the user state store.
    Overly broad roots (which should never have been written) and empty
    entries are skipped; a relative entry is anchored to the project root."""
    key = normalize_project_root(project_root)
    if not key:
        return ()
    try:
        base = Path(str(project_root or "")).expanduser().resolve()
    except OSError:
        base = Path(str(project_root or "")).expanduser()
    try:
        data = json.loads(fileio.read_text(_external_read_roots_store()))
    except (OSError, ValueError):
        return ()
    if not isinstance(data, dict):
        return ()
    roots = data.get(key)
    if not isinstance(roots, list):
        return ()
    out: list[Path] = []
    for entry in roots:
        text = str(entry or "").strip()
        if not text:
            continue
        p = Path(text).expanduser()
        if not p.is_absolute():
            p = base / p
        if not is_overly_broad_root(p) and not is_host_denylisted(p)[0]:
            out.append(p)
    return tuple(out)


def save_trusted_external_root(project_root: Path, external_root: Path) -> None:
    """Persist `external_root` as an Always-Allow external read root for
    `project_root`, written atomically to the user state store (never to a
    project `.pedacito.toml`). Overly broad roots, host-denylisted paths, empty
    paths and non-absolute keys are refused and not saved."""
    key = normalize_project_root(project_root)
    if not key:
        return
    text = str(external_root or "").strip().strip("`\"'")
    if not text:
        return
    ext = Path(text).expanduser()
    if not ext.is_absolute():
        return
    try:
        resolved = ext.resolve()
    except OSError:
        return
    if not resolved.is_absolute() or is_overly_broad_root(resolved) \
            or is_host_denylisted(resolved)[0]:
        return
    path = _external_read_roots_store()
    data: dict = {}
    try:
        loaded = json.loads(fileio.read_text(path))
        if isinstance(loaded, dict):
            data = loaded
    except (OSError, ValueError):
        pass
    roots = data.get(key)
    existing = [str(r) for r in roots] if isinstance(roots, list) else []
    entry = resolved.as_posix()
    if entry not in existing:
        existing.append(entry)
    data[key] = existing
    path.parent.mkdir(parents=True, exist_ok=True)
    fileio.write_bytes(path, json.dumps(data, indent=2, sort_keys=True)
                       .encode("utf-8"))


def _external_write_roots_store() -> Path:
    """The per-user Always-Allow external write store (``USER_STATE_DIR /
    "external_write_roots.json"``), never a project file."""
    from . import instance_paths
    return instance_paths.user_state_dir() / "external_write_roots.json"


def load_trusted_external_write_roots(project_root: Path) -> tuple[Path, ...]:
    """The persisted Always-Allow external write roots for `project_root`,
    keyed by `normalize_project_root(project_root)` in the user state store.
    Overly broad roots, host-denylisted paths (which should never have been
    written) and empty entries are skipped; a relative entry is anchored to the
    project root."""
    key = normalize_project_root(project_root)
    if not key:
        return ()
    try:
        base = Path(str(project_root or "")).expanduser().resolve()
    except OSError:
        base = Path(str(project_root or "")).expanduser()
    try:
        data = json.loads(fileio.read_text(_external_write_roots_store()))
    except (OSError, ValueError):
        return ()
    if not isinstance(data, dict):
        return ()
    roots = data.get(key)
    if not isinstance(roots, list):
        return ()
    out: list[Path] = []
    for entry in roots:
        text = str(entry or "").strip()
        if not text:
            continue
        p = Path(text).expanduser()
        if not p.is_absolute():
            p = base / p
        if not is_overly_broad_root(p) and not is_host_denylisted(p)[0]:
            out.append(p)
    return tuple(out)


def external_write_always_allow_refusal(project_root: Path,
                                        external_root: Path) -> str:
    """``""`` when `external_root` may be persisted as an Always-Allow external
    write root for `project_root`, else a human-readable reason it was (or
    would be) refused.

    Mirrors :func:`save_trusted_external_write_root` exactly, so a caller can
    report WHY an "Always Allow" click on a hard-blocked host path did not
    stick instead of failing silently (C5-M8). The reason strings come from
    `is_external_always_allow_blocked` / `is_host_denylisted`
    (``"credential / keychain / critical system directory"``,
    ``"shell startup / critical system file"``, ``"overly broad root"``, ...).
    """
    if not normalize_project_root(project_root):
        return "no project root"
    text = str(external_root or "").strip().strip("`\"'")
    if not text:
        return "empty path"
    ext = Path(text).expanduser()
    if not ext.is_absolute():
        return "path is not absolute"
    try:
        resolved = ext.resolve()
    except OSError as exc:
        return f"path could not be resolved: {exc}"
    if not resolved.is_absolute():
        return "path is not absolute"
    blocked, reason = is_external_always_allow_blocked(resolved)
    if blocked:
        return reason or "blocked path"
    return ""


def save_trusted_external_write_root(project_root: Path,
                                     external_root: Path) -> None:
    """Persist `external_root` as an Always-Allow external write root for
    `project_root`, written atomically to the user state store (never to a
    project `.pedacito.toml`). Overly broad roots and hard-blocked
    host-denylisted paths are permanently refused and not saved."""
    if external_write_always_allow_refusal(project_root, external_root):
        return
    key = normalize_project_root(project_root)
    try:
        resolved = Path(str(external_root or "").strip().strip("`\"'")
                        ).expanduser().resolve()
    except OSError:
        return
    path = _external_write_roots_store()
    data: dict = {}
    try:
        loaded = json.loads(fileio.read_text(path))
        if isinstance(loaded, dict):
            data = loaded
    except (OSError, ValueError):
        pass
    roots = data.get(key)
    existing = [str(r) for r in roots] if isinstance(roots, list) else []
    entry = resolved.as_posix()
    if entry not in existing:
        existing.append(entry)
    data[key] = existing
    path.parent.mkdir(parents=True, exist_ok=True)
    fileio.write_bytes(path, json.dumps(data, indent=2, sort_keys=True)
                       .encode("utf-8"))


def resolve_external_write_path(
    project_root: Path,
    target: str,
    *,
    approved_roots: tuple[Path, ...] = (),
) -> tuple[Path, Path | None]:
    """Resolve an external write `target` to its real path and, when it sits
    under one of `approved_roots`, return `(resolved, approved_root)`.

    `target` goes through `os.path.realpath()` + `Path.resolve()` (following
    symlinks AND Windows junctions/reparse points), so a symlink inside an
    approved root that points outside it fails the containment test for every
    candidate root. For a non-existent new file the PARENT directory's symlinks
    are resolved too, so a symlinked parent dir escaping an approved folder is
    never treated as contained. A host-denylisted (or overly broad) approved
    root is never treated as pre-approved. A non-absolute `target` (or root) is
    anchored to the resolved project root, never the process CWD."""
    try:
        root_base = Path(str(project_root or "")).expanduser().resolve()
    except OSError:
        root_base = Path(str(project_root or "")).expanduser()
    raw = str(target or "").strip().strip("`\"'")
    if not raw:
        raise SecurityError("empty path")
    cand = Path(raw).expanduser()
    if not cand.is_absolute():
        cand = root_base / cand
    try:
        resolved = Path(os.path.realpath(cand)).resolve()
    except OSError as exc:
        raise SecurityError(f"path could not be resolved: {target} ({exc})")
    for root in approved_roots:
        root_raw = str(root or "").strip()
        if not root_raw:
            continue
        rr = Path(root_raw).expanduser()
        if not rr.is_absolute():
            rr = root_base / rr
        try:
            rr = Path(os.path.realpath(rr)).resolve()
        except OSError:
            continue
        try:
            if is_external_always_allow_blocked(rr)[0]:
                continue                     # never pre-approve a blocked root
            if resolved == rr or resolved.is_relative_to(rr):
                return resolved, rr
        except (OSError, ValueError):
            continue
    return resolved, None


def _external_write_grant_matches(key: str, granted_key: str) -> bool:
    """True when `key` (a resolved external write path) is covered by the
    already-granted `granted_key` directory root, mirroring the read grant but
    additionally refusing a host-denylisted or overly broad granted root from
    ever prefix-matching."""
    try:
        rk = Path(str(granted_key or ""))
    except (TypeError, ValueError):
        return False
    if not rk.is_absolute():
        return False
    try:
        if is_external_always_allow_blocked(rk)[0]:
            return False
    except (OSError, ValueError):
        return False
    return _external_read_grant_matches(key, granted_key)


def _filter_external_write_roots(raw_roots) -> tuple[Path, ...]:
    """Defense-in-depth filter: keep only absolute, resolved paths that are
    not overly broad or on the host-denylist, deduplicated and sorted."""
    out: dict[str, Path] = {}
    for entry in (raw_roots or ()):
        if entry is None:
            continue
        try:
            p = entry if isinstance(entry, Path) else Path(str(entry).strip())
            if not str(p).strip() or not p.is_absolute():
                continue
            if is_external_always_allow_blocked(p)[0]:
                continue
            resolved = p.resolve()
            if is_external_always_allow_blocked(resolved)[0]:
                continue
            out[resolved.as_posix()] = resolved
        except (OSError, ValueError, TypeError):
            continue
    return tuple(sorted(out.values(), key=lambda p: p.as_posix()))


def _filter_local_service_ports(raw_ports) -> tuple[int, ...]:
    """Defense-in-depth filter: keep only valid TCP port ints in 1..65535."""
    ports: set[int] = set()
    for port in (raw_ports or ()):
        if (isinstance(port, int) and not isinstance(port, bool)
                and 1 <= port <= 65535):
            ports.add(port)
    return tuple(sorted(ports))


def active_external_write_roots() -> tuple[Path, ...]:
    """Session-granted external write folders (non-broad, non-denylisted) from
    the active session's permission broker or installed global permission
    handler, for WP-8502b to pass into OS sandbox bind-mounts."""
    sess = session_ctx.current_session()
    broker = getattr(sess, "permission_broker", None) if sess is not None else None
    if broker is not None and hasattr(broker, "active_external_write_roots"):
        try:
            return _filter_external_write_roots(
                broker.active_external_write_roots())
        except Exception:
            return ()
    with _hook_lock:
        handler = _hook
        provider = _external_write_roots_provider
    if handler is None:
        return ()
    if callable(provider):
        try:
            return _filter_external_write_roots(provider())
        except Exception:
            return ()
    attr = getattr(handler, "active_external_write_roots", None)
    if callable(attr):
        try:
            return _filter_external_write_roots(attr())
        except Exception:
            return ()
    return ()


def active_local_service_ports() -> tuple[int, ...]:
    """Deduplicated, sorted loopback ports granted to `CAT_LOCAL_SERVICE`
    commands by the active session's permission broker or installed global
    permission handler (empty with no session or handler). Mirrors
    `SessionPermissionBroker.active_local_service_ports` for callers that only
    hold the module (WP-8502b)."""
    sess = session_ctx.current_session()
    broker = getattr(sess, "permission_broker", None) if sess is not None else None
    if broker is not None and hasattr(broker, "active_local_service_ports"):
        try:
            return _filter_local_service_ports(
                broker.active_local_service_ports())
        except Exception:
            return ()
    with _hook_lock:
        handler = _hook
        provider = _local_service_ports_provider
    if handler is None:
        return ()
    if callable(provider):
        try:
            return _filter_local_service_ports(provider())
        except Exception:
            return ()
    attr = getattr(handler, "active_local_service_ports", None)
    if callable(attr):
        try:
            return _filter_local_service_ports(attr())
        except Exception:
            return ()
    return ()


def collect_external_write_roots(cfg, root) -> tuple[Path, ...]:
    """The union of external write roots that may be dynamically bind-mounted
    for a command (WP-8502b): session-granted `active_external_write_roots()`,
    the `cfg.allowed_write_roots` entries, and the persisted Always-Allow roots
    for this project. Every entry is filtered against overly-broad and
    host-denylisted paths, and the result is deduplicated (resolved)."""
    roots: list[Path] = list(active_external_write_roots())
    try:
        base = Path(str(root or "")).expanduser().resolve()
    except OSError:
        base = Path(str(root or "")).expanduser()
    for entry in (getattr(cfg, "allowed_write_roots", ()) or ()):
        text = str(entry or "").strip()
        if not text:
            continue
        try:
            p = Path(text).expanduser()
        except (TypeError, ValueError):
            continue
        if not p.is_absolute():
            p = base / p
        try:
            p = p.resolve()
        except OSError:
            continue
        if is_external_always_allow_blocked(p)[0]:
            continue
        roots.append(p)
    roots.extend(load_trusted_external_write_roots(root))
    seen: set[str] = set()
    out: list[Path] = []
    for p in roots:
        key = p.as_posix()
        if key not in seen:
            seen.add(key)
            out.append(p)
    return tuple(out)


def _external_read_grant_matches(key: str, granted_key: str) -> bool:
    """True when `key` (a resolved external read path) is covered by the
    already-granted `granted_key` directory root.

    The match is exact, or a prefix match ONLY when the granted root is not
    overly broad (so `/` or a drive root can never prefix-match the whole
    filesystem). Both sides must be absolute raw paths; a `sha256:...`
    broker-key hash or an empty value never matches."""
    try:
        kp_raw = Path(str(key or ""))
    except (TypeError, ValueError):
        return False
    if not kp_raw.is_absolute():
        return False
    try:
        kp = kp_raw.resolve()
    except OSError:
        return False
    try:
        rk_raw = Path(str(granted_key or ""))
    except (TypeError, ValueError):
        return False
    if not rk_raw.is_absolute():
        return False
    try:
        rk = rk_raw.resolve()
    except OSError:
        return False
    if kp == rk:
        return True
    if is_overly_broad_root(rk):
        return False
    return kp.is_relative_to(rk)


def _has_shell_meta(cmd_or_argv) -> bool:
    if isinstance(cmd_or_argv, str):
        return any(c in _SHELL_META_CHARS for c in cmd_or_argv)
    return any(any(c in _SHELL_META_CHARS for c in str(t))
               for t in (cmd_or_argv or []))


def _shell_argv(cmd_or_argv):
    """argv from a command string or an argv sequence; None when empty or
    unsplittable (an unterminated quote is not a command we can judge)."""
    if isinstance(cmd_or_argv, str):
        try:
            argv = proc.split_command(cmd_or_argv)
        except ValueError:
            return None
    else:
        argv = [str(a) for a in (cmd_or_argv or [])]
    return argv or None


def suggest_shell_pattern(cmd_or_argv) -> str:
    """A narrow, persistable allow-rule for one command, or "" when no rule
    should ever be offered: `pytest tests/test_foo.py -q` -> `pytest *`,
    `cargo test --lib` -> `cargo test *`, `npm run lint` -> `npm run lint *`.
    Installs, shells, destructive commands and anything carrying chaining
    metacharacters get no suggestion."""
    if _has_shell_meta(cmd_or_argv):
        return ""
    argv = _shell_argv(cmd_or_argv)
    if not argv or is_install_command(argv):
        return ""
    exe = _exe_name(argv[0])
    if exe in _SHELL_NEVER_ALLOW:
        return ""
    rest = argv[1:]
    words = [w for w in rest if not w.startswith("-")]
    if exe in ("npm", "pnpm", "yarn", "bun") and len(words) >= 2 \
            and words[0] == "run":
        return f"{exe} run {words[1]} *"
    if exe == "cargo" and words and words[0] in (
            "test", "build", "check", "clippy", "run", "fmt", "doc"):
        return f"cargo {words[0]} *"
    if exe == "go" and words and words[0] in ("test", "build", "vet", "fmt"):
        return f"go {words[0]} *"
    if exe in ("python", "py") and len(rest) >= 2 and rest[0] == "-m":
        mod = _exe_name(rest[1])
        if mod in _INSTALL_EXES or mod == "venv":
            return ""
        return f"{exe} -m {rest[1]} *"
    if exe == "git" and words and words[0] in (
            "status", "diff", "log", "show", "branch", "blame"):
        return f"git {words[0]} *"
    if exe == "make" and words:
        return f"make {words[0]} *"
    return f"{exe} *"


def matches_shell_allowlist(cmd_or_argv, patterns) -> bool:
    """True when a command matches one of a project's scoped allow-rules.

    Matching is argv-aware and case-insensitive: each pattern token is an
    fnmatch glob over the corresponding argv token (the executable name
    normalised: `python3.12` -> `python`), a trailing `*` covers the rest of
    the arguments (including none), and a single-token glob like `py*`
    covers the executable plus any arguments. A pattern without a trailing
    `*` must match the whole argv exactly.

    Never matches: commands carrying chaining/injection metacharacters
    (`;`, `&&`, `||`, `|`, backticks, `$()`, redirections, newlines),
    package installs, or never-allow executables (shells, `rm`, `sudo`, ...)
    -- a project rule cannot widen trust that far."""
    if not patterns or _has_shell_meta(cmd_or_argv):
        return False
    argv = _shell_argv(cmd_or_argv)
    if not argv or is_install_command(argv):
        return False
    exe = _exe_name(argv[0])
    if exe in _SHELL_NEVER_ALLOW:
        return False
    tokens = [exe] + [str(t).lower() for t in argv[1:]]
    for pattern in patterns:
        pat = str(pattern or "").strip().lower()
        if not pat or any(c in _SHELL_META_CHARS for c in pat):
            continue
        ptoks = pat.split()
        if not ptoks:
            continue
        if len(ptoks) == 1 and any(c in ptoks[0] for c in "*?["):
            if fnmatch.fnmatchcase(tokens[0], ptoks[0]):
                return True
            continue
        trailing = ptoks[-1] == "*"
        core = ptoks[:-1] if trailing else ptoks
        if len(tokens) < len(core):
            continue
        if not trailing and len(tokens) != len(core):
            continue
        if all(fnmatch.fnmatchcase(t, p) for t, p in zip(tokens, core)):
            return True
    return False


# --- session-scoped shell families / workspace writes (WP-91001B) -----------

WORKSPACE_WRITE_SENTINEL = "workspace_write:*"
SANDBOX_WORKSPACE_SHELL_SENTINEL = "sandbox_workspace_shell:*"
SHELL_FAMILY_PREFIX = "shell_family:"

# Git subcommands safe enough to cover by the "git" session family. Remote,
# destructive and repository-config operations are deliberately excluded.
_SAFE_GIT_SUBCOMMANDS = frozenset({
    "status", "diff", "log", "show", "branch", "blame", "rev-parse",
    "ls-files", "add", "commit", "checkout", "switch", "restore", "stash",
    "describe", "tag", "merge-base", "grep", "shortlog", "reflog",
})

_SANDBOX_FORBIDDEN_EXES = frozenset(_SHELL_NEVER_ALLOW) | frozenset({
    "rmdir", "truncate", "shred", "del", "erase", "remove", "rd",
    "diskpart", "format", "fdisk", "parted", "wipefs", "umount", "mount",
    "iptables", "nft", "firewall-cmd", "ufw",
})
_SANDBOX_SHELL_EXES = frozenset({"bash", "sh", "zsh", "dash", "fish", "ksh"})
_SANDBOX_SAFE_PY_MODULES = frozenset({
    "pytest", "ruff", "unittest", "mypy", "compileall", "json.tool",
    "tabnanny", "py_compile",
})


def _safe_workspace_script_token(token: str) -> str:
    """Normalise a workspace-relative script argument, or "" when unsafe."""
    raw = str(token or "").strip().strip("`'\"")
    if not raw or raw.startswith(("-", "/", "\\", "~")):
        return ""
    if len(raw) > 1 and raw[1] == ":" and raw[0].isalpha():
        return ""
    if _has_parent_component(raw) or any(c in _SHELL_META_CHARS for c in raw):
        return ""
    norm = raw.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    if not norm or norm in (".", "..") or norm.startswith("../"):
        return ""
    return norm


def _git_subcommand(argv) -> str:
    rest = [str(a) for a in (argv[1:] if argv else ())]
    i = 0
    value_flags = {
        "-C", "-c", "--git-dir", "--work-tree", "--namespace",
        "--super-prefix", "--config-env", "--exec-path",
    }
    while i < len(rest):
        tok = rest[i]
        if tok in value_flags:
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        return tok.strip().lower()
    return ""


def shell_command_family(cmd_or_argv) -> str:
    """Return a safe session family key for a shell/test command or "".

    Families cover only non-destructive, non-install commands without shell
    chaining/injection metacharacters. Used by the GUI/daemon permission broker
    so "Allow for Session" on `pytest tests/a.py` also covers `pytest -q`
    without ever covering an installer, destructive executable, shell inline
    code, or a git push/remote operation.
    """
    if _has_shell_meta(cmd_or_argv):
        return ""
    argv = _shell_argv(cmd_or_argv)
    if not argv:
        return ""
    if is_install_command(argv):
        return ""
    exe = _exe_name(argv[0])
    rest = [str(a) for a in argv[1:]]
    if exe in ("python", "py"):
        if rest and rest[0] == "-c":
            return ""
        if len(rest) >= 2 and rest[0] == "-m":
            mod = _exe_name(rest[1])
            if mod == "pytest":
                return "pytest"
            if mod in ("ruff", "unittest", "mypy", "compileall"):
                return mod
            return ""
        if rest and not rest[0].startswith("-"):
            script = _safe_workspace_script_token(rest[0])
            if script.lower().endswith((".py", ".pyw")):
                return "script:" + script
        return ""
    if exe in ("node", "nodejs"):
        if any(t in ("-e", "--eval", "-p", "--print") for t in rest):
            return ""
        if rest and rest[0] == "--test":
            return "node"
        if rest and not rest[0].startswith("-"):
            script = _safe_workspace_script_token(rest[0])
            if script.lower().endswith((".js", ".mjs", ".cjs")):
                return "node"
        return "node" if rest and all(t.startswith("-") for t in rest) else ""
    if exe in _SANDBOX_SHELL_EXES:
        if not rest or rest[0].startswith("-"):
            return ""
        script = _safe_workspace_script_token(rest[0])
        if script and script.lower().endswith((".sh", ".bash", ".py")):
            return "script:" + script
        return ""
    if exe == "git":
        sub = _git_subcommand(argv)
        if sub in _SAFE_GIT_SUBCOMMANDS:
            return "git"
        if not sub and any(t in ("--version", "-v", "--help", "-h")
                           for t in rest):
            return "git"
        return ""
    if exe in ("pytest", "py.test"):
        return "pytest"
    if exe == "ruff":
        return "ruff"
    if exe in ("mypy", "flake8", "black", "isort", "eslint", "prettier",
               "tsc", "vitest", "jest"):
        return exe
    if exe in ("npm", "pnpm", "yarn", "bun"):
        words = [w for w in rest if not w.startswith("-")]
        if not words:
            return ""
        sub = words[0].lower()
        if sub in ("test", "t"):
            return f"{exe} test"
        if sub == "run" and len(words) >= 2:
            return f"{exe} run {words[1]}"
        return ""
    if exe == "cargo":
        words = [w for w in rest if not w.startswith("-")]
        if words and words[0] in ("test", "build", "check", "clippy", "run",
                                  "fmt", "doc"):
            return f"cargo {words[0]}"
        return ""
    if exe == "go":
        words = [w for w in rest if not w.startswith("-")]
        if words and words[0] in ("test", "build", "vet", "fmt"):
            return f"go {words[0]}"
        return ""
    if exe == "make":
        words = [w for w in rest if not w.startswith("-")]
        if words:
            return f"make {words[0]}"
        return ""
    if exe in _SHELL_NEVER_ALLOW or exe in _SANDBOX_FORBIDDEN_EXES:
        return ""
    if exe in _INSTALL_EXES:
        return ""
    if not exe:
        return ""
    return exe


def _resolve_sandbox_root(root) -> Path:
    candidate = root
    if candidate is None or str(candidate).strip() == "":
        try:
            sess = session_ctx.current_session()
            if sess is not None:
                candidate = getattr(sess, "root", None)
                if candidate is None:
                    cfg = getattr(sess, "cfg", None)
                    candidate = getattr(cfg, "_root", None) if cfg else None
        except Exception:
            candidate = None
    if candidate is None or str(candidate).strip() == "":
        candidate = Path.cwd()
    try:
        return Path(str(candidate)).expanduser().resolve()
    except (OSError, ValueError, RuntimeError):
        return Path.cwd()


def _is_protected_workspace_config(path: Path, root: Path) -> bool:
    try:
        rel = path.resolve().relative_to(root.resolve()).as_posix().lower()
    except (OSError, ValueError, RuntimeError):
        return True
    parts = rel.split("/")
    leaf = parts[-1] if parts else ""
    if parts[:1] == [".pedacito"]:
        if leaf in ("policy.toml", "policy.local.toml", "managed_policy.toml",
                    "config.toml"):
            return True
        if "policy" in leaf and leaf.endswith(".toml"):
            return True
    if rel in ("pedacito.toml", ".git/config"):
        return True
    if parts[:2] == [".git", "hooks"]:
        return True
    return False


def _sandbox_path_token_allowed(token: str, root: Path) -> bool:
    raw = str(token or "").strip()
    if not raw or raw in ("-", "--"):
        return True
    candidates = [raw]
    if "=" in raw and raw.startswith("-"):
        candidates = [raw.split("=", 1)[1]]
    for text in candidates:
        text = text.strip().strip("`'\"")
        if not text:
            continue
        if text in ("-", "--"):
            continue
        if any(c in _SHELL_META_CHARS for c in text):
            return False
        try:
            p = Path(text).expanduser()
        except (OSError, ValueError):
            return False
        try:
            if p.is_absolute():
                candidate = p
            else:
                candidate = root / p
            resolved = candidate.resolve()
        except (OSError, ValueError, RuntimeError):
            return False
        try:
            resolved.relative_to(root)
        except ValueError:
            return False
        for check in (candidate, resolved):
            try:
                blocked, _reason = protected_host_target(check)
                if blocked:
                    return False
                blocked, _reason = is_host_denylisted(check)
                if blocked:
                    return False
                if is_sensitive_path(check):
                    return False
            except Exception:
                return False
        if _is_protected_workspace_config(resolved, root):
            return False
    return True


def sandbox_workspace_shell_allowed(cmd_or_argv, root=None) -> bool:
    """True when a command is a workspace-scoped, non-destructive shell action.

    Backs the "Allow sandboxed workspace shell for session" sentinel: only a
    plain argv without shell chaining/injection metacharacters, without
    installers, destructive/system commands or git push/remote operations, and
    whose path arguments stay inside the project root and away from protected
    host/config paths. A workspace-relative script run through a shell
    interpreter (e.g. `bash scripts/run_local_full_pytest.sh`) is allowed.
    """
    if _has_shell_meta(cmd_or_argv):
        return False
    argv = _shell_argv(cmd_or_argv)
    if not argv:
        return False
    if is_install_command(argv):
        return False
    root_path = _resolve_sandbox_root(root)
    exe = _exe_name(argv[0])
    rest = [str(a) for a in argv[1:]]
    if exe in _SANDBOX_FORBIDDEN_EXES and exe not in _SANDBOX_SHELL_EXES:
        return False
    if exe.startswith("mkfs") or exe in ("rm", "sudo", "dd", "chmod", "chown"):
        return False
    if exe in ("python", "py"):
        if rest and rest[0] == "-c":
            return False
        if len(rest) >= 2 and rest[0] == "-m":
            mod = _exe_name(rest[1])
            if mod in _INSTALL_EXES or mod == "venv" or mod not in _SANDBOX_SAFE_PY_MODULES:
                return False
    elif exe in ("node", "nodejs"):
        if any(t in ("-e", "--eval", "-p", "--print") for t in rest):
            return False
    elif exe in _SANDBOX_SHELL_EXES:
        if not rest or rest[0].startswith("-"):
            return False
        script = _safe_workspace_script_token(rest[0])
        if not script:
            return False
        if not _sandbox_path_token_allowed(script, root_path):
            return False
    elif exe in ("curl", "wget", "ssh", "scp", "nc", "netcat", "telnet"):
        return False
    elif exe == "git":
        sub = _git_subcommand(argv)
        if sub not in _SAFE_GIT_SUBCOMMANDS:
            return False
        if any(t in ("push", "remote") for t in rest):
            return False
    elif exe in _INSTALL_EXES and not shell_command_family(argv):
        return False
    # Every non-option path-like argument (including option `=path` values)
    # must stay inside the workspace and away from protected configuration.
    if "/" in str(argv[0]) or "\\" in str(argv[0]):
        if not _sandbox_path_token_allowed(str(argv[0]), root_path):
            return False
    for tok in rest:
        if not tok:
            continue
        if tok.startswith("-") and "=" not in tok:
            continue
        if not _sandbox_path_token_allowed(tok, root_path):
            return False
    return True


def _workspace_write_candidates(raw_key: str = "", setting_key: str = "",
                                detail: str = "", target_path: str = "") -> list[str]:
    out: list[str] = []

    def _split_add(text: str) -> None:
        raw = str(text or "").strip()
        if not raw:
            return
        for part in re.split(r"\s*->\s*", raw):
            part = part.strip().strip("`'\"")
            if not part:
                continue
            m = re.match(
                r"^(?:write|append|create|create_file|write_file|edit|edit_file|"
                r"delete|delete_file|move|rename|rename_symbol|codemod)\s*:\s*(.+)$",
                part, re.IGNORECASE)
            if m:
                part = m.group(1).strip()
            if not part or part.lower() in _FILE_MUTATION_ACTIONS:
                continue
            if part not in out:
                out.append(part)

    _split_add(target_path)
    _split_add(detail)
    rk = str(raw_key or "").strip()
    if rk and not rk.startswith("mode_escalation:"):
        parts = rk.split(":")
        while parts and parts[0].lower() in ("allow_write", "write"):
            parts.pop(0)
        if parts and parts[0].lower() in _FILE_MUTATION_ACTIONS:
            parts.pop(0)
        if parts:
            _split_add(":".join(parts))
    return out


def is_workspace_write_escalation(raw_key: str = "", setting_key: str = "",
                                  detail: str = "", action: str = "") -> bool:
    """True when a mode-escalation request is asking for workspace writes."""
    setting = str(setting_key or "").strip().lower()
    raw = str(raw_key or "").strip().lower()
    if setting in ("allow_write",) or setting.startswith(
            ("allow_write:", "mode_escalation:allow_write")):
        return True
    if raw in ("allow_write",) or raw.startswith(
            ("allow_write:", "mode_escalation:allow_write")):
        return True
    if ":allow_write:" in raw or raw.endswith(":allow_write"):
        return True
    tokens = [str(action or "")]
    for text in (raw, str(detail or "").lower(), setting):
        tokens.extend(t for t in re.split(r"[\s:]+", text) if t)
    return any(tok.strip().lower() in _FILE_MUTATION_ACTIONS for tok in tokens)


def workspace_write_scope_allowed(raw_key: str = "", setting_key: str = "",
                                  detail: str = "", target_path: str = "",
                                  project_root: str = "") -> bool:
    """True when a write-escalation request targets only safe workspace paths.

    Requires the request to be an `allow_write` escalation, a valid project
    root, at least one concrete target, and every target to resolve inside the
    project root without hitting a protected host path or protected config.
    """
    if not is_workspace_write_escalation(
            raw_key=raw_key, setting_key=setting_key, detail=detail):
        return False
    norm_root = normalize_project_root(project_root)
    if not norm_root:
        return False
    root = Path(norm_root)
    try:
        root_resolved = root.resolve()
    except (OSError, ValueError, RuntimeError):
        return False
    candidates = _workspace_write_candidates(
        raw_key=raw_key, setting_key=setting_key, detail=detail,
        target_path=target_path)
    if not candidates:
        return False
    for text in candidates:
        raw = str(text or "").strip().strip("`'\"")
        if not raw:
            return False
        if raw.lower() in _FILE_MUTATION_ACTIONS:
            continue
        try:
            p = Path(raw).expanduser()
        except (OSError, ValueError):
            return False
        try:
            candidate = p if p.is_absolute() else (root_resolved / p)
            resolved = candidate.resolve()
        except (OSError, ValueError, RuntimeError):
            return False
        try:
            resolved.relative_to(root_resolved)
        except ValueError:
            return False
        for check in (candidate, resolved):
            try:
                blocked, _reason = protected_host_target(check)
                if blocked:
                    return False
                blocked, _reason = is_host_denylisted(check)
                if blocked:
                    return False
                if is_sensitive_path(check):
                    return False
            except Exception:
                return False
        if _is_protected_workspace_config(resolved, root_resolved):
            return False
    return True


# --- local-service target detection (CAT_LOCAL_SERVICE, WP-8502b) -----------

# Local admin / host-service CLIs whose invocation is a local-service action.
# `brew` is special-cased below to only its `services` subcommand (a plain
# `brew install` is a package installer, not a service command).
_LOCAL_SERVICE_CLIS = frozenset({
    "lemonade", "lemonade-server", "ollama", "lms", "docker", "podman",
    "systemctl", "nginx", "caddy", "launchctl",
})

# Documented default loopback ports for a handful of unambiguous CLIs. Only
# applied when the executable is exactly that CLI and no explicit port was
# given, so a `docker`/`nginx` invocation never gets an invented default.
_LOCAL_SERVICE_DEFAULT_PORTS = {
    "lemonade": 13305,
    "lemonade-server": 13305,
    "ollama": 11434,
}

# An explicit loopback host:port reference (in a URL or a bare host:port token).
_LOOPBACK_HOST_PORT_RE = re.compile(
    r"(?:localhost|127\.0\.0\.1|\[::1\]):(\d{1,5})(?!\d)", re.IGNORECASE)

_PORT_EQ_RE = re.compile(r"^--port=(\d{1,5})$", re.IGNORECASE)

# Executables that only prefix/wrap the real command. Their own leading options
# (`env NAME=VAL`, `sudo -u user`, `timeout <dur>`, ...) are skipped before the
# wrapped executable is judged, so `env FOO=1 lemonade status` still resolves to
# `lemonade` rather than being mistaken for an `env` invocation (WP-8501).
_WRAPPER_EXES = frozenset({
    "env", "sudo", "command", "nohup", "nice", "timeout",
})

# Shells whose `-c` / `-lc` / `-Command` / `/c` payload runs a command string
# that must be split and inspected for a local-service target (WP-8501):
# `bash -c "lemonade config set ..."` is still a `lemonade` local-service action.
_SHELL_EXES = frozenset({
    "sh", "bash", "zsh", "dash", "fish", "ksh",
    "cmd", "powershell", "pwsh",
})

_SHELL_PAYLOAD_FLAGS = ("-c", "-lc", "-command", "/c")

# Shell command separators: split a `-c` payload into sub-commands.
_SHELL_SEPARATOR_RE = re.compile(r"&&|\|\||;|\||\n")


def _iter_loopback_ports(text: str):
    """Yield the valid loopback ports (1..65535) referenced in one argv token."""
    for m in _LOOPBACK_HOST_PORT_RE.finditer(str(text or "")):
        port = int(m.group(1))
        if 1 <= port <= 65535:
            yield port


def _strip_wrapper_argv(argv) -> list[str]:
    """Strip leading wrapper executables (and their own leading options) so the
    wrapped command is what gets judged. Handles ``env`` (with ``-i``,
    ``NAME=VAL`` and ``-u``/``--unset`` tokens), ``sudo``/``command``/``nohup``
    (with their flag options), ``nice`` (``-n N`` or ``-N``) and ``timeout``
    (its duration token)."""
    argv = list(argv)
    while argv:
        exe = _exe_name(argv[0])
        if exe == "env":
            argv = argv[1:]
            i = 0
            while i < len(argv):
                tok = str(argv[i])
                if tok == "--":
                    argv = argv[i + 1:]
                    break
                if tok in ("-i", "--ignore-environment"):
                    i += 1
                    continue
                if tok in ("-u", "--unset"):
                    i += 2
                    continue
                if tok.startswith("--unset="):
                    i += 1
                    continue
                if "=" in tok and not tok.startswith("-"):
                    i += 1
                    continue
                # First non-`env`-option token: the wrapped command starts here.
                argv = argv[i:]
                break
            continue
        if exe == "timeout":
            argv = argv[1:]
            if argv and re.fullmatch(r"\d+(\.\d+)?[smhd]?", str(argv[0])):
                argv = argv[1:]
            continue
        if exe == "nice":
            argv = argv[1:]
            if argv and argv[0] == "-n" and len(argv) >= 2:
                argv = argv[2:]
            elif argv and re.fullmatch(r"-\d+", str(argv[0])):
                argv = argv[1:]
            continue
        if exe in ("sudo", "command", "nohup"):
            argv = argv[1:]
            while argv and str(argv[0]).startswith("-"):
                if argv[0] in ("-u", "-g", "-p") and len(argv) >= 2:
                    argv = argv[2:]
                    continue
                argv = argv[1:]
            if argv and argv[0] == "--":
                argv = argv[1:]
            continue
        break
    return argv


def _shell_payloads(rest) -> list[str]:
    """The command-string payload(s) of a shell's ``-c``/``-lc``/``/c``/
    ``-Command`` flags (the token following each such flag)."""
    payloads: list[str] = []
    i = 0
    while i < len(rest):
        if str(rest[i]).lower() in _SHELL_PAYLOAD_FLAGS:
            if i + 1 < len(rest):
                payloads.append(str(rest[i + 1]))
                i += 2
                continue
        i += 1
    return payloads


def _detect_local_service_core(argv, depth: int = 0) -> tuple[str, set[int]]:
    """Return ``(cli, ports_set)`` for one argv, recursing through leading
    wrappers and shell ``-c`` payloads. ``cli`` is ``""`` for a port-only
    detection. Depth is capped so a nested shell cannot recurse unbounded."""
    if depth > 4:
        return "", set()
    argv = _strip_wrapper_argv([str(a) for a in (argv or [])])
    if not argv:
        return "", set()
    exe = _exe_name(argv[0])
    rest = argv[1:]

    # Explicit loopback host:port references anywhere in the command (all
    # tokens, including a shell payload string).
    ports: set[int] = set()
    for token in argv:
        ports.update(_iter_loopback_ports(token))

    if exe in _SHELL_EXES:
        payloads = _shell_payloads(rest)
        if payloads:
            cli = ""
            for payload in payloads:
                for sub in _SHELL_SEPARATOR_RE.split(payload):
                    sub_argv = _shell_argv(sub.strip())
                    if not sub_argv:
                        continue
                    sub_cli, sub_ports = _detect_local_service_core(
                        sub_argv, depth + 1)
                    if sub_cli:
                        cli = sub_cli
                    ports.update(sub_ports)
            return cli, ports
        return "", ports

    cli = ""
    if exe in _LOCAL_SERVICE_CLIS:
        cli = exe
    elif exe == "brew":
        words = [w for w in rest if not w.startswith("-")]
        if words and words[0].lower() in ("services", "service"):
            cli = "brew services"

    if cli:
        # `--port N` / `--port=N` only on a known local-service CLI (a bare
        # `-p` is NOT treated as a port: docker/podman use `-p` for host:container
        # mappings, which are not loopback grants).
        for i, token in enumerate(rest):
            m = _PORT_EQ_RE.match(token)
            if m:
                p = int(m.group(1))
                if 1 <= p <= 65535:
                    ports.add(p)
                continue
            if token.lower() == "--port" and i + 1 < len(rest) \
                    and rest[i + 1].isdigit():
                p = int(rest[i + 1])
                if 1 <= p <= 65535:
                    ports.add(p)
        # A documented default loopback port, only when no explicit port.
        if not ports and cli in _LOCAL_SERVICE_DEFAULT_PORTS:
            ports.add(_LOCAL_SERVICE_DEFAULT_PORTS[cli])

    return cli, ports


def detect_local_service_target(cmd_or_argv) -> dict[str, Any] | None:
    """Detect a command that targets a local admin CLI or an explicit loopback
    port, and return its scoped description -- or ``None`` for ordinary project
    commands.

    Returns ``{"cli": str, "ports": tuple[int, ...], "target_summary": str,
    "key": str}``. ``cli`` names the local-service CLI (``""`` when the command
    only references a loopback URL), ``ports`` the exact loopback port(s)
    involved (a documented default for `lemonade`/`ollama`, otherwise only
    ports spelled out as ``localhost:<port>`` / ``127.0.0.1:<port>`` /
    ``[::1]:<port>`` or ``--port N`` on a known local-service CLI).

    Ordinary dev/test commands (`pytest`, `python -m unittest`, `ruff`, `git`,
    `npm test`) without an explicit loopback URL/port or a local host-service
    CLI are never misclassified as a local service. Leading wrappers (`env`,
    `sudo`, `command`, `nohup`, `nice`, `timeout`) are unwrapped, and a shell
    running `-c`/`-lc`/`/c`/`-Command` has its payload split on shell
    separators and inspected sub-command by sub-command."""
    argv = _shell_argv(cmd_or_argv)
    if not argv:
        return None
    cli, ports = _detect_local_service_core(argv)
    if not cli and not ports:
        return None

    sorted_ports = tuple(sorted(ports))
    if cli:
        summary = f"local service CLI `{cli}`"
        if sorted_ports:
            summary += " (loopback port" + (
                "s" if len(sorted_ports) > 1 else "") + " "
            summary += ", ".join(str(p) for p in sorted_ports) + ")"
        ports_str = ",".join(str(p) for p in sorted_ports)
        key = f"local_service:{cli}:{ports_str}" if ports_str \
            else f"local_service:{cli}"
    else:
        summary = "loopback " + ", ".join(
            f"port {p}" for p in sorted_ports)
        ports_str = ",".join(str(p) for p in sorted_ports)
        key = (f"port:{ports_str}" if len(sorted_ports) == 1
               else f"ports:{ports_str}")
    return {
        "cli": cli,
        "ports": sorted_ports,
        "target_summary": summary,
        "key": key,
    }


def approve_local_service_command(cfg, root, argv, cmd: str = ""
                                  ) -> tuple[tuple[int, ...], str]:
    """Approve a command's local-service target through the Permission Broker.

    Returns `(loopback_ports, error)`: `loopback_ports` is the exact set of
    ports to grant (empty when the command is not a local-service target), and
    `error` is a non-empty refusal (`LOCAL_SERVICE_DENIED_MESSAGE`) when the
    target was denied or there was nobody to ask. WP-8502b wires this into
    `tool_run` / `start_async_job` so a local admin CLI or loopback port grant
    is never silently approved or run."""
    local_svc = detect_local_service_target(argv)
    if local_svc is None:
        return (), ""
    allowed, _msg = request_permission(
        CAT_LOCAL_SERVICE,
        action_summary=f"Access {local_svc['target_summary']}",
        detail=str(cmd or "")[:4000],
        risk_level="high",
        reason="reaching a local admin CLI or loopback service",
        key=local_svc["key"],
        project_root=str(root or ""),
        service_ports=local_svc["ports"],
        service_cli=local_svc["cli"],
    )
    if not allowed:
        return (), LOCAL_SERVICE_DENIED_MESSAGE
    return local_svc["ports"], ""


# --- dynamic external-write bind-mount selection (WP-8502b) -----------------

def _looks_like_path_arg(token: str) -> bool:
    """True when one argv token looks like a filesystem path rather than a
    flag, a URL, or a bare word. Conservative: absolute spellings (`/`, `~`,
    `C:\\`, `C:/`), leading-`.` relatives, and tokens carrying a separator."""
    s = str(token or "").strip()
    if not s:
        return False
    if s.startswith("-"):
        return False
    if "://" in s:
        return False
    if s.startswith(("~", "/", ".", "\\")):
        return True
    if re.match(r"^[A-Za-z]:[\\/]", s):
        return True
    return "/" in s or "\\" in s


def select_command_external_rw_paths(
    argv, approved_roots, *, cwd=None
) -> tuple[Path, ...]:
    """Return ONLY the exact approved external-write root(s) that contain a
    path-like argument in `argv` (or the working directory), for dynamic
    sandbox bind-mounts (WP-8502b).

    Each path-like argument is resolved (relative entries against `cwd`, which
    defaults to the process CWD) and matched against the already-filtered
    `approved_roots`; a referenced argument returns its containing approved
    root, so a command touching `/tmp/my_nginx/nginx.conf` gets ONLY
    `/tmp/my_nginx` mounted -- never an unrelated approved directory.
    Overly-broad and host-denylisted approved roots are dropped defensively,
    and the result is deduplicated and sorted."""
    if not approved_roots:
        return ()
    base = Path(str(cwd or "")).expanduser() if cwd else Path.cwd()
    try:
        base = base.resolve()
    except OSError:
        pass
    roots: list[Path] = []
    for raw in (approved_roots or ()):
        text = str(raw or "").strip()
        if not text:
            continue
        # Judge the RAW spelling BEFORE joining a relative path to `base`: on
        # Windows `Path("/private/etc/sudoers").is_absolute()` is False (no
        # drive letter), so joining first would turn it into
        # `C:\private\etc\sudoers` and hide the blocked spelling.
        try:
            if is_external_always_allow_blocked(text)[0]:
                continue
        except (OSError, ValueError):
            continue
        p = Path(text).expanduser()
        if not p.is_absolute():
            p = base / p
        # Judge the RAW spelling before resolving it: on macOS `/etc` resolves
        # to `/private/etc`, and on Windows `Path("/usr").resolve()` becomes
        # `C:\usr`, so the raw spelling must be checked on every OS.
        try:
            if is_external_always_allow_blocked(p)[0]:
                continue
        except (OSError, ValueError):
            continue
        try:
            p = p.resolve()
        except OSError:
            continue
        try:
            if is_external_always_allow_blocked(p)[0]:
                continue
        except (OSError, ValueError):
            continue
        if p not in roots:
            roots.append(p)
    if not roots:
        return ()
    matched: dict[str, Path] = {}
    for a in (argv or ()):
        token = str(a or "").strip()
        if not _looks_like_path_arg(token):
            continue
        cand = Path(token.strip().strip("`\"'")).expanduser()
        if not cand.is_absolute():
            cand = base / cand
        try:
            resolved = Path(os.path.realpath(cand)).resolve()
        except OSError:
            try:
                resolved = cand.parent.resolve() / cand.name
            except OSError:
                continue
        for root in roots:
            try:
                if resolved == root or resolved.is_relative_to(root):
                    matched[root.as_posix()] = root
                    break
            except (OSError, ValueError):
                continue
    return tuple(sorted(matched.values(), key=lambda p: p.as_posix()))


# =====================================================================
# Non-blocking secret & credential guard
# =====================================================================
#
# The scanner below is deliberately fast and local: plain regular
# expressions over text already on disk or already about to leave the
# machine. Nothing here ever blocks a run without the user's explicit
# choice, and a finding never carries the raw secret into a UI payload or
# an acknowledgment file. Severe findings are represented by a masked
# preview plus a SHA-256 fingerprint.

REDACTED_SECRET = "<REDACTED_SECRET>"
OUTBOUND_MODES = ("warn", "redact", "allow")

# Workspace scanning bounds: generous enough for a real project, small
# enough that the GUI's status poll never stalls on a giant repository.
_MAX_SCAN_FILES = 2500
_MAX_SCAN_BYTES = 1_000_000
_SKIP_SCAN_DIRS = {
    ".git", ".hg", ".svn", ".pedacito", "node_modules", "__pycache__",
    ".venv", "venv", "env", ".tox", ".mypy_cache", ".ruff_cache",
    ".pytest_cache", "dist", "build", ".next", ".nuxt", "target",
}

# Rule order matters only for overlap suppression: specific token formats
# win over the generic assignment rule.
_TOKEN_RULES = (
    ("api_key", re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{20,}")),
    ("api_key", re.compile(
        r"(?<![A-Za-z0-9])sk-(?:proj-|ant-|live-|or-v1-)?"
        r"(?=[A-Za-z0-9_-]*\d)[A-Za-z0-9_-]{8,}")),
    ("pypi_token", re.compile(r"pypi-[A-Za-z0-9_-]{20,}")),
    ("github_token", re.compile(
        r"(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}"
        r"|github_pat_[A-Za-z0-9_]{22,}")),
    ("aws_access_key", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("google_api_key", re.compile(r"AIza[0-9A-Za-z_-]{35}")),
    ("slack_token", re.compile(r"xox[baprs]-[0-9A-Za-z-]{10,}")),
    ("private_key", re.compile(
        r"-----BEGIN (?:RSA |EC |OPENSSH |DSA |PGP )?PRIVATE KEY-----")),
)

_GENERIC_ASSIGNMENT_RE = re.compile(
    r"(?P<key>\b(?:api[_-]?key|secret|token|password|passwd|authorization)\b)"
    r"(?P<sep>\s*[:=]\s*)"
    r"(?P<quote>[\"'])"
    r"(?P<value>[A-Za-z0-9_/+=-]{16,})"
    r"(?P=quote)",
    re.IGNORECASE,
)

# Credential-ish key names for the unquoted assignment rule.
_CRED_KEY_NAMES = (
    r"password|passwd|secret|token|api[_-]?key|apikey|auth[_-]?key|"
    r"access[_-]?key|private[_-]?key|credential|api[_-]?secret|"
    r"access[_-]?token|auth[_-]?token|authorization|client[_-]?secret"
)

# Unquoted `password=mySuperSecretValue99` / `API_SECRET: supersecretvalue`:
# the value is a bare token of >= 16 chars (letters, digits, and a few
# password-safe punctuation marks -- no quotes, spaces, dots or slashes, so
# `password = get_password()` and file paths are never touched). The callback
# filters placeholders, URLs, file paths and repeated fillers.
_GENERIC_ASSIGNMENT_UNQUOTED_RE = re.compile(
    r"(?P<key>(?<![A-Za-z0-9_.\-])(?:" + _CRED_KEY_NAMES + r")(?![A-Za-z0-9_.\-])"
    r"\s*[:=]\s*)(?P<value>[A-Za-z0-9_!@#$%^&*\-]{16,})(?![.(\[])",
    re.IGNORECASE,
)

# Prose `Confirm the password is mySuperSecretValue99.` The value is a compact
# token with mixed character classes; trailing sentence punctuation is
# stripped before the length/mixed-class checks.
_PROSE_SECRET_RE = re.compile(
    r"(?P<prefix>(?<![A-Za-z0-9_.\-])"
    r"(?:password|passwd|api[_-]?key|api[_-]?secret|access[_-]?token|secret)"
    r"\s+is\s+)(?P<value>[A-Za-z0-9_!@#$%^&*\-]{16,})",
    re.IGNORECASE,
)

_PEM_END_RE = re.compile(
    r"-----END (?:RSA |EC |OPENSSH |DSA |PGP )?PRIVATE KEY-----")

_PLACEHOLDER_WORDS = (
    "your_", "your-", "yourkey", "changeme", "change_me", "change-me",
    "example", "placeholder", "dummy", "sample", "redacted", "replace_me",
    "replace-me", "insert_", "insert-", "not_a_real", "not-a-real",
    "fake_", "fake-", "test_", "test-",
)

# File names whose presence in a repository is itself a hygiene problem
# when `.gitignore` does not exclude them (derived from the canonical lists).
_SENSITIVE_FILE_NAMES = SENSITIVE_NAMES | {
    ".env", ".env.local", ".env.production", "id_rsa", "id_ed25519",
}
_ENV_TEMPLATE_NAMES = ENV_TEMPLATE_NAMES
_ACK_SUBPATH = Path(".pedacito") / "security_ack.json"
_ACK_RE = re.compile(r"\A[0-9a-f]{64}\Z")


@dataclass(frozen=True)
class SecretFinding:
    """One detected secret. Only `file`, `line`, `kind`, `masked_preview`
    and `fingerprint` are safe to serialise: raw match fields are excluded
    from repr and never leave the scanner."""

    file: str
    line: int
    kind: str
    masked_preview: str
    fingerprint: str
    # Internal redaction data. repr/compare off so logging a finding can
    # never print the raw secret.
    raw_match: str = field(default="", repr=False, compare=False)
    secret: str = field(default="", repr=False, compare=False)
    start: int = field(default=0, repr=False, compare=False)
    end: int = field(default=0, repr=False, compare=False)

    def to_dict(self) -> dict:
        return {
            "file": self.file,
            "line": self.line,
            "kind": self.kind,
            "masked_preview": self.masked_preview,
            "fingerprint": self.fingerprint,
        }

    # A few call sites prefer the longer name.
    as_dict = to_dict


@dataclass(frozen=True)
class SensitiveFileFinding:
    """A sensitive file that exists but is not excluded by `.gitignore`."""

    file: str
    kind: str
    detail: str = ""

    def to_dict(self) -> dict:
        return {"file": self.file, "kind": self.kind, "detail": self.detail}

    as_dict = to_dict


def _masked_preview(value: str, kind: str) -> str:
    """A safe snippet: a short head, an ellipsis, and the last four chars.
    PEM blocks show only their header (the body is the private material)."""
    value = " ".join(str(value or "").split())
    if kind == "private_key":
        return "-----BEGIN ... PRIVATE KEY-----"
    if len(value) <= 8:
        return "***"
    head_len = min(7, max(3, len(value) // 6))
    return f"{value[:head_len]}...{value[-4:]}"


def _looks_like_placeholder(value: str) -> bool:
    """True for obvious stand-ins, env lookups and documentation samples."""
    raw = str(value or "").strip()
    low = raw.lower()
    if not raw:
        return True
    if raw.startswith("<") and raw.endswith(">"):
        return True
    if low.startswith(("os.environ", "getenv(", "process.env", "${", "{{",
                       "env:", "$")):
        return True
    if low in {"changeme", "change_me", "password", "secret", "token",
               "example", "sample", "dummy", "xxxx", "xxx", "none", "null"}:
        return True
    if any(word in low for word in _PLACEHOLDER_WORDS):
        return True
    if re.fullmatch(r"[xX]+", raw) or re.fullmatch(r"\*+", raw):
        return True
    if raw.startswith("***") or "..." in raw or "\u2026" in raw:
        return True
    if re.fullmatch(r"\.+", raw):
        return True
    return False


_SYNTHETIC_CANARY_MARKER_RE = re.compile(
    r"(?i)(?:canary|dummy|fake|example|not[-_]a[-_]real|redacted|fixture|"
    r"placeholder|sample|test[_-]|[_-]test(?![A-Za-z]))")
_TEST_LIKE_CONTEXT_RE = re.compile(
    r"(?i)(?:\b(?:tests?|testing|pytest|specs?|fixtures?|canar(?:y|ies)|"
    r"redact(?:ed|ion)?|synthetic)\b|"
    r"(?:^|[/\\_.-])(?:tests?|specs?|fixtures?|canary)(?:[/\\_.-]|$))")


def _has_placeholder_padding(value: str) -> bool:
    """True for repeated-character / low-entropy placeholder token padding."""
    raw = str(value or "")
    if len(raw) < 10:
        return False
    if re.search(r"(.)\1{6,}", raw, re.DOTALL):
        return True
    if re.search(r"(.{2,4})\1{3,}", raw, re.DOTALL):
        return True
    unique = len(set(raw.lower()))
    return unique <= max(3, int(len(raw) * 0.18))


def is_synthetic_canary_finding(finding, text: str = "",
                                *, source_label: str = "",
                                test_context: bool | None = None) -> bool:
    """Tight classifier for clearly synthetic test/redaction canary fixtures.

    Requires an explicit synthetic marker (``canary``, ``test_``/``_test``,
    ``dummy``, ``fake``, ``example``, ``not-a-real``, ``redacted``,
    ``fixture``, ``placeholder``...) in the token or its source line/context,
    OR repeated-character placeholder padding in a test/redaction-fixture
    context.  A real provider-looking secret without one of those markers is
    never synthetic and keeps the full confirmation/redaction path.
    """
    value = str(getattr(finding, "secret", "") or
                getattr(finding, "raw_match", "") or "")
    line_text = ""
    body = str(text or "")
    if body:
        start = int(getattr(finding, "start", 0) or 0)
        start = max(0, min(start, len(body)))
        ls = body.rfind("\n", 0, start)
        le = body.find("\n", start)
        line_text = body[ls + 1:le if le != -1 else len(body)]
    # File-path tokens in a tool-call echo are test-file context, not a
    # synthetic marker on their own; strip them before explicit-marker checks
    # so a real provider key written to tests/test_x.py still blocks.
    context_for_marker = re.sub(
        r"(?<![A-Za-z0-9_])[A-Za-z0-9_./\\-]*(?:[/\\][A-Za-z0-9_./\\-]+"
        r"|\.[A-Za-z0-9]{1,8}\b)[A-Za-z0-9_./\\-]*",
        " ", line_text or "")
    hay = "\n".join((value, str(getattr(finding, "raw_match", "") or ""),
                     context_for_marker))
    if _SYNTHETIC_CANARY_MARKER_RE.search(hay):
        return True
    if test_context is None:
        test_context = bool(_TEST_LIKE_CONTEXT_RE.search(
            f"{source_label}\n{line_text}"))
    if test_context and _has_placeholder_padding(value):
        return True
    return False


def _strip_trailing_punct(value: str) -> str:
    """Drop sentence punctuation that trails a prose secret value."""
    return value.rstrip(".,;)")


def _mixed_char_classes(value: str) -> bool:
    """True when `value` uses at least two of lower/upper/digit classes, so a
    plain English word is never mistaken for a secret."""
    return (any(c.islower() for c in value)
            + any(c.isupper() for c in value)
            + any(c.isdigit() for c in value)) >= 2


def _unquoted_value_is_secret(value: str) -> bool:
    """Whether an unquoted `key=value` token is a real secret, not a
    placeholder, URL, file path or repeated filler."""
    if _looks_like_placeholder(value):
        return False
    if value.lower().startswith(("http://", "https://")):
        return False
    if "/" in value or "\\" in value:
        return False
    if not (re.search(r"[A-Za-z]", value) and re.search(r"\d", value)) \
            and len(set(value)) < 6:
        return False                     # a repeated filler, not a secret
    return True


def _fingerprint(source: str, kind: str, raw_match: str) -> str:
    material = f"{source}:{kind}:{raw_match}".encode("utf-8", "replace")
    return hashlib.sha256(material).hexdigest()


def _overlaps(start: int, end: int, spans) -> bool:
    return any(start < e and end > s for s, e in spans)


def _private_key_end(text: str, start: int) -> int:
    """End of a PEM private-key block, or end of contiguous key lines when unclosed."""
    m = _PEM_END_RE.search(text, start)
    if m:
        return m.end()
    pos = start
    n = len(text)
    while pos < n and text[pos] in " \t":
        pos += 1
    if pos < n and text[pos] in "\r\n":
        pos += 2 if text[pos:pos + 2] == "\r\n" else 1
    last_key_end = start
    saw_armor_header = False
    while pos < n:
        nl = text.find("\n", pos)
        line_end = nl if nl != -1 else n
        line = text[pos:line_end].rstrip("\r").strip(" \t")
        if not line:
            if saw_armor_header:
                saw_armor_header = False
                pos = line_end + 1 if nl != -1 else n
                continue
            break
        if re.fullmatch(r"[A-Za-z0-9+/=_-]+", line):
            saw_armor_header = False
            last_key_end = line_end
            pos = line_end + 1 if nl != -1 else n
            continue
        if re.fullmatch(r"(?:Proc-Type|DEK-Info):[^\r\n]+", line, re.IGNORECASE):
            saw_armor_header = True
            last_key_end = line_end
            pos = line_end + 1 if nl != -1 else n
            continue
        break
    return last_key_end


def scan_text_for_secrets(text: str, source_label: str = "<prompt>") -> list[SecretFinding]:
    """Find known high-confidence credentials in `text`.

    `source_label` is the relative file path, or `"<prompt>"` for text that
    is not a file. Findings are ordered by position and include a masked
    preview only; the raw match is kept in memory for redaction and is
    excluded from `SecretFinding.to_dict()`.
    """
    source = str(source_label or "<prompt>")
    body = str(text or "")
    if not body:
        return []

    candidates: list[tuple[int, int, int, int, str, str, str]] = []
    # (match_start, match_end, secret_start, secret_end, kind, raw, secret)
    occupied: list[tuple[int, int]] = []

    for kind, rx in _TOKEN_RULES:
        for m in rx.finditer(body):
            raw = m.group(0)
            start, end = m.start(), m.end()
            secret_start, secret_end = start, end
            if kind == "private_key":
                secret_end = _private_key_end(body, end)
                secret_end = max(secret_end, end)
            raw = body[start:end]
            candidates.append(
                (start, end, secret_start, secret_end, kind, raw,
                 body[secret_start:secret_end]))
            occupied.append((start, end))

    for m in _GENERIC_ASSIGNMENT_RE.finditer(body):
        start, end = m.start("value"), m.end("value")
        if _overlaps(start, end, occupied):
            continue                     # already reported by a token rule
        value = m.group("value")
        if _looks_like_placeholder(value):
            continue
        candidates.append(
            (m.start(), m.end(), start, end, "credential_assignment",
             m.group(0), value))

    for m in _GENERIC_ASSIGNMENT_UNQUOTED_RE.finditer(body):
        start, end = m.start("value"), m.end("value")
        if _overlaps(start, end, occupied):
            continue
        value = m.group("value")
        if not _unquoted_value_is_secret(value):
            continue
        candidates.append(
            (m.start(), m.end(), start, end, "credential_assignment",
             m.group(0), value))
        occupied.append((start, end))

    for m in _PROSE_SECRET_RE.finditer(body):
        start, end = m.start("value"), m.end("value")
        if _overlaps(start, end, occupied):
            continue
        value = _strip_trailing_punct(m.group("value"))
        if len(value) < 16 or not _mixed_char_classes(value) \
                or _looks_like_placeholder(value):
            continue
        candidates.append(
            (m.start(), m.end(), start, end, "credential_assignment",
             m.group(0), value))
        occupied.append((start, end))

    # Deduplicate identical spans and sort by position.
    seen: set[tuple[int, int, str]] = set()
    findings: list[SecretFinding] = []
    for match_start, match_end, sec_start, sec_end, kind, raw, secret in sorted(
            candidates, key=lambda c: (c[0], c[1], c[4])):
        key = (sec_start, sec_end, kind)
        if key in seen:
            continue
        seen.add(key)
        findings.append(SecretFinding(
            file=source,
            line=body.count("\n", 0, match_start) + 1,
            kind=kind,
            masked_preview=_masked_preview(secret, kind),
            fingerprint=_fingerprint(source, kind, raw),
            raw_match=raw,
            secret=secret,
            start=sec_start,
            end=sec_end,
        ))
    return findings


def _iter_workspace_files(root: Path):
    """Bounded text-ish file walk; ignores VCS/venv/build trees and the
    guard's own state directory. Symlinks and Windows junctions/reparse points
    are never followed, and every entry must resolve back inside `root`."""
    stack = [Path(root)]
    seen = 0
    while stack and seen < _MAX_SCAN_FILES:
        directory = stack.pop()
        try:
            entries = sorted(directory.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue
        for entry in entries:
            if seen >= _MAX_SCAN_FILES:
                return
            try:
                if not safe_tree_path(root, entry):
                    continue
                if entry.is_dir():
                    if entry.name.lower() not in _SKIP_SCAN_DIRS:
                        stack.append(entry)
                    continue
                if not entry.is_file():
                    continue
                if entry.stat().st_size > _MAX_SCAN_BYTES:
                    continue
                seen += 1
                yield entry
            except OSError:
                continue


def _read_scan_text(path: Path) -> str | None:
    try:
        with path.open("rb") as fh:
            data = fh.read(_MAX_SCAN_BYTES + 1)
    except OSError:
        return None
    if len(data) > _MAX_SCAN_BYTES or b"\x00" in data[:4096]:
        return None
    return data.decode("utf-8", errors="replace")


def scan_workspace_secrets(root, files=None) -> list[SecretFinding]:
    """Scan workspace files for credentials. `files` limits the scan to the
    named relative paths (used for a run's changed files); without it the
    whole tree is walked under the standard bounds."""
    if root is None:
        return []
    base = Path(str(root))
    if not base.is_dir():
        return []
    try:
        base_resolved = base.resolve()
    except OSError:
        return []
    if files is None:
        paths = list(_iter_workspace_files(base))
    else:
        paths = []
        for rel in files:
            rel = str(rel or "").strip()
            if not rel:
                continue
            candidate = Path(rel)
            if not candidate.is_absolute():
                candidate = base / candidate
            try:
                resolved = candidate.resolve()
                if not resolved.is_relative_to(base_resolved) or not resolved.is_file():
                    continue
                if resolved.stat().st_size > _MAX_SCAN_BYTES:
                    continue
            except OSError:
                continue
            paths.append(resolved)
    findings: list[SecretFinding] = []
    for path in paths:
        try:
            label = path.resolve().relative_to(base_resolved).as_posix()
        except (OSError, ValueError):
            label = path.name
        text = _read_scan_text(path)
        if text:
            findings.extend(scan_text_for_secrets(text, label))
    return findings


# --- `.pedacito/` artifact audit -------------------------------------------------

# The state subtrees the audit walks. Symlinks and Windows junctions inside
# `.pedacito/` are never followed outside it, so a planted link cannot pull an
# out-of-tree secret (or `/etc/passwd`) into a finding's source path.
_ARTIFACT_SUBDIRS = (
    "sessions", "events", "checkpoints", "backups", "scratch",
    "trajectories", "cache", "prompt_reports", "procs",
)
_MAX_ARTIFACT_FILES = 5000


def _iter_artifact_files(state: Path):
    """Bounded walk over `.pedacito/` state files, never following symlinks or
    junctions. Each yielded entry is a regular file resolved inside `state`."""
    try:
        state_resolved = state.resolve()
    except OSError:
        return
    stack = [Path(state)]
    seen = 0
    while stack and seen < _MAX_ARTIFACT_FILES:
        directory = stack.pop()
        try:
            entries = sorted(directory.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue
        for entry in entries:
            if seen >= _MAX_ARTIFACT_FILES:
                return
            try:
                if entry.is_symlink() or is_junction_or_reparse(entry):
                    continue                      # never follow a link/junction
                if entry.is_dir():
                    stack.append(entry)
                    continue
                if not entry.is_file():
                    continue
                resolved = entry.resolve()
                if not resolved.is_relative_to(state_resolved):
                    continue                      # containment: refuse escapes
                seen += 1
                yield resolved
            except OSError:
                continue


def audit_artifacts(root: Path) -> dict:
    """Audit `.pedacito/` state for unredacted secrets and sensitive filenames.

    Walks the state directory (sessions, events, checkpoints, backups, scratch,
    trajectories, cache, prompt_reports, procs) WITHOUT following symlinks or
    junctions that point outside it. Returns ``{ok, scanned_files, findings}``
    where each finding carries a masked preview only -- raw secrets never leave
    the scanner.
    """
    base = Path(root)
    state = base / ".pedacito"
    findings: list[dict] = []
    scanned = 0
    if not state.is_dir():
        return {"ok": True, "scanned_files": 0, "findings": findings}
    try:
        state_resolved = state.resolve()
    except OSError:
        state_resolved = state
    for path in _iter_artifact_files(state):
        try:
            rel = path.resolve().relative_to(state_resolved).as_posix()
        except (OSError, ValueError):
            continue
        # A secret/credential filename under state (e.g. a backed-up `.env`) is
        # itself a hygiene finding, reported without reading its bytes.
        if is_sensitive_path(path):
            scanned += 1
            findings.append({
                "file": rel,
                "line": 0,
                "kind": "sensitive_file",
                "masked_preview": "***",
                "fingerprint": "",
            })
            continue
        text = _read_scan_text(path)
        if text is None:
            continue
        scanned += 1
        for finding in scan_text_for_secrets(text, rel):
            findings.append(finding.to_dict())
    findings.sort(key=lambda f: (f.get("file") or "", f.get("line") or 0,
                                 f.get("kind") or ""))
    return {
        "ok": not findings,
        "scanned_files": scanned,
        "findings": findings,
    }


def _content_text(content) -> str:
    """Plain text of a message content field (string or multimodal list)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict):
                text = part.get("text")
                if isinstance(text, str):
                    parts.append(text)
            elif isinstance(part, str):
                parts.append(part)
        return "\n".join(parts)
    return ""


def scan_messages_for_secrets(messages, root=None) -> list[SecretFinding]:
    """Scan every message's text content and tool/function arguments for unacknowledged secrets."""
    findings: list[SecretFinding] = []
    for message in messages or []:
        if not isinstance(message, dict):
            continue
        text = _content_text(message.get("content"))
        if text:
            findings.extend(scan_text_for_secrets(text, "<prompt>"))
        tool_calls = message.get("tool_calls")
        if isinstance(tool_calls, list):
            for call in tool_calls:
                if not isinstance(call, dict):
                    continue
                fn = call.get("function")
                if isinstance(fn, dict):
                    args = fn.get("arguments")
                    if isinstance(args, str) and args:
                        findings.extend(scan_text_for_secrets(args, "<prompt>"))
        fn_call = message.get("function_call")
        if isinstance(fn_call, dict):
            args = fn_call.get("arguments")
            if isinstance(args, str) and args:
                findings.extend(scan_text_for_secrets(args, "<prompt>"))
    return unacknowledged_findings(findings, root)


def _ack_key(root) -> str:
    if root is None:
        return ""
    try:
        return str(Path(str(root)).expanduser().resolve())
    except (OSError, ValueError):
        return str(root)


def _session_ack_key(root) -> tuple[str, str] | str:
    """Scope in-memory acknowledgments by `(session_id, resolved_root)` when a
    `SessionContext` is active, falling back to `resolved_root` otherwise."""
    root_key = _ack_key(root)
    sess = session_ctx.current_session()
    if sess is not None and sess.session_id:
        return (sess.session_id, root_key)
    return root_key


_SESSION_ACK: OrderedDict = OrderedDict()
_ACK_LOCK = threading.RLock()
# Hard cap on the in-memory session-acknowledgment ledger (ARCH-23): a long-
# running daemon that touches many sessions/roots must not accumulate an
# unbounded set of acknowledgment sets. Least-recently-used entries evict first.
_SESSION_ACK_MAX = 512


def _ack_touch(key) -> None:
    """Mark `key` most-recently-used and evict the oldest past the cap."""
    _SESSION_ACK.move_to_end(key)
    while len(_SESSION_ACK) > _SESSION_ACK_MAX:
        _SESSION_ACK.popitem(last=False)


def _normalise_fingerprints(values) -> set[str]:
    out: set[str] = set()
    if isinstance(values, (str, SecretFinding)):
        values = [values]
    for item in values or ():
        raw = item.fingerprint if isinstance(item, SecretFinding) else str(item or "")
        raw = raw.strip().lower()
        if _ACK_RE.match(raw):
            out.add(raw)
    return out


def _read_ack_file(root) -> set[str]:
    path = Path(str(root)) / _ACK_SUBPATH
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    if isinstance(data, list):
        values = data
    elif isinstance(data, dict):
        values = data.get("acknowledged")
        if values is None:
            values = data.get("fingerprints")
        if not isinstance(values, list):
            values = []
    else:
        values = []
    return _normalise_fingerprints(values)


def load_acknowledged_fingerprints(root) -> set[str]:
    """Disk acknowledgments for `root` plus this session's in-memory set."""
    key = _session_ack_key(root)
    with _ACK_LOCK:
        session = set(_SESSION_ACK.get(key, set()))
        if key in _SESSION_ACK:
            _ack_touch(key)
    disk = _read_ack_file(root) if root is not None else set()
    return disk | session


def acknowledge_findings(root, fingerprints) -> set[str]:
    """Persist only SHA-256 fingerprints, never a raw secret.

    Returns the workspace's full acknowledged set. A missing/unwritable
    `.pedacito` is non-fatal: the in-memory session set still suppresses
    the warning for the rest of this session.
    """
    wanted = _normalise_fingerprints(fingerprints)
    key = _session_ack_key(root)
    # One lock covers the session set and the file so two threads answering
    # the same preflight cannot lose each other's fingerprints.
    with _ACK_LOCK:
        session = _SESSION_ACK.setdefault(key, set())
        session.update(wanted)
        _ack_touch(key)
        clear_security_cache(root)
        if root is None or not wanted:
            return load_acknowledged_fingerprints(root)
        path = Path(str(root)) / _ACK_SUBPATH
        merged = _read_ack_file(root) | session
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps(
                {"version": 1, "acknowledged": sorted(merged)},
                indent=1) + "\n"
            fileio.write_bytes(path, payload.encode("utf-8"))
        except OSError:
            # Keep the session acknowledgment even when the file cannot land.
            pass
        return merged


def unacknowledged_findings(findings, root=None) -> list[SecretFinding]:
    """`findings` minus fingerprints the user already acknowledged."""
    acked = load_acknowledged_fingerprints(root) if root is not None else set()
    return [f for f in findings or () if f.fingerprint not in acked]


def _redact_findings(text: str, findings) -> tuple[str, int]:
    spans = sorted({(f.start, f.end) for f in findings
                    if 0 <= f.start < f.end <= len(text)})
    if not spans:
        return text, 0
    merged: list[tuple[int, int]] = []
    for start, end in spans:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    out, pos = [], 0
    for start, end in merged:
        out.append(text[pos:start])
        out.append(REDACTED_SECRET)
        pos = end
    out.append(text[pos:])
    return "".join(out), len(merged)


def redact_secrets_in_text(text: str, root=None, *,
                           redact_acknowledged: bool = False) -> str:
    """Replace unacknowledged raw secrets with `<REDACTED_SECRET>`.

    With no `root` every detected secret is redacted (there is no
    acknowledgment store to consult). Pass `redact_acknowledged=True` to
    force redaction even for a finding the user marked as ignored.
    """
    body = str(text or "")
    findings = scan_text_for_secrets(body)
    if not findings:
        return body
    if root is not None and not redact_acknowledged:
        findings = unacknowledged_findings(findings, root)
    redacted, _count = _redact_findings(body, findings)
    return redacted


def redact_messages(messages, root=None, *, only_findings=None):
    """Return `(messages, count, findings)` with unacknowledged secrets
    replaced in every text content and tool/function argument field.

    ``only_findings`` (optional) restricts redaction to findings matching those
    fingerprints; used to auto-redact synthetic test canaries while leaving
    real credentials on the normal confirmation path.
    """
    out: list[dict] = []
    total = 0
    found: list[SecretFinding] = []
    acked = load_acknowledged_fingerprints(root) if root is not None else set()
    only_fps = None
    if only_findings is not None:
        only_fps = {
            (f.fingerprint if isinstance(f, SecretFinding)
             else str(getattr(f, "fingerprint", f) or ""))
            for f in only_findings
        }

    def _wanted(items):
        return [
            f for f in items
            if f.fingerprint not in acked
            and (only_fps is None or f.fingerprint in only_fps)
        ]

    for message in messages or []:
        if not isinstance(message, dict):
            out.append(message)
            continue
        copy = dict(message)
        content = copy.get("content")
        if isinstance(content, str):
            findings = _wanted(scan_text_for_secrets(content, "<prompt>"))
            if findings:
                copy["content"], count = _redact_findings(content, findings)
                total += count
                found.extend(findings)
        elif isinstance(content, list):
            parts = []
            changed = False
            for part in content:
                if isinstance(part, dict):
                    part = dict(part)
                    text = part.get("text")
                    if isinstance(text, str):
                        findings = _wanted(scan_text_for_secrets(
                            text, "<prompt>"))
                        if findings:
                            part["text"], count = _redact_findings(text, findings)
                            total += count
                            found.extend(findings)
                            changed = True
                parts.append(part)
            if changed:
                copy["content"] = parts
        tool_calls = copy.get("tool_calls")
        if isinstance(tool_calls, list):
            new_calls = []
            calls_changed = False
            for call in tool_calls:
                if isinstance(call, dict):
                    call_copy = dict(call)
                    fn = call_copy.get("function")
                    if isinstance(fn, dict):
                        args = fn.get("arguments")
                        if isinstance(args, str) and args:
                            findings = _wanted(scan_text_for_secrets(
                                args, "<prompt>"))
                            if findings:
                                fn_copy = dict(fn)
                                fn_copy["arguments"], count = _redact_findings(
                                    args, findings)
                                call_copy["function"] = fn_copy
                                total += count
                                found.extend(findings)
                                calls_changed = True
                    new_calls.append(call_copy)
                else:
                    new_calls.append(call)
            if calls_changed:
                copy["tool_calls"] = new_calls
        fn_call = copy.get("function_call")
        if isinstance(fn_call, dict):
            args = fn_call.get("arguments")
            if isinstance(args, str) and args:
                findings = _wanted(scan_text_for_secrets(
                    args, "<prompt>"))
                if findings:
                    fn_call_copy = dict(fn_call)
                    fn_call_copy["arguments"], count = _redact_findings(
                        args, findings)
                    copy["function_call"] = fn_call_copy
                    total += count
                    found.extend(findings)
        out.append(copy)
    return out, total, found


# --- automatic ingress sensitive-token filter (WP-9905A) ------------------

_INGRESS_URL_RX = re.compile(r"https?://[^\s<>\"'`]+", re.IGNORECASE)
_INGRESS_URL_TRAILING = ".,;:!?)]}>"
_INGRESS_CODE_RX = re.compile(
    r"(?<![A-Za-z0-9_])(?<!\d[-/])"
    r"(?:\d{4,8}|\d{2,4}[ -]\d{2,4})"
    r"(?![A-Za-z0-9_])(?![-/]?\d)"
)
_INGRESS_AUTH_CONTEXT_RX = re.compile(
    r"(?iu)\b(?:"
    r"verification|verify|verified|one[-\s]?time(?:\s+code|\s+passcode)?|"
    r"otp|2fa|mfa|two[-\s]?factor|security\s+code|"
    r"auth(?:entication)?\s+code|confirmation\s+code|login\s+code|"
    r"sign[-\s]?in\s+code|your\s+code\s+is|passcode|access\s+code|"
    r"recovery\s+code|sms\s+code|"
    r"c[oó]digo\s+de\s+verificaci[oó]n|c[oó]digo\s+de\s+seguridad|"
    r"c[oó]digo\s+temporal|c[oó]digo\s+de\s+confirmaci[oó]n|"
    r"c[oó]digo\s+de\s+acceso"
    r")\b"
)
_INGRESS_SECRET_PARAM_RX = re.compile(
    r"(?:token|otp|code|key|sig|signature|secret|magic|auth|reset|hash)",
    re.IGNORECASE,
)
_INGRESS_NON_AUTH_NEAR_RX = re.compile(
    r"(?iu)\b(?:port|ports|order|price|version|date|year|amount|total|cost|"
    r"qty|quantity|count|limit|size|bytes|chars|tokens|milliseconds|ms|"
    r"seconds|user_id|uid|gid|pid)\b[^\d]{0,12}$"
)


def _ingress_url_is_sensitive(url: str) -> bool:
    """True when `url` looks like a password-reset or magic-login link."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower()
    path = (parsed.path or "").lower()
    query = parsed.query or ""
    try:
        pairs = parse_qsl(query, keep_blank_values=True)
    except Exception:
        pairs = []
    param_names = [str(name or "").lower() for name, _ in pairs]

    host_path = host + path
    pw_kw = re.search(
        r"(reset|password|passwd|recover|forgot)",
        host_path + "?" + query.lower(),
        re.IGNORECASE,
    )
    if pw_kw:
        reset_path = bool(re.search(
            r"(reset|recover|forgot)", path, re.IGNORECASE))
        token_param = any(
            _INGRESS_SECRET_PARAM_RX.search(name) for name in param_names)
        if reset_path or token_param:
            return True

    magic_kw = re.search(
        r"(magic|login|signin|sign-in|auth|verify|verification)",
        host_path,
        re.IGNORECASE,
    )
    secret_param = any(
        _INGRESS_SECRET_PARAM_RX.search(name) for name in param_names)
    if magic_kw and secret_param:
        return True
    if re.search(r"(^|/)magic(?:$|/|[-_.])", path):
        return True
    if "/auth/verify" in path:
        return True
    return False


def _redact_ingress_urls(text: str) -> str:
    def _replace(match):
        candidate = match.group(0)
        core = candidate
        suffix = ""
        while core and core[-1] in _INGRESS_URL_TRAILING:
            suffix = core[-1] + suffix
            core = core[:-1]
        if not core or not _ingress_url_is_sensitive(core):
            return candidate
        return INGRESS_REDACTED + suffix

    return _INGRESS_URL_RX.sub(_replace, text)


def _ingress_code_is_auth_context(text: str, start: int, end: int,
                                  code: str) -> bool:
    digits = re.sub(r"\D", "", code)
    if not (4 <= len(digits) <= 8):
        return False
    # Do not touch values that are clearly part of a date or a trailing
    # identifier/number run even if a nearby word happens to look auth-like.
    before_char = text[start - 1] if start > 0 else ""
    after_char = text[end] if end < len(text) else ""
    if before_char.isdigit() or after_char.isdigit():
        return False
    left_raw = text[max(0, start - 80):start]
    right_raw = text[end:min(len(text), end + 80)]
    # Keep context nearby in the same sentence/clause: an auth phrase in a
    # previous sentence must not redact an unrelated port/price/version later.
    left_window = re.split(r"[\n.!?]", left_raw)[-1]
    right_window = re.split(r"[\n.!?]", right_raw)[0]
    if _INGRESS_AUTH_CONTEXT_RX.search(left_window + "\ufffd" + right_window):
        pass
    else:
        return False
    # Explicit non-auth numeric contexts win over a nearby auth word.
    if _INGRESS_NON_AUTH_NEAR_RX.search(left_window[-40:]):
        return False
    # Protect ordinary code constants assigned to a non-auth identifier, e.g.
    # `x = 123456` or `MAX_VALUE = 654321`.
    stripped_left = left_window.rstrip()
    if stripped_left.endswith(("=", ":=")):
        token = re.search(r"([A-Za-z_][A-Za-z0-9_]*)\s*:?=\s*$",
                          left_window)
        name = token.group(1) if token else ""
        if not re.search(
                r"(?i)(otp|code|pin|token|passcode|2fa|mfa|verif|auth)",
                name):
            return False
    return True


def filter_ingress_sensitive_tokens(text: str) -> str:
    """Strip OTP/2FA codes and password-reset/magic-login links from text.

    Always-on, idempotent, and deliberately conservative: OTP-like digit runs
    are redacted only when nearby prose names an auth/verification code
    context (English or Spanish) and are not ordinary code constants or
    dates; sensitive URLs are replaced whole while trailing punctuation is
    preserved. Non-string inputs pass through unchanged.
    """
    if not isinstance(text, str):
        return text
    if not text:
        return text
    filtered = _redact_ingress_urls(text)
    out: list[str] = []
    pos = 0
    for match in _INGRESS_CODE_RX.finditer(filtered):
        start, end = match.span()
        code = match.group(0)
        if not _ingress_code_is_auth_context(filtered, start, end, code):
            continue
        out.append(filtered[pos:start])
        out.append(INGRESS_REDACTED)
        pos = end
    if not out:
        return filtered
    out.append(filtered[pos:])
    return "".join(out)


redact_ingress_tokens = filter_ingress_sensitive_tokens


# --- .gitignore hygiene -------------------------------------------------

def _gitignore_patterns(root: Path) -> list[str]:
    path = Path(root) / ".gitignore"
    try:
        # `utf-8-sig` drops a leading UTF-8 BOM (PowerShell `Set-Content
        # -Encoding utf8` prepends one), so line 1 (`\ufeff.env`) still matches
        # `.env` (R2-UI-06).
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return []
    return [ln.strip() for ln in text.splitlines()
            if ln.strip() and not ln.lstrip().startswith("#")]


def _pattern_matches(rel: str, pattern: str) -> bool:
    """Practical gitignore matching for the paths this guard checks."""
    pat = pattern.strip()
    if not pat:
        return False
    if pat.startswith("!"):
        return False
    pat = pat.strip()
    if pat.startswith("/"):
        pat = pat[1:]
    dir_only = pat.endswith("/")
    pat = pat.rstrip("/")
    if not pat:
        return False
    parts = PurePosixPath(rel).parts
    if not parts:
        return False
    if "/" in pat:
        # Anchored or path-shaped: match the whole relative path or a
        # directory prefix (a trailing "/" is the usual directory form).
        if fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(rel, f"**/{pat}"):
            return True
        for i in range(1, len(parts)):
            prefix = "/".join(parts[:i])
            if fnmatch.fnmatch(prefix, pat):
                return True
        return False
    # A bare name matches a component at any depth.
    matched = any(fnmatch.fnmatch(part, pat) for part in parts)
    if not matched and dir_only:
        return False
    return matched


def _path_ignored(root: Path, rel: str) -> bool:
    ignored = False
    for raw in _gitignore_patterns(root):
        negated = raw.startswith("!")
        pattern = raw[1:] if negated else raw
        if _pattern_matches(str(rel), pattern):
            ignored = not negated
    return ignored


def _sensitive_file_kind(name: str) -> str:
    low = name.lower()
    if low == ".env" or low.startswith(".env.") or low.endswith(".env"):
        return "unignored_env"
    if (low.startswith("id_")
            or low.endswith((".pem", ".key", ".p12", ".pfx", ".jks", ".kdbx"))):
        return "unignored_private_key"
    return "unignored_credentials"


def check_git_secret_hygiene(root) -> list[SensitiveFileFinding]:
    """Sensitive files present in the workspace but not ignored by
    `.gitignore`. Empty when there is nothing to fix (or no workspace)."""
    if root is None:
        return []
    base = Path(str(root))
    if not base.is_dir():
        return []
    try:
        base_resolved = base.resolve()
    except OSError:
        return []
    out: list[SensitiveFileFinding] = []
    seen: set[str] = set()
    for path in _iter_workspace_files(base):
        name = path.name
        try:
            rel = path.resolve().relative_to(base_resolved).as_posix()
        except (OSError, ValueError):
            rel = name
        if not is_sensitive_path(rel):
            continue
        if rel in seen:
            continue
        seen.add(rel)
        if _path_ignored(base, rel):
            continue
        out.append(SensitiveFileFinding(
            file=rel,
            kind=_sensitive_file_kind(name),
            detail=f"{rel} exists but .gitignore does not exclude it",
        ))
    return sorted(out, key=lambda f: f.file)


def ensure_gitignore_entries(root, patterns=None) -> list[str]:
    """Append missing sensitive-file patterns to the workspace's
    `.gitignore`; returns only the patterns actually written."""
    if root is None:
        return []
    patterns = list(patterns) if patterns is not None else [".env", ".env.*"]
    patterns = [str(p).strip() for p in patterns if str(p).strip()]
    if not patterns:
        return []
    base = Path(str(root))
    if not base.is_dir():
        return []
    path = base / ".gitignore"
    try:
        # `utf-8-sig` drops a leading UTF-8 BOM so line 1 matches cleanly
        # (R2-UI-06).
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        text = ""
    existing = {ln.strip() for ln in text.splitlines()
                if ln.strip() and not ln.lstrip().startswith("#")}

    def covered(pattern: str) -> bool:
        if pattern in existing or pattern.rstrip("/") in existing:
            return True
        # A broader existing pattern (".env*", "*.env") already covers it.
        for line in existing:
            if line.startswith("!"):
                continue
            probe = line[1:] if line.startswith("/") else line
            if fnmatch.fnmatch(pattern.rstrip("/"), probe.rstrip("/")):
                return True
        return False

    to_add = [p for p in patterns if not covered(p)]
    if not to_add:
        return []
    try:
        with path.open("a", encoding="utf-8") as fh:
            if text and not text.endswith("\n"):
                fh.write("\n")
            if text:
                fh.write("\n")
            fh.write("# Pedacito: keep secret files out of git\n")
            for pattern in to_add:
                fh.write(f"{pattern}\n")
    except OSError:
        return []
    clear_security_cache(root)
    return to_add


# --- status, notifications and outbound policy --------------------------

_STATUS_CACHE: OrderedDict = OrderedDict()
_STATUS_LOCK = threading.Lock()
_STATUS_TTL = 120.0
_STATUS_PRUNE_TTL = 1200.0
# Hard cap on the GUI status payload cache (ARCH-23): a daemon polling many
# roots must not grow an unbounded entry list. Least-recently-used entries
# evict first, in addition to the per-entry TTL.
_STATUS_CACHE_MAX = 256
_STATUS_GEN: dict[str, int] = {}
_STATUS_INFLIGHT: dict[str, tuple[int, threading.Event]] = {}


def _status_touch(key) -> None:
    """Mark `key` most-recently-used and evict the oldest past the cap."""
    _STATUS_CACHE.move_to_end(key)
    while len(_STATUS_CACHE) > _STATUS_CACHE_MAX:
        _STATUS_CACHE.popitem(last=False)


def _status_prune() -> None:
    """Drop long-expired entries, oldest first (an OrderedDict preserves the
    insertion order, so the earliest entries are the oldest)."""
    now = time.monotonic()
    expired = [k for k, entry in _STATUS_CACHE.items()
               if now - entry[0] > _STATUS_PRUNE_TTL]
    for k in expired:
        _STATUS_CACHE.pop(k, None)


def _status_workspace_file_sig(base: Path) -> tuple:
    """Fast bounded file-metadata signature for the secret scanner's workspace.

    Mirrors `_iter_workspace_files` filters/caps (`_SKIP_SCAN_DIRS`,
    `_MAX_SCAN_FILES`, `_MAX_SCAN_BYTES`, never following symlinks/junctions)
    without `resolve()` on every entry, keeping GUI `/api/state` polling cheap.
    """
    workspace: list[tuple[str, int, int]] = []
    stack: list[tuple[Path, str]] = [(base, "")]
    seen = 0
    dirs_seen = 0
    while stack and seen < _MAX_SCAN_FILES and dirs_seen < _MAX_SCAN_FILES:
        directory, prefix = stack.pop()
        dirs_seen += 1
        try:
            entries = sorted(os.scandir(directory),
                             key=lambda e: e.name.lower())
        except OSError:
            continue
        for entry in entries:
            if seen >= _MAX_SCAN_FILES:
                break
            try:
                if entry.is_symlink():
                    continue
                if os.name == "nt" and is_junction_or_reparse(
                        Path(entry.path)):
                    continue
                name = entry.name
                rel = f"{prefix}/{name}" if prefix else name
                if entry.is_dir(follow_symlinks=False):
                    if name.lower() not in _SKIP_SCAN_DIRS:
                        stack.append((Path(entry.path), rel))
                    continue
                if not entry.is_file(follow_symlinks=False):
                    continue
                st = entry.stat(follow_symlinks=False)
                if st.st_size > _MAX_SCAN_BYTES:
                    continue
                seen += 1
                workspace.append((rel, st.st_mtime_ns, st.st_size))
            except OSError:
                continue
    workspace.sort(key=lambda item: item[0])
    return tuple(workspace)


def _status_stat_sig(root) -> tuple:
    """Bounded stat signature over files that alter workspace security status.

    Includes the fixed `.gitignore`/ack/git files plus the scanned workspace
    file metadata (same skip dirs, size cap and `_MAX_SCAN_FILES` bound as the
    secret scan), so newly added, removed or modified workspace files (e.g.
    `.env`) invalidate the stale-while-revalidate status cache promptly.
    Stat failures are fail-safe: unreadable entries are skipped/None rather
    than raising.
    """
    if root is None:
        return ()
    base = Path(root)
    sig: list = []
    for rel in (
        Path(".gitignore"),
        Path(".pedacito") / "security_ack.json",
        Path(".git") / "HEAD",
        Path(".git") / "index",
    ):
        try:
            st = (base / rel).stat()
            sig.append((st.st_mtime_ns, st.st_size))
        except OSError:
            sig.append(None)
    try:
        sig.append(("workspace", _status_workspace_file_sig(base)))
    except Exception:
        # Fail safe: an unreadable workspace gets a stable sentinel so the
        # cache revalidates instead of crashing the status poll.
        sig.append(("workspace", None))
    return tuple(sig)


def _copy_status_payload(payload: dict, cfg) -> dict:
    """Return a fresh copy of a cached status payload with current `mode`."""
    out = dict(payload)
    out["mode"] = outbound_mode(cfg)
    out["findings"] = [dict(f) for f in (payload.get("findings") or ())]
    out["unignored_sensitive_files"] = [
        dict(h) for h in (payload.get("unignored_sensitive_files") or ())
    ]
    out["unignored_env"] = list(payload.get("unignored_env") or ())
    return out


def outbound_mode(cfg) -> str:
    """The workspace's outbound policy, normalised to a known value."""
    mode = str(getattr(cfg, "security_outbound_mode", "warn") or "warn").strip().lower()
    return mode if mode in OUTBOUND_MODES else "warn"


def clear_security_cache(root=None) -> None:
    """Drop cached status (after a run, an acknowledgment, or a fix)."""
    with _STATUS_LOCK:
        if root is None:
            _STATUS_CACHE.clear()
            for k in list(_STATUS_GEN):
                _STATUS_GEN[k] = _STATUS_GEN[k] + 1
            return
        key = _ack_key(root)
        _STATUS_CACHE.pop(key, None)
        _STATUS_GEN[key] = _STATUS_GEN.get(key, 0) + 1


def _status_payload(root, cfg, findings, hygiene) -> dict:
    mode = outbound_mode(cfg)
    return {
        "root": str(root) if root is not None else "",
        "mode": mode,
        "findings": [f.to_dict() for f in findings],
        "unignored_sensitive_files": [h.to_dict() for h in hygiene],
        "unignored_env": [h.file for h in hygiene
                          if h.kind == "unignored_env"],
        "secrets_found": bool(findings),
        "env_unignored": bool(hygiene),
        "count": len(findings),
    }


def _compute_status_payload(root, cfg, files=None) -> dict:
    findings = unacknowledged_findings(
        scan_workspace_secrets(root, files=files), root)
    hygiene = check_git_secret_hygiene(root)
    return _status_payload(root, cfg, findings, hygiene)


def _finish_inflight(key: str, gen: int, ev: threading.Event,
                     payload: dict | None, sig: tuple) -> None:
    try:
        with _STATUS_LOCK:
            cur = _STATUS_INFLIGHT.get(key)
            if cur is not None and cur[1] is ev:
                _STATUS_INFLIGHT.pop(key, None)
            if payload is not None and _STATUS_GEN.get(key, 0) == gen:
                _STATUS_CACHE[key] = (time.monotonic(), payload, sig)
                _status_touch(key)
                _status_prune()
    finally:
        ev.set()


def _bg_refresh_status(key: str, root, cfg, gen: int,
                       ev: threading.Event) -> None:
    payload = None
    sig = ()
    try:
        payload = _compute_status_payload(root, cfg, files=None)
        sig = _status_stat_sig(root)
    except Exception:
        payload = None
    finally:
        _finish_inflight(key, gen, ev, payload, sig)


def _schedule_bg_refresh_locked(key: str, root, cfg) -> None:
    """Spawn at most one background scan per `(key, gen)`. Caller holds `_STATUS_LOCK`."""
    gen = _STATUS_GEN.get(key, 0)
    inflight = _STATUS_INFLIGHT.get(key)
    if inflight is not None and inflight[0] == gen:
        return
    ev = threading.Event()
    _STATUS_INFLIGHT[key] = (gen, ev)
    t = threading.Thread(
        target=_bg_refresh_status,
        args=(key, root, cfg, gen, ev),
        daemon=True,
        name="pedacito-sec-scan",
    )
    t.start()


def security_status(root, cfg=None, files=None, use_cache: bool = False) -> dict:
    """Workspace security summary: unacknowledged secrets plus unignored
    sensitive files. `files` limits the secret scan to a run's changed
    files; `use_cache` is for the GUI's stale-while-revalidate polling."""
    if files is not None or root is None:
        return _compute_status_payload(root, cfg, files=files)
    key = _ack_key(root)
    cur_sig = _status_stat_sig(root)
    if use_cache:
        with _STATUS_LOCK:
            entry = _STATUS_CACHE.get(key)
            if entry is not None:
                stamp, payload, cached_sig = entry
                _status_touch(key)
                if (time.monotonic() - stamp <= _STATUS_TTL
                        and cached_sig == cur_sig):
                    return _copy_status_payload(payload, cfg)
                _schedule_bg_refresh_locked(key, root, cfg)
                out = _copy_status_payload(payload, cfg)
                out["stale"] = True
                return out
            _schedule_bg_refresh_locked(key, root, cfg)
            out = _status_payload(root, cfg, [], [])
            out["stale"] = True
            out["scanning"] = True
            return out

    # Explicit / synchronous scan with single-flight coalescing per (key, gen).
    ev: threading.Event | None = None
    is_owner = False
    with _STATUS_LOCK:
        gen = _STATUS_GEN.get(key, 0)
        inflight = _STATUS_INFLIGHT.get(key)
        if inflight is not None and inflight[0] == gen:
            ev = inflight[1]
        else:
            ev = threading.Event()
            _STATUS_INFLIGHT[key] = (gen, ev)
            is_owner = True

    if not is_owner and ev is not None:
        ev.wait(timeout=30.0)
        with _STATUS_LOCK:
            entry = _STATUS_CACHE.get(key)
            if entry is not None:
                _status_touch(key)
                return _copy_status_payload(entry[1], cfg)
        # Fallback if the owner failed or cache was cleared mid-wait.
        return _compute_status_payload(root, cfg, files=None)

    payload = None
    sig = ()
    try:
        payload = _compute_status_payload(root, cfg, files=None)
        sig = _status_stat_sig(root)
        return _copy_status_payload(payload, cfg)
    finally:
        assert ev is not None
        _finish_inflight(key, gen, ev, payload, sig)


def format_finding(finding) -> str:
    """One-line, masked finding suitable for a terminal or GUI banner."""
    if isinstance(finding, dict):
        return (f"{finding.get('file', '?')}:{finding.get('line', '?')} "
                f"[{finding.get('kind', '?')}] "
                f"{finding.get('masked_preview', '***')}")
    return (f"{finding.file}:{finding.line} [{finding.kind}] "
            f"{finding.masked_preview}")


def emit_post_run_notice(root, cfg=None, files=None) -> dict:
    """Scan after a run and emit a non-blocking `security_notice` event.

    Returns the same payload `security_status` reports. The event only
    carries masked findings; raw secrets never enter the event log.
    """
    status = security_status(root, cfg, files=files, use_cache=False)
    clear_security_cache(root)
    if not (status["secrets_found"] or status["env_unignored"]):
        return status
    message = (f"{status['count']} unacknowledged secret(s) and "
               f"{len(status['unignored_env'])} unignored .env file(s) "
               "detected in the workspace")
    try:
        from . import events as events_mod
        events_mod.get(root, cfg).emit(
            "security_notice",
            message=message,
            findings=status["findings"],
            unignored_env=status["unignored_env"],
        )
    except Exception:
        pass
    return status
