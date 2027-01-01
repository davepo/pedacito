#!/usr/bin/env python3
"""WP-9707 Fast-Track shared preflight and stage dispatcher.

Implements the Plan 08 / 15-round fast-track contract:
  * disk-backed scratch + free-space refusal (never falls back to /tmp)
  * exact wheel SHA-256 verification
  * ONE immutable read-only shared venv reused across all lanes
  * Gate 0 fail-fast, Stage B parallel non-GPU lanes, optional C/D helpers
  * negative-control injection stopping before Stage B

Only Python's standard library is used.  Candidate code is never imported
from the source tree; every candidate interaction runs through subprocesses
from the installed wheel in the shared venv.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

STAGES = ("preflight", "gate0", "lanes", "gpu", "sh",
          "sh_orchestrated", "sh-orchestrated", "all")
DEFAULT_MIN_FREE_GB = 15.0
MAX_LANES_TIMEOUT_S = 1080.0
EVIDENCE_STORE = Path(
    "/mnt/hdd/projects/reference/cross-version/dogfooding_reference/"
    "dogfood-regression-evidence/evidence.py"
)
REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_DIR = Path(__file__).resolve().parent

# Hosted credential variables stripped from every isolated child environment.
_HOSTED_ENV_KEYS = (
    "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "DEEPSEEK_API_KEY",
    "GEMINI_API_KEY", "GOOGLE_API_KEY", "DASHSCOPE_API_KEY",
    "OPENROUTER_API_KEY", "MISTRAL_API_KEY", "GROQ_API_KEY",
    "XAI_API_KEY", "TOGETHER_API_KEY", "FIREWORKS_API_KEY",
    "MOONSHOT_API_KEY", "PERPLEXITY_API_KEY", "COHERE_API_KEY",
)
_STRIP_ENV_KEYS = (
    "PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "PYTHONSTARTUP",
    "PYTHONUSERBASE", "PYTHONEXECUTABLE", "CONDA_PREFIX",
)
_FORBIDDEN_FSTYPES = frozenset({
    "tmpfs", "ramfs", "devtmpfs", "proc", "sysfs", "cgroup", "cgroup2",
    "devpts", "mqueue", "hugetlbfs", "debugfs", "tracefs", "pstore",
    "efivarfs", "autofs", "rpc_pipefs", "nsfs", "bpf",
})


def sha256_file(path: Path | str) -> str:
    """Return the lowercase SHA-256 digest of *path*."""
    h = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


# ------------------------------------------------- manifest.json consistency
MANIFEST_NAME = "manifest.json"
_SHA256_RE = re.compile(r"\b[0-9a-f]{64}\b")


def _strict_sha256(value: Any) -> str:
    text = str(value or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", text):
        return ""
    return text


def _sha_from_wheel_file(path: Path) -> tuple[str, str]:
    try:
        raw = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return "", f"cannot read wheel.sha256 {path}: {exc}"
    matches = sorted(set(_SHA256_RE.findall(raw.lower())))
    if len(matches) != 1:
        return "", (f"wheel.sha256 {path} must contain exactly one "
                    f"SHA-256 (found {len(matches)})")
    return matches[0], ""


def _manifest_candidates(*paths: Any) -> list[Path]:
    out: list[Path] = []
    seen: set[str] = set()
    for item in paths:
        if not item:
            continue
        p = Path(item).expanduser()
        if p.name == MANIFEST_NAME:
            cand = p
        elif p.is_file() or p.suffix:
            cand = p.parent / MANIFEST_NAME
        else:
            cand = p / MANIFEST_NAME
        if not cand.is_file():
            continue
        try:
            key = str(cand.resolve())
        except OSError:
            key = str(cand)
        if key not in seen:
            seen.add(key)
            out.append(cand)
    return out


def find_manifest(*paths: Any) -> Path | None:
    """Return the first manifest.json found at *paths* (files or directories)."""
    hits = _manifest_candidates(*paths)
    return hits[0] if hits else None


def _venv_direct_url_sha(venv_path: Path) -> str | None:
    if not venv_path.is_dir():
        return None
    patterns = (
        "lib/python*/site-packages/pedacito-*.dist-info/direct_url.json",
        "Lib/site-packages/pedacito-*.dist-info/direct_url.json",
    )
    for pattern in patterns:
        for path in sorted(venv_path.glob(pattern)):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            hashes = ((data.get("archive_info") or {}).get("hashes") or {})
            sha = _strict_sha256(hashes.get("sha256"))
            if sha:
                return sha
    return None


def validate_manifest_consistency(
    manifest_path: Path | str,
    wheel_sha256: str | None = None,
    *,
    shared_venv: str | None = None,
    wheel_sha_files: tuple[Any, ...] = (),
) -> tuple[bool, str]:
    """Return (ok, detail) for manifest.json wheel-hash pointer consistency.

    Fail-closed validation of ``wheel.sha256`` (when present), ``shared_venv``
    and ``evidence.final_wheel_sha256`` against the actual/expected wheel SHA.
    Exposed as an importable helper so negative-control tests can exercise it
    without building a venv or launching the runner.
    """
    try:
        path = Path(manifest_path)
        if not path.is_file() or path.is_symlink():
            return False, f"manifest.json missing or linked: {path}"
        try:
            manifest = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            return False, f"manifest.json unreadable ({path}): {exc}"
        if not isinstance(manifest, dict):
            return False, f"manifest.json must be a JSON object: {path}"

        expected = ""
        if wheel_sha256 is not None and str(wheel_sha256).strip():
            expected = _strict_sha256(wheel_sha256)
            if not expected:
                return False, (f"invalid expected wheel SHA-256: "
                               f"{wheel_sha256!r}")

        wheel = manifest.get("wheel")
        if wheel is not None:
            if not isinstance(wheel, dict):
                return False, "manifest.json 'wheel' must be an object"
            manifest_wheel = _strict_sha256(wheel.get("sha256"))
            if not manifest_wheel:
                return False, ("manifest.json wheel.sha256 missing or not a "
                               "64-char SHA-256")
            if not expected:
                expected = manifest_wheel
            if manifest_wheel != expected:
                return False, (
                    "manifest.json wheel.sha256 mismatch: manifest="
                    f"{manifest_wheel} expected={expected} (stale pointer)")

        files = [path.parent / "wheel.sha256"]
        files.extend(Path(p).expanduser() for p in wheel_sha_files if p)
        for sha_file in files:
            if not sha_file.is_file():
                continue
            if sha_file.is_symlink():
                return False, f"refusing linked wheel.sha256: {sha_file}"
            file_sha, err = _sha_from_wheel_file(sha_file)
            if err:
                return False, f"{err} (fail closed)"
            if not expected:
                expected = file_sha
            if file_sha != expected:
                return False, (
                    f"wheel.sha256 mismatch at {sha_file}: file={file_sha} "
                    f"expected={expected} (stale pointer)")

        if not expected:
            return False, (
                "manifest.json consistency needs an expected wheel SHA-256 "
                "(run wheel sha, manifest wheel.sha256, or wheel.sha256 file)")

        evidence = manifest.get("evidence")
        if not isinstance(evidence, dict):
            return False, "manifest.json 'evidence' object missing (fail closed)"
        final_sha = _strict_sha256(evidence.get("final_wheel_sha256"))
        if not final_sha:
            return False, (
                "manifest.json evidence.final_wheel_sha256 missing or not a "
                "64-char SHA-256 (fail closed)")
        if final_sha != expected:
            return False, (
                "manifest.json evidence.final_wheel_sha256 mismatch: "
                f"manifest={final_sha} expected={expected} (stale pointer)")

        shared = manifest.get("shared_venv")
        shared_text = str(shared or "").strip()
        if not shared_text:
            return False, "manifest.json shared_venv missing/empty (fail closed)"
        if shared_venv is not None and shared_text != str(shared_venv):
            return False, (
                "manifest.json shared_venv mismatch: manifest="
                f"{shared_text!r} expected={str(shared_venv)!r}")
        recorded = _venv_direct_url_sha(Path(shared_text))
        if recorded is not None:
            if recorded != expected:
                return False, (
                    f"manifest.json shared_venv {shared_text!r} installs "
                    f"wheel {recorded} != expected {expected} (stale pointer)")
        elif expected[:12] not in shared_text.lower():
            return False, (
                f"manifest.json shared_venv {shared_text!r} does not match "
                f"current wheel sha prefix {expected[:12]} (stale pointer)")
        return True, (
            f"manifest.json consistent: wheel={expected[:12]} "
            f"shared_venv={shared_text} final_wheel={final_sha[:12]}")
    except Exception as exc:  # noqa: BLE001 - helper always fails closed
        return False, f"manifest.json validation error: {type(exc).__name__}: {exc}"


check_manifest_consistency = validate_manifest_consistency
verify_manifest_consistency = validate_manifest_consistency
validate_manifest = validate_manifest_consistency
validate_manifest_wheel_hashes = validate_manifest_consistency


def assert_manifest_consistency(
    manifest_path: Path | str,
    wheel_sha256: str | None = None,
    *,
    shared_venv: str | None = None,
    wheel_sha_files: tuple[Any, ...] = (),
) -> str:
    """Raise RuntimeError unless *manifest_path* is consistent."""
    ok, detail = validate_manifest_consistency(
        manifest_path, wheel_sha256, shared_venv=shared_venv,
        wheel_sha_files=wheel_sha_files)
    if not ok:
        raise RuntimeError(detail)
    return detail


def _manifest_check_for_paths(
    paths: tuple[Any, ...],
    wheel_sha256: str,
    *,
    explicit: Any = None,
) -> tuple[Path | None, str]:
    """Validate the nearest manifest.json if any exists; None = no manifest."""
    hits = _manifest_candidates(*paths)
    if not hits:
        if explicit:
            raise RuntimeError(f"manifest.json not found: {explicit}")
        return None, ""
    extra = []
    for item in paths:
        if not item:
            continue
        p = Path(item).expanduser()
        _dir = p if p.is_dir() else p.parent
        extra.append(_dir / "wheel.sha256")
    details = []
    for found in hits:
        details.append(assert_manifest_consistency(
            found, wheel_sha256, wheel_sha_files=tuple(extra)))
    return hits[0], "; ".join(details)


def _existing_ancestor(path: Path) -> Path:
    cur = path
    while not cur.exists():
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return cur


def _mount_for(path: Path) -> tuple[str, str]:
    """Return (mountpoint, fstype) for the filesystem holding *path*."""
    probe = _existing_ancestor(path).resolve()
    best_mp = "/"
    best_fs = ""
    try:
        lines = Path("/proc/self/mountinfo").read_text(
            encoding="utf-8", errors="replace").splitlines()
        for line in lines:
            left, sep, right = line.partition(" - ")
            if not sep:
                continue
            fields = left.split()
            if len(fields) < 5:
                continue
            mp = fields[4].replace("\\040", " ")
            try:
                if os.path.commonpath([str(probe), mp]) != mp:
                    continue
            except ValueError:
                continue
            rfields = right.split()
            if not rfields:
                continue
            fstype = rfields[0]
            if len(mp) >= len(best_mp) and (
                    best_fs == "" or len(mp) > len(best_mp)
                    or str(probe).startswith(mp)):
                best_mp, best_fs = mp, fstype
    except OSError:
        try:
            for line in Path("/proc/mounts").read_text(
                    encoding="utf-8", errors="replace").splitlines():
                fields = line.split()
                if len(fields) < 3:
                    continue
                mp, fstype = fields[1].replace("\\040", " "), fields[2]
                if str(probe) == mp or str(probe).startswith(
                        mp.rstrip("/") + "/") or mp == "/":
                    if len(mp) >= len(best_mp):
                        best_mp, best_fs = mp, fstype
        except OSError:
            pass
    return best_mp, best_fs


def free_gb(path: Path | str) -> float:
    """Available space in GiB on the filesystem that will hold *path*."""
    probe = _existing_ancestor(Path(path))
    try:
        return float(shutil.disk_usage(probe).free) / float(1024 ** 3)
    except (OSError, AttributeError):
        pass
    try:
        st = os.statvfs(probe)
    except (OSError, AttributeError):
        return 0.0
    return (st.f_bavail * st.f_frsize) / float(1024 ** 3)


def _configure_stdio_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _venv_bindir(venv: Path) -> Path:
    """Return the Scripts dir on Windows, bin on POSIX (existing preferred)."""
    venv = Path(venv)
    scripts = venv / "Scripts"
    bindir = venv / "bin"
    if os.name == "nt":
        return scripts if scripts.is_dir() else bindir
    return bindir if bindir.is_dir() else scripts


def _venv_python(venv: Path) -> Path:
    bindir = _venv_bindir(venv)
    names = ("python.exe", "python") if os.name == "nt" else (
        "python", "python.exe")
    for name in names:
        cand = bindir / name
        if cand.exists():
            return cand
    return bindir / ("python.exe" if os.name == "nt" else "python")


def _venv_pdc(venv: Path) -> Path:
    bindir = _venv_bindir(venv)
    names = ("pdc.exe", "pdc.bat", "pdc.cmd", "pdc") if os.name == "nt" else (
        "pdc", "pdc.exe", "pdc.bat", "pdc.cmd")
    for name in names:
        cand = bindir / name
        if cand.exists():
            return cand
    return bindir / ("pdc.exe" if os.name == "nt" else "pdc")


def is_disk_backed(path: Path | str) -> bool:
    """True when *path* is on a persistent disk-backed filesystem."""
    _mp, fstype = _mount_for(Path(path))
    return fstype.lower() not in _FORBIDDEN_FSTYPES


def check_scratch(path: Path | str, min_free_gb: float = DEFAULT_MIN_FREE_GB
                  ) -> dict:
    """Validate the scratch root and return a compact summary.

    Raises RuntimeError with an actionable message when the target is not
    disk-backed or has less than *min_free_gb* GiB available.  Never falls
    back to /tmp.
    """
    target = Path(path).expanduser()
    mount, fstype = _mount_for(target)
    available = free_gb(target)
    info = {
        "scratch_root": str(target.resolve()) if target.exists()
        else str(target.absolute()),
        "disk_backed": fstype.lower() not in _FORBIDDEN_FSTYPES,
        "fstype": fstype,
        "mountpoint": mount,
        "free_gb": round(available, 3),
        "min_free_gb": float(min_free_gb),
    }
    if not info["disk_backed"]:
        raise RuntimeError(
            f"refusing scratch root {target}: filesystem {fstype!r} at "
            f"{mount} is not disk-backed (never fall back to /tmp)")
    if available < float(min_free_gb):
        raise RuntimeError(
            f"refusing scratch root {target}: {available:.2f} GiB free "
            f"< required {float(min_free_gb):.2f} GiB")
    return info


def _run(cmd: list[str], *, env: dict[str, str] | None = None,
         cwd: Path | str | None = None, timeout: float = 60.0,
         input_text: str | None = None) -> dict:
    """Run a command with its own process group and hard timeout."""
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd) if cwd else None,
        env=env,
        stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        start_new_session=True,
        close_fds=True,
    )
    try:
        out, err = proc.communicate(input=input_text, timeout=timeout)
        rc = proc.returncode
        timed_out = False
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            if os.name == "nt":
                proc.kill()
            else:
                os.killpg(proc.pid, signal.SIGKILL)
        except (OSError, AttributeError):
            try:
                proc.kill()
            except OSError:
                pass
        try:
            out, err = proc.communicate(timeout=5)
        except Exception:
            out, err = "", ""
        rc = -9
    return {
        "rc": rc, "stdout": out or "", "stderr": err or "",
        "timed_out": timed_out, "cmd": list(cmd),
    }



# ------------------------------------------------------- single-GPU OOM guard
class GpuLockError(RuntimeError):
    """Base error for the single-GPU scratch lockfile guard."""


class GpuLockContention(GpuLockError):
    """Raised when another owner already holds the scratch GPU lockfile."""


class LemonadeNotReadyError(RuntimeError):
    """Raised when the local Lemonade server is unreachable or has models loaded."""


def gpu_lock_path(scratch_root: Path | str) -> Path:
    """Return the scratch GPU lockfile path honoring PEDACITO_GPU_LOCK_FILE."""
    override = os.environ.get("PEDACITO_GPU_LOCK_FILE", "").strip()
    if override:
        return Path(override).expanduser()
    return Path(scratch_root).expanduser() / ".pedacito-gpu.lock"


def _read_gpu_lock(path: Path | str) -> dict | None:
    try:
        raw = Path(path).read_text(encoding="utf-8")
        data = json.loads(raw)
        if isinstance(data, dict):
            return data
    except Exception:
        return None
    return None


def gpu_lock_held(path: Path | str) -> bool:
    """Existence of the lockfile means held (even if malformed)."""
    return Path(path).exists()


def acquire_gpu_lock(path: Path | str, owner: str) -> dict:
    """Atomically acquire the scratch GPU lockfile.

    JSON shape: {"owner", "pid", "acquired_at"}. Same-owner re-entry is
    allowed so a parent runner holding the lock can hand it to a child driver.
    Contention raises GpuLockContention without modifying the existing file.
    """
    lock = Path(path).expanduser()
    owner = str(owner or "").strip()
    if not owner:
        raise GpuLockError("GPU lock owner must be a non-empty string")
    lock.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "owner": owner,
        "pid": os.getpid(),
        "acquired_at": datetime.now(timezone.utc).isoformat(),
    }
    encoded = (json.dumps(payload, sort_keys=True) + "\n").encode("utf-8")
    try:
        fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        existing = _read_gpu_lock(lock)
        if existing is not None and str(existing.get("owner") or "") == owner:
            out = dict(existing)
            out["reentered"] = True
            return out
        existing_owner = (existing or {}).get("owner") if existing else None
        if existing_owner:
            detail = (f"GPU lock {lock} held by owner {existing_owner!r} "
                      f"(pid {existing.get('pid')}, acquired "
                      f"{existing.get('acquired_at')})")
        elif existing is not None:
            detail = f"GPU lock {lock} held by an unknown owner"
        else:
            detail = f"GPU lock {lock} exists and is unreadable (fail closed)"
        raise GpuLockContention(
            f"{detail}; refusing concurrent GPU work for owner {owner!r}")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(encoded)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
    except Exception:
        try:
            lock.unlink()
        except OSError:
            pass
        raise
    out = dict(payload)
    out["reentered"] = False
    return out


def release_gpu_lock(path: Path | str, owner: str) -> bool:
    """Release the lockfile only when *owner* matches. Returns True if removed."""
    lock = Path(path).expanduser()
    owner = str(owner or "").strip()
    if not lock.exists():
        return False
    existing = _read_gpu_lock(lock)
    if existing is None:
        return False
    if str(existing.get("owner") or "") != owner:
        return False
    try:
        lock.unlink()
        return True
    except FileNotFoundError:
        return False


def check_lemonade_empty(
    base_url: str = "http://127.0.0.1:11434",
    timeout: float = 3.0,
) -> dict:
    """GET /api/v1/health and report whether all_models_loaded is empty.

    Returns {ok, loaded, error, reachable}. Fail closed: malformed payloads or
    unreachable health yield ok=False with an explanatory error.
    """
    result: dict[str, Any] = {
        "ok": False, "loaded": [], "error": "", "reachable": False,
    }
    root = str(base_url or "http://127.0.0.1:11434").rstrip("/")
    last_error = ""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for suffix in ("/api/v1/health", "/health"):
        url = root + suffix
        try:
            req = urllib.request.Request(
                url, headers={"Accept": "application/json"})
            with opener.open(req, timeout=float(timeout)) as resp:
                status = getattr(resp, "status", 200)
                raw = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            last_error = f"HTTP {exc.code} from {url}"
            continue
        except Exception as exc:  # noqa: BLE001 - network failure is reported
            last_error = f"{type(exc).__name__}: {exc}"
            continue
        if int(status) != 200:
            last_error = f"HTTP {status} from {url}"
            continue
        try:
            data = json.loads(raw) if raw.strip() else None
        except Exception as exc:  # noqa: BLE001
            result["reachable"] = True
            result["error"] = f"invalid health JSON from {url}: {exc}"
            return result
        if not isinstance(data, dict):
            result["reachable"] = True
            result["error"] = f"unexpected health payload from {url}"
            return result
        if "all_models_loaded" not in data and "loaded_models" not in data:
            result["reachable"] = True
            result["error"] = (
                f"health payload from {url} lacks all_models_loaded "
                f"(fail closed)")
            return result
        raw_loaded = data.get("all_models_loaded")
        if raw_loaded is None:
            raw_loaded = data.get("loaded_models")
        if not isinstance(raw_loaded, list):
            result["reachable"] = True
            result["error"] = (
                f"all_models_loaded from {url} is not a list (fail closed)")
            return result
        loaded: list[str] = []
        for it in raw_loaded:
            if isinstance(it, dict):
                mid = str(it.get("model") or it.get("id")
                          or it.get("model_name") or "").strip()
            else:
                mid = str(it).strip()
            if mid:
                loaded.append(mid)
        result["reachable"] = True
        result["loaded"] = loaded
        result["ok"] = len(loaded) == 0
        if loaded:
            result["error"] = (
                f"Lemonade still has models loaded: {', '.join(loaded)}")
        return result
    result["error"] = last_error or f"Lemonade unreachable at {root}"
    return result


def assert_lemonade_empty(
    base_url: str = "http://127.0.0.1:11434",
    timeout: float = 3.0,
) -> dict:
    """Fail closed unless Lemonade health is reachable AND reports no models."""
    info = check_lemonade_empty(base_url=base_url, timeout=timeout)
    if not info.get("ok"):
        loaded = info.get("loaded") or []
        if loaded:
            detail = ("Lemonade must have all_models_loaded == [] before GPU "
                      f"work, but has: {', '.join(map(str, loaded))}")
        else:
            detail = ("Lemonade health check failed (fail closed): "
                      f"{info.get('error') or 'unreachable'}")
        info["error"] = detail
        raise LemonadeNotReadyError(detail)
    return info


def parse_lemonade_offline(text: str) -> bool | None:
    """Parse ``offline true|false`` from `lemonade config` output."""
    for line in str(text or "").splitlines():
        m = re.match(r"^\s*offline\s+(true|false)\s*$", line, re.IGNORECASE)
        if m:
            return m.group(1).lower() == "true"
    return None


def lemonade_offline_state(*, timeout: float = 10.0) -> dict:
    """Read the current Lemonade offline flag; tolerate a missing CLI."""
    exe = shutil.which("lemonade")
    info: dict[str, Any] = {
        "available": bool(exe), "offline": None, "error": "",
        "executable": exe or "",
    }
    if not exe:
        return info
    try:
        res = _run([exe, "config"], timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        info["error"] = f"{type(exc).__name__}: {exc}"
        return info
    if res.get("rc") != 0:
        info["error"] = ((res.get("stderr") or res.get("stdout")
                          or "lemonade config failed").strip()[-300:])
        return info
    value = parse_lemonade_offline(res.get("stdout") or "")
    if value is None:
        info["error"] = "could not parse offline value from lemonade config"
        return info
    info["offline"] = value
    return info


def set_lemonade_offline(value: bool, *, timeout: float = 10.0) -> dict:
    """Run ``lemonade config set offline=true|false``; tolerant of absence."""
    exe = shutil.which("lemonade")
    out: dict[str, Any] = {
        "available": bool(exe), "ok": False, "value": bool(value),
        "error": "", "skipped": False,
    }
    if not exe:
        out["skipped"] = True
        out["error"] = "lemonade CLI not found"
        return out
    try:
        res = _run([exe, "config", "set",
                    f"offline={'true' if value else 'false'}"],
                   timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"{type(exc).__name__}: {exc}"
        return out
    out["ok"] = res.get("rc") == 0
    if not out["ok"]:
        out["error"] = ((res.get("stderr") or res.get("stdout")
                         or "lemonade config set failed").strip()[-300:])
    return out


class LemonadeOfflineGuard:
    """Temporarily force ``lemonade config set offline=true`` and restore it."""

    def __init__(self, enabled: bool = True, *, timeout: float = 10.0
                 ) -> None:
        self.enabled = bool(enabled)
        self.timeout = float(timeout)
        self.available = True
        self.previous: bool | None = None
        self.changed = False
        self.skipped = False
        self.error = ""
        self.reason = ""

    def __enter__(self) -> "LemonadeOfflineGuard":
        if not self.enabled:
            self.skipped = True
            self.reason = "disabled"
            return self
        state = lemonade_offline_state(timeout=self.timeout)
        self.available = bool(state.get("available"))
        if not self.available:
            self.skipped = True
            self.reason = "lemonade CLI not found"
            return self
        if state.get("error") or state.get("offline") is None:
            self.skipped = True
            self.reason = "lemonade config unreadable"
            self.error = str(state.get("error") or "")
            return self
        self.previous = bool(state.get("offline"))
        if self.previous is True:
            self.reason = "already offline"
            return self
        res = set_lemonade_offline(True, timeout=self.timeout)
        if not res.get("ok"):
            self.skipped = True
            self.reason = "set offline=true failed"
            self.error = str(res.get("error") or "")
            return self
        self.changed = True
        self.reason = "engaged offline=true"
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if self.changed and self.previous is not None:
            res = set_lemonade_offline(self.previous, timeout=self.timeout)
            if res.get("ok"):
                self.changed = False
            else:
                self.error = (self.error + "; " if self.error else "") + (
                    "restore failed: " + str(res.get("error") or ""))
        return False

    def as_dict(self) -> dict:
        return {
            "enabled": self.enabled,
            "available": self.available,
            "previous": self.previous,
            "changed": self.changed,
            "skipped": self.skipped,
            "reason": self.reason,
            "error": self.error,
        }


def lemonade_offline_guard(enabled: bool = True, *,
                           timeout: float = 10.0) -> LemonadeOfflineGuard:
    """Return a context manager for the Lemonade offline qualification lock."""
    return LemonadeOfflineGuard(enabled=enabled, timeout=timeout)



def _candidate_interpreters() -> list[str]:
    seen: list[str] = []
    candidates: list[str] = []
    if os.environ.get("PEDACITO_SHARED_PYTHON"):
        candidates.append(os.environ["PEDACITO_SHARED_PYTHON"])
    candidates.extend([
        sys.executable, "python3", "python3.12", "python3.11",
        str(Path.home() / ".local/bin/python3.12"),
        "/usr/bin/python3.12", "/usr/bin/python3.11",
    ])
    for cand in candidates:
        if not cand:
            continue
        resolved = shutil.which(cand) if not os.path.isabs(cand) else cand
        if not resolved or not Path(resolved).exists():
            continue
        try:
            real = str(Path(resolved).resolve())
        except OSError:
            real = resolved
        if real not in seen:
            seen.append(real)
    return seen


def _wheelhouses() -> list[Path]:
    out: list[Path] = []
    env_wh = os.environ.get("PEDACITO_WHEELHOUSE") or os.environ.get(
        "WHEELHOUSE")
    if env_wh:
        out.append(Path(env_wh).expanduser())
    out.extend([
        Path("/tmp/opencode/wp9615-wheelhouse"),
        Path("/tmp/opencode/wheelhouse"),
    ])
    cache = Path.home() / ".cache" / "pedacito-wheelhouse"
    out.append(cache)
    dedup: list[Path] = []
    for p in out:
        try:
            rp = p.resolve()
        except OSError:
            rp = p
        if rp.is_dir() and rp not in dedup:
            dedup.append(rp)
    return dedup


def _isolated_env(shared_venv: Path | None = None, *,
                  home: Path | None = None, tmpdir: Path | None = None,
                  round_dir: Path | None = None,
                  evidence_dir: str = "") -> dict[str, str]:
    env: dict[str, str] = {}
    for key, value in os.environ.items():
        if key in _STRIP_ENV_KEYS:
            continue
        if key in _HOSTED_ENV_KEYS:
            continue
        if key.startswith("PEDACITO_"):
            continue
        env[key] = value
    if home is not None:
        env["HOME"] = str(home)
        env["XDG_CONFIG_HOME"] = str(home / ".config")
        env["XDG_STATE_HOME"] = str(home / ".local" / "state")
        env["XDG_DATA_HOME"] = str(home / ".local" / "share")
        env["XDG_CACHE_HOME"] = str(home / ".cache")
    if tmpdir is not None:
        env["TMPDIR"] = str(tmpdir)
    if round_dir is not None:
        env["ROUND_DIR"] = str(round_dir)
    if evidence_dir:
        env["EVIDENCE_DIR"] = str(evidence_dir)
    env["HTTP_PROXY"] = "http://127.0.0.1:9"
    env["HTTPS_PROXY"] = "http://127.0.0.1:9"
    env["ALL_PROXY"] = "http://127.0.0.1:9"
    env["http_proxy"] = env["HTTP_PROXY"]
    env["https_proxy"] = env["HTTPS_PROXY"]
    env["all_proxy"] = env["ALL_PROXY"]
    env["NO_PROXY"] = "127.0.0.1,localhost,::1"
    env["no_proxy"] = env["NO_PROXY"]
    env["PEDACITO_CHECK_FOR_UPDATES"] = "0"
    env["PEDACITO_AUTO_REFRESH_MODEL_CATALOG"] = "0"
    env["PYTHONNOUSERSITE"] = "1"
    env["PYTHONSAFEPATH"] = "1"
    env["PIP_NO_INDEX"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if shared_venv is not None:
        bindir = str(_venv_bindir(Path(shared_venv)))
        env["PATH"] = bindir + os.pathsep + env.get("PATH", "")
    return env


def _entry_readonly(p: Path) -> bool:
    try:
        mode = p.lstat().st_mode
    except OSError:
        return False
    if stat.S_ISLNK(mode):
        return True
    if os.name == "nt":
        # On Windows Python maps FILE_ATTRIBUTE_READONLY to S_IWRITE.
        return not bool(mode & stat.S_IWRITE)
    return not bool(mode & 0o222)


def _venv_readonly(vroot: Path) -> bool:
    if os.name == "nt":
        if not _entry_readonly(vroot):
            return False
        for dirpath, dirnames, filenames in os.walk(vroot):
            dp = Path(dirpath)
            if not _entry_readonly(dp):
                return False
            for name in dirnames:
                if not _entry_readonly(dp / name):
                    return False
            for name in filenames:
                p = dp / name
                try:
                    if p.is_symlink():
                        continue
                    if not _entry_readonly(p):
                        return False
                except OSError:
                    continue
        return True
    try:
        if vroot.stat().st_mode & 0o222:
            return False
        for dirpath, dirnames, filenames in os.walk(vroot):
            dp = Path(dirpath)
            if dp.stat().st_mode & 0o222:
                return False
            for name in dirnames:
                if (dp / name).stat().st_mode & 0o222:
                    return False
            for name in filenames:
                p = dp / name
                try:
                    if p.is_symlink():
                        continue
                    if p.stat().st_mode & 0o222:
                        return False
                except OSError:
                    continue
    except OSError:
        return False
    return True


def _lock_readonly(vroot: Path) -> None:
    # Portability-safe equivalent of `chmod -R a-w`: remove write bits for
    # owner/group/other on every real file/directory (symlinks skipped),
    # deepest entries first so directories stay traversable by us while locking.
    if os.name == "nt":
        # Windows only understands the read-only attribute: os.chmod(..., S_IREAD)
        # sets FILE_ATTRIBUTE_READONLY and clears S_IWRITE in st_mode.
        for dirpath, dirnames, filenames in os.walk(vroot, topdown=False):
            dp = Path(dirpath)
            for name in filenames:
                p = dp / name
                try:
                    if p.is_symlink():
                        continue
                    os.chmod(p, stat.S_IREAD)
                except OSError:
                    pass
            for name in dirnames:
                p = dp / name
                try:
                    if p.is_symlink():
                        continue
                    os.chmod(p, stat.S_IREAD)
                except OSError:
                    pass
            try:
                os.chmod(dp, stat.S_IREAD)
            except OSError:
                pass
        return
    for dirpath, dirnames, filenames in os.walk(vroot, topdown=False):
        dp = Path(dirpath)
        for name in filenames:
            p = dp / name
            try:
                if p.is_symlink():
                    continue
                mode = p.stat().st_mode & 0o7777
                os.chmod(p, mode & ~0o222)
            except OSError:
                pass
        for name in dirnames:
            p = dp / name
            try:
                if p.is_symlink():
                    continue
                mode = p.stat().st_mode & 0o7777
                os.chmod(p, mode & ~0o222)
            except OSError:
                pass
        try:
            mode = dp.stat().st_mode & 0o7777
            os.chmod(dp, mode & ~0o222)
        except OSError:
            pass


def _identity_check(venv: Path, expected_version: str,
                    expected_sha256: str) -> dict:
    """Verify candidate identity inside the venv, never from the source tree."""
    py = _venv_python(venv)
    code = r"""
