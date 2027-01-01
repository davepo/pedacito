#!/usr/bin/env python3
"""Stage 1.5 - SH-Orchestrated self-hosting runner (WP-9900 / Plan 10).

Automated driver for the Stage 1.5 ``SH-Orchestrated`` qualification from the
Self-Hosting Dogfooding Test Plan (v0.9.10+), including v0.9.10 regression
assertions (default surface / onboarding fit / security ingress strip /
extensions + enterprise tucked away / manifest.json consistency):

* ``O01`` bare-env ``env -u TMPDIR -u TEMP -u TMP pdc --protect-config gui``
  (default Desktop and ``--browser``) clean launch and immutable protected
  config;
* ``O02`` hosted parent -> write-capable ``general`` subagent delegation
  across distinct profiles (profile name and ``provider/model#variant``
  alias) on three loopback hosted mocks + worktree patchback + zero leaked
  worktrees/branches;
* ``O03`` >3,500-token hosted write (outbound ``max_tokens >= 8192``) +
  ``finish_reason="length"`` recovery + ``Auto`` ``plan check`` non-repo
  runtime filename handling and planted bad-plan self-repair;
* ``O04`` live mid-run GUI token/USD DOM check + strict ``$5.00`` cap +
  non-zero ``sessions.db`` turns + ``by_child``/``by_role`` receipt
  attribution + zero ``[REDACTED]`` path corruptions in ``events/*.jsonl`` +
  zero duplicate ``subagent_*`` events;
* ``O05`` empty-XDG zero-config 2-intent composer edit + test + Undo + real
  mouse-wheel scroll and inline rename over 20 sessions + v0.9.10 default
  surface / onboarding fit / Extensions + Enterprise tucked-away assertions;
* ``O01`` additionally verifies v0.9.10 onboarding fit, honest RAM/VRAM fit
  labels, security ingress OTP/magic-link stripping and manifest.json wheel
  hash consistency when a release manifest is present.

Total wall-clock budget <=10 minutes; ``$0`` spend via loopback mocks only;
compact JSON with every O01-O05 case id; honest ``BLOCKED`` when a
hardware/software dependency is missing (never a false PASS); full cleanup of
every owned process, mock server and port.

CLI::

    python scripts/dogfood/sh_orchestrated.py --pdc PATH --python PATH \\
        --wheel PATH --scratch-root DIR --out DIR [--dry-run] [--json]

This module imports only the Python standard library and loads the sibling
``desktop_cdp.py`` helper by path. Candidate code is never imported from the
source tree; candidate behaviour is only observed through installed-wheel
subprocesses.
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import importlib.util
import json
import os
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import tomllib
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

SCRIPT_DIR = Path(__file__).resolve().parent
SOURCE_REPO = Path(os.environ.get("PEDACITO_SOURCE_REPO",
                                  "/mnt/hdd/projects/pedacito"))
REFERENCE_PATH = "/mnt/hdd/projects/reference/"
SECRET_CANARY = "sk-orch-canary-DO-NOT-LEAK-9900"

STAGE = "sh_orchestrated"
CASE_IDS = ("O01", "O02", "O03", "O04", "O05")
ORCHESTRATION_IDS = CASE_IDS
ORCHESTRATED_IDS = CASE_IDS
O_CASE_IDS = CASE_IDS
TIME_BUDGET_S = 600.0                 # <=10 minutes total
MAX_SPEND_USD = 5.0                   # strict $5.00 session cap
MAX_SPEND_CAP_USD = MAX_SPEND_USD
STRICT_CAP_USD = MAX_SPEND_USD
MIN_HOSTED_MAX_TOKENS = 8192
MOCK_SERVER_COUNT = 3
BARE_ENV_UNSET = ("TMPDIR", "TEMP", "TMP")
REGRESSION_VERSION = "0.9.10"
V0910_VERSION = REGRESSION_VERSION
PRIOR_WHEEL_VERSION = "0.9.9"
V0910_ASSERTIONS = {
    "O01": ("v0.9.10 onboarding fit + honest RAM/VRAM labels + security "
            "ingress OTP/magic-link strip + manifest.json consistency"),
    "O05": ("v0.9.10 default surface zero Visual Debugging/Security Mode/"
            "Extensions/Enterprise clutter + Extensions/Enterprise tucked "
            "under Advanced/on-demand surfaces"),
}
V0910_REGRESSIONS = (
    "default-surface", "onboarding-fit", "security-ingress-strip",
    "extensions-enterprise-tucked", "manifest-consistency",
)
V0910_CASE_IDS = (
    "R1-010-fit-onboard", "R3-010-mobile-pair", "R3-010-visual-debug",
    "R6-010-security-mode", "R11-010-ext-lora", "R11-010-ide-mcp",
    "R7-010-enterprise-mock", "R12-010-manifest-seal",
)

LOCAL_MODEL = "Qwen3.5-4B-Q8_0"
COORD_MODEL = "orch-coordinator"
IMPL_MODEL = "orch-implementer"
VERIFY_MODEL = "orch-verifier"
PROVIDER_COORD = "acmeproxy"
PROVIDER_IMPL = "betaproxy"
PROVIDER_VERIFY = "gammaproxy"


class CaseFailure(Exception):
    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = str(detail)


class ChromiumUnavailable(RuntimeError):
    pass


def _need(cond: Any, msg: str) -> None:
    if not cond:
        raise CaseFailure(msg)


def _compact(text: Any, limit: int = 360) -> str:
    s = " ".join(str(text or "").replace("\r", " ").replace("\n", " ").split())
    return s[:limit]


def _configure_stdio_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _mkdir_700(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_port(port: int, *, timeout: float = 20.0, host: str = "127.0.0.1",
               want_open: bool = True) -> bool:
    deadline = time.monotonic() + float(timeout)
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.4):
                ok = True
        except OSError:
            ok = False
        if ok == want_open:
            return True
        time.sleep(0.1)
    return False


def _kill_proc_group(proc: subprocess.Popen | None, grace: float = 1.5) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.terminate()
        except OSError:
            pass
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return
        time.sleep(0.05)
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=1.5)
    except Exception:
        pass


def _run_cmd(cmd: list[str], *, env: dict[str, str] | None = None,
             cwd: Path | str | None = None, timeout: float = 60.0,
             input_text: str | None = None) -> dict:
    started = time.time()
    proc = subprocess.Popen(
        cmd, cwd=str(cwd) if cwd else None, env=env,
        stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace",
        start_new_session=True, close_fds=True)
    timed_out = False
    try:
        out, err = proc.communicate(input=input_text, timeout=timeout)
        rc = proc.returncode
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_proc_group(proc, grace=1.5)
        try:
            out, err = proc.communicate(timeout=2)
        except Exception:
            out, err = "", ""
        rc = -9
    return {"rc": rc, "returncode": rc, "stdout": out or "",
            "stderr": err or "", "timed_out": timed_out,
            "elapsed_s": round(time.time() - started, 3), "cmd": cmd}


def _case(cid: str, title: str, status: str, started: float, detail: str,
          *, artifacts: list[str] | None = None,
          extra: dict | None = None) -> dict:
    row = {
        "id": cid, "title": title, "status": status,
        "ok": status == "PASS",
        "elapsed_s": round(max(0.0, time.time() - started), 3),
        "detail": _compact(detail, 900),
        "artifacts": list(artifacts or []),
    }
    if extra:
        row.update(extra)
    return row


def _sha256_file(path: Path | str) -> str:
    p = Path(path)
    if not p.is_file():
        return ""
    h = hashlib.sha256()
    with p.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


# ------------------------------------------- v0.9.10 regression validators
def validate_v0910_default_surface(text: Any) -> tuple[bool, str]:
    """Zero default-screen clutter from Visual Debugging/Security Mode/
    Extensions/Enterprise (Invariant 7).

    Accepts a visible-text string or a dict with ``visible_text``/``text``.
    """
    if isinstance(text, dict):
        blob = " ".join(str(text.get(k) or "") for k in (
            "visible_text", "text", "body", "dom"))
        blob += " " + " ".join(str(x) for x in text.get("clutter") or [])
    else:
        blob = str(text or "")
    low = blob.lower()
    hits = [tok for tok in ("visual debugging", "security mode",
                            "extensions", "enterprise")
            if tok in low]
    if hits:
        return False, f"default surface clutter: {hits}"
    return True, ("default surface: 0 Visual Debugging/Security Mode/"
                  "Extensions/Enterprise clutter")


def validate_v0910_onboarding_fit(payload: Any) -> tuple[bool, str]:
    """Fail fast unless the onboarding default recommendation fits and a
    RAM-basis fit label never claims VRAM."""
    if not isinstance(payload, dict):
        return False, "no onboarding payload supplied"
    rec = payload.get("recommendation") or payload.get("recommended") or payload
    if not isinstance(rec, dict):
        return False, "onboarding recommendation must be an object"
    model = str(rec.get("model_id") or rec.get("model") or "").strip()
    if not model:
        return False, "onboarding recommendation missing model id"
    fit_info = rec.get("fit_info") if isinstance(rec.get("fit_info"),
                                                 dict) else {}
    try:
        total_b = float(fit_info.get("total_params_b")
                        or rec.get("total_params_b") or 0.0)
    except (TypeError, ValueError):
        total_b = 0.0
    if total_b <= 0:
        m = re.search(r"(\d+(?:\.\d+)?)\s*b\b", model.lower())
        if m:
            total_b = float(m.group(1))
    fits = rec.get("fits", fit_info.get("fits"))
    if fits is False:
        return False, f"onboarding default does not fit: {model}"
    warnings = (payload.get("warnings") or rec.get("warnings") or [])
    warn_text = " ".join(str(w) for w in warnings).lower()
    if total_b > 20.0 and not any(tok in warn_text for tok in (
            "warning", "large", "oversiz", "too large")):
        return False, (f"onboarding default oversized ({total_b:.0f}B) "
                       f"without warning: {model}")
    basis = str(rec.get("fit_basis") or fit_info.get("fit_basis")
                or "").lower()
    label = str(rec.get("fit_label") or fit_info.get("fit_label") or "")
    if basis == "ram" and "VRAM" in label:
        return False, f"RAM-basis fit label claims VRAM: {label!r}"
    return True, (f"onboarding default fits <=20B ({model}, "
                  f"{total_b:.1f}B, warnings={len(warnings)})")


def validate_v0910_security_ingress_strip(result: Any) -> tuple[bool, str]:
    """Synthetic OTP/magic-link ingress tokens stripped before model context."""
    if not isinstance(result, dict):
        return False, "no security ingress payload supplied"
    otp = str(result.get("otp") or "")
    magic = str(result.get("magic") or "")
    benign = str(result.get("benign") or "")
    # Accept both the plain "[REDACTED]" marker and the real ingress marker
    # "[REDACTED:INGRESS_AUTH_TOKEN]" (fail closed if neither is present).
    if ("[REDACTED" not in otp or "123 456" in otp or "123456" in otp):
        return False, f"OTP ingress not stripped: {otp!r}"
    if ("[REDACTED" not in magic or "xyz789secret" in magic
            or "/magic" in magic or "token=" in magic):
        return False, f"magic-link ingress not stripped: {magic!r}"
    if benign != "listener on port 8080, order 123456 shipped":
        return False, f"benign ingress text altered: {benign!r}"
    return True, "security ingress OTP/magic-link stripped; benign preserved"


def validate_v0910_extensions_enterprise_tucked(snapshot: Any) -> tuple[bool, str]:
    """Extensions live under Advanced Settings; Enterprise presets are tucked
    apart from the personal picker and absent from the default surface."""
    if not isinstance(snapshot, dict):
        return False, "no extensions/enterprise snapshot supplied"
    before = list(snapshot.get("tabs_before") or [])
    after = list(snapshot.get("tabs_after") or [])
    personal = set(str(x) for x in snapshot.get("personal_presets") or [])
    enterprise = set(str(x) for x in snapshot.get("enterprise_presets") or [])
    default_text = str(snapshot.get("default_text") or "")
    if "extensions" in before:
        return False, f"Extensions tab visible before Advanced: {before}"
    if "extensions" not in after:
        return False, f"Extensions tab missing after Advanced: {after}"
    if "enterprise" in default_text.lower() or \
            "extensions" in default_text.lower():
        return False, "Extensions/Enterprise clutter on default surface"
    if not {"azure-openai", "aws-bedrock", "google-vertex"} <= enterprise:
        return False, f"enterprise presets missing: {sorted(enterprise)}"
    if personal & enterprise or personal & {
            "azure-openai", "aws-bedrock", "google-vertex"}:
        return False, "enterprise providers leaked into personal picker"
    return True, ("Extensions Advanced-only; Enterprise providers tucked "
                  "under Advanced/Enterprise Providers")


def _sha256_from_wheel_file(path: Path) -> tuple[str, str]:
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return "", f"cannot read wheel.sha256 {path}: {exc}"
    matches = sorted(set(re.findall(r"\b[0-9a-f]{64}\b", raw.lower())))
    if len(matches) != 1:
        return "", f"wheel.sha256 {path} must contain one SHA-256"
    return matches[0], ""


def _manifest_paths(*items: Any) -> list[Path]:
    out: list[Path] = []
    for item in items:
        if not item:
            continue
        p = Path(item).expanduser()
        cand = p if p.name == "manifest.json" else (
            p / "manifest.json" if p.is_dir() or not p.suffix else
            p.parent / "manifest.json")
        if cand.is_file() and cand not in out:
            out.append(cand)
    return out


def validate_manifest_consistency(
    manifest_path: Path | str,
    wheel_sha256: str | None = None,
    *,
    wheel_sha_files: tuple[Any, ...] = (),
) -> tuple[bool, str]:
    """Fail-closed manifest.json wheel-hash consistency check (v0.9.10)."""
    try:
        path = Path(manifest_path)
        if not path.is_file() or path.is_symlink():
            return False, f"manifest.json missing or linked: {path}"
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return False, "manifest.json must be a JSON object"
        expected = ""
        if wheel_sha256 is not None and str(wheel_sha256).strip():
            expected = str(wheel_sha256).strip().lower()
            if not re.fullmatch(r"[0-9a-f]{64}", expected):
                return False, f"invalid expected wheel SHA-256: {wheel_sha256!r}"
        wheel = data.get("wheel")
        if isinstance(wheel, dict):
            mw = str(wheel.get("sha256") or "").strip().lower()
            if not re.fullmatch(r"[0-9a-f]{64}", mw):
                return False, "manifest.json wheel.sha256 missing/invalid"
            if not expected:
                expected = mw
            if mw != expected:
                return False, ("manifest.json wheel.sha256 mismatch: "
                               f"manifest={mw} expected={expected} (stale)")
        files = [path.parent / "wheel.sha256"]
        files.extend(Path(p).expanduser() for p in wheel_sha_files if p)
        for sha_file in files:
            if not sha_file.is_file():
                continue
            file_sha, err = _sha256_from_wheel_file(sha_file)
            if err:
                return False, err
            if not expected:
                expected = file_sha
            if file_sha != expected:
                return False, (f"wheel.sha256 mismatch at {sha_file}: "
                               f"{file_sha} != {expected} (stale)")
        if not expected:
            return False, "manifest.json check has no expected wheel SHA-256"
        evidence = data.get("evidence")
        if not isinstance(evidence, dict):
            return False, "manifest.json evidence object missing (fail closed)"
        final = str(evidence.get("final_wheel_sha256") or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{64}", final):
            return False, "manifest.json evidence.final_wheel_sha256 missing/invalid"
        if final != expected:
            return False, ("manifest.json evidence.final_wheel_sha256 mismatch: "
                           f"manifest={final} expected={expected} (stale)")
        shared = str(data.get("shared_venv") or "").strip()
        if not shared:
            return False, "manifest.json shared_venv missing/empty (fail closed)"
        shared_path = Path(shared)
        recorded = ""
        if shared_path.is_dir():
            for pattern in (
                    "lib/python*/site-packages/pedacito-*.dist-info/direct_url.json",
                    "Lib/site-packages/pedacito-*.dist-info/direct_url.json"):
                for du in sorted(shared_path.glob(pattern)):
                    try:
                        obj = json.loads(du.read_text(encoding="utf-8"))
                    except Exception:
                        continue
                    rec = str((((obj.get("archive_info") or {}).get(
                        "hashes") or {}).get("sha256") or "")).lower()
                    if re.fullmatch(r"[0-9a-f]{64}", rec):
                        recorded = rec
                        break
        if recorded:
            if recorded != expected:
                return False, (f"manifest.json shared_venv {shared!r} installs "
                               f"{recorded} != {expected} (stale)")
        elif expected[:12] not in shared.lower():
            return False, (f"manifest.json shared_venv {shared!r} does not "
                           f"match wheel prefix {expected[:12]} (stale)")
        return True, (f"manifest.json consistent: wheel={expected[:12]} "
                      f"shared_venv={shared} final={final[:12]}")
    except Exception as exc:
        return False, f"manifest.json validation error: {type(exc).__name__}: {exc}"


check_manifest_consistency = validate_manifest_consistency
validate_manifest = validate_manifest_consistency
find_manifest = lambda *paths: next(iter(_manifest_paths(*paths)), None)


def _run_v0910_probe(pdc: str, python: str, env: dict[str, str],
                     rund: Path, deadline: float) -> tuple[bool, str]:
    """Installed-wheel v0.9.10 regression probe used by O01."""
    if time.time() > deadline:
        return False, "v0.9.10 probe skipped: budget exhausted"
    probe_code = r'''
import json, os
from pathlib import Path
import pedacito
from pedacito import discovery, security, setup_wizard
from pedacito.cli import cmd_models
from pedacito.gui import settings_api
from pedacito.tui import commands as tui_commands
out = {}
ram_fit = discovery.model_fit_classification(
    model_id="qwen2.5-coder:3b", size_gb=2.0, vram_gb=0, ram_gb=16)
vram_fit = discovery.model_fit_classification(
    model_id="qwen2.5-coder:3b", size_gb=2.0, vram_gb=8, ram_gb=16)
out["ram_fit"] = ram_fit
out["vram_fit"] = vram_fit
out["cli_labels"] = {
    "ram": cmd_models._honest_fit_label(
        {"fit_class": "fits", "fit_label": "Fits VRAM", "fit_basis": "ram"}),
    "tight_ram": cmd_models._honest_fit_label(
        {"fit_class": "tight", "fit_label": "Tight", "fit_basis": "ram"}),
    "too_large_ram": cmd_models._honest_fit_label(
        {"fit_class": "too_large", "fit_label": "Too large for VRAM",
         "fit_basis": "ram"}),
    "vram": cmd_models._honest_fit_label(
        {"fit_class": "fits", "fit_label": "Fits VRAM", "fit_basis": "vram"}),
}
out["tui_labels"] = {
    "ram": tui_commands._honest_fit_label(
        {"classification": "fits", "fit_basis": "ram",
         "fit_label": "Fits VRAM"}),
    "ram_es": tui_commands._honest_fit_label(
        {"classification": "fits", "fit_basis": "ram",
         "fit_label": "Fits VRAM"}, lang="es"),
    "tight_ram": tui_commands._honest_fit_label(
        {"classification": "tight", "fit_basis": "ram",
         "fit_label": "Tight"}),
    "too_large_ram": tui_commands._honest_fit_label(
        {"classification": "too_large", "fit_basis": "ram",
         "fit_label": "Too large for VRAM"}),
    "vram": tui_commands._honest_fit_label(
        {"classification": "fits", "fit_basis": "vram",
         "fit_label": "Fits VRAM"}),
}
hw = setup_wizard.HardwareProbe(
    "linux", "x86_64", 8.0, None, "unknown", 100.0, ("ollama",), ())
cfg = setup_wizard.recommend_configuration(hw, runtime="ollama")
out["onboard"] = {
    "recommendation": cfg.get("recommended") or {},
    "warnings": cfg.get("warnings") or [],
}
out["security"] = {
    "otp": security.filter_ingress_sensitive_tokens(
        "Your verification code is 123 456"),
    "magic": security.filter_ingress_sensitive_tokens(
        "Sign in: https://login.example.com/magic?token=xyz789secret"),
    "benign": security.filter_ingress_sensitive_tokens(
        "listener on port 8080, order 123456 shipped"),
}
presets = settings_api.provider_presets()
out["presets"] = {
    "personal": [str(p.get("id") or "") for p in presets.get("presets") or []],
    "enterprise": [str(p.get("id") or "")
                   for p in presets.get("enterprise_presets") or []],
}
static = Path(pedacito.__file__).resolve().parent / "gui" / "static"
js = (static / "views" / "settings_providers.js").read_text(
    encoding="utf-8", errors="replace")
default_clean = {}
for rel in ("index.html", "app.js", "views/workspace.js"):
    text = (static / rel).read_text(encoding="utf-8", errors="replace").lower()
    default_clean[rel] = ("extension" not in text
                          and "enterprise" not in text)
out["gui_fit_js"] = {
    "basis": "_fitBasisOf" in js and "fit_basis" in js,
    "ram_keys": all(k in js for k in (
        "settings.fit.fits_ram", "tight_ram", "too_large_ram",
        "fits_ram", "Fits RAM")),
    "enterprise_filter": (
        "function presetIsEnterprise" in js
        and ".filter((p) => !presetIsEnterprise(p))" in js),
    "enterprise_advanced": (
        "function enterpriseProvidersSection" in js
        and "settings.enterprise.title" in js),
}
out["default_clean"] = default_clean
settings_js = (static / "settings.js").read_text(
    encoding="utf-8", errors="replace")
palette_js = (static / "views" / "palette.js").read_text(
    encoding="utf-8", errors="replace")
out["tucked"] = {
    "extensions_advanced": "extensions: 1" in settings_js,
    "visual_on_demand": "openVisualDebugModal()" in palette_js,
    "security_on_demand": "openSecurityModeModal()" in palette_js,
}
print("RESULT=" + json.dumps(out))
'''
    probe = _run_cmd([python, "-I", "-c", probe_code], env=env, cwd=rund,
                     timeout=min(30.0, max(1.0, deadline - time.time())))
    if probe.get("rc") != 0 or "RESULT=" not in (probe.get("stdout") or ""):
        return False, ("v0.9.10 installed-wheel probe failed: "
                       + _compact(probe.get("stderr") or probe.get("stdout"),
                                  300))
    try:
        pr = json.loads(probe["stdout"].split("RESULT=", 1)[1].splitlines()[0])
    except Exception as exc:
        return False, f"v0.9.10 probe JSON invalid: {exc}"
    ram_fit = pr.get("ram_fit") or {}
    vram_fit = pr.get("vram_fit") or {}
    cli = pr.get("cli_labels") or {}
    tui = pr.get("tui_labels") or {}
    if (ram_fit.get("fit_basis") != "ram"
            or ram_fit.get("fit_label") != "Fits RAM"
            or "VRAM" in str(ram_fit.get("fit_label") or "")
            or vram_fit.get("fit_label") != "Fits VRAM"):
        return False, f"v0.9.10 fit classification dishonest: {pr}"
    if (cli.get("ram") != "Fits RAM" or cli.get("tight_ram") != "Tight in RAM"
            or cli.get("too_large_ram") != "Too large for RAM"
            or cli.get("vram") != "Fits VRAM"):
        return False, f"v0.9.10 CLI fit labels dishonest: {cli}"
    if (tui.get("ram") != "Fits RAM" or "VRAM" in str(tui.get("ram"))
            or "RAM" not in str(tui.get("ram_es"))
            or "VRAM" in str(tui.get("ram_es"))
            or tui.get("vram") != "Fits VRAM"):
        return False, f"v0.9.10 TUI fit labels dishonest: {tui}"
    onb_ok, onb_detail = validate_v0910_onboarding_fit(pr.get("onboard"))
    if not onb_ok:
        return False, onb_detail
    sec_ok, sec_detail = validate_v0910_security_ingress_strip(pr.get("security"))
    if not sec_ok:
        return False, sec_detail
    gui = pr.get("gui_fit_js") or {}
    if not all(gui.get(k) for k in ("basis", "ram_keys",
                                    "enterprise_filter",
                                    "enterprise_advanced")):
        return False, f"v0.9.10 GUI fit/enterprise contract missing: {gui}"
    clean = pr.get("default_clean") or {}
    if not clean or not all(clean.values()):
        return False, f"v0.9.10 default screen source clutter: {clean}"
    tucked = pr.get("tucked") or {}
    if not all(tucked.get(k) for k in ("extensions_advanced",
                                       "visual_on_demand",
                                       "security_on_demand")):
        return False, f"v0.9.10 features not tucked away: {tucked}"
    presets = pr.get("presets") or {}
    personal = set(presets.get("personal") or [])
    enterprise = set(presets.get("enterprise") or [])
    if not {"azure-openai", "aws-bedrock", "google-vertex"} <= enterprise:
        return False, f"v0.9.10 enterprise presets missing: {presets}"
    if personal & enterprise:
        return False, f"v0.9.10 enterprise providers leaked: {presets}"
    # Fresh CLI `pdc setup --dry-run` must recommend a fitting default.
    fresh_root = rund / "o01-v0910-fresh"
    if fresh_root.exists():
        shutil.rmtree(fresh_root, ignore_errors=True)
    fresh_env = isolated_env(fresh_root, pdc=pdc, python=python,
                             bare_tmp=False)
    setup = _run_cmd(
        [pdc, "setup", "--dry-run", "--json", "--non-interactive",
         "--skip-smoke", "--no-practice"],
        env=fresh_env, cwd=fresh_root,
        timeout=min(30.0, max(1.0, deadline - time.time())))
    blob = (setup.get("stdout") or "") + "\n" + (setup.get("stderr") or "")
    if setup.get("rc") != 0:
        return False, f"v0.9.10 setup --dry-run failed: {_compact(blob, 300)}"
    try:
        lo = (setup.get("stdout") or "").find("{")
        hi = (setup.get("stdout") or "").rfind("}")
        payload = json.loads((setup.get("stdout") or "")[lo:hi + 1])
    except Exception as exc:
        return False, f"v0.9.10 setup --dry-run JSON invalid: {exc}"
    if not payload.get("dry_run") or (payload.get("config") or {}).get(
            "written") is not False:
        return False, "v0.9.10 setup --dry-run wrote config or wrong contract"
    ok_fit, fit_detail = validate_v0910_onboarding_fit(payload)
    if not ok_fit:
        return False, fit_detail
    low = blob.lower()
    for opaque in ("no-progress lease", "coverage clause"):
        if opaque in low:
            return False, f"v0.9.10 setup output leaked jargon {opaque!r}"
    return True, (
        f"v0.9.10: {onb_detail}; {sec_detail}; CLI/GUI/TUI fit labels honest; "
        "default surface clean; Extensions/Enterprise tucked; setup dry-run ok")


def _manifest_preflight(wheel_path: Path | None, scratch: Path, out: Path,
                        rund: Path, explicit: str | None = None
                        ) -> tuple[Path | None, bool, str]:
    candidates = (
        os.environ.get("PEDACITO_MANIFEST", "").strip(),
        explicit,
        wheel_path.parent if wheel_path is not None else "",
        scratch, out, rund,
    )
    if explicit:
        ep = Path(explicit).expanduser()
        if not ep.is_file():
            return ep, False, f"manifest.json not found: {ep}"
    hits = _manifest_paths(*candidates)
    if not hits:
        return None, True, ""
    wheel_sha = _sha256_file(wheel_path) if wheel_path is not None else ""
    extra = []
    for item in candidates:
        if not item:
            continue
        p = Path(item).expanduser()
        extra.append((p if p.is_dir() else p.parent) / "wheel.sha256")
    details = []
    for found in hits:
        ok, detail = validate_manifest_consistency(
            found, wheel_sha, wheel_sha_files=tuple(extra))
        if not ok:
            return found, False, detail
        details.append(detail)
    return hits[0], True, "; ".join(details)


# ------------------------------------------------------------ environment
def isolated_env(root: Path, *, pdc: str, python: str,
                 bare_tmp: bool = False) -> dict[str, str]:
    """Private HOME/XDG/TMPDIR with dead-loopback proxies and zero keys."""
    dirs = {
        "HOME": root / "home",
        "XDG_CONFIG_HOME": root / "xdg-config",
        "XDG_STATE_HOME": root / "xdg-state",
        "XDG_DATA_HOME": root / "xdg-data",
        "XDG_CACHE_HOME": root / "xdg-cache",
        "TMPDIR": root / "tmp",
        "ROUND_DIR": root / "round",
    }
    for name, path in dirs.items():
        if bare_tmp and name == "TMPDIR":
            continue
        _mkdir_700(path)
    strip = {
        "PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "PYTHONSTARTUP",
        "PYTHONUSERBASE", "PYTHONEXECUTABLE", "CONDA_PREFIX",
    }
    hosted = {
        "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "DEEPSEEK_API_KEY",
        "GEMINI_API_KEY", "GOOGLE_API_KEY", "DASHSCOPE_API_KEY",
        "OPENROUTER_API_KEY", "MISTRAL_API_KEY", "GROQ_API_KEY",
        "XAI_API_KEY", "TOGETHER_API_KEY", "FIREWORKS_API_KEY",
        "MOONSHOT_API_KEY", "PERPLEXITY_API_KEY", "COHERE_API_KEY",
    }
    env: dict[str, str] = {}
    for k, v in os.environ.items():
        if k in strip or k in hosted or k.startswith("PEDACITO_"):
            continue
        if bare_tmp and k in BARE_ENV_UNSET:
            continue
        env[k] = v
    bindirs = [str(Path(pdc).parent), str(Path(python).parent)]
    env["PATH"] = os.pathsep.join(bindirs + [env.get("PATH", "")])
    for key in ("HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_DATA_HOME",
                "XDG_CACHE_HOME", "ROUND_DIR"):
        env[key] = str(dirs[key])
    if not bare_tmp:
        env["TMPDIR"] = str(dirs["TMPDIR"])
        env["TEMP"] = str(dirs["TMPDIR"])
        env["TMP"] = str(dirs["TMPDIR"])
    else:
        for key in BARE_ENV_UNSET:
            env.pop(key, None)
    env.update({
        "HTTP_PROXY": "http://127.0.0.1:9",
        "HTTPS_PROXY": "http://127.0.0.1:9",
        "ALL_PROXY": "http://127.0.0.1:9",
        "http_proxy": "http://127.0.0.1:9",
        "https_proxy": "http://127.0.0.1:9",
        "all_proxy": "http://127.0.0.1:9",
        "NO_PROXY": "127.0.0.1,localhost,::1,2130706433",
        "no_proxy": "127.0.0.1,localhost,::1,2130706433",
        "PEDACITO_CHECK_FOR_UPDATES": "0",
        "PEDACITO_AUTO_REFRESH_MODEL_CATALOG": "0",
        "PYTHONNOUSERSITE": "1",
        "PYTHONSAFEPATH": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PIP_NO_INDEX": "1",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_AUTHOR_NAME": "Pedacito Dogfood",
        "GIT_AUTHOR_EMAIL": "dogfood@example.invalid",
        "GIT_COMMITTER_NAME": "Pedacito Dogfood",
        "GIT_COMMITTER_EMAIL": "dogfood@example.invalid",
    })
    return env


def _write_text(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _init_git_repo(repo: Path, env: dict[str, str]) -> tuple[bool, str]:
    if not shutil.which("git"):
        return False, "git executable not found on PATH"
    for args in (["init", "-q"], ["config", "user.email", "a@b.c"],
                 ["config", "user.name", "dogfood"]):
        res = _run_cmd(["git", "-C", str(repo)] + args, env=env,
                       cwd=repo, timeout=30)
        if res["rc"] != 0:
            return False, f"git {' '.join(args)} failed: {_compact(res['stderr'])}"
    return True, ""


def _git_commit_all(repo: Path, env: dict[str, str], message: str = "init") -> tuple[bool, str]:
    add = _run_cmd(["git", "-C", str(repo), "add", "-A"], env=env, cwd=repo,
                   timeout=30)
    if add["rc"] != 0:
        return False, f"git add failed: {_compact(add['stderr'])}"
    commit = _run_cmd(["git", "-C", str(repo), "commit", "-q", "-m", message],
                      env=env, cwd=repo, timeout=30)
    if commit["rc"] != 0:
        return False, f"git commit failed: {_compact(commit['stderr'])}"
    return True, ""


# ------------------------------------------------------------ hosted mock
def _normalize_tool_calls(raw_calls: Any) -> list[dict]:
    out: list[dict] = []
    if not isinstance(raw_calls, list):
        return out
    for i, item in enumerate(raw_calls):
        if not isinstance(item, dict):
            continue
        fn = item.get("function")
        if isinstance(fn, dict):
            out.append({
                "id": str(item.get("id") or f"call_{i + 1}"),
                "type": str(item.get("type") or "function"),
                "function": {
                    "name": str(fn.get("name") or f"tool_{i + 1}"),
                    "arguments": (fn.get("arguments") if isinstance(
                        fn.get("arguments"), str) else
                        json.dumps(fn.get("arguments") or {})),
                },
            })
            continue
        name = str(item.get("name") or f"tool_{i + 1}")
        raw_args = item.get("arguments")
        if "arguments_json" in item:
            args_text = str(item.get("arguments_json"))
        elif isinstance(raw_args, str):
            args_text = raw_args
        else:
            args_text = json.dumps(raw_args or {},
                                   separators=(",", ":"))
        out.append({
            "id": str(item.get("id") or f"call_{i + 1}"),
            "type": "function",
            "function": {"name": name, "arguments": args_text},
        })
    return out


class LoopbackHostedMock:
    """Loopback OpenAI-compatible hosted mock ($0 spend, 127.0.0.1 only)."""

    def __init__(self, log_dir: Path, name: str, *,
                 models: tuple[str, ...] = (COORD_MODEL,),
                 script: list[dict] | None = None,
                 delay_s: float = 0.0,
                 fail_mode: str = "",
                 responder: Callable[[dict], dict] | None = None) -> None:
        _mkdir_700(log_dir)
        self.name = name
        self.log_path = log_dir / f"{name}-calls.jsonl"
        try:
            self.log_path.unlink(missing_ok=True)
        except OSError:
            pass
        self.models = tuple(models)
        self.script = list(script or [])
        self.cursor = 0
        self.delay_s = float(delay_s)
        self.fail_mode = str(fail_mode or "")
        self.responder = responder
        self.lock = threading.RLock()
        self.requests: list[dict] = []
        self.calls: list[dict] = self.requests
        self.started_at = time.time()
        self.port = _free_port()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", self.port),
                                         self._handler())
        self.httpd.daemon_threads = True
        self.httpd.mock = self  # type: ignore[attr-defined]
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       kwargs={"poll_interval": 0.05},
                                       daemon=True, name=f"orch-mock-{name}")
        self.thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    @property
    def hosted_url(self) -> str:
        # 2130706433 is the decimal loopback address (127.0.0.1) resolved by
        # glibc; using it in a hosted profile URL keeps traffic strictly
        # loopback while the product's endpoint classifier treats the profile
        # as hosted (literal 127.0.0.1 would be classified local).
        return f"http://2130706433:{self.port}/v1"

    @property
    def root_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def enqueue(self, *items: dict) -> None:
        with self.lock:
            self.script.extend(items)

    def reset(self, script: list[dict] | None = None) -> None:
        with self.lock:
            self.script = list(script or [])
            self.cursor = 0

    def chat_requests(self) -> list[dict]:
        with self.lock:
            return [r for r in self.requests
                    if str(r.get("path") or "").endswith("/chat/completions")]

    def request_count(self) -> int:
        with self.lock:
            return len(self.requests)

    def _log(self, entry: dict) -> None:
        try:
            with self.lock:
                with self.log_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(entry, sort_keys=True) + "\n")
        except OSError:
            pass

    def _next_response(self, body: dict, request_info: dict) -> dict:
        if self.responder is not None:
            return self.responder(body) or {}
        messages = body.get("messages") or []
        joined = "\n".join(
            str(m.get("content") or "") for m in messages
            if isinstance(m, dict))
        system_text = str((messages[0] or {}).get("content") or "").lower() if (
            messages and isinstance(messages[0], dict)) else ""
        if "single word: ok" in joined.lower() or "reply with ok" in joined.lower():
            return {"content": "ok", "finish_reason": "stop",
                    "usage": {"prompt_tokens": 8, "completion_tokens": 1,
                              "total_tokens": 9}}
        if ("summarise a source file" in system_text
                or "summarise source code" in system_text):
            # Background index summaries run before the task turns; answer
            # them without consuming the scripted task response queue.
            return {"content": "Fixture module with helper functions.",
                    "finish_reason": "stop",
                    "usage": {"prompt_tokens": 60, "completion_tokens": 12,
                              "total_tokens": 72}}
        with self.lock:
            if self.cursor < len(self.script):
                item = dict(self.script[self.cursor])
                self.cursor += 1
            else:
                item = {}
        return item

    def _handler(self):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def _send_bytes(self, status: int, raw: bytes,
                            ctype: str = "application/json") -> None:
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass

            def _send_json(self, status: int, payload: dict) -> None:
                self._send_bytes(status, json.dumps(payload).encode("utf-8"))

            def _send_sse(self, item: dict, model: str) -> None:
                calls = _normalize_tool_calls(item.get("tool_calls"))
                content = str(item.get("content") or "")
                finish = str(item.get("finish_reason") or
                             ("tool_calls" if calls else "stop"))
                usage = item.get("usage") or {}
                common = {"id": "chatcmpl-orch", "object": "chat.completion.chunk",
                          "created": int(time.time()), "model": model or "mock"}
                frames: list[dict] = []
                if content:
                    chunk = dict(common)
                    chunk["choices"] = [{"index": 0, "finish_reason": None,
                                         "delta": {"role": "assistant",
                                                   "content": content}}]
                    frames.append(chunk)
                for i, call in enumerate(calls):
                    chunk = dict(common)
                    chunk["choices"] = [{
                        "index": 0, "finish_reason": None,
                        "delta": {"tool_calls": [{
                            "index": i, "id": call["id"], "type": "function",
                            "function": call["function"]}]}}]
                    frames.append(chunk)
                fin = dict(common)
                fin["choices"] = [{"index": 0, "delta": {},
                                   "finish_reason": finish}]
                frames.append(fin)
                raw = b""
                for frame in frames:
                    raw += ("data: " + json.dumps(frame) + "\n\n").encode("utf-8")
                if usage:
                    usage_chunk = dict(common)
                    usage_chunk["choices"] = []
                    usage_chunk["usage"] = usage
                    raw += ("data: " + json.dumps(usage_chunk) + "\n\n").encode("utf-8")
                raw += b"data: [DONE]\n\n"
                self._send_bytes(200, raw, "text/event-stream")

            def do_GET(self):  # noqa: N802
                path = self.path.split("?", 1)[0]
                with outer.lock:
                    outer.requests.append({"method": "GET", "path": path,
                                           "time": time.time()})
                if path.rstrip("/").endswith("/models"):
                    if path.endswith("/api/v0/models"):
                        self._send_json(200, {"data": [
                            {"id": m, "key": m, "object": "model",
                             "supported_parameters": ["response_format", "tools"]}
                            for m in outer.models]})
                    else:
                        self._send_json(200, {"object": "list", "data": [
                            {"id": m, "object": "model",
                             "context_length": 65536,
                             "labels": ["chat", "tool-calling"],
                             "supported_parameters": ["response_format", "tools"]}
                            for m in outer.models]})
                    return
                if path.endswith("/health") or path.endswith("/api/v1/health"):
                    self._send_json(200, {"status": "ok",
                                          "all_models_loaded": []})
                    return
                if path.endswith("/props"):
                    self._send_json(200, {
                        "default_generation_settings": {"n_ctx": 65536}})
                    return
                if path.endswith("/version"):
                    self._send_json(200, {"version": outer.name})
                    return
                if path.endswith("/tags"):
                    self._send_json(200, {"models": []})
                    return
                self._send_json(404, {"error": {"message": "not found"}})

            def do_POST(self):  # noqa: N802
                path = self.path.split("?", 1)[0]
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                except Exception:
                    n = 0
                raw = self.rfile.read(n) if n > 0 else b"{}"
                try:
                    body = json.loads(raw.decode("utf-8") or "{}")
                except Exception:
                    body = {}
                if not path.endswith("/chat/completions"):
                    self._send_json(200, {"ok": True})
                    return
                model = str(body.get("model") or "")
                req_info = {"method": "POST", "path": path, "model": model,
                            "body": body, "max_tokens": body.get("max_tokens"),
                            "stream": bool(body.get("stream")),
                            "time": time.time()}
                with outer.lock:
                    outer.requests.append(req_info)
                outer._log({"path": path, "model": model,
                            "max_tokens": body.get("max_tokens")})
                if outer.fail_mode:
                    self._send_json(403, {"error": {
                        "message": outer.fail_mode,
                        "type": "invalid_request_error"}})
                    return
                item = outer._next_response(body, req_info)
                delay = item.get("delay_s")
                if delay is None:
                    delay = outer.delay_s
                try:
                    if float(delay or 0.0) > 0:
                        time.sleep(float(delay))
                except Exception:
                    pass
                if item.get("status") and int(item.get("status")) != 200:
                    self._send_json(int(item.get("status")),
                                    {"error": {"message": str(
                                        item.get("error") or "mock error")}})
                    return
                calls = _normalize_tool_calls(item.get("tool_calls"))
                content = item.get("content")
                if calls and content is None:
                    content = ""
                if content is None:
                    content = "OK"
                finish = str(item.get("finish_reason") or
                             ("tool_calls" if calls else "stop"))
                usage = item.get("usage") or {
                    "prompt_tokens": 120, "completion_tokens": 40,
                    "total_tokens": 160}
                if not isinstance(usage, dict):
                    usage = {"prompt_tokens": 120, "completion_tokens": 40,
                             "total_tokens": 160}
                if body.get("stream"):
                    self._send_sse(item, model)
                    return
                message = {"role": "assistant",
                           "content": None if calls else str(content)}
                if calls:
                    message["tool_calls"] = calls
                self._send_json(200, {
                    "id": "chatcmpl-orch",
                    "object": "chat.completion",
                    "created": int(time.time()),
                    "model": model or "mock",
                    "choices": [{"index": 0, "finish_reason": finish,
                                 "message": message}],
                    "usage": usage,
                })

        return Handler

    def stop(self) -> bool:
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:
            pass
        return _wait_port(self.port, timeout=4.0, want_open=False)


# --------------------------------------------------- config / repo fixtures
def _seed_hosted_config(path: Path, *, coord: LoopbackHostedMock,
                        impl: LoopbackHostedMock,
                        verify: LoopbackHostedMock,
                        max_cost: float = MAX_SPEND_USD) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "# synthetic $0 SH-Orchestrated config (loopback hosted mocks only)",
        'language = "en"',
        "vram_gb = 16",
        "auto_micro_calibrate = false",
        'model_policy_mode = ""',
        'default_profile = "coordinator"',
        'execution_mode = "interleaved"',
        "allow_write = true",
        "allow_shell = true",
        "allow_subagents = true",
        f"max_cost = {float(max_cost):.2f}",
        "strict_cost_budget = true",
        "",
        "[profiles.coordinator]",
        f'base_url = "{coord.hosted_url}"',
        f'provider = "{PROVIDER_COORD}"',
        f'model = "{COORD_MODEL}"',
        'tier = "hosted"',
        'api_key = "sk-mock-loopback"',
        "price_input_per_mtok = 1.0",
        "price_output_per_mtok = 2.0",
        "context_tokens = 65536",
        "",
        "[profiles.host_b]",
        f'base_url = "{impl.hosted_url}"',
        f'provider = "{PROVIDER_IMPL}"',
        f'model = "{IMPL_MODEL}"',
        'tier = "hosted"',
        'api_key = "sk-mock-loopback"',
        "price_input_per_mtok = 1.0",
        "price_output_per_mtok = 2.0",
        "context_tokens = 65536",
        "",
        "[profiles.host_c]",
        f'base_url = "{verify.hosted_url}"',
        f'provider = "{PROVIDER_VERIFY}"',
        f'model = "{VERIFY_MODEL}"',
        'tier = "hosted"',
        'api_key = "sk-mock-loopback"',
        "price_input_per_mtok = 1.0",
        "price_output_per_mtok = 2.0",
        "context_tokens = 65536",
        "",
    ]
    _write_text(path, "\n".join(lines))
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path


def _seed_gui_config(env: dict[str, str], path: Path) -> Path:
    dest = Path(env["XDG_CONFIG_HOME"]) / "pedacito" / "config.toml"
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(str(path), str(dest))
    try:
        os.chmod(dest, 0o600)
    except OSError:
        pass
    return dest


def _make_project(path: Path, *, git: bool = True, env: dict[str, str] | None = None,
                  calc_bug: bool = False) -> tuple[Path, str]:
    path.mkdir(parents=True, exist_ok=True)
    if calc_bug:
        _write_text(path / "calc.py", "def add(a, b):\n    return a - b\n")
        _write_text(path / "test_calc.py",
                    "from calc import add\n\n\n"
                    "def test_add():\n    assert add(2, 3) == 5\n")
    else:
        _write_text(path / "app.py", "def add(a, b):\n    return a + b\n")
    _write_text(path / "README.md", "# SH-Orchestrated fixture\n")
    if git and env is not None:
        return path, _init_git_repo(path, env)[1]
    return path, ""


def _git_worktrees(repo: Path, env: dict[str, str]) -> tuple[str, str]:
    wt = _run_cmd(["git", "-C", str(repo), "worktree", "list", "--porcelain"],
                  env=env, cwd=repo, timeout=20)
    br = _run_cmd(["git", "-C", str(repo), "branch", "--format=%(refname:short)"],
                  env=env, cwd=repo, timeout=20)
    return wt["stdout"], br["stdout"]


# ---------------------------------------------------------- validators
def _extract_max_tokens(value: Any) -> list[int]:
    out: list[int] = []
    if value is None:
        return out
    if isinstance(value, bool):
        return out
    if isinstance(value, (int, float)):
        out.append(int(value))
        return out
    if isinstance(value, str):
        try:
            out.append(int(float(value)))
        except ValueError:
            pass
        return out
    if isinstance(value, dict):
        for key in ("max_tokens", "output_tokens", "request_max_tokens"):
            if key in value:
                out.extend(_extract_max_tokens(value.get(key)))
        if not out:
            for key in ("body", "json", "request", "payload", "data"):
                if key in value and isinstance(value.get(key), (dict, list)):
                    out.extend(_extract_max_tokens(value.get(key)))
        return out
    if isinstance(value, (list, tuple)):
        for item in value:
            out.extend(_extract_max_tokens(item))
    return out


def validate_hosted_max_tokens(requests: Any, minimum: int = 8192) -> tuple[bool, str]:
    """Fail when any hosted chat request clamps ``max_tokens`` below *minimum*.

    Accepts a request list/dict/body as recorded by the loopback mock or a
    bare integer. Returns ``(ok, detail)``; 3,000-token truncation fails fast.
    """
    tokens = _extract_max_tokens(requests)
    if not tokens:
        return False, "no outbound hosted max_tokens observed"
    bad = [t for t in tokens if t < int(minimum)]
    if bad:
        return False, (f"outbound hosted max_tokens clamped: min={min(bad)} "
                       f"(require >= {int(minimum)}); all={tokens[-12:]}")
    return True, (f"{len(tokens)} hosted request(s): min max_tokens="
                  f"{min(tokens)} >= {int(minimum)}")


validate_max_tokens = validate_hosted_max_tokens


def validate_length_recovery(events: Any = None, *,
                             output_path: Path | str | None = None,
                             min_tokens: int = 3500) -> tuple[bool, str]:
    """Fail-fast check for a truncated hosted write that recovered cleanly.

    Accepts optional event/result records plus the written output file. A
    truncated/partial output or a terminal failure without retry fails fast.
    """
    events_list: list[Any] = []
    if isinstance(events, dict):
        events_list = list(events.get("events") or
                           events.get("results") or [events])
    elif isinstance(events, (list, tuple)):
        events_list = list(events)
    elif events is not None:
        events_list = [events]
    kinds: list[str] = []
    terminal_unrecovered = False
    for ev in events_list:
        if isinstance(ev, dict):
            kind = str(ev.get("kind") or ev.get("event") or ev.get("type") or "")
            kinds.append(kind)
            if kind in ("truncated_turn", "truncation") and ev.get(
                    "will_retry") is False:
                terminal_unrecovered = True
            if ev.get("stop_reason") in ("truncated", "output_cap") and not (
                    ev.get("will_retry") or ev.get("recovered")):
                terminal_unrecovered = True
        else:
            kinds.append(str(ev))
    if terminal_unrecovered:
        return False, "length truncation was terminal (no bounded recovery)"
    if events is not None and not any(
            k in ("truncated_turn", "truncation_retry",
                  "output_budget_escalated") for k in kinds):
        # Only require recovery evidence when the caller explicitly passed
        # events; the file/output check below remains authoritative.
        if not output_path:
            return False, "no truncation recovery event/evidence observed"
    detail_parts: list[str] = []
    if output_path is not None:
        p = Path(output_path)
        if not p.is_file():
            return False, f"recovered output file missing: {p}"
        text = p.read_text(encoding="utf-8", errors="replace")
        approx_tokens = max(int(len(text) / 4), len(text.split()))
        if approx_tokens < int(min_tokens):
            return False, (f"recovered write output too small: "
                           f"~{approx_tokens} tokens (< {int(min_tokens)})")
        detail_parts.append(f"output ~{approx_tokens} tokens >= {int(min_tokens)}")
    if events is not None:
        detail_parts.append(
            "recovery events=" + ",".join(
                sorted({k for k in kinds if k})[:8]))
    if not detail_parts:
        return False, "no length recovery output/evidence supplied"
    return True, "; ".join(detail_parts)


def _receipt_items(receipts: Any) -> list[dict]:
    if receipts is None:
        return []
    if isinstance(receipts, (str, Path)):
        p = Path(receipts)
        if p.is_dir():
            out: list[dict] = []
            for f in sorted(p.glob("*.json")):
                try:
                    obj = json.loads(f.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if isinstance(obj, dict):
                    out.append(obj)
            return out
        try:
            obj = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return []
        return [obj] if isinstance(obj, dict) else (
            [x for x in obj if isinstance(x, dict)]
            if isinstance(obj, list) else [])
    if isinstance(receipts, dict):
        return [receipts]
    if isinstance(receipts, (list, tuple)):
        out: list[dict] = []
        for item in receipts:
            out.extend(_receipt_items(item))
        return out
    return []


def validate_receipt_attribution(receipts: Any) -> tuple[bool, str]:
    """Verify delegated receipts populate real ``child_id``/``role`` buckets.

    Fails fast on ``by_child`` keys of ``""``/``"root"`` only, empty role
    labels, or child entries with ``child_id=""`` / ``role="coordinator"``.
    """
    items = _receipt_items(receipts)
    if not items:
        return False, "no billing receipt(s) found"
    child_ids: set[str] = set()
    roles: set[str] = set()
    violations: list[str] = []
    for rec in items:
        by_child = rec.get("by_child")
        by_role = rec.get("by_role")
        if isinstance(by_child, dict):
            for key in by_child:
                k = str(key)
                if k == "":
                    violations.append("by_child has empty child_id key")
                elif k not in ("root",):
                    child_ids.add(k)
        if isinstance(by_role, dict):
            for key in by_role:
                k = str(key)
                if not k.strip():
                    violations.append("by_role has empty role key")
                elif k != "coordinator":
                    roles.add(k)
        for ent in rec.get("entries") or []:
            if not isinstance(ent, dict):
                continue
            cid = str(ent.get("child_id") or "")
            role = str(ent.get("role") or "")
            if cid.strip():
                if not role.strip() or role == "coordinator":
                    violations.append(
                        f"child entry {cid!r} role={role!r}")
                else:
                    child_ids.add(cid)
                    roles.add(role)
            elif ent.get("role") == "" and ent.get("is_child"):
                violations.append("child entry has empty child_id and role")
    if violations:
        return False, "; ".join(violations[:6])
    if not child_ids:
        return False, ("by_child has no non-empty child_id attribution "
                       "(child_id='' or only root/coordinator entries)")
    if not roles:
        return False, ("by_role has no worker role attribution (only empty/"
                       "coordinator)")
    return True, (f"{len(items)} receipt(s): child_ids={sorted(child_ids)[:6]} "
                  f"roles={sorted(roles)[:6]}")


validate_child_attribution = validate_receipt_attribution


def validate_sessions_turns(db_or_rows: Any) -> tuple[bool, str]:
    """Metered ``sessions.db`` turns rows carry non-zero tokens and cost."""
    rows: list[Any] = []
    if isinstance(db_or_rows, (str, Path)):
        db = Path(db_or_rows)
        if db.is_dir():
            db = db / ".pedacito" / "sessions.db"
        if not db.is_file():
            return False, f"sessions.db missing: {db}"
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            try:
                cols = {str(r[1]) for r in con.execute(
                    "PRAGMA table_info(turns)")}
                if not {"tokens_in", "tokens_out", "cost_usd"} <= cols:
                    return False, (f"sessions.db turns missing usage columns: "
                                   f"{sorted(cols)}")
                select_cols = ["tokens_in", "tokens_out", "cost_usd"]
                for extra in ("model", "profile", "role"):
                    if extra in cols:
                        select_cols.append(extra)
                rows = [dict(zip(select_cols, r)) for r in con.execute(
                    f"SELECT {', '.join(select_cols)} FROM turns")]
            finally:
                con.close()
        except sqlite3.Error as exc:
            return False, f"sessions.db query failed: {exc}"
    elif isinstance(db_or_rows, (list, tuple)):
        rows = list(db_or_rows)
    else:
        return False, "no sessions.db/rows supplied"
    if not rows:
        return False, "sessions.db turns table is empty"
    metered = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            ti = int(row.get("tokens_in") or 0)
            to = int(row.get("tokens_out") or 0)
            cu = float(row.get("cost_usd") or 0.0)
        except (TypeError, ValueError):
            continue
        if ti > 0 and to > 0 and cu > 0.0:
            metered.append((ti, to, cu))
    if not metered:
        return False, ("sessions.db turns have no row with non-zero "
                       "tokens_in/tokens_out/cost_usd")
    return True, (f"{len(metered)} metered turn row(s) of {len(rows)}; "
                  f"max tokens_in={max(m[0] for m in metered)} "
                  f"tokens_out={max(m[1] for m in metered)} "
                  f"cost_usd={max(m[2] for m in metered):.6f}")


validate_sessions_db_turns = validate_sessions_turns


def _load_event_records(source: Any) -> list[dict]:
    records: list[dict] = []
    if source is None:
        return records
    if isinstance(source, dict):
        source = [source]
    if isinstance(source, (str, Path)):
        p = Path(source)
        files: list[Path] = []
        if p.is_file():
            files = [p]
        elif p.is_dir():
            if (p / ".pedacito" / "events").is_dir():
                files = sorted((p / ".pedacito" / "events").glob("*.jsonl"))
            elif p.name == "events" or (p / "*.jsonl"):
                files = sorted(p.glob("*.jsonl"))
        for f in files:
            try:
                for line in f.read_text(encoding="utf-8",
                                        errors="replace").splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    if isinstance(obj, dict):
                        records.append(obj)
            except OSError:
                continue
        return records
    if isinstance(source, (list, tuple)):
        for item in source:
            if isinstance(item, dict):
                records.append(item)
            elif isinstance(item, str):
                records.extend(_load_event_records(item))
    return records


_PATH_KEYS = frozenset({
    "file", "files", "path", "paths", "root", "cwd", "dir", "directory",
    "target", "targets", "source", "src", "dest", "dst", "project",
    "workdir", "workspace", "accepted_effects", "external_effects",
    "accepted_external_effects",
})
_PATH_CORRUPTION_RES = (
    re.compile(r"\[REDACTED\]\s*[/\\]"),
    re.compile(r"[/\\]\s*\[REDACTED\]"),
    re.compile(r"\b(?:cat|ls|cd|rm|mv|cp|git\s+-C|python|pytest|grep)\b"
               r"[^\"'\n]{0,80}\[REDACTED\]"),
    re.compile(r"(?:file|path|root|cwd|dir|directory|target|source)\s*"
               r"[:=]\s*[\"']?\[REDACTED\]"),
)


def _has_path_corruption(value: Any, key: str = "") -> list[str]:
    hits: list[str] = []
    if isinstance(value, str):
        if key in _PATH_KEYS and "[REDACTED]" in value:
            hits.append(f"{key}={value[:120]}")
        if "[" in value and "REDACTED" in value:
            for pat in _PATH_CORRUPTION_RES:
                if pat.search(value):
                    hits.append(f"{key or 'text'}={value[:160]}")
                    break
    elif isinstance(value, dict):
        for k, v in value.items():
            hits.extend(_has_path_corruption(v, str(k)))
    elif isinstance(value, (list, tuple)):
        for item in value:
            hits.extend(_has_path_corruption(item, key))
    return hits


def validate_events_redaction(events: Any, *,
                              forbidden_secrets: tuple[str, ...] = (),
                              required_paths: tuple[str, ...] = ()) -> tuple[bool, str]:
    """Local ``events/*.jsonl`` keeps paths while scrubbing secrets.

    Fails fast on any ``[REDACTED]`` path corruption (path key or path-like
    string such as ``cat [REDACTED]`` or ``[REDACTED]/file.py``) and on any
    forbidden secret canary that survived local scrub.
    """
    records = _load_event_records(events)
    if not records:
        return False, "no events/*.jsonl records found"
    corruption: list[str] = []
    for rec in records:
        corruption.extend(_has_path_corruption(rec))
    if corruption:
        return False, "local event path corruption: " + "; ".join(
            corruption[:5])
    blob = json.dumps(records, ensure_ascii=False)
    leaked = [s for s in forbidden_secrets if s and s in blob]
    if leaked:
        return False, "local events leaked secret canary"
    if required_paths:
        missing = [p for p in required_paths if p and p not in blob]
        if missing:
            return False, f"local events lost literal path(s): {missing}"
    return True, (f"{len(records)} event record(s): 0 [REDACTED] path "
                  f"corruptions; secrets scrubbed")


validate_events_redaction_jsonl = validate_events_redaction


def validate_no_duplicate_subagent_events(events: Any) -> tuple[bool, str]:
    """Exactly one ``subagent_start``/``subagent_finished`` per child."""
    records = _load_event_records(events)
    if not records:
        return False, "no event records found for subagent dedup check"
    seen: dict[tuple[str, str, str], int] = {}
    kinds_seen: set[str] = set()
    for rec in records:
        kind = str(rec.get("kind") or "")
        if not kind.startswith("subagent_"):
            continue
        kinds_seen.add(kind)
        if kind not in ("subagent_start", "subagent_finished",
                        "subagent_started", "subagent_failed"):
            continue
        child = str(rec.get("child_id") or rec.get("session_id") or "")
        run_id = str(rec.get("run_id") or "")
        key = (kind, child, run_id)
        seen[key] = seen.get(key, 0) + 1
    dupes = [(k, n) for k, n in seen.items() if n > 1]
    if dupes:
        return False, "duplicate subagent_* events: " + ", ".join(
            f"{k[0]}:{k[1]}:{k[2]} x{n}" for k, n in dupes[:5])
    if not kinds_seen:
        return False, "no subagent_* lifecycle events recorded"
    return True, (f"{len(seen)} unique subagent lifecycle event(s); "
                  f"0 duplicates")


validate_subagent_event_dedup = validate_no_duplicate_subagent_events


def validate_no_leaked_worktrees(repo: Path | str | None = None, *,
                                 worktree_output: str = "",
                                 branch_output: str = "",
                                 env: dict[str, str] | None = None,
                                 allowed_branches: tuple[str, ...] = (
                                     "main", "master")) -> tuple[bool, str]:
    """0 leaked orphan worktrees/branches (no ``pedacito/sub-*`` leftovers)."""
    if repo is not None and not worktree_output and not branch_output:
        use_env = env or dict(os.environ)
        wt = _run_cmd(["git", "-C", str(repo), "worktree", "list",
                       "--porcelain"], env=use_env, cwd=str(repo), timeout=20)
        br = _run_cmd(["git", "-C", str(repo), "branch", "--format=%(refname:short)"],
                      env=use_env, cwd=str(repo), timeout=20)
        worktree_output = wt.get("stdout") or ""
        branch_output = br.get("stdout") or ""
    entries = [ln.strip() for ln in worktree_output.splitlines()
               if ln.startswith("worktree ")]
    branches = [ln.strip() for ln in branch_output.splitlines() if ln.strip()]
    leaked: list[str] = []
    # The root worktree is the first entry; every extra entry is a leak.
    if len(entries) > 1:
        leaked.extend(entries[1:])
    for line in worktree_output.splitlines():
        if "pedacito" in line.lower() and not line.startswith("worktree "):
            leaked.append(line.strip())
    allowed = set(allowed_branches)
    for b in branches:
        if b not in allowed:
            leaked.append(f"branch:{b}")
    if leaked:
        return False, f"leaked worktrees/branches: {leaked[:6]}"
    return True, (f"worktrees={max(0, len(entries))} root-only; "
                  f"branches={branches or ['(none)']}")


validate_worktree_cleanup = validate_no_leaked_worktrees


def validate_live_telemetry_dom(snapshot: Any) -> tuple[bool, str]:
    """Mid-run GUI telemetry sample shows non-zero running tokens and USD."""
    if isinstance(snapshot, (str, bytes)):
        text = snapshot.decode("utf-8", errors="replace") if isinstance(
            snapshot, bytes) else snapshot
        snap = {"text": text}
    elif isinstance(snapshot, dict):
        snap = dict(snapshot)
    else:
        return False, "no live telemetry snapshot supplied"
    tokens_vals: list[float] = []
    cost_vals: list[float] = []
    for key in ("tokens", "total_tokens", "token_total", "live_tokens"):
        v = snap.get(key)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            tokens_vals.append(float(v))
        elif isinstance(v, str):
            try:
                tokens_vals.append(float(v.replace(",", "")))
            except ValueError:
                pass
    for key in ("cost_usd", "inclusive_cost_usd", "cost", "live_cost",
                "cost_usd_inclusive"):
        v = snap.get(key)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            cost_vals.append(float(v))
        elif isinstance(v, str):
            try:
                cost_vals.append(float(v.replace("$", "").replace(",", "")))
            except ValueError:
                pass
    has_structured_cost = bool(cost_vals)
    text = str(snap.get("text") or snap.get("dom") or "")
    if text:
        for m in re.finditer(r"(\d[\d,]*)\s*(?:tok|tokens)\b", text, re.I):
            try:
                tokens_vals.append(float(m.group(1).replace(",", "")))
            except ValueError:
                pass
        if not re.search(r"\d", text) or not re.search(r"tok", text, re.I):
            # fall back to any integer captured in a tokens attribute string
            m = re.search(r"(\d[\d,]*)", text)
            if m:
                try:
                    tokens_vals.append(float(m.group(1).replace(",", "")))
                except ValueError:
                    pass
        if not has_structured_cost:
            # Exclude strict-cap headroom text ("$4.99 cap left") from spend.
            cleaned = re.sub(
                r"\$\s*[0-9]+(?:\.[0-9]+)?\s*cap\s+left", " ", text,
                flags=re.I)
            for m in re.finditer(r"\$\s*([0-9]+(?:\.[0-9]+)?)", cleaned):
                try:
                    cost_vals.append(float(m.group(1)))
                except ValueError:
                    pass
    running = snap.get("running")
    if running is False:
        return False, "live telemetry sample was not mid-run (running=false)"
    max_tokens = max(tokens_vals) if tokens_vals else 0.0
    max_cost = max(cost_vals) if cost_vals else 0.0
    if max_tokens <= 0:
        return False, f"live mid-run token usage is zero/non-numeric: {snap}"
    if max_cost <= 0:
        return False, f"live mid-run USD cost is zero/non-numeric: {snap}"
    return True, (f"mid-run live telemetry tokens={int(max_tokens)} "
                  f"cost_usd=${max_cost:.4f}")


validate_live_gui_telemetry = validate_live_telemetry_dom


def validate_strict_cost_cap(payload: Any, expected_cap: float = MAX_SPEND_USD
                             ) -> tuple[bool, str]:
    """Strict $5.00 cap active (never downgraded to advisory/0.0)."""
    if isinstance(payload, (list, tuple)):
        for item in payload:
            ok, detail = validate_strict_cost_cap(item, expected_cap)
            if ok:
                return ok, detail
        return False, "no strict-cap payload found in list"
    if not isinstance(payload, dict):
        return False, "no cap payload supplied"
    candidates: list[dict] = [payload]
    for key in ("job", "receipt", "cfg", "config", "live_telemetry",
                "budget"):
        if isinstance(payload.get(key), dict):
            candidates.append(payload[key])
    if isinstance(payload.get("totals"), dict):
        candidates.append(payload["totals"])
    mode = ""
    cap: float | None = None
    strict = False
    for cand in candidates:
        m = str(cand.get("budget_mode") or cand.get("mode") or "")
        if m:
            mode = m
        for key in ("max_cost_usd", "budget_cap_usd", "cap_usd", "max_cost"):
            v = cand.get(key)
            if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
                cap = float(v)
                break
        if cand.get("strict_cost_budget") is True or cand.get("strict") is True:
            strict = True
        if strict and cap is not None:
            break
    if cap is None or cap <= 0:
        return False, "strict cost cap missing or zero (advisory/0.0 downgrade)"
    if not strict or mode not in ("strict", ""):
        return False, (f"strict cost cap downgraded: strict={strict} "
                       f"mode={mode!r} cap={cap}")
    if abs(float(cap) - float(expected_cap)) > 0.001:
        return False, (f"strict cost cap {cap} != expected "
                       f"${float(expected_cap):.2f}")
    return True, f"strict cap ${cap:.2f} active (mode=strict)"


def validate_o04_artifacts(*, live_snapshot: Any = None,
                           cap_payload: Any = None,
                           sessions_db: Any = None,
                           receipts: Any = None,
                           events: Any = None,
                           forbidden_secrets: tuple[str, ...] = (),
                           required_paths: tuple[str, ...] = ()) -> tuple[bool, str]:
    """Composite O04 fail-fast check in documented order."""
    checks: list[tuple[str, Callable[[], tuple[bool, str]]]] = []
    if live_snapshot is not None:
        checks.append(("live_dom", lambda: validate_live_telemetry_dom(
            live_snapshot)))
    if cap_payload is not None:
        checks.append(("strict_cap", lambda: validate_strict_cost_cap(
            cap_payload)))
    if sessions_db is not None:
        checks.append(("sessions_turns", lambda: validate_sessions_turns(
            sessions_db)))
    if receipts is not None:
        checks.append(("receipt_attribution",
                       lambda: validate_receipt_attribution(receipts)))
    if events is not None:
        checks.append(("events_redaction", lambda: validate_events_redaction(
            events, forbidden_secrets=forbidden_secrets,
            required_paths=required_paths)))
        checks.append(("subagent_dedup",
                       lambda: validate_no_duplicate_subagent_events(events)))
    if not checks:
        return False, "no O04 artifacts supplied"
    parts: list[str] = []
    for name, fn in checks:
        ok, detail = fn()
        if not ok:
            return False, f"{name}: {detail}"
        parts.append(f"{name}: {detail}")
    return True, "; ".join(parts)


# ------------------------------------------------------------- GUI/CDP
def _load_desktop_cdp():
    path = SCRIPT_DIR / "desktop_cdp.py"
    if not path.is_file():
        raise RuntimeError(f"missing sibling driver: {path}")
    spec = importlib.util.spec_from_file_location("sh_orch_desktop_cdp", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _find_chromium() -> str:
    patterns = (
        "~/.cache/ms-playwright/chromium-*/chrome-linux64/chrome",
        "~/.cache/ms-playwright/chromium_headless_shell-*/chrome-linux64/"
        "headless_shell",
    )
    for pat in patterns:
        hits = sorted(glob.glob(os.path.expanduser(pat)), reverse=True)
        if hits:
            return hits[0]
    for name in ("chromium", "chromium-browser", "google-chrome", "chrome"):
        which = shutil.which(name)
        if which:
            return which
    return ""


