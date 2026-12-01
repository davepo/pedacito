"""Load the machine-managed policy ceiling.

The managed file is deliberately separate from project policy files: it is an
administrator-controlled upper bound and is never written by Pedacito.
"""

from __future__ import annotations

import os
import tomllib
from pathlib import Path
from typing import Any

from . import security

MAX_MANAGED_POLICY_BYTES = 1_000_000


def managed_policy_path() -> Path:
    """Return the managed policy location for this host.

    ``PEDACITO_MANAGED_POLICY`` is an explicit administrator override. The
    platform defaults follow the system-wide configuration locations.
    """
    override = os.environ.get("PEDACITO_MANAGED_POLICY", "").strip()
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        program_data = Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData"))
        return program_data / "pedacito" / "managed_policy.toml"
    return Path(os.sep) / "etc" / "pedacito" / "managed_policy.toml"


def load_managed_policy() -> dict[str, Any]:
    """Read and parse the managed policy, failing closed on malformed input.

    A missing managed policy is equivalent to an empty policy. Parse, encoding,
    and size errors are represented as ``_schema_error`` for PolicyEngine to
    fail closed on mutating capabilities.
    """
    path = managed_policy_path()
    if path.is_symlink() or security.is_junction_or_reparse(path):
        return {"_schema_error": "managed policy may not be a symlink or reparse point"}
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return {}
    except OSError as exc:
        return {"_schema_error": f"cannot read managed policy: {type(exc).__name__}"}
    if len(raw) > MAX_MANAGED_POLICY_BYTES:
        return {"_schema_error": "managed policy exceeds the size limit"}
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return {"_schema_error": "managed policy must be UTF-8 TOML"}
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return {"_schema_error": "managed policy is not valid UTF-8"}
    try:
        parsed = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        return {"_schema_error": f"invalid managed policy TOML: {exc}"}
    if not isinstance(parsed, dict):
        return {"_schema_error": "managed policy root must be a table"}
    return parsed


__all__ = ["managed_policy_path", "load_managed_policy"]