import importlib.metadata as md, json, pathlib, sys
d = md.distribution("pedacito")
import pedacito
p = pathlib.Path(pedacito.__file__).resolve()
vroot = pathlib.Path(sys.argv[1]).resolve()
info = {
  "version": d.version,
  "package_path": str(p),
  "inside_venv": p.is_relative_to(vroot),
  "sys_executable": sys.executable,
  "python_version": sys.version.split()[0],
}
try:
    direct = json.loads(d.read_text("direct_url.json") or "{}")
except Exception as exc:
    direct = {"error": f"{type(exc).__name__}: {exc}"}
info["direct_url"] = direct
hashes = ((direct.get("archive_info") or {}).get("hashes") or {})
info["direct_url_sha256"] = str(hashes.get("sha256") or "")
print(json.dumps(info, sort_keys=True))
"""
    env = _isolated_env()
    res = _run([str(py), "-I", "-c", code, str(venv)],
               env=env, cwd=Path("/"), timeout=45)
    if res["rc"] != 0:
        raise RuntimeError(
            f"shared venv identity check failed: {res['stderr'][-800:]}")
    try:
        info = json.loads(res["stdout"].strip().splitlines()[-1])
    except Exception as exc:
        raise RuntimeError(f"shared venv identity JSON parse failed: {exc}")
    if not info.get("inside_venv"):
        raise RuntimeError(
            f"candidate package resolved outside shared venv: "
            f"{info.get('package_path')}")
    if expected_version and info.get("version") != expected_version:
        raise RuntimeError(
            f"shared venv version {info.get('version')!r} != expected "
            f"{expected_version!r}")
    if expected_sha256:
        actual_direct = str(info.get("direct_url_sha256") or "")
        if actual_direct != expected_sha256:
            raise RuntimeError(
                "shared venv direct_url.json sha256 "
                f"{actual_direct or '(missing)'} != expected {expected_sha256}")
    return info


def _deps_ok(venv: Path, python_exe: str) -> tuple[bool, str]:
    code = (
        "import importlib\n"
        "mods = ['requests','tree_sitter','tree_sitter_language_pack',"
        "'pytest','ruff']\n"
        "missing=[]\n"
        "for m in mods:\n"
        "    try: importlib.import_module(m)\n"
        "    except Exception as e: missing.append(m+':'+type(e).__name__)\n"
        "print(','.join(missing))\n"
        "raise SystemExit(0 if not missing else 1)\n"
    )
    res = _run([str(_venv_python(venv)), "-c", code],
               env=_isolated_env(), cwd=Path("/"), timeout=30)
    return res["rc"] == 0, res["stdout"].strip() or res["stderr"].strip()


def _venv_pdc_ok(venv: Path, expected_version: str) -> tuple[bool, str]:
    pdc = _venv_pdc(venv)
    py = _venv_python(venv)
    res = _run([str(pdc), "--version"], env=_isolated_env(venv),
               cwd=Path("/"), timeout=30)
    out = (res["stdout"] + "\n" + res["stderr"]).strip()
    if res["rc"] != 0:
        return False, out
    if expected_version and expected_version not in out:
        return False, f"version mismatch: {out}"
    # Verify the launcher script points at this venv's interpreter.  Windows
    # console scripts are .exe/binary wrappers and need no shebang check.
    if pdc.suffix.lower() not in (".exe", ".bat", ".cmd"):
        shebang = ""
        try:
            raw = pdc.read_bytes()
            first = raw.splitlines()[0] if raw.splitlines() else b""
            shebang = first.decode("utf-8")
        except (OSError, IndexError, UnicodeDecodeError):
            shebang = ""
        if shebang.startswith("#!"):
            interp = shebang[2:].strip().split()[0]
            if interp not in (str(py), str(py.resolve())):
                return False, f"pdc shebang {interp!r} does not match {py}"
    return True, out


def _install_offline_deps(venv: Path, wheelhouses: list[Path]) -> list[str]:
    installed: list[str] = []
    py = _venv_python(venv)
    for wh in wheelhouses:
        if not wh.is_dir():
            continue
        res = _run(
            [str(py), "-m", "pip", "install", "--no-index",
             "--find-links", str(wh), "--disable-pip-version-check",
             "--no-input", "requests", "tree-sitter",
             "tree-sitter-language-pack", "pytest", "ruff"],
            env=_isolated_env(), cwd=Path("/"), timeout=120)
        if res["rc"] == 0:
            installed.append(str(wh))
            break
    return installed


def _build_shared_venv(wheel: Path, wheel_sha: str, scratch: Path,
                       expected_version: str, target: Path | None = None
                       ) -> dict:
    sha12 = wheel_sha[:12]
    vroot = target or (scratch / f"shared-venv-{sha12}")
    used_python = ""
    wheelhouses_used: list[str] = []
    if vroot.exists():
        # Reuse: verify identity/permissions; repair write bits defensively.
        repaired = False
        if not _venv_readonly(vroot):
            _lock_readonly(vroot)
            repaired = True
        ident = _identity_check(vroot, expected_version, wheel_sha)
        pdc_ok, pdc_out = _venv_pdc_ok(vroot, expected_version)
        if not pdc_ok:
            raise RuntimeError(
                f"existing shared venv {vroot} failed pdc --version: {pdc_out}")
        deps_ok, deps_msg = _deps_ok(vroot, "")
        if not deps_ok:
            raise RuntimeError(
                f"existing shared venv {vroot} is missing runtime deps: "
                f"{deps_msg}")
        if not _venv_readonly(vroot):
            raise RuntimeError(f"shared venv {vroot} is not read-only")
        return {
            "shared_venv": str(vroot), "created": False,
            "repaired_permissions": repaired,
            "locked_readonly": True, "identity": ident,
            "version": ident.get("version", ""),
            "pdc": str(_venv_pdc(vroot)),
            "python": str(_venv_python(vroot)),
            "pdc_version_output": pdc_out,
        }

    if vroot.exists():
        shutil.rmtree(vroot, ignore_errors=True)
    last_error = ""
    for py in _candidate_interpreters():
        if vroot.exists():
            # Previous attempt may have left a partial directory.
            for dirpath, dirnames, filenames in os.walk(vroot):
                try:
                    os.chmod(dirpath, 0o755)
                except OSError:
                    pass
            shutil.rmtree(vroot, ignore_errors=True)
        res = _run([py, "-m", "venv", "--system-site-packages", str(vroot)],
                   env=_isolated_env(), cwd=Path("/"), timeout=90)
        if res["rc"] != 0:
            last_error = f"{py}: venv failed: {res['stderr'][-400:]}"
            continue
        vpy = _venv_python(vroot)
        if not vpy.exists():
            last_error = f"{py}: venv missing python"
            continue
        pip_res = _run(
            [str(vpy), "-m", "pip", "install", "--no-index", "--no-deps",
             "--disable-pip-version-check", "--no-input", str(wheel)],
            env=_isolated_env(), cwd=Path("/"), timeout=120)
        if pip_res["rc"] != 0:
            last_error = f"{py}: wheel install failed: {pip_res['stderr'][-600:]}"
            continue
        deps_ok, deps_msg = _deps_ok(vroot, py)
        if not deps_ok:
            used = _install_offline_deps(vroot, _wheelhouses())
            wheelhouses_used.extend(used)
            deps_ok, deps_msg = _deps_ok(vroot, py)
        if not deps_ok:
            last_error = f"{py}: runtime deps unavailable: {deps_msg}"
            continue
        try:
            ident = _identity_check(vroot, expected_version, wheel_sha)
        except Exception as exc:
            last_error = f"{py}: {exc}"
            continue
        pdc_ok, pdc_out = _venv_pdc_ok(vroot, expected_version)
        if not pdc_ok:
            last_error = f"{py}: pdc --version failed: {pdc_out}"
            continue
        _lock_readonly(vroot)
        if not _venv_readonly(vroot):
            last_error = f"{py}: could not lock {vroot} read-only"
            continue
        used_python = py
        return {
            "shared_venv": str(vroot), "created": True,
            "repaired_permissions": False,
            "locked_readonly": True, "identity": ident,
            "version": ident.get("version", ""),
            "pdc": str(_venv_pdc(vroot)),
            "python": str(_venv_python(vroot)),
            "base_python": used_python,
            "wheelhouses_used": wheelhouses_used,
            "pdc_version_output": pdc_out,
        }
    raise RuntimeError(
        "could not build a working shared venv from the wheel. "
        + (last_error or "no candidate Python interpreter succeeded"))


def _allocate_evidence(version: str, wheel_sha: str, case_id: str,
                       *, disabled: bool,
                       manifest_paths: tuple[Any, ...] = ()) -> tuple[str, str]:
    """Best-effort evidence allocation; never fails the run."""
    if disabled:
        return "", ""
    try:
        hits = _manifest_candidates(
            os.environ.get("PEDACITO_MANIFEST", "").strip(),
            *manifest_paths)
        for found in hits:
            ok, detail = validate_manifest_consistency(found, wheel_sha)
            if not ok:
                return "", detail
    except Exception as exc:  # noqa: BLE001 - fail closed, never allocate
        return "", f"manifest.json validation error: {type(exc).__name__}: {exc}"
    assigned = os.environ.get("ASSIGNED_EVIDENCE_DIR", "").strip()
    if assigned:
        return assigned, ""
    store = Path(os.environ.get("PEDACITO_EVIDENCE_STORE", str(EVIDENCE_STORE)))
    try:
        if not store.is_file():
            return "", f"evidence store missing: {store}"
        if not os.access(store.parent, os.W_OK):
            return "", f"evidence library not writable: {store.parent}"
        res = _run(
            [sys.executable, str(store), "start", version, "rounds",
             wheel_sha, case_id],
            env=_isolated_env(), cwd=Path("/"), timeout=20)
        if res["rc"] == 0 and res["stdout"].strip():
            return res["stdout"].strip().splitlines()[-1].strip(), ""
        return "", (res["stderr"] or res["stdout"]).strip()[-300:]
    except Exception as exc:  # noqa: BLE001 - evidence must never break a run
        return "", f"{type(exc).__name__}: {exc}"


def preflight(wheel: Path | str, scratch_root: Path | str, *,
              expected_version: str = "",
              expected_sha256: str = "",
              min_free_gb: float = DEFAULT_MIN_FREE_GB,
              shared_venv: Path | str | None = None,
              run_dir: Path | str | None = None,
              stage: str = "preflight",
              no_evidence: bool = False,
              manifest: Path | str | None = None) -> dict:
    """Verify scratch/wheel, build or reuse the shared venv, allocate dirs."""
    wheel_path = Path(wheel).expanduser().resolve()
    if not wheel_path.is_file():
        raise RuntimeError(f"wheel not found: {wheel_path}")
    scratch = Path(scratch_root).expanduser().resolve()
    scratch_meta = check_scratch(scratch, min_free_gb=min_free_gb)
    scratch.mkdir(parents=True, exist_ok=True)
    actual_sha = sha256_file(wheel_path)
    if expected_sha256:
        exp = expected_sha256.strip().lower()
        if actual_sha != exp:
            raise RuntimeError(
                f"wheel SHA-256 mismatch: actual {actual_sha} != expected {exp}")
    manifest_candidates = (
        os.environ.get("PEDACITO_MANIFEST", "").strip(),
        manifest,
        run_dir,
        scratch,
        wheel_path.parent,
        Path.cwd(),
    )
    manifest_path = None
    manifest_detail = ""
    if manifest:
        explicit_manifest = Path(manifest).expanduser()
        if not explicit_manifest.is_file():
            raise RuntimeError(f"manifest.json not found: {explicit_manifest}")
    manifest_path, manifest_detail = _manifest_check_for_paths(
        manifest_candidates, actual_sha, explicit=manifest)
    venv_target = None
    if shared_venv:
        venv_target = Path(shared_venv).expanduser().resolve()
    venv_info = _build_shared_venv(
        wheel_path, actual_sha, scratch, expected_version, venv_target)
    version = str(venv_info.get("version") or "")
    if expected_version and version != expected_version:
        raise RuntimeError(
            f"candidate version {version!r} != expected {expected_version!r}")
    # A successful direct pdc --version also checks the venv is writable-free.
    deps_ok, deps_msg = _deps_ok(Path(venv_info["shared_venv"]), "")
    if not deps_ok:
        raise RuntimeError(f"runtime dependencies missing: {deps_msg}")
    if run_dir:
        rdir = Path(run_dir).expanduser().resolve()
    else:
        rdir = scratch / f"run-{actual_sha[:12]}"
    round_dir = rdir / "round"
    rdir.mkdir(parents=True, exist_ok=True)
    round_dir.mkdir(parents=True, exist_ok=True)
    case_id = "R01" if stage in ("gate0", "preflight", "all") else (
        "fast-run" if stage == "lanes" else stage)
    evidence_dir, evidence_error = _allocate_evidence(
        version, actual_sha, case_id, disabled=bool(no_evidence),
        manifest_paths=manifest_candidates)
    info = {
        "ok": True,
        "stage": "preflight",
        "version": version,
        "expected_version": expected_version,
        "wheel": str(wheel_path),
        "wheel_sha256": actual_sha,
        "expected_sha256": expected_sha256,
        "scratch_root": str(scratch),
        "free_gb": scratch_meta["free_gb"],
        "min_free_gb": scratch_meta["min_free_gb"],
        "disk_backed": scratch_meta["disk_backed"],
        "fstype": scratch_meta["fstype"],
        "shared_venv": venv_info["shared_venv"],
        "venv_version": version,
        "venv_created": bool(venv_info.get("created")),
        "venv_readonly": bool(venv_info.get("locked_readonly")),
        "venv_identity": venv_info.get("identity") or {},
        "pdc": venv_info["pdc"],
        "python": venv_info["python"],
        "round_dir": str(round_dir),
        "run_dir": str(rdir),
        "evidence_dir": evidence_dir,
        "evidence_error": evidence_error,
        "manifest": {
            "path": str(manifest_path) if manifest_path else "",
            "ok": True,
            "detail": manifest_detail,
        } if manifest_path else None,
        "hosted_spend": 0,
    }
    return info


def _replace_with_retry(src: Path, dst: Path) -> None:
    """Atomic replace with bounded retries for Windows WinError 5/32."""
    delays = (0.01, 0.02, 0.04, 0.08, 0.08)
    for delay in delays:
        try:
            os.replace(src, dst)
            return
        except PermissionError as exc:
            winerror = getattr(exc, "winerror", 0) or 0
            if winerror not in (5, 32) and os.name != "nt":
                raise
            time.sleep(delay)
    os.replace(src, dst)


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp-{os.getpid()}")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True,
                              default=str) + "\n", encoding="utf-8")
    _replace_with_retry(tmp, path)


def _summary_table(result: dict) -> str:
    lines: list[str] = []
    lines.append(
        f"{'CASE':<36} {'LANE':<8} {'OK':<5} {'ELAPSED':>8}  DETAIL")
    rows: list[dict] = []
    if result.get("stage") == "gate0":
        rows = result.get("cases") or []
    elif result.get("stage") == "lanes":
        rows = result.get("cases") or []
    elif result.get("stage") == "all":
        for stage_res in result.get("stages") or []:
            for c in stage_res.get("cases") or []:
                cc = dict(c)
                cc.setdefault("lane", stage_res.get("stage", ""))
                rows.append(cc)
    for c in rows:
        detail = str(c.get("detail") or "").replace("\n", " ")[:96]
        lines.append(
            f"{str(c.get('id', '')):<36} {str(c.get('lane', result.get('stage', ''))):<8} "
            f"{'PASS' if c.get('ok') else 'FAIL':<5} "
            f"{float(c.get('elapsed_s', 0.0)):>7.1f}s  {detail}")
    return "\n".join(lines)


def _import_sibling(name: str):
    if str(SCRIPT_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPT_DIR))
    return __import__(name)


def _call_stage_fn(module, fn_name: str, args: tuple, kwargs: dict):
    fn = getattr(module, fn_name, None)
    if not callable(fn):
        raise RuntimeError(f"{module.__name__}.{fn_name} is unavailable")
    try:
        import inspect
        sig = inspect.signature(fn)
        accepts_kwargs = any(
            p.kind == inspect.Parameter.VAR_KEYWORD
            for p in sig.parameters.values())
        if not accepts_kwargs:
            kwargs = {k: v for k, v in kwargs.items() if k in sig.parameters}
    except (TypeError, ValueError):
        pass
    return fn(*args, **kwargs)


def execute_stages(args: argparse.Namespace) -> tuple[int, dict]:
    """Run the requested stage(s) with fail-fast semantics."""
    started = time.time()
    pf = preflight(
        args.wheel, args.scratch_root,
        expected_version=args.expected_version or "",
        expected_sha256=args.expected_sha256 or "",
        min_free_gb=args.min_free_gb,
        shared_venv=args.shared_venv,
        run_dir=args.run_dir,
        stage=args.stage,
        no_evidence=bool(args.no_evidence),
        manifest=getattr(args, "manifest", None) or None,
    )
    stage = args.stage
    if not isinstance(pf, dict):
        pf = {"ok": True}
    raw_run_dir = pf.get("run_dir")
    if raw_run_dir:
        run_dir = Path(raw_run_dir).expanduser().resolve()
    elif args.run_dir:
        run_dir = Path(args.run_dir).expanduser().resolve()
    else:
        fallback_sha = str(pf.get("wheel_sha256") or "")
        if not fallback_sha:
            try:
                fallback_sha = sha256_file(args.wheel)
            except Exception:
                fallback_sha = "unknown"
        run_dir = (Path(args.scratch_root).expanduser().resolve()
                   / f"run-{fallback_sha[:12]}")
    run_dir.mkdir(parents=True, exist_ok=True)
    results_root = run_dir / "results.json"
    shared_venv = pf.get("shared_venv")
    pf_pdc = str(pf.get("pdc") or (
        str(_venv_pdc(Path(shared_venv))) if shared_venv else ""))
    pf_python = str(pf.get("python") or (
        str(_venv_python(Path(shared_venv))) if shared_venv
        else sys.executable))
    pf_version = str(pf.get("version") or args.expected_version or "")
    pf_sha = str(pf.get("wheel_sha256") or "")
    if not pf_sha:
        try:
            pf_sha = sha256_file(args.wheel)
        except Exception:
            pf_sha = ""
    pf_evidence = str(pf.get("evidence_dir") or "")
    # Independently verify manifest.json pointers on the execute path even if
    # preflight was replaced/stubbed (fail closed on stale wheel hashes).
    manifest_arg = getattr(args, "manifest", None) or None
    manifest_paths = (
        os.environ.get("PEDACITO_MANIFEST", "").strip(),
        manifest_arg,
        args.run_dir,
        run_dir,
        Path(args.scratch_root).expanduser().resolve(),
        Path(args.wheel).expanduser().parent if str(args.wheel or "") else "",
    )
    if manifest_arg:
        explicit_manifest = Path(manifest_arg).expanduser()
        if not explicit_manifest.is_file():
            raise RuntimeError(f"manifest.json not found: {explicit_manifest}")
    expected_manifest_sha = pf_sha or (
        sha256_file(args.wheel) if str(args.wheel or "") and
        Path(args.wheel).expanduser().is_file() else "")
    if find_manifest(*manifest_paths) is not None:
        if not expected_manifest_sha:
            raise RuntimeError(
                "manifest.json present but no wheel SHA-256 available "
                "(fail closed)")
        _manifest_check_for_paths(
            manifest_paths, expected_manifest_sha)
    if stage == "preflight":
        if args.json:
            print(json.dumps(pf, sort_keys=True, indent=2))
        else:
            print(json.dumps(pf, sort_keys=True, indent=2))
        return 0, pf

    gate0_mod = None
    lanes_mod = None

    def _run_gate0() -> dict:
        nonlocal gate0_mod
        if gate0_mod is None:
            gate0_mod = _import_sibling("gate0")
        res = _call_stage_fn(
            gate0_mod, "run_gate0", (),
            dict(
                wheel=str(args.wheel),
                scratch_root=str(Path(args.scratch_root).expanduser().resolve()),
                shared_venv=shared_venv,
                pdc=pf_pdc, python=pf_python,
                run_dir=str(run_dir),
                evidence_dir=pf_evidence,
                timeout_s=float(args.gate0_timeout),
                expected_version=args.expected_version or pf_version,
                expected_sha256=args.expected_sha256 or pf_sha,
                negative_control=args.negative_control or "",
            ))
        # gate0 writes results-gate0.json itself; mirror at stable path.
        _write_json(run_dir / "results-gate0.json", res)
        return res

    def _run_lanes() -> dict:
        nonlocal lanes_mod
        if lanes_mod is None:
            lanes_mod = _import_sibling("lanes_nongpu")
        timeout_s = min(float(args.lanes_timeout), MAX_LANES_TIMEOUT_S)
        res = _call_stage_fn(
            lanes_mod, "run_lanes", (),
            dict(
                pdc=pf_pdc, python=pf_python,
                scratch_root=str(Path(args.scratch_root).expanduser().resolve()),
                timeout_s=timeout_s,
                out_dir=str(run_dir),
                wheel_sha256=pf_sha,
                version=pf_version,
            ))
        _write_json(run_dir / "results-lanes.json", res)
        return res

    offline_flag = getattr(args, "lemonade_offline", None)
    if stage in ("gpu", "sh", "all"):
        offline_default_enabled = offline_flag is not False
    else:
        offline_default_enabled = offline_flag is True

    def _gpu_failure(stage_key: str, out_name: str, detail: str) -> dict:
        stage_name = out_name.replace("results-", "").replace(".json", "")
        res = {
            "ok": False, "stage": stage_name,
            "cases": [],
            "first_failure": {"id": stage_name, "detail": detail},
            "error": detail,
            "gpu_guard": {"ok": False, "error": detail},
        }
        if stage_key:
            res["stage_key"] = stage_key
        return res

    def _run_helper(module_name: str, fn_name: str, out_name: str, *,
                    stage_key: str = "") -> dict:
        guard_meta: dict[str, Any] = {}
        is_gpu_stage = stage_key in ("gpu", "sh")
        try:
            mod = _import_sibling(module_name)
        except Exception as exc:  # noqa: BLE001
            res = {
                "ok": False, "stage": out_name.replace("results-", "").replace(
                    ".json", ""),
                "cases": [], "first_failure": {
                    "detail": f"{module_name} unavailable: {exc}"},
                "error": f"{module_name} unavailable: {exc}",
            }
            _write_json(run_dir / out_name, res)
            return res

        # In-process test doubles (no __file__ or a monkeypatched spy function
        # defined outside the stage script) must never mutate the real host
        # Lemonade config or require a live local server on CI.
        mod_file = str(getattr(mod, "__file__", "") or "")
        stage_fn = getattr(mod, fn_name, None)
        fn_file = str(getattr(getattr(stage_fn, "__code__", None),
                              "co_filename", "") or "")
        try:
            real_stage = bool(mod_file and fn_file and
                              Path(mod_file).resolve() == Path(fn_file).resolve())
        except OSError:
            real_stage = False
        lock = gpu_lock_path(Path(args.scratch_root).expanduser().resolve())
        owner = f"fast_runner:{os.getpid()}"
        saved_env: dict[str, str | None] = {}
        lock_acquired = False
        health_required = bool(is_gpu_stage and real_stage)
        offline_guard: LemonadeOfflineGuard | None = None

        if is_gpu_stage:
            try:
                lock_info = acquire_gpu_lock(lock, owner)
                lock_acquired = True
            except GpuLockError as exc:
                res = _gpu_failure(stage_key, out_name, str(exc))
                res.setdefault("gpu_guard", {})["lock_path"] = str(lock)
                _write_json(run_dir / out_name, res)
                return res
            guard_meta["gpu_lock"] = {
                "path": str(lock), "owner": owner,
                "reentered": bool(lock_info.get("reentered")),
                "acquired": True, "released": False,
            }
            for key, value in (("PEDACITO_GPU_LOCK_FILE", str(lock)),
                               ("PEDACITO_GPU_LOCK_OWNER", owner)):
                saved_env[key] = os.environ.get(key)
                os.environ[key] = value
            if health_required:
                try:
                    assert_lemonade_empty()
                    guard_meta["health_before"] = {
                        "ok": True, "loaded": [], "reachable": True}
                except Exception as exc:  # noqa: BLE001
                    detail = f"pre-{stage_key} empty-VRAM guard failed: {exc}"
                    if lock_acquired:
                        release_gpu_lock(lock, owner)
                        lock_acquired = False
                        guard_meta["gpu_lock"]["released"] = True
                    for key, prev in saved_env.items():
                        if prev is None:
                            os.environ.pop(key, None)
                        else:
                            os.environ[key] = prev
                    res = _gpu_failure(stage_key, out_name, detail)
                    res["gpu_guard"] = guard_meta
                    _write_json(run_dir / out_name, res)
                    return res
            if offline_default_enabled and real_stage:
                offline_guard = LemonadeOfflineGuard(enabled=True)
                try:
                    offline_guard.__enter__()
                except Exception as exc:  # noqa: BLE001 - never leak lock/env
                    offline_guard.skipped = True
                    offline_guard.error = f"{type(exc).__name__}: {exc}"
                guard_meta["lemonade_offline"] = offline_guard.as_dict()

        res: dict = {}
        try:
            res = _call_stage_fn(
                mod, fn_name, (),
                dict(
                    wheel=str(args.wheel),
                    scratch_root=str(Path(args.scratch_root).expanduser().resolve()),
                    pdc=pf_pdc, python=pf_python,
                    shared_venv=shared_venv,
                    out_dir=str(run_dir), run_dir=str(run_dir),
                    evidence_dir=pf_evidence,
                    expected_version=args.expected_version or pf_version,
                    expected_sha256=args.expected_sha256 or pf_sha,
                    # sh_interactive I05 needs the prior release wheel; stages
                    # without a prior_wheel parameter ignore it via signature
                    # filtering in _call_stage_fn.
                    prior_wheel=str(getattr(args, "prior_wheel", "") or ""),
                ))
            if not isinstance(res, dict):
                res = {"ok": bool(res), "cases": []}
        finally:
            post_error = ""
            if health_required:
                try:
                    assert_lemonade_empty()
                    guard_meta["health_after"] = {
                        "ok": True, "loaded": [], "reachable": True}
                except Exception as exc:  # noqa: BLE001
                    post_error = f"post-{stage_key} empty-VRAM verification failed: {exc}"
                    guard_meta["health_after"] = {
                        "ok": False, "error": str(exc)}
            if offline_guard is not None:
                offline_guard.__exit__(None, None, None)
                if "lemonade_offline" in guard_meta:
                    guard_meta["lemonade_offline"] = offline_guard.as_dict()
                if offline_guard.changed:
                    restore_err = (
                        "Lemonade offline state restore failed: "
                        f"{offline_guard.error or 'still modified'}")
                    post_error = ((post_error + "; ") if post_error
                                  else "") + restore_err
            if lock_acquired:
                released = release_gpu_lock(lock, owner)
                if not released and gpu_lock_held(lock):
                    post_error = ((post_error + "; ") if post_error else "") + (
                        f"could not release GPU lock {lock} for owner {owner}")
                else:
                    lock_acquired = False
                if "gpu_lock" in guard_meta:
                    guard_meta["gpu_lock"]["released"] = bool(
                        not gpu_lock_held(lock))
            for key, prev in saved_env.items():
                if prev is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = prev
            if is_gpu_stage and isinstance(res, dict) and res:
                existing_guard = res.get("gpu_guard")
                merged = dict(existing_guard) if isinstance(
                    existing_guard, dict) else {}
                merged.update(guard_meta)
                res["gpu_guard"] = merged
                if post_error:
                    res["ok"] = False
                    if not res.get("first_failure"):
                        res["first_failure"] = {
                            "id": stage_key, "detail": post_error}
                    res["error"] = res.get("error") or post_error
        _write_json(run_dir / out_name, res)
        return res

    if stage == "gate0":
        res = _run_gate0()
        _write_json(run_dir / "results.json", res)
        if args.json:
            print(json.dumps(res, sort_keys=True, indent=2))
        else:
            print(_summary_table(res))
            print(f"results: {run_dir / 'results-gate0.json'}")
        return (0 if res.get("ok") else 1), res

    if stage == "lanes":
        res = _run_lanes()
        _write_json(run_dir / "results.json", res)
        if args.json:
            print(json.dumps(res, sort_keys=True, indent=2))
        else:
            print(_summary_table(res))
            print(f"results: {run_dir / 'results-lanes.json'}")
        return (0 if res.get("ok") else 1), res

    if stage == "gpu":
        res = _run_helper("lane_gpu_visual", "run", "results-gpu.json",
                          stage_key="gpu")
        _write_json(run_dir / "results.json", res)
        if args.json:
            print(json.dumps(res, sort_keys=True, indent=2))
        else:
            print(_summary_table(res))
        return (0 if res.get("ok") else 1), res

    if stage == "sh":
        res = _run_helper("sh_interactive", "run", "results-sh.json",
                          stage_key="sh")
        _write_json(run_dir / "results.json", res)
        if args.json:
            print(json.dumps(res, sort_keys=True, indent=2))
        else:
            print(_summary_table(res))
        return (0 if res.get("ok") else 1), res

    if stage in ("sh_orchestrated", "sh-orchestrated"):
        res = _run_helper("sh_orchestrated", "run",
                          "results-sh-orchestrated.json")
        _write_json(run_dir / "results.json", res)
        if args.json:
            print(json.dumps(res, sort_keys=True, indent=2))
        else:
            print(_summary_table(res))
        return (0 if res.get("ok") else 1), res

    # stage == "all"
    all_result: dict[str, Any] = {
        "ok": False,
        "stage": "all",
        "version": pf_version,
        "wheel_sha256": pf_sha,
        "started_at": started,
        "negative_control": args.negative_control or "",
        "stage_b_started": False,
        "stages": [],
        "cases": [],
        "first_failure": None,
    }
    gate_res = _run_gate0()
    all_result["stages"].append(gate_res)
    all_result["cases"].extend(gate_res.get("cases") or [])
    if not gate_res.get("ok"):
        all_result["ok"] = False
        all_result["first_failure"] = gate_res.get("first_failure") or {
            "id": "gate0", "detail": "Gate 0 failed"}
        all_result["duration_s"] = round(time.time() - started, 3)
        # Explicit marker proving Stage B never started.
        _write_json(run_dir / "stage_b_not_started.json", {
            "stage_b_started": False,
            "gate0_ok": False,
            "first_failure": all_result["first_failure"],
            "negative_control": args.negative_control or "",
        })
        _write_json(results_root, all_result)
        if args.json:
            print(json.dumps(all_result, sort_keys=True, indent=2))
        else:
            print(_summary_table(all_result))
            print("Stage B NOT started: Gate 0 failed.")
            print(f"results: {results_root}")
        return 1, all_result

    all_result["stage_b_started"] = True
    lanes_res = _run_lanes()
    all_result["stages"].append(lanes_res)
    all_result["cases"].extend(lanes_res.get("cases") or [])
    gpu_res = _run_helper("lane_gpu_visual", "run", "results-gpu.json",
                          stage_key="gpu")
    all_result["stages"].append(gpu_res)
    # Verify the GPU lock was released between the two GPU-using stages.
    _gpu_between_lock = gpu_lock_path(
        Path(args.scratch_root).expanduser().resolve())
    if gpu_lock_held(_gpu_between_lock):
        detail = ("GPU lock still held between gpu and sh stages: "
                  f"{_gpu_between_lock}")
        if isinstance(gpu_res, dict) and gpu_res.get("ok"):
            gpu_res["ok"] = False
            gpu_res["first_failure"] = {"id": "gpu", "detail": detail}
            gpu_res["error"] = detail
        sh_res = _gpu_failure("sh", "results-sh.json", detail)
    else:
        sh_res = _run_helper("sh_interactive", "run", "results-sh.json",
                             stage_key="sh")
    all_result["stages"].append(sh_res)
    # Stage 1.5 SH-Orchestrated runs loopback-only ($0 hosted mocks, no GPU)
    # after Stage D; it does not need the GPU lock/empty-VRAM gate.
    orch_res = _run_helper("sh_orchestrated", "run",
                           "results-sh-orchestrated.json")
    all_result["stages"].append(orch_res)
    all_cases = list(all_result["cases"])
    for c in gpu_res.get("cases") or []:
        all_cases.append(c)
    for c in sh_res.get("cases") or []:
        all_cases.append(c)
    for c in orch_res.get("cases") or []:
        all_cases.append(c)
    all_result["cases"] = all_cases
    all_result["ok"] = bool(
        gate_res.get("ok") and lanes_res.get("ok")
        and gpu_res.get("ok") and sh_res.get("ok") and orch_res.get("ok"))
    if not all_result["ok"]:
        for res in (lanes_res, gpu_res, sh_res, orch_res):
            if not res.get("ok"):
                all_result["first_failure"] = res.get("first_failure") or {
                    "id": res.get("stage", "stage"),
                    "detail": res.get("error") or "stage failed"}
                break
    all_result["duration_s"] = round(time.time() - started, 3)
    _write_json(results_root, all_result)
    if args.json:
        print(json.dumps(all_result, sort_keys=True, indent=2))
    else:
        print(_summary_table(all_result))
        print(f"results: {results_root}")
    return (0 if all_result["ok"] else 1), all_result


def main(argv: list[str] | None = None) -> int:
    _configure_stdio_utf8()
    ap = argparse.ArgumentParser(
        description="WP-9707 fast-track dogfooding preflight and stage runner")
    ap.add_argument("--wheel", required=True, help="candidate .whl path")
    ap.add_argument("--stage", choices=STAGES, default="preflight")
    ap.add_argument("--scratch-root", required=True)
    ap.add_argument("--expected-version", default="")
    ap.add_argument("--expected-sha256", default="")
    ap.add_argument("--min-free-gb", type=float,
                    default=DEFAULT_MIN_FREE_GB)
    ap.add_argument("--shared-venv", default=None)
    ap.add_argument("--prior-wheel", default="",
                    help="previous release .whl for I05 upgrade path "
                         "(forwarded to stages that accept prior_wheel)")
    ap.add_argument("--run-dir", default=None)
    ap.add_argument("--manifest", default=None,
                    help="release manifest.json to verify for wheel-hash "
                         "consistency (default: nearest manifest in scratch/"
                         "run/wheel dirs, if present)")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--no-evidence", action="store_true")
    ap.add_argument("--negative-control", choices=("", "s1", "s2"),
                    default="")
    ap.add_argument("--lanes-timeout", type=float,
                    default=MAX_LANES_TIMEOUT_S)
    ap.add_argument("--gate0-timeout", type=float, default=600.0)
    offline = ap.add_mutually_exclusive_group()
    offline.add_argument(
        "--lemonade-offline", dest="lemonade_offline", action="store_true",
        default=None,
        help="force Lemonade offline=true during gpu/sh/all (restored on exit)")
    offline.add_argument(
        "--no-lemonade-offline", dest="lemonade_offline",
        action="store_false",
        help="do not toggle the Lemonade offline setting")
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    args = ap.parse_args([str(a) for a in raw_argv])
    try:
        rc, _res = execute_stages(args)
        return int(rc)
    except Exception as exc:  # noqa: BLE001 - CLI must fail cleanly
        payload = {"ok": False, "stage": args.stage,
                   "error": str(exc), "error_type": type(exc).__name__}
        if args.json:
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            print(f"fast_runner: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