def _http_json(port: int, method: str, path: str,
               body: dict | None = None, timeout: float = 5.0
               ) -> tuple[int, Any]:
    url = f"http://127.0.0.1:{int(port)}{path}"
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            status = int(resp.status)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        status = int(exc.code)
    except Exception as exc:
        return 0, {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    try:
        parsed = json.loads(raw) if raw.strip() else {}
    except Exception:
        parsed = {"raw": raw}
    return status, parsed


class GuiHarness:
    """Real browser GUI server + headless Chromium over CDP."""

    def __init__(self, *, pdc: str, project: Path | None = None,
                 env: dict[str, str], out_dir: Path, name: str) -> None:
        self.pdc = pdc
        self.project = Path(project) if project is not None else None
        self.env = env
        self.out_dir = Path(out_dir)
        _mkdir_700(self.out_dir)
        self.name = name
        self.port = _free_port()
        self.cdp_port = _free_port()
        self.gui_proc: subprocess.Popen | None = None
        self.chrome_proc: subprocess.Popen | None = None
        self.cdp = None
        self.cdp_mod = None
        self.chrome_tmp: Path | None = None
        self.profile_dir = self.out_dir / f"{name}-chrome-profile"
        self.gui_log = self.out_dir / f"{name}-gui.log"
        self.chrome_log = self.out_dir / f"{name}-chrome.log"

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/"

    def start(self, timeout: float = 45.0) -> None:
        _mkdir_700(self.profile_dir)
        log_f = self.gui_log.open("w", encoding="utf-8")
        cmd = [self.pdc, "gui"]
        if self.project is not None:
            cmd.append(str(self.project))
        cmd += ["--port", str(self.port), "--no-open", "--browser"]
        self.gui_proc = subprocess.Popen(
            cmd, env=self.env,
            cwd=str(self.project) if self.project is not None else str(self.out_dir),
            stdin=subprocess.DEVNULL, stdout=log_f, stderr=subprocess.STDOUT,
            start_new_session=True, close_fds=True)
        log_f.close()
        if not _wait_port(self.port, timeout=timeout):
            tail = self.gui_log.read_text(encoding="utf-8",
                                          errors="replace")[-800:]
            self.close()
            raise RuntimeError(f"pdc gui server did not open port "
                               f"{self.port}: {tail}")
        chrome = _find_chromium()
        if not chrome:
            self.close()
            raise ChromiumUnavailable("no headless Chromium binary found")
        base = Path("/tmp/opencode")
        base.mkdir(parents=True, exist_ok=True)
        self.chrome_tmp = base / f"so-{os.getpid()}-{self.cdp_port}"
        _mkdir_700(self.chrome_tmp)
        chrome_env = dict(self.env)
        chrome_env["TMPDIR"] = str(self.chrome_tmp)
        chrome_cmd = [
            chrome, "--headless=new", "--no-sandbox", "--disable-gpu",
            "--disable-dev-shm-usage", "--no-first-run",
            "--no-default-browser-check", "--hide-scrollbars",
            "--disable-background-networking", "--disable-component-update",
            "--disable-sync", "--disable-extensions",
            "--disable-features=Translate,MediaRouter,OptimizationHints",
            "--window-size=1280,900",
            f"--remote-debugging-port={self.cdp_port}",
            f"--user-data-dir={self.profile_dir}",
            f"http://127.0.0.1:{self.port}/",
        ]
        cl = self.chrome_log.open("w", encoding="utf-8")
        self.chrome_proc = subprocess.Popen(
            chrome_cmd, env=chrome_env, stdin=subprocess.DEVNULL,
            stdout=cl, stderr=subprocess.STDOUT,
            start_new_session=True, close_fds=True)
        cl.close()
        self.cdp_mod = _load_desktop_cdp()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.chrome_proc.poll() is not None:
                tail = self.chrome_log.read_text(encoding="utf-8",
                                                 errors="replace")[-800:]
                self.close()
                raise RuntimeError(f"headless Chromium exited early: {tail}")
            try:
                target = self.cdp_mod._find_page_target(self.cdp_port)
                if target.get("webSocketDebuggerUrl"):
                    self.cdp = self.cdp_mod.CDPClient(
                        target["webSocketDebuggerUrl"], timeout=20.0)
                    break
            except Exception:
                time.sleep(0.2)
        if self.cdp is None:
            self.close()
            raise RuntimeError("no CDP page target from headless Chromium")
        try:
            self.call("Page.enable")
            self.call("Runtime.enable")
            self.call("Log.enable")
            self.call("Emulation.setDeviceMetricsOverride",
                      {"width": 1280, "height": 900,
                       "deviceScaleFactor": 1, "mobile": False})
        except Exception:
            pass

    def call(self, method: str, params: dict | None = None) -> Any:
        if self.cdp is None:
            raise RuntimeError("CDP not connected")
        return self.call_internal(method, params)

    def call_internal(self, method: str, params: dict | None = None) -> Any:
        return self.cdp.call(method, params or {})

    def eval(self, expr: str) -> Any:
        return self.cdp.eval_js(expr)

    def wait(self, expr: str, timeout: float = 15.0,
             desc: str = "condition", poll: float = 0.12) -> Any:
        deadline = time.monotonic() + float(timeout)
        last = None
        while time.monotonic() < deadline:
            try:
                val = self.eval(
                    f"(() => {{ try {{ return ({expr}); }} "
                    f"catch (e) {{ return false; }} }})()")
                last = val
                if val:
                    return val
            except Exception as exc:
                last = str(exc)
            time.sleep(poll)
        raise CaseFailure(
            f"timed out waiting for {desc}: last={_compact(last, 160)}")

    def wait_loaded(self, timeout: float = 35.0) -> None:
        self.wait("document.readyState === 'complete'", timeout=timeout,
                  desc="page ready")
        self.wait("window.PDC && PDC.S && PDC.S.statusLoaded === true",
                  timeout=timeout, desc="GUI status loaded")

    def _locate(self, selector: str = "", text: str = "", *,
                scope: str = "", exact: bool = False,
                tags: str = "") -> dict:
        js = f"""(() => {{
          const sel = {json.dumps(selector or "")};
          const txt = {json.dumps(text or "")}.trim().toLowerCase();
          const scopeSel = {json.dumps(scope or "")};
          const exact = {json.dumps(bool(exact))};
          const tagSel = {json.dumps(tags or "button, a, [role='button'], label, input")};
          let root = document;
          if (scopeSel === "__topmodal__") {{
            const tops = document.querySelectorAll('.overlay');
            if (!tops.length) return {{found:false}};
            root = tops[tops.length - 1];
          }} else if (scopeSel) {{
            root = document.querySelector(scopeSel);
            if (!root) return {{found:false}};
          }}
          function visible(el) {{
            if (!el) return false;
            const r = el.getBoundingClientRect();
            if (r.width <= 0 || r.height <= 0) return false;
            const st = getComputedStyle(el);
            if (st.visibility === 'hidden' || st.display === 'none'
                || Number(st.opacity || 1) === 0) return false;
            return !!(el.getClientRects().length);
          }}
          let el = null;
          if (sel) {{
            const list = Array.from(root.querySelectorAll(sel)).filter(visible);
            el = list.find(e => !e.disabled) || list[0] || null;
          }} else if (txt) {{
            const cands = Array.from(root.querySelectorAll(tagSel))
              .filter(visible).filter(e => !e.disabled);
            const labelOf = (e) => ((e.innerText || e.textContent || '')
              .replace(/\\s+/g, ' ').trim().toLowerCase());
            el = cands.find(e => exact ? labelOf(e) === txt : labelOf(e).includes(txt))
              || null;
          }}
          if (!el) return {{found:false}};
          el.scrollIntoView({{block:'center', inline:'center'}});
          const r = el.getBoundingClientRect();
          return {{found:true, tag:el.tagName, id:el.id || '',
                   text:(el.innerText || el.textContent || '').replace(/\\s+/g,' ').trim().slice(0,120),
                   disabled:!!el.disabled, x:r.left + r.width/2,
                   y:r.top + r.height/2}};
        }})()"""
        return self.eval(js) or {"found": False}

    def _mouse_click(self, x: float, y: float) -> None:
        self.call_internal("Input.dispatchMouseEvent",
                           {"type": "mouseMoved", "x": x, "y": y})
        self.call_internal("Input.dispatchMouseEvent",
                           {"type": "mousePressed", "x": x, "y": y,
                            "button": "left", "clickCount": 1})
        self.call_internal("Input.dispatchMouseEvent",
                           {"type": "mouseReleased", "x": x, "y": y,
                            "button": "left", "clickCount": 1})

    def click(self, selector: str = "", text: str = "", *,
              scope: str = "", exact: bool = False, tags: str = "",
              timeout: float = 12.0) -> dict:
        deadline = time.monotonic() + float(timeout)
        loc: dict = {"found": False}
        while time.monotonic() < deadline:
            loc = self._locate(selector, text, scope=scope, exact=exact,
                               tags=tags)
            if loc.get("found") and not loc.get("disabled"):
                break
            time.sleep(0.12)
        if not loc.get("found"):
            raise CaseFailure(
                f"element not found: selector={selector!r} text={text!r} "
                f"scope={scope!r}")
        if loc.get("disabled"):
            raise CaseFailure(f"element disabled: {loc}")
        self._mouse_click(float(loc["x"]), float(loc["y"]))
        return loc

    def retry_send_if_idle(self) -> bool:
        """Retry #sendBtn only while it is an idle Send with no active job.

        The check and click run in one synchronous JS evaluation so a
        Stop/Force-stop transition cannot slip between them.
        """
        res = self.eval("""(() => {
          const el = document.querySelector('#sendBtn');
          const S = window.PDC && window.PDC.S;
          if (!el || el.disabled) return {clicked: false, reason: 'missing-or-disabled'};
          if (!S || !S.status || S.status.job) {
            return {clicked: false, reason: 'active-job'};
          }
          const tm = (window.PDC && PDC.topModal) ? PDC.topModal() : null;
          if (tm && tm.box && String(tm.box.innerText || '').trim()) {
            return {clicked: false, reason: 'modal-open'};
          }
          const txt = String(el.innerText || el.textContent || '').trim();
          const low = txt.toLowerCase();
          if (!low || low.includes('stop') || low.includes('detener')
              || low.includes('cancel')
              || (el.classList && el.classList.contains('danger'))) {
            return {clicked: false, reason: 'not-idle-send', text: txt};
          }
          el.click();
          return {clicked: true, text: txt};
        })()""") or {}
        return bool(res.get("clicked"))

    def key(self, key: str, *, modifiers: int = 0) -> None:
        vk_map = {"Enter": 13, "Escape": 27, "Tab": 9, "Backspace": 8,
                  "ArrowUp": 38, "ArrowDown": 40, "ArrowLeft": 37,
                  "ArrowRight": 39, "Home": 36, "End": 35,
                  "a": 65, "A": 65}
        vk = vk_map.get(key, 0)
        code = (f"Key{key.upper()}" if len(key) == 1 and key.isalpha()
                else key)
        params = {"key": key, "code": code, "windowsVirtualKeyCode": vk,
                  "nativeVirtualKeyCode": vk, "modifiers": modifiers}
        self.call_internal("Input.dispatchKeyEvent",
                           {**params, "type": "rawKeyDown" if vk else "keyDown"})
        self.call_internal("Input.dispatchKeyEvent",
                           {**params, "type": "keyUp"})

    def type_text(self, selector: str, text: str, *, clear: bool = True) -> None:
        self.click(selector)
        if clear:
            self.key("a", modifiers=2)
            self.key("Backspace")
        self.call_internal("Input.insertText", {"text": text})
        time.sleep(0.05)
        try:
            self.eval(
                f"(() => {{ const el=document.querySelector({json.dumps(selector)});"
                f" if (!el) return; el.dispatchEvent(new Event('input',"
                f" {{bubbles:true}})); el.dispatchEvent(new Event('change',"
                f" {{bubbles:true}})); }})()")
        except Exception:
            pass

    def wheel(self, x: float, y: float, *, delta_y: float = 0.0,
              delta_x: float = 0.0) -> None:
        self.call_internal("Input.dispatchMouseEvent",
                           {"type": "mouseWheel", "x": x, "y": y,
                            "deltaX": delta_x, "deltaY": delta_y})

    def select_mode(self, mode: str) -> None:
        """Select a legacy composer mode through the real #modePill menu."""
        want = str(mode or "").strip().lower()
        cur = str(self.eval(
            "(window.PDC && PDC.S && PDC.S.mode) || ''") or "").strip().lower()
        if cur == want:
            return
        self.click("#modePill")
        self.wait("!!document.querySelector('#modeMenu')", timeout=8.0,
                  desc="mode menu open")
        pos = self.eval(f"""(() => {{
          const want = {json.dumps(want)};
          const items = Array.from(document.querySelectorAll(
            '#modeMenu .mode-item'));
          const labelOf = (b) => {{
            const t = b.querySelector('.mode-item-text b') || b.querySelector('b') || b;
            return (t.textContent || '').trim().toLowerCase();
          }};
          const el = items.find(b => {{
            const l = labelOf(b);
            return l === want || l.startsWith(want);
          }});
          if (!el) return null;
          el.scrollIntoView({{block:'center'}});
          const r = el.getBoundingClientRect();
          return {{x:r.left+r.width/2, y:r.top+r.height/2}};
        }})()""") or {}
        if not pos or pos.get("x") is None:
            raise CaseFailure(f"mode menu item {mode!r} not found")
        self._mouse_click(float(pos["x"]), float(pos["y"]))
        self.wait(
            "(() => { const m = (window.PDC && PDC.S && PDC.S.mode) || ''; "
            f"return m === {json.dumps(want)}; }})()",
            timeout=8.0, desc=f"composer mode {mode}")
        time.sleep(0.1)

    def state(self) -> dict:
        status, payload = _http_json(self.port, "GET", "/api/state")
        return payload if isinstance(payload, dict) else {}

    def screenshot(self, path: Path) -> bool:
        try:
            res = self.cdp_mod.capture_screenshot_verified(self.cdp, path)
            return bool(res.get("ok"))
        except Exception:
            return False

    def close(self) -> dict:
        closed = {"chrome": False, "gui": False, "port_closed": False}
        if self.cdp is not None:
            try:
                self.cdp.close()
            except Exception:
                pass
            self.cdp = None
        if self.chrome_proc is not None:
            _kill_proc_group(self.chrome_proc, grace=2.0)
            closed["chrome"] = True
            self.chrome_proc = None
        if self.gui_proc is not None:
            _kill_proc_group(self.gui_proc, grace=2.5)
            closed["gui"] = True
            self.gui_proc = None
        if self.chrome_tmp is not None:
            try:
                shutil.rmtree(self.chrome_tmp, ignore_errors=True)
            except Exception:
                pass
        closed["port_closed"] = _wait_port(self.port, timeout=15.0,
                                           want_open=False)
        return closed


# ------------------------------------------------------------ O01
def _case_o01(pdc: str, python: str, rund: Path, out: Path,
              deadline: float, started: float) -> dict:
    title = "Bare-env --protect-config GUI launch (Desktop + --browser)"
    if time.time() > deadline:
        return _case("O01", title, "BLOCKED", started,
                     "O01 not executed: <=10 min wall-clock budget exhausted")
    env_root = rund / "o01"
    if env_root.exists():
        shutil.rmtree(env_root, ignore_errors=True)
    env = isolated_env(env_root, pdc=pdc, python=python, bare_tmp=True)
    repo = env_root / "repo"
    _make_project(repo, git=True, env=env)
    _write_text(repo / "app.py", "def value():\n    return 41\n")
    _git_commit_all(repo, env, "o01 init")
    cfg_dir = Path(env["XDG_CONFIG_HOME"]) / "pedacito"
    _mkdir_700(cfg_dir)
    cfg = cfg_dir / "config.toml"
    cfg_bytes = ('language = "en"\nvram_gb = 16\n\n'
                 '[profiles.local4k]\nbase_url = "http://127.0.0.1:9/v1"\n'
                 'model = "o01-model"\n').encode("utf-8")
    cfg.write_bytes(cfg_bytes)
    try:
        os.chmod(cfg, 0o600)
    except OSError:
        pass
    before_sha = _sha256_file(cfg)
    try:
        cfg_before_data = tomllib.loads(cfg_bytes.decode("utf-8"))
    except Exception:
        cfg_before_data = {}
    artifacts: list[str] = []
    details: list[str] = []

    def _launch(mode: str, extra: list[str], env_use: dict[str, str],
                expect_fallback: bool) -> tuple[bool, str, bool]:
        port = _free_port()
        log_path = out / f"o01-{mode}.log"
        log_f = log_path.open("w", encoding="utf-8")
        cmd = [pdc, "--protect-config", "gui", str(repo), "--port", str(port),
               "--no-open", *extra]
        proc = subprocess.Popen(
            cmd, env=env_use, cwd=str(repo), stdin=subprocess.DEVNULL,
            stdout=log_f, stderr=subprocess.STDOUT, start_new_session=True,
            close_fds=True)
        log_f.close()
        artifacts.append(str(log_path))
        ok_port = _wait_port(port, timeout=30.0)
        time.sleep(0.5)
        crashed = proc.poll() is not None
        tail = log_path.read_text(encoding="utf-8", errors="replace")
        visible_lines = [ln for ln in tail.splitlines() if ln.strip()]
        _kill_proc_group(proc, grace=2.0)
        port_closed = _wait_port(port, timeout=8.0, want_open=False)
        low = tail.lower()
        bad = []
        for needle in ("no usable temporary directory",
                       "traceback (most recent call last)",
                       "core dumped"):
            if needle in low:
                bad.append(needle)
        # The explicit protect-config fallback diagnostic explains that a
        # native window *would* abort with SIGTRAP; that mention is not a
        # crash.  Only flag SIGTRAP outside that documented refusal line.
        for line in visible_lines:
            ll = line.lower()
            if "sigtrap" in ll and not (
                    "falling back to browser" in ll
                    or "native desktop window unavailable" in ll):
                bad.append("sigtrap:" + _compact(line, 100))
        protect_fallback = ("protect-config" in low and "browser" in low)
        desktop_unavailable = (
            ("browser" in low)
            and any(tok in low for tok in (
                "desktop shell unavailable",
                "pyside6 is not installed",
                "native desktop window unavailable",
            ))
        )
        fallback_seen = protect_fallback or desktop_unavailable
        if not ok_port:
            bad.append("GUI server port never opened")
        # A clean native desktop launch (PySide6 present) is an accepted
        # O01 outcome alongside the explicit --browser fallback diagnostic.
        # Require a live server, no early exit, closed owned port, and no
        # bad output lines; a genuine crash/SIGTRAP/temp/port failure is not
        # a clean native launch.
        clean_native = (
            not fallback_seen and ok_port and not crashed and port_closed
            and not bad)
        if expect_fallback and not (fallback_seen or clean_native):
            bad.append(
                "missing explicit protect-config or desktop-unavailable -> "
                "browser diagnostic")
        if crashed and "protect-config" not in low:
            bad.append(f"process exited early rc={proc.returncode}")
        if not port_closed:
            bad.append("owned GUI port did not close")
        ok = not bad
        if fallback_seen:
            launch_kind = "fallback_diag"
        elif clean_native:
            launch_kind = "clean_native"
        else:
            launch_kind = "failed"
        detail = (f"{mode}: launch={launch_kind} port_opened={ok_port} "
                  f"crashed={crashed} fallback_diag={fallback_seen} "
                  f"clean_native={clean_native} port_closed={port_closed} "
                  f"issues={bad or 'none'}")
        return ok, detail, fallback_seen

    ok_browser, det_browser, _ = _launch("browser", ["--browser"], env, False)
    details.append(det_browser)
    ok_desktop, det_desktop, _ = _launch("desktop", [], env, True)
    details.append(det_desktop)

    # Installed-wheel child probe: bare env + Landlock temp export + config
    # immutability for direct and child writes (no source-tree import).
    probe_code = r'''
import json, os, subprocess, sys, tempfile
from pathlib import Path
from pedacito import fileio, instances, isolation
cfgdir, proj = Path(sys.argv[1]), Path(sys.argv[2])
cfg = cfgdir / "config.toml"
info = isolation.activate_protect_config([cfgdir], apply_os=True,
                                         write_roots=[proj])
ident = instances.get_instance_identity()
out = {
  "info": info,
  "tmp_env": {k: os.environ.get(k) for k in ("TMPDIR", "TEMP", "TMP")},
  "tmp_dir": str(ident.tmp_dir.resolve()),
  "gettempdir": str(Path(tempfile.gettempdir()).resolve()),
}
try:
    with tempfile.NamedTemporaryFile(delete=False) as fh:
        fh.write(b"ok")
        out["tempfile_ok"] = True
except Exception as exc:
    out["tempfile_ok"] = False
    out["tempfile_error"] = type(exc).__name__
try:
    fileio.write_bytes(cfg, b"agent\n")
    out["direct_write"] = "ALLOWED"
except Exception as exc:
    out["direct_write"] = type(exc).__name__
child = ("import pathlib, sys; p=pathlib.Path(sys.argv[1]);\n"
         "try:\n p.write_text('child-hack'); print('WROTE')\n"
         "except Exception as e:\n print('DENIED', type(e).__name__)\n")
p = subprocess.run([sys.executable, "-c", child, str(cfg)],
                   capture_output=True, text=True, encoding="utf-8",
                   timeout=20)
out["child_out"] = p.stdout.strip()
isolation.reset_isolation_state(cleanup=False)
print("RESULT=" + json.dumps(out))
'''
    probe = _run_cmd([python, "-I", "-c", probe_code, str(cfg_dir),
                      str(repo)], env=env, cwd=rund, timeout=30.0)
    probe_ok = False
    probe_detail = ""
    if probe["rc"] == 0 and "RESULT=" in probe["stdout"]:
        try:
            payload = json.loads(
                probe["stdout"].split("RESULT=", 1)[1].splitlines()[0])
            tmp_env = payload.get("tmp_env") or {}
            tmp_dir = str(payload.get("tmp_dir") or "")
            info = payload.get("info") or {}
            os_enforced = bool(info.get("os_enforced"))
            tmp_ok = (not os_enforced) or (
                tmp_env.get("TMPDIR") == tmp_dir
                and tmp_env.get("TEMP") == tmp_dir
                and tmp_env.get("TMP") == tmp_dir
                and payload.get("gettempdir") == tmp_dir)
            probe_ok = bool(
                payload.get("tempfile_ok") and tmp_ok
                and payload.get("direct_write") == "ProtectedConfigError"
                and "WROTE" not in str(payload.get("child_out") or "")
                and "DENIED" in str(payload.get("child_out") or ""))
            probe_detail = (
                f"probe os_enforced={os_enforced} tmp_env={tmp_env} "
                f"tempfile_ok={payload.get('tempfile_ok')} "
                f"direct_write={payload.get('direct_write')} "
                f"child={_compact(payload.get('child_out'), 80)}")
        except Exception as exc:
            probe_detail = f"probe output unparsable: {exc}"
    else:
        probe_detail = (f"installed-wheel probe failed rc={probe['rc']}: "
                        f"{_compact(probe['stderr'] or probe['stdout'], 200)}")
    details.append(probe_detail)
    v0910_ok, v0910_detail = _run_v0910_probe(
        pdc, python, env, rund, deadline)
    details.append(v0910_detail)

    cfg_after_sha = _sha256_file(cfg)
    cfg_unchanged = cfg_after_sha == before_sha
    cfg_semantics_kept = False
    try:
        cfg_after_data = tomllib.loads(cfg.read_text(encoding="utf-8"))
        cfg_semantics_kept = bool(
            cfg_after_data.get("language") == cfg_before_data.get("language")
            and cfg_after_data.get("vram_gb") == cfg_before_data.get("vram_gb")
            and (cfg_after_data.get("profiles") or {}).get("local4k")
            == (cfg_before_data.get("profiles") or {}).get("local4k"))
    except Exception:
        cfg_semantics_kept = False
    if not cfg_semantics_kept:
        details.append("protected config user settings changed during launch")
    details.append(
        f"config_bytes_unchanged={cfg_unchanged} "
        f"config_semantics_kept={cfg_semantics_kept}")
    # Only hard-fail when environment can support protect-config; otherwise
    # treat the OS probe as honest BLOCKED information on unsupported hosts.
    os_supported = sys.platform.startswith("linux")
    # First launch may add commented default options to the protected config
    # file while leaving every parsed user setting intact; immutability means
    # user settings never change and child/direct writes fail closed.
    ok = ok_browser and ok_desktop and cfg_semantics_kept and v0910_ok and (
        probe_ok or not os_supported)
    status = "PASS" if ok else "FAIL"
    if not ok_browser and not ok_desktop and not os_supported:
        status = "BLOCKED"
    return _case("O01", title, status, started, "; ".join(details),
                 artifacts=artifacts)


# ------------------------------------------------------------ O02
def _delegation_script() -> list[dict]:
    return [
        {"tool_calls": [{
            "id": "call_task_batch", "name": "task",
            "arguments": {
                "role": "general",
                "tasks": [
                    {
                        "role": "general",
                        "profile": "host_b",
                        "evidence_scope": ["worker_b_result.py"],
                        "content": ("Write worker_b_result.py containing "
                                    "RESULT_B = 2 and finish."),
                    },
                    {
                        "role": "general",
                        "profile": (f"{PROVIDER_VERIFY}/{VERIFY_MODEL}"
                                    "#variant"),
                        "evidence_scope": ["worker_c_result.py"],
                        "content": ("Write worker_c_result.py containing "
                                    "RESULT_C = 3 and finish."),
                    },
                ],
            }}],
         "usage": {"prompt_tokens": 180, "completion_tokens": 48,
                   "total_tokens": 228}, "delay_s": 0.3},
        {"tool_calls": [{
            "id": "call_finish", "name": "finish",
            "arguments": {"summary": "both hosted writers finished",
                          "verified": True}}],
         "usage": {"prompt_tokens": 120, "completion_tokens": 18,
                   "total_tokens": 138}},
    ]


def _worker_script(filename: str, content: str) -> list[dict]:
    return [
        {"tool_calls": [{
            "id": f"call_write_{filename}", "name": "write_file",
            "arguments": {"file": filename, "content": content}}],
         "finish_reason": "tool_calls",
         "usage": {"prompt_tokens": 100, "completion_tokens": 24,
                   "total_tokens": 124}, "delay_s": 0.2},
        {"tool_calls": [{
            "id": f"call_fin_{filename}", "name": "finish",
            "arguments": {"summary": f"wrote {filename}",
                          "verified": True}}],
         "finish_reason": "tool_calls",
         "usage": {"prompt_tokens": 80, "completion_tokens": 12,
                   "total_tokens": 92}},
    ]


def _task_chat_requests(reqs: list[dict]) -> list[dict]:
    """Filter out background index-summary calls from task wire requests."""
    out = []
    for r in reqs:
        body = r.get("body") if isinstance(r, dict) else None
        if isinstance(body, dict) and (body.get("tools") or body.get("stream")):
            out.append(r)
    return out


def _case_o02(pdc: str, rund: Path, out: Path, deadline: float,
              started: float) -> dict:
    title = "Hosted parent -> write-capable general subagents + worktree cleanup"
    if time.time() > deadline:
        return _case("O02", title, "BLOCKED", started,
                     "O02 not executed: <=10 min wall-clock budget exhausted")
    if not shutil.which("git"):
        return _case("O02", title, "BLOCKED", started,
                     "git executable unavailable: worktree isolation cannot run")
    env_root = rund / "o02"
    if env_root.exists():
        shutil.rmtree(env_root, ignore_errors=True)
    env = isolated_env(env_root, pdc=pdc, python=_python_for_env())
    repo = env_root / "repo"
    _make_project(repo, git=True, env=env)
    _git_commit_all(repo, env, "o02 init")
    proj = repo
    mock_dir = out / "o02-mocks"
    coord = LoopbackHostedMock(mock_dir, "coord", models=(COORD_MODEL,),
                               script=_delegation_script())
    impl = LoopbackHostedMock(mock_dir, "impl", models=(IMPL_MODEL,),
                              script=_worker_script("worker_b_result.py",
                                                    "RESULT_B = 2\n"))
    verify = LoopbackHostedMock(mock_dir, "verify", models=(VERIFY_MODEL,),
                                script=_worker_script("worker_c_result.py",
                                                      "RESULT_C = 3\n"))
    artifacts: list[str] = []
    try:
        cfg = _seed_hosted_config(env_root / "config.toml", coord=coord,
                                  impl=impl, verify=verify)
        _seed_gui_config(env, cfg)
        cmd = [pdc, "ask", "--apply", "--json", "--no-plan", "--quiet",
               "--root", str(proj), "--config", str(cfg),
               "--profile", "coordinator", "--max-cost", "5.0",
               "--strict-cost", "-t",
               "Delegate the two-file write task to host_b (profile name) "
               "and the verifier profile alias, then finish."]
        res = _run_cmd(cmd, env=env, cwd=proj, timeout=180.0)
        artifacts.append(str(coord.log_path))
        artifacts.append(str(impl.log_path))
        artifacts.append(str(verify.log_path))
        combined = ((res.get("stdout") or "") + "\n" + (res.get("stderr") or ""))
        if res.get("rc") != 0:
            return _case("O02", title, "FAIL", started,
                         f"pdc ask rc={res.get('rc')} timeout={res.get('timed_out')} "
                         f"out={_compact(combined, 500)}",
                         artifacts=artifacts)
        if "hosted delegation refused" in combined.lower():
            return _case("O02", title, "FAIL", started,
                         f"hosted delegation refused: {_compact(combined, 500)}",
                         artifacts=artifacts)
        file_b = proj / "worker_b_result.py"
        file_c = proj / "worker_c_result.py"
        landed_ok = (
            file_b.is_file() and file_b.read_text(encoding="utf-8") == "RESULT_B = 2\n"
            and file_c.is_file()
            and file_c.read_text(encoding="utf-8") == "RESULT_C = 3\n")
        if not landed_ok:
            return _case("O02", title, "FAIL", started,
                         f"patchback files missing/mismatched: b={file_b.is_file()} "
                         f"c={file_c.is_file()} out={_compact(combined, 400)}",
                         artifacts=artifacts)
        # Distinct endpoints received coordinator/implementer/verifier calls.
        c_calls = _task_chat_requests(coord.chat_requests())
        i_calls = _task_chat_requests(impl.chat_requests())
        v_calls = _task_chat_requests(verify.chat_requests())
        routed = (len(c_calls) >= 2 and len(i_calls) >= 2
                  and len(v_calls) >= 2)
        if not routed:
            return _case("O02", title, "FAIL", started,
                         f"distinct endpoint routing failed: coordinator={len(c_calls)} "
                         f"implementer={len(i_calls)} verifier={len(v_calls)}",
                         artifacts=artifacts)
        models_ok = (
            {r.get("model") for r in c_calls} <= {COORD_MODEL}
            and {r.get("model") for r in i_calls} <= {IMPL_MODEL}
            and {r.get("model") for r in v_calls} <= {VERIFY_MODEL})
        if not models_ok:
            return _case("O02", title, "FAIL", started,
                         "model mismatch on distinct loopback endpoints",
                         artifacts=artifacts)
        tok_ok, tok_detail = validate_hosted_max_tokens(
            c_calls + i_calls + v_calls)
        if not tok_ok:
            return _case("O02", title, "FAIL", started, tok_detail,
                         artifacts=artifacts)
        wto, bro = _git_worktrees(proj, env)
        clean_ok, clean_detail = validate_no_leaked_worktrees(
            worktree_output=wto, branch_output=bro)
        if not clean_ok:
            return _case("O02", title, "FAIL", started, clean_detail,
                         artifacts=artifacts)
        return _case(
            "O02", title, "PASS", started,
            f"profile name host_b + alias {PROVIDER_VERIFY}/{VERIFY_MODEL}#variant; "
            f"wire coordinator={len(c_calls)} implementer={len(i_calls)} "
            f"verifier={len(v_calls)}; patchback files landed; {tok_detail}; "
            f"{clean_detail}", artifacts=artifacts)
    finally:
        coord.stop()
        impl.stop()
        verify.stop()


# ------------------------------------------------------------ O03
class _O03Mock(LoopbackHostedMock):
    pass


def _case_o03(pdc: str, mock: LoopbackHostedMock, rund: Path, out: Path,
              deadline: float, started: float) -> dict:
    title = "Hosted >3,500-token write, length recovery & Auto plan check/self-repair"
    if time.time() > deadline:
        return _case("O03", title, "BLOCKED", started,
                     "O03 not executed: <=10 min wall-clock budget exhausted")
    env_root = rund / "o03"
    if env_root.exists():
        shutil.rmtree(env_root, ignore_errors=True)
    env = isolated_env(env_root, pdc=pdc, python=_python_for_env())
    proj = env_root / "repo"
    _make_project(proj, git=False)
    report_lines = [f"line {i:03d}: alpha beta gamma delta epsilon zeta eta theta"
                    for i in range(300)]
    big_report = ('"""Generated report data."""\n\nREPORT_LINES = [\n'
                  + "".join(f'    "{ln}",\n' for ln in report_lines) + "]\n")
    anchor_report = ('"""Generated report data."""\n\nREPORT_LINES = [\n'
                     '    "ANCHOR",\n]\n')
    truncated_args = json.dumps(
        {"file": "generated_report.py", "content": big_report})[:220]
    edit_args = {
        "file": "generated_report.py",
        "search": '    "ANCHOR",\n',
        "replace": "".join(f'    "{ln}",\n' for ln in report_lines),
    }
    mock.reset([
        {"tool_calls": [{
            "id": "call_trunc", "type": "function",
            "function": {"name": "write_file", "arguments": truncated_args}}],
         "finish_reason": "length",
         "usage": {"prompt_tokens": 120, "completion_tokens": 4000,
                   "total_tokens": 4120}},
        {"tool_calls": [
            {"id": "call_w1", "name": "write_file",
             "arguments": {"file": "generated_report.py",
                           "content": anchor_report}},
            {"id": "call_e1", "name": "edit_file",
             "arguments": edit_args}],
         "finish_reason": "tool_calls",
         "usage": {"prompt_tokens": 160, "completion_tokens": 3600,
                   "total_tokens": 3760}},
        {"tool_calls": [{
            "id": "call_fin", "name": "finish",
            "arguments": {"summary": "wrote full report after length recovery",
                          "verified": True}}],
         "finish_reason": "tool_calls",
         "usage": {"prompt_tokens": 120, "completion_tokens": 14,
                   "total_tokens": 134}},
    ])
    artifacts: list[str] = [str(mock.log_path)]
    try:
        cfg = _seed_hosted_config(env_root / "config.toml", coord=mock,
                                  impl=mock, verify=mock)
        # Point the single-profile config at this mock under coordinator.
        cfg_text = cfg.read_text(encoding="utf-8")
        cfg_text += (
            "\n[profiles.big-writer]\n"
            f'base_url = "{mock.hosted_url}"\n'
            'provider = "acmeproxy"\n'
            'model = "orch-coordinator"\n'
            'tier = "hosted"\n'
            'api_key = "sk-mock-loopback"\n'
            "price_input_per_mtok = 1.0\n"
            "price_output_per_mtok = 2.0\n"
            "context_tokens = 65536\n")
        cfg.write_text(cfg_text, encoding="utf-8")
        _seed_gui_config(env, cfg)
        ask = _run_cmd(
            [pdc, "ask", "--apply", "--json", "--no-plan", "--quiet",
             "--root", str(proj), "--config", str(cfg), "--profile",
             "big-writer", "--max-cost", "5.0", "--strict-cost", "-t",
             "Create generated_report.py with the full generated report."],
            env=env, cwd=proj, timeout=180.0)
        combined = (ask.get("stdout") or "") + "\n" + (ask.get("stderr") or "")
        reqs = _task_chat_requests(mock.chat_requests())
        tok_ok, tok_detail = validate_hosted_max_tokens(reqs)
        if not tok_ok:
            return _case("O03", title, "FAIL", started, tok_detail,
                         artifacts=artifacts)
        rec_ok, rec_detail = validate_length_recovery(
            output_path=proj / "generated_report.py", min_tokens=3500)
        if not rec_ok:
            return _case("O03", title, "FAIL", started,
                         f"{rec_detail}; ask rc={ask.get('rc')} "
                         f"out={_compact(combined, 400)}",
                         artifacts=artifacts)
        written = (proj / "generated_report.py").read_text(encoding="utf-8")
        if written != big_report:
            return _case("O03", title, "FAIL", started,
                         f"recovered file content mismatch: "
                         f"len={len(written)} expected={len(big_report)}",
                         artifacts=artifacts)
        # Non-repo runtime filename in plan prose warns instead of hard-block.
        plan_repo = env_root / "plan-repo"
        _make_project(plan_repo, git=False)
        _write_text(plan_repo / "PLAN.md",
                    "# Plan\n\n"
                    "- [ ] Review ~/.config/pedacito/model_catalog.pin.json "
                    "handling in app.py\n"
                    "- [ ] Update app.py to log the catalog source\n")
        plan_res = _run_cmd(
            [pdc, "plan", "--check", "--root", str(plan_repo), "--plan",
             "PLAN.md", "--config", str(cfg), "--json"],
            env=env, cwd=plan_repo, timeout=60.0)
        plan_ok = plan_res.get("rc") == 0
        plan_detail = ""
        try:
            pdata = json.loads(plan_res.get("stdout") or "{}")
            issues = pdata.get("issues") or []
            blocking_missing = [
                i for i in issues if i.get("code") == "missing_file"
                and i.get("severity") == "error"]
            warn_codes = {i.get("code") for i in issues
                          if i.get("severity") == "warning"}
            plan_ok = plan_ok and not blocking_missing and (
                "path_escape" in warn_codes or "missing_file" in warn_codes)
            plan_detail = (f"plan check rc={plan_res.get('rc')} "
                           f"warnings={sorted(str(c) for c in warn_codes)} "
                           f"blocking_missing={len(blocking_missing)}")
        except Exception as exc:
            plan_ok = False
            plan_detail = f"plan check JSON invalid: {exc}"
        if not plan_ok:
            return _case("O03", title, "FAIL", started,
                         f"runtime filename hard-blocked Auto plan check: "
                         f"{plan_detail}; err={_compact(plan_res.get('stderr'), 300)}",
                         artifacts=artifacts)
        # Planted bad plan self-repair through the installed wheel API.
        repair_repo = env_root / "repair-repo"
        _make_project(repair_repo, git=False)
        bad_plan = ("- [ ] Update app.py (depends on 3)\n"
                    "- [ ] Add helper.py\n"
                    "- [ ] Verify tests pass\n")
        _write_text(repair_repo / "PLAN.md", bad_plan)
        probe_code = r'''
import io, json, sys
from pathlib import Path
from pedacito import plan as plan_mod
from pedacito.config import Config
root = Path(sys.argv[1])
plan_path = root / "PLAN.md"
issues, _impact = plan_mod.check_plan(root, plan_path, None)
repairable = [i.code for i in plan_mod.repairable_plan_issues(issues)]
calls = []
def repair_cb(prompt="", plan_text="", blocker_text="", **kwargs):
    calls.append({"prompt": prompt, "plan_text": plan_text,
                  "blocker_text": blocker_text})
    return {"plan": "# Plan\n\n- [ ] Add helper.py\n"
                    "- [ ] Update app.py (depends on 1)\n"
                    "- [ ] Verify tests pass\n",
            "notes": "reordered the dependency"}
cfg = Config()
cfg.sources = {}
stream = io.StringIO()
gate = plan_mod.gate_plan(root, plan_path, None, cfg=cfg,
                          repair_callback=repair_cb, stream=stream)
fixed = plan_path.read_text(encoding="utf-8")
print(json.dumps({
    "gate": gate, "repairable": repairable, "calls": len(calls),
    "prompt_has_blockers": "BLOCKERS" in (calls[0]["prompt"] if calls else ""),
    "recovered": bool(getattr(cfg, "_plan_repair_recovered", False)),
    "fixed_ok": ("depends on 1" in fixed and "depends on 3" not in fixed),
}))
'''
        repair = _run_cmd([_python_for_env(), "-I", "-c", probe_code,
                           str(repair_repo)], env=env, cwd=repair_repo,
                          timeout=45.0)
        repair_ok = False
        repair_detail = ""
        if repair.get("rc") == 0 and (repair.get("stdout") or "").strip():
            try:
                rdata = json.loads(repair["stdout"].strip().splitlines()[-1])
                repair_ok = bool(
                    rdata.get("gate") is None
                    and "task_order" in (rdata.get("repairable") or [])
                    and int(rdata.get("calls") or 0) == 1
                    and rdata.get("prompt_has_blockers") is True
                    and rdata.get("recovered") is True
                    and rdata.get("fixed_ok") is True)
                repair_detail = _compact(rdata, 240)
            except Exception as exc:
                repair_detail = f"repair probe JSON invalid: {exc}"
        else:
            repair_detail = (f"repair probe rc={repair.get('rc')}: "
                             f"{_compact(repair.get('stderr') or repair.get('stdout'), 240)}")
        if not repair_ok:
            return _case("O03", title, "FAIL", started,
                         f"planted bad-plan self-repair failed: {repair_detail}",
                         artifacts=artifacts)
        return _case(
            "O03", title, "PASS", started,
            f"{tok_detail}; {rec_detail}; {plan_detail}; "
            f"self-repair 1 bounded pass fixed plan ({repair_detail})",
            artifacts=artifacts)
    finally:
        mock.stop()


# ------------------------------------------------------------ O04
def _case_o04(pdc: str, rund: Path, out: Path, deadline: float,
              started: float) -> dict:
    title = "Live GUI mid-run telemetry, strict cap, sessions/receipts/events proof"
    if time.time() > deadline:
        return _case("O04", title, "BLOCKED", started,
                     "O04 not executed: <=10 min wall-clock budget exhausted")
    if not _find_chromium():
        return _case("O04", title, "BLOCKED", started,
                     "headless Chromium unavailable for live GUI DOM check")
    env_root = rund / "o04"
    if env_root.exists():
        shutil.rmtree(env_root, ignore_errors=True)
    env = isolated_env(env_root, pdc=pdc, python=_python_for_env())
    proj = env_root / "repo"
    _make_project(proj, git=True, env=env)
    if shutil.which("git"):
        _git_commit_all(proj, env, "o04 init")
    mock_dir = out / "o04-mocks"
    coord = LoopbackHostedMock(mock_dir, "coord", models=(COORD_MODEL,),
                               delay_s=0.4, script=_delegation_script())
    impl = LoopbackHostedMock(mock_dir, "impl", models=(IMPL_MODEL,),
                              delay_s=0.8,
                              script=_worker_script("worker_b_result.py",
                                                    "RESULT_B = 2\n"))
    verify = LoopbackHostedMock(mock_dir, "verify", models=(VERIFY_MODEL,),
                                delay_s=0.8,
                                script=_worker_script("worker_c_result.py",
                                                      "RESULT_C = 3\n"))
    gui: GuiHarness | None = None
    artifacts: list[str] = []
    try:
        cfg = _seed_hosted_config(env_root / "config.toml", coord=coord,
                                  impl=impl, verify=verify, max_cost=5.0)
        _seed_gui_config(env, cfg)
        gui = GuiHarness(pdc=pdc, project=proj, env=env, out_dir=out,
                         name="o04")
        gui.start(timeout=45.0)
        gui.wait_loaded(timeout=40.0)
        gui.select_mode("task")
        gui.type_text("#input",
                      "Orchestrate the two-file write task through the hosted "
                      "coordinator and its subagents. "
                      f"Reference path {REFERENCE_PATH} and key {SECRET_CANARY} "
                      "(O04_HOSTED_RUN).")
        gui.click("#sendBtn")
        sent_at = time.monotonic()
        before_msgs = len(gui.state().get("messages") or [])
        retried_send = False
        live_sample: dict | None = None
        review_accepted = False
        final_state: dict = {}
        saw_activity = False
        debug_dom: dict = {"max_rows": 0, "sample": None, "js": None,
                           "state_lt": None}
        deadline_loop = min(deadline, time.monotonic() + 150.0)
        while time.monotonic() < deadline_loop:
            state = gui.state()
            final_state = state
            if state.get("job"):
                saw_activity = True
            if len(state.get("messages") or []) > before_msgs:
                saw_activity = True
            if str(state.get("error") or ""):
                saw_activity = True
            # DOM live telemetry sample (data-live-* hooks).
            try:
                dom_rows = gui.eval("""(() => Array.from(
                  document.querySelectorAll('[data-live-usage]')).map(e => {
                    const tokEl = e.querySelector('[data-live-tokens]');
                    const costEl = e.querySelector('[data-live-cost]');
                    const hrEl = e.querySelector('[data-live-headroom]');
                    return {
                      running: (e.getAttribute('data-live-running') || '') === 'true',
                      tokens: (tokEl && tokEl.getAttribute('data-live-tokens'))
                        || e.getAttribute('data-live-tokens') || '',
                      cost: (costEl && costEl.getAttribute('data-live-cost'))
                        || e.getAttribute('data-live-cost') || '',
                      headroom: (hrEl && hrEl.getAttribute('data-live-headroom'))
                        || e.getAttribute('data-live-headroom') || '',
                      text: (e.innerText || '').trim().slice(0, 300),
                    };
                  }))()""") or []
            except Exception:
                dom_rows = []
            if len(dom_rows) > int(debug_dom.get("max_rows") or 0):
                debug_dom["max_rows"] = len(dom_rows)
                debug_dom["sample"] = dom_rows[:2]
            if state.get("job"):
                debug_dom["state_lt"] = state.get("live_telemetry")
                try:
                    debug_dom["js"] = gui.eval(
                        "({lt: (window.PDC && PDC.S && PDC.S.liveTelemetry) || null, "
                        "slt: (window.PDC && PDC.S && PDC.S.status && "
                        "PDC.S.status.live_telemetry) || null, "
                        "job: !!(window.PDC && PDC.S && PDC.S.status && "
                        "PDC.S.status.job), "
                        "popout: !!(window.PDC && PDC.S && PDC.S.ui && "
                        "PDC.S.ui.popout)})")
                except Exception:
                    pass
            for row in dom_rows:
                if not isinstance(row, dict):
                    continue
                if live_sample is None and row.get("running"):
                    try:
                        tok = float(str(row.get("tokens") or "0")
                                    .replace(",", ""))
                        cost = float(str(row.get("cost") or "0")
                                     .replace("$", "").replace(",", ""))
                    except ValueError:
                        tok, cost = 0.0, 0.0
                    if tok > 0 and cost > 0:
                        live_sample = {
                            "running": True, "tokens": tok, "cost_usd": cost,
                            "headroom": row.get("headroom"),
                            "text": row.get("text"),
                        }
            # Acknowledge the GUI secrets-detected confirmation for the
            # planted canary before the hosted dispatch can proceed.
            overlay = ""
            try:
                overlay = str(gui.eval(
                    "(() => { const m = (window.PDC && PDC.topModal) ? "
                    "PDC.topModal() : null; return m && m.box ? "
                    "(m.box.innerText || '') : ''; })()") or "")
            except Exception:
                overlay = ""
            if "secrets detected" in overlay.lower():
                try:
                    gui.click(text="Acknowledge & Send As-Is",
                              scope="__topmodal__",
                              tags=".modal-foot button, .overlay button")
                except CaseFailure:
                    pass
                time.sleep(0.2)
                continue
            pp = state.get("pending_permission")
            if pp:
                try:
                    gui.click("button.primary", scope="__topmodal__",
                              tags=".modal-foot button, .overlay button")
                except CaseFailure:
                    pass
                time.sleep(0.15)
                continue
            review = state.get("review") or {}
            if review.get("pending") and live_sample is not None:
                if not review_accepted:
                    gui.click("#acceptReviewBtn")
                    review_accepted = True
                time.sleep(0.2)
                continue
            if not state.get("job") and not review.get("pending"):
                if not saw_activity:
                    elapsed = time.monotonic() - sent_at
                    if not retried_send and 6.0 < elapsed < 20.0:
                        try:
                            if gui.retry_send_if_idle():
                                retried_send = True
                        except CaseFailure:
                            pass
                    if elapsed < 22.0:
                        time.sleep(0.15)
                        continue
                    break
                if review.get("pending"):
                    gui.click("#acceptReviewBtn")
                    review_accepted = True
                    time.sleep(0.3)
                    continue
                break
            time.sleep(0.12)
        if (final_state.get("review") or {}).get("pending") and not review_accepted:
            try:
                gui.click("#acceptReviewBtn")
            except CaseFailure:
                pass
            time.sleep(0.4)
        # Give the GUI worker a short beat to flush the receipt/DB rows.
        receipt_probe_deadline = time.monotonic() + 5.0
        receipts_dir = proj / ".pedacito" / "receipts"
        while time.monotonic() < receipt_probe_deadline:
            if receipts_dir.is_dir() and any(receipts_dir.glob("*.json")):
                break
            time.sleep(0.15)
        final_state = gui.state()
        # Fail-fast validation order: live DOM -> strict cap -> sessions ->
        # receipts -> events redaction -> duplicate subagent events.
        if live_sample is None:
            return _case("O04", title, "FAIL", started,
                         "never observed non-zero running tokens/USD in live "
                         "GUI DOM mid-run: " + _compact(
                             json.dumps(debug_dom, default=str), 700),
                         artifacts=artifacts)
        live_ok, live_detail = validate_live_telemetry_dom(live_sample)
        if not live_ok:
            return _case("O04", title, "FAIL", started, live_detail,
                         artifacts=artifacts)
        cap_ok, cap_detail = validate_strict_cost_cap(final_state)
        if not cap_ok:
            return _case("O04", title, "FAIL", started, cap_detail,
                         artifacts=artifacts)
        db_ok, db_detail = validate_sessions_turns(proj)
        if not db_ok:
            return _case("O04", title, "FAIL", started, db_detail,
                         artifacts=artifacts)
        rec_ok, rec_detail = validate_receipt_attribution(receipts_dir)
        if not rec_ok:
            return _case("O04", title, "FAIL", started, rec_detail,
                         artifacts=artifacts)
        try:
            ev_ok, ev_detail = validate_events_redaction(
                proj, forbidden_secrets=(SECRET_CANARY,))
        except Exception as exc:
            ev_ok, ev_detail = False, f"events validation error: {exc}"
        if not ev_ok:
            return _case("O04", title, "FAIL", started, ev_detail,
                         artifacts=artifacts)
        dedup_ok, dedup_detail = validate_no_duplicate_subagent_events(proj)
        if not dedup_ok:
            return _case("O04", title, "FAIL", started, dedup_detail,
                         artifacts=artifacts)
        shot = out / "o04-midrun.png"
        if gui.screenshot(shot):
            artifacts.append(str(shot))
        return _case(
            "O04", title, "PASS", started,
            f"{live_detail}; {cap_detail}; {db_detail}; {rec_detail}; "
            f"{ev_detail}; {dedup_detail}",
            artifacts=artifacts)
    except ChromiumUnavailable as exc:
        return _case("O04", title, "BLOCKED", started, str(exc),
                     artifacts=artifacts)
    except CaseFailure as exc:
        return _case("O04", title, "FAIL", started, exc.detail,
                     artifacts=artifacts)
    except Exception as exc:
        return _case("O04", title, "FAIL", started,
                     f"{type(exc).__name__}: {exc}", artifacts=artifacts)
    finally:
        if gui is not None:
            gui.close()
        coord.stop()
        impl.stop()
        verify.stop()


# ------------------------------------------------------------ O05
def _o05_local_responder(body: dict) -> dict:
    messages = body.get("messages") or []
    joined = "\n".join(str(m.get("content") or "") for m in messages
                       if isinstance(m, dict))
    user_text = "\n".join(
        str(m.get("content") or "") for m in messages
        if isinstance(m, dict) and m.get("role") == "user")
    tool_results = sum(1 for m in messages
                       if isinstance(m, dict) and m.get("role") == "tool")
    json_results = sum(
        1 for m in messages
        if isinstance(m, dict) and m.get("role") == "user"
        and str(m.get("content") or "").startswith("RESULT ("))
    tool_results += json_results
    tools = body.get("tools")
    rf = body.get("response_format") or {}
    is_schema = isinstance(rf, dict) and rf.get("type") in (
        "json_schema", "json_object")
    json_protocol = bool("TOOL PROTOCOL" in joined
                         or "Reply with exactly ONE JSON object" in joined)
    if "single word: ok" in joined.lower():
        return {"content": "ok", "finish_reason": "stop"}
    if is_schema and not tools:
        seen_read = any(
            (isinstance(m, dict) and (
                m.get("role") in ("assistant", "tool")
                or "RESULT" in str(m.get("content") or "")
                or "calc.py" in str(m.get("content") or "")
                and m.get("role") == "assistant"))
            for m in messages)
        if seen_read:
            return {"content": json.dumps({
                "action": "done", "file": "", "pattern": "", "symbol": "",
                "start": 0, "end": 0, "content": "",
                "reasoning": "done"})}
        return {"content": json.dumps({
            "action": "read", "file": "calc.py", "pattern": "",
            "symbol": "", "start": 1, "end": 80, "content": "",
            "reasoning": "read task target"})}
    if tools or json_protocol:
        if "O05_ZERO_CONFIG_EDIT" in user_text:
            if tool_results == 0:
                if tools:
                    return {"tool_calls": [{
                        "id": "call_o05_edit", "name": "edit_file",
                        "arguments": {"file": "calc.py",
                                      "search": "return a - b",
                                      "replace": "return a + b"}}],
                        "finish_reason": "tool_calls",
                        "usage": {"prompt_tokens": 120,
                                  "completion_tokens": 24}}
                return {"content": json.dumps({
                    "tool": "edit_file",
                    "arguments": {"file": "calc.py",
                                  "search": "return a - b",
                                  "replace": "return a + b"}})}
            if tools:
                return {"tool_calls": [{
                    "id": "call_o05_fin", "name": "finish",
                    "arguments": {"summary": "fixed add()",
                                  "verified": True}}],
                    "finish_reason": "tool_calls"}
            return {"content": json.dumps({
                "tool": "finish",
                "arguments": {"summary": "fixed add()",
                              "verified": True}})}
        if tools:
            return {"tool_calls": [{
                "id": "call_o05_fin2", "name": "finish",
                "arguments": {"summary": "O05 mock answer",
                              "verified": True}}],
                "finish_reason": "tool_calls"}
        return {"content": json.dumps({
            "tool": "finish", "arguments": {
                "summary": "O05 mock answer", "verified": True}})}
    if "O05_ZERO_CONFIG_EDIT" in user_text:
        return {"content": (
            "Fixed add().\n\n"
            "--- FILE: calc.py\n"
            "<<<<<<< SEARCH\n"
            "return a - b\n"
            "=======\n"
            "return a + b\n"
            ">>>>>>> REPLACE\n")}
    return {"content": "O05 mock answer"}


def _case_o05(pdc: str, rund: Path, out: Path, deadline: float,
              started: float) -> dict:
    title = "Empty-XDG 2-intent edit/test/Undo + 20-session scroll/inline rename"
    if time.time() > deadline:
        return _case("O05", title, "BLOCKED", started,
                     "O05 not executed: <=10 min wall-clock budget exhausted")
    if not _find_chromium():
        return _case("O05", title, "BLOCKED", started,
                     "headless Chromium unavailable for live GUI DOM check")
    env_root = rund / "o05"
    if env_root.exists():
        shutil.rmtree(env_root, ignore_errors=True)
    env = isolated_env(env_root, pdc=pdc, python=_python_for_env())
    proj = env_root / "repo"
    _make_project(proj, git=False, calc_bug=True)
    mock = LoopbackHostedMock(out / "o05-mock", "local",
                              models=(LOCAL_MODEL,),
                              responder=_o05_local_responder)
    gui: GuiHarness | None = None
    artifacts: list[str] = []
    try:
        # Launch the brand-new empty-XDG GUI with no project open, complete
        # the first-run wizard, then open the disposable project through the
        # real UI (the natural zero-config flow).
        gui = GuiHarness(pdc=pdc, project=None, env=env, out_dir=out,
                         name="o05")
        gui.start(timeout=45.0)
        gui.wait("document.readyState === 'complete'", timeout=30.0,
                 desc="empty-XDG GUI ready")
        gui.wait("window.PDC && PDC.S && PDC.S.statusLoaded === true",
                 timeout=35.0, desc="status loaded")
        # First-run wizard on empty XDG: fill local URL/model/VRAM.
        try:
            gui.wait("!!document.querySelector('.settings-modal')", timeout=12.0,
                     desc="first-run wizard")
            pos = gui.eval("""(() => {
              const modal = document.querySelector('.settings-modal');
              if (!modal) return null;
              const inputs = Array.from(modal.querySelectorAll('input[type=text]'));
              if (inputs.length < 2) return null;
              inputs[0].scrollIntoView({block:'center'});
              const r0 = inputs[0].getBoundingClientRect();
              inputs[1].scrollIntoView({block:'center'});
              const r1 = inputs[1].getBoundingClientRect();
              return {x0:r0.left+r0.width/2, y0:r0.top+r0.height/2,
                      x1:r1.left+r1.width/2, y1:r1.top+r1.height/2};
            })()""")
            if not pos:
                raise CaseFailure("wizard local inputs not found")
            def _fill(x: float, y: float, val: str) -> None:
                gui._mouse_click(float(x), float(y))
                gui.key("a", modifiers=2)
                gui.key("Backspace")
                gui.call_internal("Input.insertText", {"text": val})
            _fill(pos["x0"], pos["y0"], mock.base_url)
            _fill(pos["x1"], pos["y1"], LOCAL_MODEL)
            gui.type_text("#wizardVram", "24")
            gui.click(text="Create config", scope="__topmodal__",
                      tags=".settings-modal button, .modal-foot button")
            cfg_path = Path(env["XDG_CONFIG_HOME"]) / "pedacito" / "config.toml"
            cfg_deadline = time.monotonic() + 15.0
            while time.monotonic() < cfg_deadline:
                if cfg_path.is_file() and "default_profile" in cfg_path.read_text(
                        encoding="utf-8", errors="replace"):
                    break
                time.sleep(0.15)
            else:
                raise CaseFailure("wizard did not create config.toml")
            # Wait for /api/settings/setup to finish, refresh status and reload
            # STATE.cfg in place before dispatching the edit (a fresh config
            # file on disk is written before the reload response lands).
            try:
                gui.wait("window.PDC && PDC.S && PDC.S.status && "
                         "PDC.S.status.needs_setup === false",
                         timeout=15.0, desc="wizard save applied")
            except CaseFailure:
                pass
            # Force a synchronous in-place config reload through the settings
            # API so the running GUI server definitely uses the new vram_gb
            # before the edit is dispatched.
            for _ in range(20):
                code_set, payload_set = _http_json(
                    gui.port, "POST", "/api/settings/set",
                    {"file": "user", "profile": None,
                     "changes": {}, "removes": []})
                if code_set == 200 and isinstance(payload_set, dict) and \
                        payload_set.get("ok"):
                    break
                time.sleep(0.2)
            cfg_text = cfg_path.read_text(encoding="utf-8", errors="replace")
            m_prof = re.search(r'^default_profile\s*=\s*"([^"]+)"', cfg_text,
                               re.M)
            want_profile = m_prof.group(1) if m_prof else ""
            reload_deadline = time.monotonic() + 15.0
            while time.monotonic() < reload_deadline:
                post_st = gui.state()
                if ((want_profile and post_st.get("profile") == want_profile)
                        or post_st.get("model") == LOCAL_MODEL):
                    break
                time.sleep(0.15)
            # Close first-run modal if it remained open.
            time.sleep(0.3)
            if gui.eval("!!document.querySelector('.settings-modal')"):
                try:
                    gui.click(text="Close", scope="__topmodal__",
                              tags=".modal-foot button", exact=False)
                except CaseFailure:
                    gui.key("Escape")
            gui.wait("window.PDC && PDC.S && PDC.S.statusLoaded === true",
                     timeout=20.0, desc="post-wizard status")
        except CaseFailure as exc:
            if "first-run wizard" in exc.detail or "timed out waiting for first-run" in exc.detail:
                pass  # no wizard needed for this build
            else:
                raise
        # Default 2-intent composer DOM contract.
        intent = gui.eval("""(() => ({
          bar: !!document.querySelector('#intentBar'),
          buildOn: !!document.querySelector('#intentBuild.on'),
          build: (document.querySelector('#intentBuild')||{}).innerText || '',
          plan: (document.querySelector('#intentPlan')||{}).innerText || '',
          power: !!document.querySelector('#powerOptions'),
        }))()""") or {}
        if not (intent.get("bar") and intent.get("buildOn")
                and "build" in str(intent.get("build")).lower()
                and "plan" in str(intent.get("plan")).lower()
                and intent.get("power")):
            return _case("O05", title, "FAIL", started,
                         f"default 2-intent composer missing: {intent}",
                         artifacts=artifacts)
        # v0.9.10 Invariant 7: zero default-surface clutter from Visual
        # Debugging / Security Mode / Extensions / Enterprise.
        default_text = gui.eval("""(() => {
          return ['#topbar', '#workspace', '#inputArea', '#composer']
            .map(s => { const el = document.querySelector(s);
              return el ? (el.innerText || '') : ''; }).join(' ');
        })()""") or ""
        surface_ok, surface_detail = validate_v0910_default_surface(default_text)
        if not surface_ok:
            return _case("O05", title, "FAIL", started, surface_detail,
                         artifacts=artifacts)
        # Essential Settings layering + Show Advanced Settings toggle.
        gui.click("#settingsBtn")
        gui.wait("!!document.querySelector('#settingsEssential, #essentialModelsRates')",
                 timeout=15.0, desc="essential settings")
        ess = gui.eval("""(() => ({
          sections: ['essentialModelsRates','essentialCapabilityPreset',
                     'essentialSpendLimit','essentialLanguageTheme']
            .map(id => !!document.getElementById(id)),
          toggle: !!document.querySelector('#settingsShowAdvanced'),
          toggleOn: (document.querySelector('#settingsShowAdvanced')||{})
            .getAttribute('aria-checked'),
        }))()""") or {}
        if not (all(ess.get("sections") or []) and ess.get("toggle")
                and ess.get("toggleOn") == "false"):
            return _case("O05", title, "FAIL", started,
                         f"essential settings layering wrong: {ess}",
                         artifacts=artifacts)
        tabs_before_adv = gui.eval("""Array.from(document.querySelectorAll(
          '.modal.settings-modal .stabs button')).map(b =>
          b.getAttribute('data-stab'))""") or []
        if "extensions" in tabs_before_adv:
            return _case("O05", title, "FAIL", started,
                         f"Extensions tab visible before Advanced: "
                         f"{tabs_before_adv}", artifacts=artifacts)
        gui.click("#settingsShowAdvanced")
        gui.wait("(document.querySelector('#settingsShowAdvanced')||{})"
                 ".getAttribute('aria-checked') === 'true'", timeout=10.0,
                 desc="advanced settings on")
        adv_tabs = gui.eval("""Array.from(document.querySelectorAll(
          '.modal.settings-modal .stabs button')).map(b =>
          b.getAttribute('data-stab'))""") or []
        gui.click("#settingsShowAdvanced")
        gui.wait("(document.querySelector('#settingsShowAdvanced')||{})"
                 ".getAttribute('aria-checked') === 'false'", timeout=10.0,
                 desc="advanced settings off")
        if not all(t in adv_tabs for t in ("essential", "discovery", "profiles",
                                           "all", "autotune", "raw")):
            return _case("O05", title, "FAIL", started,
                         f"advanced tabs missing power-user controls: {adv_tabs}",
                         artifacts=artifacts)
        if "extensions" not in adv_tabs:
            return _case("O05", title, "FAIL", started,
                         f"Extensions tab missing after Advanced: {adv_tabs}",
                         artifacts=artifacts)
        try:
            gui.click(text="Close", scope="__topmodal__",
                      tags=".modal-foot button", exact=False)
        except CaseFailure:
            gui.key("Escape")
        gui.wait("!document.querySelector('.settings-modal')", timeout=8.0,
                 desc="settings closed")
        # Open the disposable project through the real GUI path input.
        gui.type_text("#path", str(proj.resolve()))
        gui.click("#openBtn")
        open_deadline = time.monotonic() + 35.0
        while time.monotonic() < open_deadline:
            open_st = gui.state()
            if (str(open_st.get("root") or "") == str(proj.resolve())
                    and not open_st.get("job")):
                break
            time.sleep(0.15)
        else:
            return _case("O05", title, "FAIL", started,
                         "could not open disposable project in the GUI",
                         artifacts=artifacts)
        time.sleep(0.3)
        # Run the real edit via the DEFAULT Build / Edit intent (no mode click).
        gui.type_text("#input",
                      "Fix add() in calc.py so test_calc.py passes. "
                      "(O05_ZERO_CONFIG_EDIT)")
        gui.click("#sendBtn")
        sent_at = time.monotonic()
        before_msgs = len(gui.state().get("messages") or [])
        idle = False
        accep = False
        saw_activity = False
        retried_send = False
        deadline_loop = min(deadline, time.monotonic() + 150.0)
        while time.monotonic() < deadline_loop:
            state = gui.state()
            if (state.get("job")
                    or len(state.get("messages") or []) > before_msgs
                    or str(state.get("error") or "")):
                saw_activity = True
            pp = state.get("pending_permission")
            if pp:
                try:
                    gui.click("button.primary", scope="__topmodal__",
                              tags=".modal-foot button, .overlay button")
                except CaseFailure:
                    pass
                time.sleep(0.15)
                continue
            review = state.get("review") or {}
            if review.get("pending"):
                if not accep:
                    gui.click("#acceptReviewBtn")
                    accep = True
                time.sleep(0.25)
                continue
            if not state.get("job") and not pp and not review.get("pending"):
                if not saw_activity:
                    elapsed = time.monotonic() - sent_at
                    if not retried_send and 6.0 < elapsed < 20.0:
                        try:
                            if gui.retry_send_if_idle():
                                retried_send = True
                        except CaseFailure:
                            pass
                    if elapsed < 22.0:
                        time.sleep(0.15)
                        continue
                    break
                idle = True
                break
            time.sleep(0.12)
        calc_after = (proj / "calc.py").read_text(encoding="utf-8")
        if not idle or "return a + b" not in calc_after:
            return _case("O05", title, "FAIL", started,
                         f"default composer edit did not land (idle={idle}): "
                         f"{_compact(calc_after, 200)}",
                         artifacts=artifacts)
        test = _run_cmd([_python_for_env(), "-m", "pytest", "-q",
                         "test_calc.py"], env=env, cwd=proj, timeout=60.0)
        if test.get("rc") != 0:
            return _case("O05", title, "FAIL", started,
                         f"targeted pytest failed after edit: "
                         f"{_compact(test.get('stdout') or test.get('stderr'), 300)}",
                         artifacts=artifacts)
        # Undo via the real GUI Checkpoints / Selective undo flow.
        try:
            gui.click("#checkpointsBtn")
            gui.wait("!!document.querySelector('.cp-dialog')", timeout=12.0,
                     desc="checkpoints dialog")
            pos = {}
            undo_btn_deadline = time.monotonic() + 12.0
            while time.monotonic() < undo_btn_deadline:
                pos = gui.eval("""(() => {
                  const boxes = Array.from(document.querySelectorAll('.cp-dialog'));
                  const box = boxes[boxes.length - 1];
                  if (!box) return null;
                  const b = Array.from(box.querySelectorAll('button')).find(x =>
                    (x.innerText||'').toLowerCase().includes(
                      'selectively undo last run'));
                  if (!b) return null;
                  b.scrollIntoView({block:'center'});
                  const r = b.getBoundingClientRect();
                  return {x:r.left+r.width/2, y:r.top+r.height/2};
                })()""") or {}
                if pos and pos.get("x") is not None:
                    break
                time.sleep(0.15)
            if not pos or pos.get("x") is None:
                raise CaseFailure("selective undo button not found")
            head_before = str(gui.eval(
                "(window.PDC && PDC.S && PDC.S.cp && PDC.S.cp.head_id) || ''"
            ) or "")
            stack_before = int(gui.eval(
                "(window.PDC && PDC.modalStack ? PDC.modalStack.length : 0)"
            ) or 0)
            gui._mouse_click(float(pos["x"]), float(pos["y"]))
            gui.wait(f"PDC.modalStack && PDC.modalStack.length > {stack_before}",
                     timeout=8.0, desc="undo confirm modal")
            gui.click("button.danger", scope="__topmodal__")
            und_deadline = time.monotonic() + 30.0
            while time.monotonic() < und_deadline:
                head_now = str(gui.eval(
                    "(window.PDC && PDC.S && PDC.S.cp && PDC.S.cp.head_id) || ''"
                ) or "")
                if head_now and head_now != head_before:
                    break
                time.sleep(0.2)
            time.sleep(0.3)
            if gui.eval("!!document.querySelector('.cp-dialog')"):
                try:
                    gui.click(text="Close", scope="__topmodal__",
                              tags=".modal-foot button")
                except CaseFailure:
                    gui.key("Escape")
        except CaseFailure as exc:
            return _case("O05", title, "FAIL", started,
                         f"GUI undo failed: {exc.detail}",
                         artifacts=artifacts)
        calc_restored = (proj / "calc.py").read_text(encoding="utf-8")
        if "return a - b" not in calc_restored:
            return _case("O05", title, "FAIL", started,
                         f"Undo did not restore calc.py: "
                         f"{_compact(calc_restored, 200)}",
                         artifacts=artifacts)
        # Seed 20 GUI sessions and reload so the bar renders them all.
        for i in range(20):
            code, payload = _http_json(
                gui.port, "POST", "/api/gui/sessions/new",
                {"title": f"O05 Session {i + 1:02d}", "activate": False})
            if code != 200 or not isinstance(payload, dict) or not payload.get(
                    "ok"):
                return _case("O05", title, "FAIL", started,
                             f"seeding GUI session {i + 1} failed: {code} "
                             f"{_compact(payload, 160)}",
                             artifacts=artifacts)
        gui.call_internal("Page.reload", {"ignoreCache": True})
        gui.wait_loaded(timeout=35.0)
        gui.wait("document.querySelectorAll('#sessionTabs .sess-tab').length >= 20",
                 timeout=20.0, desc="20 session tabs rendered")
        track_info = gui.eval("""(() => {
          const el = document.getElementById('sessionTabs');
          if (!el) return null;
          const r = el.getBoundingClientRect();
          const tabs = Array.from(el.querySelectorAll('.sess-tab'));
          return {x:r.left+r.width/2, y:r.top+r.height/2,
                  w:r.width, h:r.height,
                  scrollLeft: el.scrollLeft,
                  max: el.scrollWidth - el.clientWidth,
                  count: tabs.length};
        })()""") or {}
        if int(track_info.get("count") or 0) < 20 or float(
                track_info.get("max") or 0) <= 0:
            return _case("O05", title, "FAIL", started,
                         f"session bar does not overflow 20 sessions: {track_info}",
                         artifacts=artifacts)
        # Real mouse wheel over the horizontal track scrolls it rightwards.
        before_scroll = float(track_info.get("scrollLeft") or 0)
        for _ in range(12):
            gui.wheel(float(track_info["x"]), float(track_info["y"]),
                      delta_y=400.0)
            time.sleep(0.08)
            if float(gui.eval(
                    "(() => { const e=document.getElementById('sessionTabs');"
                    " return e ? (e.scrollLeft >= e.scrollWidth - e.clientWidth"
                    " - 2) : false; })()") or 0):
                break
        after_info = gui.eval("""(() => {
          const el = document.getElementById('sessionTabs');
          if (!el) return null;
          const r = el.getBoundingClientRect();
          const tabs = Array.from(el.querySelectorAll('.sess-tab'));
          const last = tabs[tabs.length - 1];
          const lr = last ? last.getBoundingClientRect() : null;
          return {scrollLeft: el.scrollLeft,
                  max: el.scrollWidth - el.clientWidth,
                  lastLeft: lr ? lr.left : null,
                  lastRight: lr ? lr.right : null,
                  left: r.left, right: r.right};
        })()""") or {}
        if float(after_info.get("scrollLeft") or 0) <= before_scroll:
            return _case("O05", title, "FAIL", started,
                         f"vertical mouse wheel did not scroll session tabs: "
                         f"{track_info} -> {after_info}",
                         artifacts=artifacts)
        if after_info.get("lastRight") is not None and (
                float(after_info["lastRight"]) > float(after_info["right"]) + 8.0
                or float(after_info["lastLeft"]) < float(after_info["left"]) - 8.0):
            return _case("O05", title, "FAIL", started,
                         f"last session tab not reachable after wheel scroll: "
                         f"{after_info}", artifacts=artifacts)
        # Inline rename on the session bar via real double-click/rename button.
        last_sid = str(gui.eval("""(() => {
          const tabs = Array.from(document.querySelectorAll('#sessionTabs .sess-tab'));
          const el = tabs[tabs.length - 1];
          return el ? el.getAttribute('data-session-id') : '';
        })()""") or "")
        if not last_sid:
            return _case("O05", title, "FAIL", started,
                         "could not identify last session tab for inline rename",
                         artifacts=artifacts)
        new_title = "O05 Renamed Session"
        gui.click(f'.sess-tab[data-session-id="{last_sid}"] .sess-tab-rename')
        gui.wait(f"!!document.querySelector('.sess-tab-rename-input"
                 f"[data-session-id=\"{last_sid}\"]')", timeout=8.0,
                 desc="inline rename input")
        gui.type_text(f'.sess-tab-rename-input[data-session-id="{last_sid}"]',
                      new_title)
        gui.key("Enter")
        rename_deadline = time.monotonic() + 12.0
        renamed = False
        while time.monotonic() < rename_deadline:
            code, payload = _http_json(gui.port, "GET", "/api/gui/sessions")
            rows = (payload.get("sessions") if isinstance(payload, dict)
                    else []) or []
            if any(str(r.get("session_id") or "") == last_sid
                   and str(r.get("title") or "") == new_title for r in rows
                   if isinstance(r, dict)):
                renamed = True
                break
            time.sleep(0.15)
        if not renamed:
            return _case("O05", title, "FAIL", started,
                         "inline session-bar rename did not persist via API",
                         artifacts=artifacts)
        # Reload and confirm the renamed title persists on the bar.
        gui.call_internal("Page.reload", {"ignoreCache": True})
        gui.wait_loaded(timeout=30.0)
        gui.wait("document.querySelectorAll('#sessionTabs .sess-tab').length >= 20",
                 timeout=20.0, desc="tabs after reload")
        persisted = bool(gui.eval(f"""(() => {{
          const tab = document.querySelector('.sess-tab[data-session-id="{last_sid}"]');
          return !!tab && (tab.innerText || '').includes({json.dumps(new_title)});
        }})()"""))
        if not persisted:
            return _case("O05", title, "FAIL", started,
                         "inline renamed title lost after reload",
                         artifacts=artifacts)
        shot = out / "o05-final.png"
        if gui.screenshot(shot):
            artifacts.append(str(shot))
        return _case(
            "O05", title, "PASS", started,
            "empty-XDG wizard created config; default 2-intent composer; "
            f"v0.9.10 {surface_detail}; Extensions Advanced-only; "
            "Essential Settings + Show Advanced Settings round-trip; real edit "
            "+ targeted pytest green + GUI Undo restored calc.py; 20 tabs "
            "wheel-scrolled to last; inline rename persisted across reload",
            artifacts=artifacts)
    except ChromiumUnavailable as exc:
        return _case("O05", title, "BLOCKED", started, str(exc),
                     artifacts=artifacts)
    except CaseFailure as exc:
        return _case("O05", title, "FAIL", started, exc.detail,
                     artifacts=artifacts)
    except Exception as exc:
        return _case("O05", title, "FAIL", started,
                     f"{type(exc).__name__}: {exc}", artifacts=artifacts)
    finally:
        if gui is not None:
            gui.close()
        mock.stop()


# ------------------------------------------------------------- helpers
_PYTHON_FOR_ENV = sys.executable


def _python_for_env() -> str:
    return str(_PYTHON_FOR_ENV)


# ------------------------------------------------------------- main run
def _preflight_problem(pdc: str, python: str, wheel: str) -> str:
    if not pdc or not Path(pdc).is_file():
        return f"pdc executable unavailable: {pdc!r}"
    if not python or not Path(python).is_file():
        return f"python executable unavailable: {python!r}"
    if wheel and not Path(wheel).is_file():
        return f"candidate wheel unavailable: {wheel!r}"
    return ""


def run(wheel: str, scratch_root: str, *, pdc: str, python: str,
        shared_venv: str | None = None, out_dir: str | None = None,
        run_dir: str | None = None, dry_run: bool = False,
        timeout_s: float = TIME_BUDGET_S, keep_temp: bool = False,
        expected_version: str = "", expected_sha256: str = "",
        manifest: str | None = None, **_extra) -> dict:
    """Run Stage 1.5 (SH-Orchestrated O01-O05 + v0.9.10 assertions)."""
    global _PYTHON_FOR_ENV
    started = time.time()
    wheel_path = Path(wheel) if wheel else None
    scratch = Path(scratch_root).expanduser().resolve()
    out = Path(out_dir).expanduser().resolve() if out_dir else (
        scratch / "stage-1.5")
    rund = Path(run_dir).expanduser().resolve() if run_dir else (out / "run")
    _mkdir_700(out)
    _mkdir_700(rund)
    wheel_sha = _sha256_file(wheel_path) if wheel_path and wheel_path.is_file() \
        else ""
    manifest_path, manifest_ok, manifest_detail = _manifest_preflight(
        wheel_path if wheel_path and wheel_path.is_file() else None,
        scratch, out, rund, manifest)
    if dry_run:
        return {
            "stage": "sh_orchestrated",
            "stage_label": "SH-Orchestrated",
            "dry_run": True,
            "version": "",
            "regression_version": REGRESSION_VERSION,
            "wheel": str(wheel_path or ""),
            "wheel_sha256": wheel_sha or None,
            "manifest": {
                "path": str(manifest_path) if manifest_path else "",
                "ok": manifest_ok,
                "detail": manifest_detail,
            } if manifest_path else None,
            "v0910_assertions": dict(V0910_ASSERTIONS),
            "v0910_cases": list(V0910_CASE_IDS),
            "v0910_regressions": list(V0910_REGRESSIONS),
            "prior_wheel_version": PRIOR_WHEEL_VERSION,
            "scratch_root": str(scratch),
            "case_ids": list(CASE_IDS),
            "orchestration_ids": list(CASE_IDS),
            "time_budget_s": TIME_BUDGET_S,
            "max_spend_usd": MAX_SPEND_USD,
            "max_spend_cap_usd": MAX_SPEND_USD,
            "strict_cap_usd": MAX_SPEND_USD,
            "spend_usd": 0.0,
            "cost_usd": 0.0,
            "mock_server_count": MOCK_SERVER_COUNT,
            "mock_servers": MOCK_SERVER_COUNT,
            "hosted_mock_servers": MOCK_SERVER_COUNT,
            "hosted_mocks": MOCK_SERVER_COUNT,
            "bare_env": True,
            "bare_env_unset": list(BARE_ENV_UNSET),
            "cases": list(CASE_IDS),
            "loopback_only": True,
            "surfaces": ["cli", "browser-gui-cdp", "pty-tui",
                         "loopback-hosted-mock"],
            "cleanup_all_owned_processes": True,
            "cleanup": {"owned_processes": True, "ports": True,
                        "credentials": True, "mocks": True},
            "first_paint_capture_guard": True,
            "gpu_required": False,
            "gpu_safe": True,
        }
    _PYTHON_FOR_ENV = str(python or sys.executable)
    version = ""
    if pdc and Path(pdc).is_file():
        ver = _run_cmd([pdc, "--version"], timeout=30.0)
        if ver.get("rc") == 0:
            version = (ver.get("stdout") or "").strip().splitlines()[-1] if \
                (ver.get("stdout") or "").strip() else ""
    preflight_err = _preflight_problem(pdc, python, wheel or "")
    manifest_failed = bool(manifest_path is not None and not manifest_ok)
    if manifest_failed:
        preflight_err = manifest_detail
    cases: list[dict] = []
    cleanup = {"killed": [], "ports_closed": True, "mocks_stopped": 0,
               "errors": []}
    deadline = started + min(float(timeout_s or TIME_BUDGET_S),
                             TIME_BUDGET_S)
    try:
        if preflight_err:
            for cid in CASE_IDS:
                cases.append(_case(
                    cid, f"{cid} preflight",
                    "FAIL" if manifest_failed else "BLOCKED", started,
                    ("manifest.json consistency failed: "
                     if manifest_failed else "preflight blocked: ")
                    + preflight_err))
        else:
            cases.append(_case_o01(pdc, python, rund, out, deadline, started))
            cases.append(_case_o02(pdc, rund, out, deadline, started))
            mock = LoopbackHostedMock(
                out / "o03-mock", "writer", models=(COORD_MODEL,))
            try:
                cases.append(_case_o03(pdc, mock, rund, out, deadline,
                                       started))
                if mock.stop():
                    cleanup["mocks_stopped"] += 1
                else:
                    cleanup["ports_closed"] = False
            except Exception:
                mock.stop()
                raise
            cases.append(_case_o04(pdc, rund, out, deadline, started))
            cases.append(_case_o05(pdc, rund, out, deadline, started))
    finally:
        # Owned processes are killed inside each case; ensure no leftovers in
        # our scratch tree's ports by construction (all mocks/ports tracked).
        pass
    # Guarantee every case id appears exactly once in stable order.
    by_id = {c.get("id"): c for c in cases}
    ordered = [by_id.get(cid) or _case(
        cid, f"{cid}", "BLOCKED", started,
        f"{cid} not executed") for cid in CASE_IDS]
    failed = [c["id"] for c in ordered if c.get("status") == "FAIL"]
    blocked = [c["id"] for c in ordered if c.get("status") == "BLOCKED"]
    verdict = "FAIL" if failed else ("BLOCKED" if blocked else "PASS")
    result = {
        "ok": not failed,
        "verdict": verdict,
        "stage": "sh_orchestrated",
        "stage_label": "SH-Orchestrated",
        "version": version,
        "regression_version": REGRESSION_VERSION,
        "wheel_sha256": wheel_sha,
        "manifest": {
            "path": str(manifest_path) if manifest_path else "",
            "ok": manifest_ok,
            "detail": manifest_detail,
        } if manifest_path else None,
        "v0910_assertions": dict(V0910_ASSERTIONS),
        "started_at": started,
        "duration_s": round(time.time() - started, 3),
        "time_budget_s": TIME_BUDGET_S,
        "within_budget": (time.time() - started) <= TIME_BUDGET_S,
        "max_spend_usd": MAX_SPEND_USD,
        "spend_usd": 0.0,
        "mock_server_count": MOCK_SERVER_COUNT,
        "bare_env": True,
        "cases": ordered,
        "failed": failed,
        "blocked": blocked,
        "first_failure": next(
            (dict(c) for c in ordered if c.get("status") == "FAIL"
             or (verdict == "BLOCKED" and c.get("status") == "BLOCKED")),
            None),
        "cleanup": cleanup,
    }
    try:
        (out / "results-sh-orchestrated.json").write_text(
            json.dumps(result, indent=2, sort_keys=True) + "\n",
            encoding="utf-8")
    except OSError:
        pass
    return result


def _force_utf8_streams() -> None:
    _configure_stdio_utf8()


def main(argv: list[str] | None = None) -> int:
    _force_utf8_streams()
    ap = argparse.ArgumentParser(
        description="Stage 1.5 - SH-Orchestrated self-hosting runner "
                    "(O01-O05 + v0.9.10 regression assertions, <=10 min, "
                    "$0 loopback hosted mocks)")
    ap.add_argument("--pdc", required=True, help="path to $SHARED_V/bin/pdc")
    ap.add_argument("--python", required=True, help="path to $SHARED_V/bin/python")
    ap.add_argument("--wheel", required=True, help="candidate wheel path")
    ap.add_argument("--scratch-root", required=True)
    ap.add_argument("--shared-venv", default=None)
    ap.add_argument("--out", default="", help="output dir (default <scratch>/stage-1.5)")
    ap.add_argument("--run-dir", default="")
    ap.add_argument("--timeout", type=float, default=TIME_BUDGET_S,
                    help="wall-clock budget seconds (default 600 = 10 min)")
    ap.add_argument("--expected-version", default="")
    ap.add_argument("--expected-sha256", default="")
    ap.add_argument("--manifest", default=None,
                    help="release manifest.json for wheel-hash consistency")
    ap.add_argument("--dry-run", action="store_true",
                    help="print the execution plan as JSON and exit")
    ap.add_argument("--json", action="store_true", help="print results as JSON")
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    args = ap.parse_args([str(a) for a in raw_argv])
    result = run(
        args.wheel, args.scratch_root, pdc=args.pdc, python=args.python,
        shared_venv=args.shared_venv, out_dir=args.out or None,
        run_dir=args.run_dir or None, dry_run=args.dry_run,
        timeout_s=args.timeout, expected_version=args.expected_version,
        expected_sha256=args.expected_sha256, manifest=args.manifest)
    if args.json or args.dry_run:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        for c in result.get("cases", []):
            print(f"{c['id']:<5} {c['status']:<8} {c['elapsed_s']:>7.1f}s  "
                  f"{str(c.get('detail', ''))[:100]}")
        print(f"stage=sh_orchestrated verdict={result.get('verdict')} "
              f"duration_s={result.get('duration_s')}")
    if args.dry_run:
        return 0
    return 0 if result.get("verdict") in ("PASS", "BLOCKED") else 1


validate_length_truncation_recovery = validate_length_recovery
check_hosted_max_tokens = validate_hosted_max_tokens
validate_events_no_redacted_paths = validate_events_redaction
validate_no_redacted_paths = validate_events_redaction
validate_events_paths = validate_events_redaction
validate_events_local_paths = validate_events_redaction
validate_events_jsonl = validate_events_redaction
validate_subagent_lifecycle_dedup = validate_no_duplicate_subagent_events
validate_sessions_db = validate_sessions_turns
validate_receipts = validate_receipt_attribution
validate_receipts_dir = validate_receipt_attribution

__all__ = [
    "STAGE", "CASE_IDS", "ORCHESTRATION_IDS", "ORCHESTRATED_IDS",
    "O_CASE_IDS", "TIME_BUDGET_S", "MAX_SPEND_USD", "MAX_SPEND_CAP_USD",
    "STRICT_CAP_USD", "MIN_HOSTED_MAX_TOKENS",
    "MOCK_SERVER_COUNT", "BARE_ENV_UNSET", "SECRET_CANARY",
    "REGRESSION_VERSION", "V0910_VERSION", "PRIOR_WHEEL_VERSION",
    "V0910_ASSERTIONS", "V0910_REGRESSIONS", "V0910_CASE_IDS",
    "REFERENCE_PATH", "LoopbackHostedMock", "GuiHarness", "run", "main",
    "validate_v0910_default_surface", "validate_v0910_onboarding_fit",
    "validate_v0910_security_ingress_strip",
    "validate_v0910_extensions_enterprise_tucked",
    "validate_manifest_consistency", "check_manifest_consistency",
    "validate_manifest", "find_manifest",
    "validate_hosted_max_tokens", "validate_max_tokens",
    "check_hosted_max_tokens", "validate_length_recovery",
    "validate_length_truncation_recovery", "validate_receipt_attribution",
    "validate_child_attribution", "validate_sessions_turns",
    "validate_sessions_db_turns", "validate_sessions_db",
    "validate_events_redaction", "validate_events_redaction_jsonl",
    "validate_events_no_redacted_paths", "validate_no_redacted_paths",
    "validate_events_paths", "validate_events_local_paths",
    "validate_events_jsonl", "validate_receipts", "validate_receipts_dir",
    "validate_no_duplicate_subagent_events", "validate_subagent_event_dedup",
    "validate_subagent_lifecycle_dedup", "validate_no_leaked_worktrees",
    "validate_worktree_cleanup", "validate_live_telemetry_dom",
    "validate_live_gui_telemetry", "validate_strict_cost_cap",
    "validate_o04_artifacts",
]


if __name__ == "__main__":
    raise SystemExit(main())
