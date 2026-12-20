"""WP-9309 G6c — bench-local OpenCode comparator adapter contract (v2.5.1).

Standalone bench module: stdlib only, no ``run.py``/``pedacito`` imports, so
it loads from an immutable runner copy outside the repository and is fully
testable with a fake CLI (WP9309-D04/D06). It owns the executable contract for
the external OpenCode comparator arm:

* strict environment allowlist — personal ``OPENCODE_*``/``OPENCHAMBER_*``
  variables, proxies and provider credentials never survive into an attempt;
  ``HOME``/XDG are forced onto per-attempt disposable directories (the
  offline ``--version`` probe likewise runs against a fresh disposable
  writable HOME/XDG tree, WP-9309 G6c-prep repair);
* an explicitly isolated OpenCode config bound to the exact loopback
  Lemonade endpoint/model, external providers disabled, no hosted fallback;
* workspace-only tool/permission scope;
* killable timeout/deadline with process-group SIGTERM/SIGKILL and retry +
  budget accounting;
* validated JSON output rows (``replies``/``steps``/``changed``/``turns``/
  ``timestamps``/``tokens``/``metrics``/``failure``).

Bench-side profile validation is INDEPENDENT of the product's
``comparison._has_local_profile``: a declaration-only profile (flags without a
verified binary hash/version/config/permissions) is rejected (WP9309-D06).

The generated config document is the bench-side contract the owner-approved
profile must realize; the real CLI invocation is only scheduled once the whole
profile validates READY (never declaration-only, never personal config).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.parse import urlparse

OPENCODE_VERSION = "2.5.1"
ADAPTER_NAME = "opencode"

# Strict allowlist for isolated comparator attempt environments (WP9309-D04).
# Everything else in the parent environment — personal HOME/XDG, proxies,
# provider credentials, OPENCODE_*/OPENCHAMBER_* personal config — is dropped;
# only these survive, plus the explicit WP9309_*/isolated-config overrides.
ISOLATED_ENV_ALLOWLIST = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "LC_MESSAGES",
                          "TZ", "TMPDIR", "TEMP", "TMP", "SYSTEMROOT",
                          "COMSPEC", "PYTHONIOENCODING", "NO_COLOR")
COMPARATOR_ENV_PREFIXES = ("OPENCODE_", "OPENCHAMBER_")
PROXY_ENV_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy",
                  "https_proxy", "all_proxy")
CREDENTIAL_ENV_VARS = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "DEEPSEEK_API_KEY",
                       "GEMINI_API_KEY", "GOOGLE_API_KEY", "AZURE_OPENAI_API_KEY",
                       "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY",
                       "GITHUB_TOKEN", "GH_TOKEN", "HF_TOKEN",
                       "TOGETHER_API_KEY", "MISTRAL_API_KEY", "XAI_API_KEY",
                       "OPENROUTER_API_KEY")

# Validated JSON output row contract (WP9309-D04).
REQUIRED_ROW_FIELDS = ("replies", "steps", "changed", "turns", "timestamps",
                       "tokens", "metrics", "failure")
REQUIRED_TIMESTAMP_FIELDS = ("start_epoch", "finish_epoch")
ELIGIBLE_RETRY_FAILURES = ("timeout", "server_error", "sandbox_failure",
                           "crash")

# Full profile schema (WP9309-D06/D09). Declaration-only profiles — nothing
# but local_only/endpoint/isolated_home flags — are rejected.
PROFILE_REQUIRED_KEYS = (
    "binary_path", "binary_sha256", "version",
    "isolated_home", "isolated_config",
    "base_url", "model", "endpoint",
    "timeout_s", "max_retries", "budget_usd",
    "disable_external_providers", "personal_config", "local_only",
)
DECLARATION_ONLY_KEYS = ("local_only", "endpoint", "isolated_home",
                         "isolated_config")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def sha256_file(path: Path | str, *, chunk_size: int = 1 << 20) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _is_loopback(host: str) -> bool:
    host = (host or "").lower().strip("[]")
    return host in ("127.0.0.1", "localhost", "::1")


def probe_binary_version(binary_path: str, *, timeout_s: float = 10.0) -> str:
    """Offline ``--version`` probe in a minimal isolated env; never inference.

    WP-9309 G6c-prep repair A: the probe used to force the unwritable
    ``HOME=/nonexistent-wp9309``; the real OpenCode v2.5.1 CLI creates
    ``$HOME/.local/share/opencode/log`` at startup and exits 1 with
    PermissionDenied, so a real binary could never pass profile validation
    and the external comparator arm was never scheduled. The probe now runs
    the binary against a fresh disposable WRITABLE HOME/XDG tree (created
    per probe, removed afterwards) with a minimal sanitized environment —
    ``PATH`` + ``NO_COLOR`` + the five disposable dirs only, so no personal
    HOME/XDG, no proxy/credential state and no network can leak in. Missing/
    non-executable/timed-out binaries still fail closed to "" (the caller
    treats a probe lacking the required version as a validation problem).
    """
    env = {"PATH": os.environ.get("PATH", ""), "NO_COLOR": "1"}
    root = tempfile.mkdtemp(prefix="wp9309-opencode-probe-")
    try:
        for key, var in (("home", "HOME"),
                         ("config", "XDG_CONFIG_HOME"),
                         ("state", "XDG_STATE_HOME"),
                         ("data", "XDG_DATA_HOME"),
                         ("cache", "XDG_CACHE_HOME")):
            path = os.path.join(root, key)
            os.makedirs(path, exist_ok=True)
            env[var] = path
        try:
            proc = subprocess.run(
                [str(binary_path), "--version"], capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=timeout_s,
                stdin=subprocess.DEVNULL, env=env, start_new_session=True)
        except (OSError, subprocess.SubprocessError):
            return ""
        text = (proc.stdout or proc.stderr or "").strip()
        return text.splitlines()[0][:160] if text else ""
    finally:
        shutil.rmtree(root, ignore_errors=True)


def isolated_config_document(*, base_url: str, model: str,
                             provider_name: str = "lemonade-local",
                             timeout_s: float = 180.0,
                             max_retries: int = 2,
                             budget_usd: float = 0.0) -> dict:
    """The isolated OpenCode config contract: one loopback OpenAI-compatible
    provider, external providers disabled, no hosted fallback, workspace-only
    permissions, bounded timeout/retry/budget (WP9309-D04/D06).

    Provider policy: external providers are disabled via ``enabled_providers``
    ONLY — this document deliberately does NOT emit a wildcard
    ``disabled_providers`` key. WP-9309 G6c-prep follow-up: emitting BOTH
    ``enabled_providers=[provider]`` AND ``disabled_providers=["*"]`` made the
    real OpenCode v2.5.1 reject the generated config with
    ``Model unavailable`` / ``provider.no-route``. An offline probe with the
    real CLI against a deterministic fake loopback server proved that
    removing ``disabled_providers`` yields the expected v2.5.1 config
    resolution (provider policies: deny ``*`` then allow ``provider_name``)
    and a working ``opencode-cli run --standalone --format json
    --model provider/model --auto --session ...`` attempt (2 turns -> 2
    requests, row captured). No wildcard deny is added back.
    """
    return {
        "wp9309": {
            "schema_version": 1,
            "work_package": "WP-9309",
            "harness": ADAPTER_NAME,
            "version": OPENCODE_VERSION,
            "generated_by": "bench/wp9309/opencode_adapter.py",
        },
        "provider": {
            provider_name: {
                "npm": "@ai-sdk/openai-compatible",
                "options": {
                    "baseURL": base_url,
                    "apiKey": "wp9309-local-no-key",
                },
                "models": {model: {"name": model}},
            },
        },
        "model": f"{provider_name}/{model}",
        "small_model": f"{provider_name}/{model}",
        # External providers stay disabled through enabled_providers ONLY:
        # v2.5.1 resolves this to "deny * then allow <provider>" (verified by
        # offline probe with the real CLI against a deterministic fake
        # loopback server). The former disabled_providers=["*"] emitted
        # alongside it broke routing (Model unavailable / provider.no-route);
        # do NOT reintroduce a wildcard disabled_providers key here.
        "enabled_providers": [provider_name],
        "hosted_fallback": "disabled",
        "permissions": {
            "edit": "workspace-only",
            "bash": "workspace-only",
            "external_network": "deny",
            "personal_config": "deny",
        },
        "limits": {
            "timeout_s": timeout_s,
            "max_retries": max_retries,
            "budget_usd": budget_usd,
        },
        "autoupdate": False,
        "model_catalog_fetch": False,
    }


def write_isolated_config(config_dir: Path | str, *, base_url: str, model: str,
                          **kwargs) -> Path:
    config_dir = Path(config_dir)
    config_dir.mkdir(parents=True, exist_ok=True)
    doc = isolated_config_document(base_url=base_url, model=model, **kwargs)
    out = config_dir / "opencode.wp9309.json"
    out.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n",
                   encoding="utf-8")
    return out


def validate_profile(profile: dict, *, endpoint: str,
                     personal_home: str | None = None) -> list[str]:
    """Bench-side independent profile validation (WP9309-D06).

    Returns a list of issues (empty = fully verified READY). A
    declaration-only profile, a missing/mismatched binary hash or version, a
    non-loopback destination, personal configuration or personal env vars all
    fail closed.
    """
    problems: list[str] = []
    if not isinstance(profile, dict):
        return ["profile is not a dict"]
    missing = [k for k in PROFILE_REQUIRED_KEYS if profile.get(k) in (None, "")]
    if missing:
        problems.append(f"profile missing required keys: {missing}")
        # declaration-only shortcut: flags without the verification keys
        if all(k in profile for k in ("local_only", "endpoint")) and \
                not profile.get("binary_sha256"):
            problems.append("declaration-only profile rejected "
                            "(no binary hash/version/config verification)")
        return problems

    binary = Path(str(profile["binary_path"]))
    if not binary.is_file():
        problems.append(f"comparator binary missing: {binary}")
    else:
        declared_sha = str(profile["binary_sha256"])
        if not _SHA256_RE.match(declared_sha):
            problems.append("declared binary_sha256 is not a 64-hex digest")
        else:
            actual = sha256_file(binary)
            if actual != declared_sha:
                problems.append(f"binary sha256 mismatch: declared "
                                f"{declared_sha[:12]}… actual {actual[:12]}…")
        declared_version = str(profile["version"])
        if OPENCODE_VERSION not in declared_version:
            problems.append(f"declared version {declared_version!r} does not "
                            f"contain required {OPENCODE_VERSION}")
        probed = probe_binary_version(binary)
        if OPENCODE_VERSION not in probed:
            problems.append(f"binary --version probe lacks {OPENCODE_VERSION}: "
                            f"{probed!r}")

    base_url = str(profile["base_url"])
    parsed = urlparse(base_url)
    if parsed.scheme != "http" or not _is_loopback(parsed.hostname or ""):
        problems.append(f"profile base_url not loopback http: {base_url}")
    endpoint_parsed = urlparse(str(endpoint or ""))
    if not endpoint or parsed.netloc != endpoint_parsed.netloc:
        problems.append(f"profile base_url {base_url} does not match the frozen "
                        f"endpoint {endpoint}")
    if str(profile.get("model") or "") == "":
        problems.append("profile has no model mapping")

    personal_home = personal_home or str(Path.home())
    for key in ("isolated_home", "isolated_config"):
        value = Path(str(profile[key]))
        if str(value) == str(Path(personal_home)) or \
                str(value).startswith(str(Path(personal_home)) + os.sep):
            problems.append(f"profile {key} resolves inside the personal home")
        if not value.exists():
            problems.append(f"profile {key} directory does not exist: {value}")

    if profile.get("disable_external_providers") is not True:
        problems.append("profile must disable external providers")
    if profile.get("personal_config"):
        problems.append("profile must not use personal configuration")
    if profile.get("local_only") is not True:
        problems.append("profile must declare local_only")
    timeout_s = profile.get("timeout_s")
    if not isinstance(timeout_s, (int, float)) or timeout_s <= 0:
        problems.append("profile timeout_s must be a positive number")
    retries = profile.get("max_retries")
    if not isinstance(retries, int) or retries < 0:
        problems.append("profile max_retries must be a non-negative integer")
    budget = profile.get("budget_usd")
    if not isinstance(budget, (int, float)) or budget < 0:
        problems.append("profile budget_usd must be a non-negative number")

    # personal comparator env vars must not leak into validation/attempt
    leaked = sorted(name for name in os.environ
                    if any(name.startswith(p)
                           for p in COMPARATOR_ENV_PREFIXES))
    if leaked:
        problems.append(f"personal comparator env vars present: {leaked}")
    return problems


def build_attempt_env(profile: dict, *, workspace: Path,
                      attempt_dirs: dict, endpoint: str, model_id: str,
                      context: int, task_key: str, payload_path: Path,
                      isolated_config_path: Path) -> dict:
    """Strict allowlist attempt environment (WP9309-D04).

    Starts from nothing but the allowlist, forces disposable per-attempt
    HOME/XDG directories, points OPENCODE_CONFIG at the isolated generated
    config, and adds the WP9309_* dispatch context. Personal
    OPENCODE_*/OPENCHAMBER_*, proxy and credential variables can never enter.
    """
    env: dict = {}
    for name in ISOLATED_ENV_ALLOWLIST:
        value = os.environ.get(name)
        if value:
            env[name] = value
    # belt-and-braces: never carry personal comparator/proxy/credential state
    env = {k: v for k, v in env.items()
           if not any(k.startswith(p) for p in COMPARATOR_ENV_PREFIXES)
           and k not in PROXY_ENV_VARS and k not in CREDENTIAL_ENV_VARS}
    env.update({
        "HOME": str(attempt_dirs["home"]),
        "XDG_CONFIG_HOME": str(attempt_dirs["config"]),
        "XDG_STATE_HOME": str(attempt_dirs["state"]),
        "XDG_DATA_HOME": str(attempt_dirs["data"]),
        "XDG_CACHE_HOME": str(attempt_dirs["cache"]),
        "OPENCODE_CONFIG": str(isolated_config_path),
        "WP9309_TASK_KEY": str(task_key),
        "WP9309_ADAPTER": ADAPTER_NAME,
        "WP9309_KIND": "opencode",
        "WP9309_PAYLOAD": str(payload_path),
        "WP9309_ENDPOINT": str(endpoint),
        "WP9309_MODEL_ID": str(model_id),
        "WP9309_CONTEXT": str(context),
        "WP9309_WORKSPACE": str(workspace),
        "WP9309_ARM": ADAPTER_NAME,
    })
    for key, var in (("home", "HOME"), ("config", "XDG_CONFIG_HOME"),
                     ("state", "XDG_STATE_HOME"), ("data", "XDG_DATA_HOME"),
                     ("cache", "XDG_CACHE_HOME")):
        if attempt_dirs.get(key):
            env[var] = str(attempt_dirs[key])
    return env


def validate_row(row) -> list[str]:
    """Validate the comparator's JSON output row contract (WP9309-D04)."""
    problems: list[str] = []
    if not isinstance(row, dict):
        return ["row is not a JSON object"]
    for field in REQUIRED_ROW_FIELDS:
        if field not in row:
            problems.append(f"row missing field: {field}")
    if problems:
        return problems
    if not isinstance(row["replies"], str):
        problems.append("replies must be a string")
    if not isinstance(row["steps"], list):
        problems.append("steps must be a list")
    if not isinstance(row["changed"], list):
        problems.append("changed must be a list")
    if not isinstance(row["turns"], int) or isinstance(row["turns"], bool):
        problems.append("turns must be an integer")
    timestamps = row["timestamps"]
    if not isinstance(timestamps, dict):
        problems.append("timestamps must be an object")
    else:
        for field in REQUIRED_TIMESTAMP_FIELDS:
            value = timestamps.get(field)
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                problems.append(f"timestamps.{field} must be numeric")
    if not isinstance(row["tokens"], dict):
        problems.append("tokens must be an object")
    if not isinstance(row["metrics"], dict):
        problems.append("metrics must be an object")
    failure = row["failure"]
    if failure is not None and not isinstance(failure, (str, dict)):
        problems.append("failure must be null, a string or an object")
    return problems


def _kill_process_group(pid: int, *, grace_s: float = 2.0) -> bool:
    """SIGTERM then SIGKILL the attempt's process group; True when reaped."""
    try:
        pgid = os.getpgid(pid)
    except OSError:
        try:
            os.waitpid(pid, 0)
        except ChildProcessError:
            pass
        return True
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(pgid, sig)
        except OSError:
            pass
        deadline = time.monotonic() + (grace_s if sig == signal.SIGTERM else 5.0)
        while time.monotonic() < deadline:
            try:
                done, _ = os.waitpid(pid, os.WNOHANG)
                if done == pid:
                    return True
            except ChildProcessError:
                return True
            time.sleep(0.05)
    return False


def run_attempt(*, command: list, env: dict, workdir: Path, timeout_s: float,
                max_retries: int = 0, payload_path: Path | None = None,
                sleep: object = time.sleep) -> dict:
    """Run one killable comparator attempt and return the validated row.

    The child runs in its own process group (``start_new_session``); on
    timeout the whole group gets SIGTERM then SIGKILL and is reaped BEFORE
    returning, so no late workspace/server effects survive (WP9309-D07).
    Retries apply only to eligible infrastructure failures and are accounted.
    """
    workdir = Path(workdir)
    attempts_used = 0
    started = time.time()
    last_failure = ""
    for attempt in range(max_retries + 1):
        attempts_used += 1
        proc = None
        try:
            proc = subprocess.Popen(
                [str(c) for c in command], cwd=str(workdir), env=env,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                encoding="utf-8", errors="replace", start_new_session=True,
                stdin=subprocess.DEVNULL)
        except OSError as exc:
            return {"failure": f"opencode-exec: {exc}",
                    "attempts_used": attempts_used,
                    "elapsed_s": round(time.time() - started, 3)}
        timed_out = False
        try:
            stdout, stderr = proc.communicate(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
            killed = _kill_process_group(proc.pid)
            try:
                stdout, stderr = proc.communicate(timeout=5)
            except Exception:
                stdout, stderr = "", ""
            if not killed:
                return {"failure": "opencode-unkillable-attempt",
                        "attempts_used": attempts_used,
                        "elapsed_s": round(time.time() - started, 3)}
        rc = proc.returncode
        if timed_out:
            last_failure = f"timeout: exceeded {timeout_s}s wall clock"
            if attempt < max_retries:
                continue
            return {"failure": last_failure, "attempts_used": attempts_used,
                    "elapsed_s": round(time.time() - started, 3),
                    "retried": True}
        if rc != 0:
            last_failure = (f"crash: rc={rc} "
                            f"{(stderr or stdout or '')[:160]}")
            if attempt < max_retries and \
                    any(kind in last_failure for kind in ELIGIBLE_RETRY_FAILURES):
                continue
            return {"failure": last_failure, "attempts_used": attempts_used,
                    "elapsed_s": round(time.time() - started, 3)}
        row = None
        for line in reversed((stdout or "").splitlines()):
            line = line.strip()
            if line.startswith("{"):
                try:
                    row = json.loads(line)
                    break
                except json.JSONDecodeError:
                    continue
        if row is None:
            last_failure = "row-missing: no JSON row on stdout"
            if attempt < max_retries:
                continue
            return {"failure": last_failure, "attempts_used": attempts_used,
                    "elapsed_s": round(time.time() - started, 3)}
        row_problems = validate_row(row)
        if row_problems:
            return {"failure": f"row-validation: {'; '.join(row_problems)}",
                    "attempts_used": attempts_used,
                    "elapsed_s": round(time.time() - started, 3),
                    "row": row}
        row["_adapter"] = {
            "harness": ADAPTER_NAME,
            "version": OPENCODE_VERSION,
            "attempts_used": attempts_used,
            "elapsed_s": round(time.time() - started, 3),
            "payload_path": str(payload_path) if payload_path else None,
        }
        return row
    return {"failure": last_failure or "opencode-failed",
            "attempts_used": attempts_used,
            "elapsed_s": round(time.time() - started, 3)}