"""Guided first-run setup wizard (`pdc setup`): hardware/runtime probing,
offline model recommendations, consent-gated model pull/serve, config writing,
auto-calibration, and optional smoke verification.

Pure Python 3.11+ stdlib plus existing Pedacito modules. Zero Node.js, no
cloud dependency, no network call at import time.
"""

from __future__ import annotations

import getpass
import hashlib
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, fields as dataclass_fields
from pathlib import Path

from . import config, config_editor, discovery, fileio, i18n, modelcard, profiler, servers
from .llm import LLMClient, LLMError, one_shot_completion

__all__ = [
    "HardwareProbe",
    "ModelRecommendation",
    "detect_installed_models",
    "format_setup_report",
    "installation_guidance",
    "manual_setup_path",
    "model_fit_info",
    "pick_fit_model",
    "probe_hardware",
    "recommend_configuration",
    "recommend_models",
    "router_cache_status",
    "run_disposable_practice",
    "run_setup",
]


@dataclass(frozen=True)
class HardwareProbe:
    os_name: str
    arch: str
    ram_gb: float
    vram_gb: float | None
    vram_source: str
    disk_free_gb: float
    runtimes: tuple[str, ...]
    running_servers: tuple[dict, ...]


@dataclass(frozen=True)
class ModelRecommendation:
    tier: str
    model_id: str
    runtime: str
    quant: str
    context_tokens: int
    license: str
    expected_tok_s: str
    min_vram_gb: float
    min_ram_gb: float
    reason: str


_RUNTIME_BINARIES: tuple[tuple[str, str], ...] = (
    ("ollama", "ollama"),
    ("llama-server", "llama.cpp"),
    ("lemonade-server", "lemonade"),
    ("lms", "lmstudio"),
)

_RUNTIME_ALIASES: dict[str, str] = {
    "ollama": "ollama",
    "lemonade": "lemonade",
    "lemonade-server": "lemonade",
    "lemond": "lemonade",
    "llama.cpp": "llama.cpp",
    "llamacpp": "llama.cpp",
    "llama-cpp": "llama.cpp",
    "llama-server": "llama.cpp",
    "llama_cpp": "llama.cpp",
    "lmstudio": "lmstudio",
    "lm-studio": "lmstudio",
    "lm studio": "lmstudio",
    "lms": "lmstudio",
}

_RUNTIME_DEFAULT_URLS: dict[str, str] = {
    "ollama": "http://127.0.0.1:11434/v1",
    "lemonade": "http://127.0.0.1:8000/api/v1",
    "llama.cpp": "http://127.0.0.1:8080/v1",
    "lmstudio": "http://127.0.0.1:1234/v1",
}

_RUNTIME_PROVIDERS: dict[str, str] = {
    "ollama": "ollama",
    "lemonade": "lemonade",
    "llama.cpp": "llama-server",
    "lmstudio": "lmstudio",
}

# Offline deterministic model recommendations for tiny/small/medium coding tiers.
_TIER_SPECS: tuple[dict, ...] = (
    {
        "tier": "tiny",
        "quant": "Q4_K_M",
        "context_tokens": 8192,
        "license": "Apache-2.0",
        "min_vram_gb": 2.5,
        "min_ram_gb": 4.0,
        "download_mb": 2100,
        "disk_mb": 3500,
        "runtime_download_mb": 1200,
        "runtime_disk_mb": 2000,
        "gpu_tok_s": "45-90 tok/s",
        "cpu_tok_s": "10-25 tok/s (CPU/unknown VRAM)",
        "models": {
            "ollama": "qwen2.5-coder:3b",
            "lemonade": "Qwen2.5-Coder-3B-Instruct-GGUF",
            "llama.cpp": "Qwen/Qwen2.5-Coder-3B-Instruct-GGUF:Q4_K_M",
            "lmstudio": "qwen2.5-coder-3b-instruct",
        },
    },
    {
        "tier": "small",
        "quant": "Q4_K_M",
        "context_tokens": 16384,
        "license": "Apache-2.0",
        "min_vram_gb": 6.0,
        "min_ram_gb": 12.0,
        "download_mb": 4700,
        "disk_mb": 6400,
        "runtime_download_mb": 1200,
        "runtime_disk_mb": 2000,
        "gpu_tok_s": "25-60 tok/s",
        "cpu_tok_s": "5-15 tok/s (CPU/unknown VRAM)",
        "models": {
            "ollama": "qwen2.5-coder:7b",
            "lemonade": "Qwen2.5-Coder-7B-Instruct-GGUF",
            "llama.cpp": "Qwen/Qwen2.5-Coder-7B-Instruct-GGUF:Q4_K_M",
            "lmstudio": "qwen2.5-coder-7b-instruct",
        },
    },
    {
        "tier": "medium",
        "quant": "Q4_K_M",
        "context_tokens": 32768,
        "license": "Apache-2.0",
        "min_vram_gb": 10.0,
        "min_ram_gb": 24.0,
        "download_mb": 9000,
        "disk_mb": 11500,
        "runtime_download_mb": 1200,
        "runtime_disk_mb": 2000,
        "gpu_tok_s": "15-35 tok/s",
        "cpu_tok_s": "2-8 tok/s (CPU/unknown VRAM)",
        "models": {
            "ollama": "qwen2.5-coder:14b",
            "lemonade": "Qwen2.5-Coder-14B-Instruct-GGUF",
            "llama.cpp": "Qwen/Qwen2.5-Coder-14B-Instruct-GGUF:Q4_K_M",
            "lmstudio": "qwen2.5-coder-14b-instruct",
        },
    },
    {
        # 15b-39b band: 27B dense / 30B MoE. The VRAM/RAM fit uses the MoE
        # TOTAL weights (30B -> ~18 GB Q4), never the 3B active experts.
        "tier": "large",
        "band": "15b-39b",
        "quant": "Q4_K_M",
        "context_tokens": 32768,
        "license": "Apache-2.0",
        "min_vram_gb": 18.0,
        "min_ram_gb": 32.0,
        "download_mb": 18000,
        "disk_mb": 22000,
        "runtime_download_mb": 1200,
        "runtime_disk_mb": 2000,
        "gpu_tok_s": "8-20 tok/s",
        "cpu_tok_s": "1-4 tok/s (CPU/unknown VRAM)",
        "total_params_b": 30.0,
        "active_params_b": 3.0,
        "is_moe": True,
        "models": {
            "ollama": "qwen3:30b-a3b",
            "lemonade": "Qwen3-30B-A3B-Instruct-GGUF",
            "llama.cpp": "Qwen/Qwen3-30B-A3B-Instruct-GGUF:Q4_K_M",
            "lmstudio": "qwen3-30b-a3b-instruct",
        },
    },
    {
        # 40b+ band: 40B/72B multi-GPU / high-RAM rigs.
        "tier": "large",
        "band": "40b+",
        "quant": "Q4_K_M",
        "context_tokens": 32768,
        "license": "Apache-2.0",
        "min_vram_gb": 24.0,
        "min_ram_gb": 48.0,
        "download_mb": 43000,
        "disk_mb": 50000,
        "runtime_download_mb": 1200,
        "runtime_disk_mb": 2000,
        "gpu_tok_s": "4-12 tok/s (multi-GPU)",
        "cpu_tok_s": "1-3 tok/s (CPU/unknown VRAM)",
        "total_params_b": 72.0,
        "active_params_b": 0.0,
        "is_moe": False,
        "models": {
            "ollama": "qwen2.5:72b",
            "lemonade": "Qwen2.5-72B-Instruct-GGUF",
            "llama.cpp": "Qwen/Qwen2.5-72B-Instruct-GGUF:Q4_K_M",
            "lmstudio": "qwen2.5-72b-instruct",
        },
    },
)


# Bounded per-stage timing budgets for setup.  A stage's reported timing is
# clamped to its budget (the unclamped elapsed value stays in
# ``stage_timings[stage]["seconds"]``), and an explicit ``run_setup(
# max_seconds=...)`` budget stops setup cleanly between stages with a
# structured setup failure instead of an external timeout kill.
SETUP_STAGE_BUDGETS: dict[str, float] = {
    "validate_runtime": 1.0,
    "bundle_verify": 15.0,
    "hardware_probe": 10.0,
    "recommend_models": 2.0,
    "select": 5.0,
    "plan": 5.0,
    "pull": 300.0,
    "serve": 60.0,
    "config_write": 5.0,
    "calibration": 120.0,
    "practice": 120.0,
    "router": 2.0,
}
DEFAULT_SETUP_STAGE_BUDGET = 300.0

# WP-C: setup calibration is a bounded first-use pass, not the full explicit
# calibration suite. Its budget is derived from the overall setup deadline
# after warmup and leaves room for the smoke task, retry headroom and teardown;
# the standalone cap keeps setup inside the frozen 120s setup deadline even
# when run without an explicit max_seconds.
SETUP_FIRST_USE_CALIBRATION_BUDGET = 75.0
SETUP_CALIBRATION_DEADLINE_RESERVE = 5.0
SETUP_SMOKE_RESERVE_SECONDS = 15.0


class _SetupBudgetExceeded(Exception):
    """Internal signal: the whole-setup monotonic budget was exhausted."""

    def __init__(self, stage: str):
        super().__init__(stage)
        self.stage = str(stage or "")


class _SetupTimer:
    """Record bounded monotonic timings for each setup stage."""

    def __init__(self, max_seconds: float | None = None):
        self.max_seconds = (float(max_seconds)
                            if max_seconds is not None else None)
        self._start = time.monotonic()
        self._stages: dict[str, dict] = {}
        self._order: list[str] = []

    def elapsed(self) -> float:
        return max(0.0, time.monotonic() - self._start)

    def remaining(self) -> float | None:
        if self.max_seconds is None:
            return None
        return self.max_seconds - self.elapsed()

    def deadline(self) -> float | None:
        """Absolute monotonic deadline for the whole setup, or None."""
        if self.max_seconds is None:
            return None
        return self._start + self.max_seconds

    def _check_budget(self, stage: str) -> None:
        remaining = self.remaining()
        if remaining is not None and remaining <= 0:
            raise _SetupBudgetExceeded(stage)

    def record(self, stage: str, elapsed: float, *, status: str = "ok",
               budget: float | None = None) -> None:
        name = str(stage or "setup")
        raw_budget = budget
        if raw_budget is None:
            raw_budget = SETUP_STAGE_BUDGETS.get(
                name, DEFAULT_SETUP_STAGE_BUDGET)
        try:
            bound = max(0.0, float(raw_budget))
        except (TypeError, ValueError):
            bound = DEFAULT_SETUP_STAGE_BUDGET
        if self.max_seconds is not None:
            bound = min(bound, max(0.0, self.max_seconds))
        secs = max(0.0, float(elapsed or 0.0))
        bounded = min(secs, bound)
        previous = self._stages.get(name)
        if previous is None:
            self._order.append(name)
            total_secs = secs
            total_bounded = bounded
            prev_status = status
        else:
            total_secs = previous["seconds"] + secs
            total_bounded = min(bound, previous["bounded_seconds"] + bounded)
            prev_status = status if status != "ok" else previous["status"]
        self._stages[name] = {
            "seconds": round(total_secs, 6),
            "bounded_seconds": round(total_bounded, 6),
            "budget_seconds": round(bound, 6),
            "within_budget": total_secs <= bound + 1e-9,
            "status": str(prev_status or "ok"),
        }

    def run(self, stage: str, fn, *args, budget: float | None = None,
            **kwargs):
        self._check_budget(stage)
        started = time.monotonic()
        status = "ok"
        try:
            return fn(*args, **kwargs)
        except _SetupBudgetExceeded:
            status = "timeout"
            raise
        except BaseException:
            status = "error"
            raise
        finally:
            self.record(stage, time.monotonic() - started, status=status,
                        budget=budget)

    def mark(self, stage: str, started: float, *, status: str = "ok",
             budget: float | None = None) -> None:
        self.record(stage, time.monotonic() - started, status=status,
                    budget=budget)

    def snapshot(self) -> dict:
        total = self.elapsed()
        if self.max_seconds is not None:
            total_bounded = min(total, max(0.0, self.max_seconds))
        else:
            total_bounded = total
        return {
            "total_seconds": round(total_bounded, 6),
            "elapsed_seconds": round(total, 6),
            "max_seconds": self.max_seconds,
            "bounded": self.max_seconds is not None,
            "stages": {name: dict(self._stages[name])
                       for name in self._order},
            "last_stage": self._order[-1] if self._order else "",
        }


def _attach_setup_timings(result: dict, timer: _SetupTimer) -> dict:
    """Attach bounded stage timings and setup/edit failure classification."""
    out = dict(result or {})
    snap = timer.snapshot()
    timings = {"total": snap["total_seconds"]}
    for name, info in snap["stages"].items():
        timings[name] = info["bounded_seconds"]
    practice = out.get("practice") if isinstance(out.get("practice"), dict) \
        else {}
    coding = 0.0
    if isinstance(practice.get("timings"), dict):
        try:
            coding = float(practice["timings"].get("coding") or 0.0)
        except (TypeError, ValueError):
            coding = 0.0
    timings.setdefault("download", timings.get("pull", 0.0))
    timings.setdefault("loading", timings.get("serve", 0.0))
    timings.setdefault("calibration", timings.get("calibration", 0.0))
    timings["coding"] = round(coding, 6)
    out["timings"] = timings
    out["duration_breakdown"] = {
        "download": timings["download"],
        "loading": timings["loading"],
        "calibration": timings["calibration"],
        "coding": timings["coding"],
        "total": timings["total"],
    }
    out["stage_timings"] = snap
    out["total_seconds"] = snap["total_seconds"]
    if out.get("ok"):
        out.setdefault("failure_kind", "")
        out.setdefault("failed_stage", "")
        if not out.get("status"):
            out["status"] = "dry_run" if out.get("dry_run") else "ok"
    else:
        kind = str(out.get("failure_kind") or "setup")
        out["failure_kind"] = kind
        stage = str(out.get("failed_stage") or snap.get("last_stage")
                    or "setup")
        out["failed_stage"] = stage
        if not out.get("status"):
            out["status"] = ("refused" if out.get("refused")
                             else "declined" if out.get("declined")
                             else "failed")
        out.setdefault("failure", {
            "kind": kind,
            "stage": stage,
            "error": str(out.get("error") or ""),
        })
    return out


def _normalize_runtime(name: str) -> str:
    raw = str(name or "").strip().lower()
    if not raw:
        return ""
    return _RUNTIME_ALIASES.get(raw, "")


def _runtime_for_label(label: str) -> str:
    low = str(label or "").strip().lower()
    if low in _RUNTIME_ALIASES:
        return _RUNTIME_ALIASES[low]
    if "ollama" in low:
        return "ollama"
    if "lemonade" in low or "lemond" in low:
        return "lemonade"
    if "llama" in low:
        return "llama.cpp"
    if "lm studio" in low or "lmstudio" in low:
        return "lmstudio"
    return low or "openai-compatible"


def _disk_free_gb() -> float:
    candidates = []
    try:
        cfg_parent = Path(config.USER_CONFIG).parent
        candidates.append(cfg_parent if cfg_parent.exists() else cfg_parent.parent)
    except Exception:
        pass
    candidates.extend([Path.home(), Path.cwd()])
    for path in candidates:
        try:
            if path and path.exists():
                usage = shutil.disk_usage(path)
                return round(float(usage.free) / (1024 ** 3), 2)
        except OSError:
            continue
    return 0.0


def probe_hardware(*, discover: bool = True, lan_consent: bool = False,
                   lan_hosts=(), lan_urls=(), urls=(),
                   profile_urls=(), auth=None) -> HardwareProbe:
    """Probe OS, CPU arch, RAM, VRAM (never 0 when unknown), disk, runtimes,
    and optionally running local model servers.

    ``lan_consent=True`` explicitly allows probing private-LAN candidates;
    without it LAN URLs/hosts are skipped rather than contacted. Existing
    profile URLs stay probeable because they are explicit configuration."""
    try:
        snap = profiler.snapshot()
    except Exception:
        snap = {}
    _LAST_HARDWARE_DETAILS.clear()
    try:
        ram_info = snap.get("ram") if isinstance(snap, dict) else {}
        ram_avail = None
        if isinstance(ram_info, dict):
            ram_avail = ram_info.get("available_gb")
        if ram_avail is None and isinstance(snap, dict):
            ram_avail = snap.get("ram_available_gb")
        if ram_avail is not None:
            _LAST_HARDWARE_DETAILS["ram_available_gb"] = round(
                max(0.0, float(ram_avail)), 2)
        vram_info = snap.get("vram") if isinstance(snap, dict) else {}
        if isinstance(vram_info, dict) and vram_info.get("free_gb") is not None:
            _LAST_HARDWARE_DETAILS["vram_free_gb"] = round(
                max(0.0, float(vram_info.get("free_gb") or 0.0)), 2)
    except (TypeError, ValueError):
        pass

    os_name = str(
        snap.get("platform")
        or (platform.system().lower() if platform.system() else "")
        or sys.platform
    )
    arch = str(platform.machine() or "unknown")

    ram_raw = snap.get("ram_total_gb")
    if ram_raw is None:
        ram_raw = (snap.get("ram") or {}).get("total_gb")
    try:
        ram_gb = round(max(0.0, float(ram_raw or 0.0)), 2)
    except (TypeError, ValueError):
        ram_gb = 0.0

    vram_raw = snap.get("vram_total_gb")
    if vram_raw is None:
        vram_raw = (snap.get("vram") or {}).get("total_gb")
    vram_src_raw = str(
        (snap.get("sources") or {}).get("vram_total_gb") or ""
    ).strip()
    try:
        vram_val = float(vram_raw) if vram_raw is not None else 0.0
    except (TypeError, ValueError):
        vram_val = 0.0

    if vram_val > 0 and vram_src_raw:
        vram_gb: float | None = round(vram_val, 2)
        vram_source = vram_src_raw
    elif vram_val > 0:
        vram_gb = round(vram_val, 2)
        vram_source = "detected"
    else:
        # Windows AMD/Intel, Apple Silicon unified memory, or CPU-only hosts
        # lack a discrete VRAM counter: report None + "unknown", never 0.
        vram_gb = None
        vram_source = "unknown"

    found_runtimes: list[str] = []
    for binary, rt_name in _RUNTIME_BINARIES:
        try:
            if shutil.which(binary) and rt_name not in found_runtimes:
                found_runtimes.append(rt_name)
        except Exception:
            continue

    running_servers: list[dict] = []
    if discover:
        if not profile_urls:
            profile_urls, auto_auth = _configured_endpoints(
                Path(config.USER_CONFIG))
            if auth is None:
                auth = auto_auth
        scan_kwargs = {"timeout": 1.5, "budget": 3.0}
        if urls or lan_urls:
            scan_kwargs["urls"] = list(urls) + list(lan_urls)
        if lan_consent:
            scan_kwargs["lan_consent"] = True
        if lan_hosts:
            scan_kwargs["lan_hosts"] = list(lan_hosts)
        if profile_urls:
            scan_kwargs["profile_urls"] = list(profile_urls)
        if auth:
            scan_kwargs["auth"] = auth
        try:
            try:
                discovered = discovery.discover_servers(**scan_kwargs)
            except TypeError:
                try:
                    discovered = discovery.discover_servers(
                        timeout=1.5, budget=3.0)
                except TypeError:
                    discovered = discovery.discover_servers()
        except Exception:
            discovered = ()
        for item in discovered or ():
            if not isinstance(item, (tuple, list)) or len(item) < 2:
                continue
            label = str(item[0] or "OpenAI-compatible")
            base_url = str(item[1] or "")
            models = list(item[2]) if len(item) > 2 and item[2] else []
            running_servers.append({
                "label": label,
                "runtime": _runtime_for_label(label),
                "base_url": base_url,
                "models": [str(m) for m in models if m],
            })

    return HardwareProbe(
        os_name=os_name,
        arch=arch,
        ram_gb=ram_gb,
        vram_gb=vram_gb,
        vram_source=vram_source,
        disk_free_gb=_disk_free_gb(),
        runtimes=tuple(found_runtimes),
        running_servers=tuple(running_servers),
    )


def _pick_runtime(hw: HardwareProbe, explicit: str = "") -> str:
    if explicit:
        norm = _normalize_runtime(explicit)
        if norm:
            return norm
    for srv in hw.running_servers:
        rt = str(srv.get("runtime") or "")
        if rt in _RUNTIME_DEFAULT_URLS:
            return rt
    for rt in hw.runtimes:
        if rt in _RUNTIME_DEFAULT_URLS:
            return rt
    return "ollama"


def recommend_models(hw: HardwareProbe, *, runtime: str = "",
                     max_size_gb: float | None = None
                     ) -> tuple[ModelRecommendation, ...]:
    """Return offline deterministic model recommendations for tiny/small/medium tiers.

    ``max_size_gb`` caps the candidates to models at or below that size (GB),
    so a user constrained to a small model is never offered a 14B+ download."""
    chosen_rt = _pick_runtime(hw, runtime)
    known_vram = hw.vram_gb is not None and hw.vram_gb > 0
    recs: list[ModelRecommendation] = []
    cap_gb: float | None = None
    if max_size_gb is not None:
        try:
            parsed_cap = float(max_size_gb)
        except (TypeError, ValueError):
            parsed_cap = 0.0
        if parsed_cap > 0:
            cap_gb = parsed_cap

    for spec in _TIER_SPECS:
        model_id = spec["models"].get(chosen_rt, spec["models"]["ollama"])
        if cap_gb is not None:
            size_gb = model_size_gb(model_id, spec)
            if size_gb > 0 and size_gb > cap_gb:
                continue
        disk_note = ""
        if hw.disk_free_gb > 0 and hw.disk_free_gb < spec["min_vram_gb"] * 1.2:
            disk_note = f" Low disk warning ({hw.disk_free_gb:.1f} GB free)."

        if known_vram:
            assert hw.vram_gb is not None
            if hw.vram_gb < spec["min_vram_gb"]:
                continue
        else:
            if hw.ram_gb < spec["min_ram_gb"]:
                continue
        # Apply the real weight/headroom fit check on top of the coarse tier
        # minimums: a 24 GB card must never be offered a 72B model (required
        # ~40+ GB) just because its min_vram_gb floor is 24.
        fit = model_fit_info(model_id, vram_gb=hw.vram_gb or 0,
                             ram_gb=hw.ram_gb)
        if fit["fits"] is False:
            continue
        total_b = float(fit.get("total_params_b") or 0.0)
        required_gb = float(fit.get("required_gb") or 0.0)
        headroom_gb = fit.get("headroom_gb")
        try:
            headroom_f = (float(headroom_gb)
                          if headroom_gb is not None else 0.0)
        except (TypeError, ValueError):
            headroom_f = 0.0
        tight = bool(required_gb > 0 and
                     headroom_f < max(1.0, required_gb * 0.15))
        large_warning = ""
        if total_b >= 30.0:
            if tight:
                # Never surface a 30B+ model as a default-tier choice when
                # headroom is tight; the smaller fitting tiers are safer.
                continue
            large_warning = (
                f" Warning: large {total_b:.0f}B+ model (needs about "
                f"{required_gb:.1f} GB); choose a smaller model unless you "
                "need its capacity.")

        if known_vram:
            assert hw.vram_gb is not None
            reason = (
                f"Fits {hw.vram_gb:.1f} GB VRAM ({hw.vram_source}); "
                f"{spec['tier']} tier coding model.{disk_note}"
                f"{large_warning}"
            )
            tok_s = spec["gpu_tok_s"]
        else:
            reason = (
                f"VRAM unknown ({hw.vram_source}); conservative RAM-based "
                f"fit for {hw.ram_gb:.1f} GB RAM.{disk_note}{large_warning}"
            )
            tok_s = spec["cpu_tok_s"]

        recs.append(
            ModelRecommendation(
                tier=spec["tier"],
                model_id=model_id,
                runtime=chosen_rt,
                quant=spec["quant"],
                context_tokens=spec["context_tokens"],
                license=spec["license"],
                expected_tok_s=tok_s,
                min_vram_gb=spec["min_vram_gb"],
                min_ram_gb=spec["min_ram_gb"],
                reason=reason,
            )
        )

    if not recs:
        spec = _TIER_SPECS[0]
        model_id = spec["models"].get(chosen_rt, spec["models"]["ollama"])
        cap_note = ""
        if cap_gb is not None:
            cap_note = (f" No catalog tier fits the {cap_gb:g} GB size cap, so "
                        "the smallest tier is shown instead.")
        if known_vram:
            assert hw.vram_gb is not None
            why = (
                f"Fallback tiny tier: {hw.vram_gb:.1f} GB VRAM is below "
                f"{spec['min_vram_gb']:.1f} GB recommended minimum."
            )
            tok_s = spec["gpu_tok_s"]
        else:
            why = (
                f"Fallback tiny tier (VRAM {hw.vram_source}): "
                f"{hw.ram_gb:.1f} GB RAM is below {spec['min_ram_gb']:.1f} GB "
                f"recommended minimum."
            )
            tok_s = spec["cpu_tok_s"]
        why += cap_note
        recs.append(
            ModelRecommendation(
                tier=spec["tier"],
                model_id=model_id,
                runtime=chosen_rt,
                quant=spec["quant"],
                context_tokens=spec["context_tokens"],
                license=spec["license"],
                expected_tok_s=tok_s,
                min_vram_gb=spec["min_vram_gb"],
                min_ram_gb=spec["min_ram_gb"],
                reason=why,
            )
        )

    return tuple(recs)


def _default_recommendation(recs, *, vram_gb: float | None = None,
                            ram_gb: float | None = None,
                            prefer_4b: bool = False):
    """Pick the default catalog tier without defaulting to a 30B+ model.

    Prefer the largest fitting tiny/small/medium (<=20B) entry; only fall
    back to a large-tier entry when no smaller tier is available/fits.
    With ``prefer_4b`` (R13-010), prefer the SMALLEST fitting 4B-class entry
    instead of the largest: a user constrained to a 4B model gets it directly
    rather than having to reject the 14B default.
    """
    items = list(recs or ())
    if not items:
        return None
    small = []
    tiny_fit = []
    for rec in items:
        info = model_fit_info(rec.model_id, vram_gb=vram_gb or 0,
                              ram_gb=ram_gb or 0)
        total = float(info.get("total_params_b") or 0.0)
        if total <= 20.0 and info.get("fits") is not False:
            small.append(rec)
            if 0.0 < total <= PREFER_4B_MAX_PARAMS_B:
                tiny_fit.append(rec)
    if prefer_4b:
        if tiny_fit:
            return tiny_fit[0]
        if small:
            return small[0]
        return items[0]
    if small:
        return small[-1]
    return items[-1]



# --------------------------------------------------------------- onboarding
# WP-9502: one explained configuration recommendation, speed/quality
# alternatives, per-OS installation guidance with download/disk estimates,
# installed-model detection, and an offline/manual path.  Everything here is
# deterministic and offline: no network call, no download, no write.

_LAST_HARDWARE_DETAILS: dict = {}

_RUNTIME_FIXED_URLS = _RUNTIME_DEFAULT_URLS

_RUNTIME_INSTALL_ESTIMATES: dict[str, tuple[int, int]] = {
    "ollama": (1200, 2000),
    "llama.cpp": (350, 700),
    "lemonade": (450, 900),
    "lmstudio": (900, 1800),
}

_TIER_DEFAULT_ESTIMATES: dict[str, tuple[int, int]] = {
    "tiny": (2100, 3500),
    "small": (4700, 6400),
    "medium": (9000, 11500),
    "large": (18000, 22000),
    "hosted": (0, 0),
}

_SPEED_QUALITY = {
    "tiny": "fastest; lowest memory and download; best for small single-file edits",
    "small": "balanced speed and quality; good default for everyday local edits",
    "medium": "higher quality for multi-file work; slower and needs more memory",
    "large": "highest quality; slowest and needs the most memory and disk",
}


def _normalize_os_name(os_name) -> str:
    raw = str(os_name or "").strip().lower()
    if not raw:
        try:
            raw = platform.system().lower()
        except Exception:
            raw = sys.platform.lower()
    if raw.startswith("win"):
        return "windows"
    if raw.startswith(("darwin", "mac", "osx")):
        return "macos"
    if "linux" in raw:
        return "linux"
    return raw.split()[0] if raw.split() else "unknown"


def _hw_value(hw, name, default=None):
    if isinstance(hw, dict):
        return hw.get(name, default)
    return getattr(hw, name, default)


def _hw_as_dict(hw) -> dict:
    if isinstance(hw, dict):
        return dict(hw)
    out = {}
    for f in dataclass_fields(HardwareProbe):
        out[f.name] = getattr(hw, f.name, None)
    out["ram_available_gb"] = getattr(hw, "ram_available_gb", None)
    return out


def _spec_for(tier: str, model_id: str = "", runtime: str = "") -> dict:
    candidates = [s for s in _TIER_SPECS if s.get("tier") == tier]
    for spec in candidates:
        if runtime and spec.get("models", {}).get(runtime) == model_id:
            return spec
    if model_id:
        for spec in _TIER_SPECS:
            if model_id in (spec.get("models") or {}).values():
                return spec
    if candidates:
        return candidates[-1]
    return _TIER_SPECS[0]


def _rec_estimates(tier: str, model_id: str = "", runtime: str = "") -> dict:
    spec = _spec_for(tier, model_id, runtime)
    model_download = int(spec.get("download_mb")
                         or _TIER_DEFAULT_ESTIMATES.get(tier, (2100, 3500))[0])
    model_disk = int(spec.get("disk_mb")
                     or _TIER_DEFAULT_ESTIMATES.get(tier, (2100, 3500))[1])
    rt = _normalize_runtime(runtime) or "ollama"
    rt_download, rt_disk = _RUNTIME_INSTALL_ESTIMATES.get(rt, (1200, 2000))
    return {
        "model_download_mb": model_download,
        "model_disk_mb": model_disk,
        "runtime_download_mb": rt_download,
        "runtime_disk_mb": rt_disk,
        "download_mb": model_download + rt_download,
        "disk_mb": model_disk + rt_disk,
        "download_gb": round((model_download + rt_download) / 1024.0, 2),
        "disk_gb": round((model_disk + rt_disk) / 1024.0, 2),
        "estimated": True,
    }


def detect_installed_models(*, extra_dirs=(), limit: int = 50) -> tuple[dict, ...]:
    """Detect local model files in common runtime directories, offline.

    Scans only known, bounded locations (never the whole home tree):
    Ollama's manifest store (`OLLAMA_MODELS` or ``~/.ollama/models``), LM
    Studio's model folders, and `.gguf` files under `PEDACITO_MODEL_DIRS` /
    `LLAMA_MODEL_DIRS` and common local-model caches. Returns deterministic
    dicts `{id, runtime, source, path, size_bytes}`."""
    found: list[dict] = []
    seen: set[tuple[str, str]] = set()
    entries = 0

    def add(item: dict) -> None:
        nonlocal entries
        key = (str(item.get("id") or ""), str(item.get("runtime") or ""))
        if not key[0] or key in seen or entries >= max(1, int(limit)):
            return
        seen.add(key)
        entries += 1
        found.append(item)

    def safe_home() -> Path:
        try:
            return Path.home()
        except Exception:
            return Path("")

    # Ollama manifests: <models>/manifests/registry.ollama.ai/library/<name>/<tag>
    ollama_root = os.environ.get("OLLAMA_MODELS", "").strip()
    ollama_models = (Path(ollama_root).expanduser() if ollama_root
                     else safe_home() / ".ollama" / "models")
    manifests = ollama_models / "manifests"
    if manifests.is_dir():
        try:
            for current, dirs, files in os.walk(manifests):
                rel = Path(current).relative_to(manifests)
                if len(rel.parts) >= 5:
                    dirs[:] = []
                if len(rel.parts) >= 3 and files:
                    name = rel.parts[-1]
                    for filename in sorted(files)[:6]:
                        if filename.startswith("."):
                            continue
                        add({
                            "id": f"{name}:{filename}",
                            "runtime": "ollama",
                            "source": "ollama_manifests",
                            "path": str((Path(current) / filename)),
                            "size_bytes": 0,
                        })
        except OSError:
            pass

    # GGUF directories: LM Studio, Lemonade, llama.cpp and explicit model dirs.
    dirs: list[tuple[Path, str]] = []

    def add_dir(raw, runtime: str) -> None:
        if not raw:
            return
        try:
            path = Path(str(raw)).expanduser()
        except (OSError, ValueError):
            return
        if path.is_dir():
            dirs.append((path, runtime))

    for raw in extra_dirs:
        add_dir(raw, "llama.cpp")
    for env_name in ("PEDACITO_MODEL_DIRS", "LLAMA_MODEL_DIRS"):
        for raw in os.environ.get(env_name, "").split(os.pathsep):
            add_dir(raw, "llama.cpp")
    for raw in os.environ.get("LMSTUDIO_MODELS_DIR", "").split(os.pathsep):
        add_dir(raw, "lmstudio")
    for raw in os.environ.get("LEMONADE_MODEL_DIRS", "").split(os.pathsep):
        add_dir(raw, "lemonade")
    home = safe_home()
    for path, rt in (
        (home / ".lmstudio" / "models", "lmstudio"),
        (home / ".cache" / "lm-studio" / "models", "lmstudio"),
        (home / ".cache" / "lemonade", "lemonade"),
        (home / ".local" / "share" / "lemonade", "lemonade"),
        (home / ".cache" / "llama.cpp", "llama.cpp"),
        (home / "models", "llama.cpp"),
    ):
        add_dir(path, rt)

    for base, runtime in dirs:
        try:
            for current, dirnames, filenames in os.walk(base):
                rel = Path(current).relative_to(base)
                if len(rel.parts) >= 4:
                    dirnames[:] = []
                # Deterministic order and skip hidden/cache trees.
                dirnames[:] = sorted(d for d in dirnames
                                     if not d.startswith("."))
                for filename in sorted(filenames):
                    if not filename.lower().endswith(".gguf"):
                        continue
                    full = Path(current) / filename
                    rel_file = full.relative_to(base).as_posix()
                    size = 0
                    try:
                        size = int(full.stat().st_size)
                    except OSError:
                        pass
                    add({
                        "id": rel_file,
                        "runtime": runtime,
                        "source": "local_dir",
                        "path": str(full),
                        "size_bytes": size,
                    })
                    if entries >= max(1, int(limit)):
                        break
                if entries >= max(1, int(limit)):
                    break
        except OSError:
            continue
    found.sort(key=lambda item: (item["runtime"], item["id"]))
    return tuple(found)


def _normalize_servers(reachable_servers) -> list[dict]:
    out: list[dict] = []
    if isinstance(reachable_servers, dict):
        if "servers" in reachable_servers:
            reachable_servers = reachable_servers.get("servers") or ()
        else:
            reachable_servers = (reachable_servers,)
    for item in reachable_servers or ():
        if isinstance(item, dict):
            label = str(item.get("label") or item.get("server_label") or "")
            base_url = str(item.get("base_url") or "")
            models = item.get("models") or []
            runtime = str(item.get("runtime") or _runtime_for_label(label))
            if not base_url:
                continue
            out.append({
                "label": label or runtime,
                "runtime": runtime,
                "base_url": base_url,
                "models": [str(m) for m in models if str(m).strip()],
            })
            continue
        if isinstance(item, (tuple, list)) and len(item) >= 2:
            label = str(item[0] or "OpenAI-compatible")
            base_url = str(item[1] or "")
            if not base_url:
                continue
            models = list(item[2]) if len(item) > 2 and item[2] else []
            out.append({
                "label": label,
                "runtime": _runtime_for_label(label),
                "base_url": base_url,
                "models": [str(m) for m in models if str(m).strip()],
            })
    return out


def _normalize_installed(installed_models) -> list[dict]:
    out: list[dict] = []
    for item in installed_models or ():
        if isinstance(item, str):
            if item.strip():
                out.append({"id": item.strip(), "runtime": "",
                            "source": "reported", "path": "", "size_bytes": 0})
        elif isinstance(item, dict):
            mid = str(item.get("id") or item.get("model") or "").strip()
            if mid:
                out.append({**item, "id": mid})
    return out


def _model_match_key(value: str) -> str:
    text = str(value or "").strip().lower().replace("\\", "/")
    for suffix in (".gguf",):
        if text.endswith(suffix):
            text = text[:-len(suffix)]
    text = text.rsplit("/", 1)[-1]
    for sep in ("@", ":", " "):
        if sep in text:
            text = text.split(sep, 1)[0]
    return text


def _strict_model_id(value: str) -> str:
    """Canonical full model id used for exact installation claims.

    Unlike ``_model_match_key`` (a family hint for ranking/dedup only), this
    keeps the complete tag/quant suffix so ``model:3b`` never matches an
    installed ``model:32b``. Case, surrounding whitespace, a trailing
    ``.gguf`` and the implicit ``:latest`` tag are the only safe equivalences.
    """
    text = str(value or "").strip().lower()
    if text.endswith(".gguf"):
        text = text[:-len(".gguf")].rstrip()
    if text.endswith(":latest"):
        text = text[:-len(":latest")].rstrip()
    return text


def _same_model_id(left: str, right: str) -> bool:
    key = _strict_model_id(left)
    return bool(key) and key == _strict_model_id(right)


def model_fit_info(model_id: str, *, vram_gb: float | None = None,
                   ram_gb: float | None = None) -> dict:
    """Explainable hardware-fit estimate for one model id.

    Uses the model-name parameter count and quantization when present, keeps
    ~20% VRAM headroom for KV cache/runtime overhead, and reports whether the
    weights fit the available memory. Unknown sizes return ``fits=None`` so a
    caller can fall back to its existing ordering instead of guessing.
    """
    raw = str(model_id or "").strip()
    try:
        # Ollama-style ids use ':' for the parameter/tag suffix
        # (`qwen2.5-coder:7b`, `qwen3:30b-a3b`, `name:latest`). Normalize the
        # colon separator for the shared parser; unknown tags stay unsized.
        parse_text = raw.replace(":", "-") if ":" in raw else raw
        total_b, active_b, is_moe = profiler._parse_params_from_name(
            parse_text)
        if total_b <= 0 and parse_text != raw:
            total_b, active_b, is_moe = profiler._parse_params_from_name(raw)
    except Exception:
        total_b, active_b, is_moe = 0.0, 0.0, False
    try:
        quant = profiler._quant_from_name(raw) or "q4_k_m"
        bpp = float(profiler.quant_bytes_per_param(quant) or 0.6)
    except Exception:
        quant, bpp = "", 0.6
    weights_gb = round(float(total_b) * bpp, 3) if total_b > 0 else 0.0
    required_gb = round(weights_gb * 1.15, 3) if weights_gb > 0 else 0.0
    budget_gb = 0.0
    for raw_budget, factor in ((vram_gb, 0.80), (ram_gb, 0.50)):
        try:
            candidate = float(raw_budget or 0.0)
        except (TypeError, ValueError):
            candidate = 0.0
        if candidate > 0:
            budget_gb = round(candidate * factor, 3)
            break
    if budget_gb <= 0 or required_gb <= 0:
        fits: bool | None = None
        headroom_gb: float | None = None
    else:
        headroom_gb = round(budget_gb - required_gb, 3)
        fits = headroom_gb >= 0
    return {
        "model_id": raw,
        "total_params_b": float(total_b),
        "active_params_b": float(active_b),
        "is_moe": bool(is_moe),
        "quant": quant,
        "weights_gb": weights_gb,
        "required_gb": required_gb,
        "available_gb": budget_gb,
        "headroom_gb": headroom_gb,
        "fits": fits,
    }


# R13-010: a new user constrained to a small (4B-class) model needs an explicit
# way to ask for it -- `--prefer-4b` (default = the smallest fitting tier) and
# `--max-size-gb N` (cap the candidate list), aligning `pdc setup` with
# `pdc models scan` which already filters by size.
PREFER_4B_MAX_PARAMS_B = 4.0


def model_size_gb(model_id: str, spec: dict | None = None) -> float:
    """Best-effort on-disk size (GB) for one model id.

    Prefers the weight estimate from :func:`model_fit_info` (parameter count x
    quant bytes) and falls back to the tier spec's download size. Returns 0.0
    when the size is genuinely unknown so callers never guess a cap."""
    try:
        info = model_fit_info(model_id)
        weights = float(info.get("weights_gb") or 0.0)
    except Exception:
        weights = 0.0
    if weights > 0:
        return round(weights, 3)
    if spec:
        try:
            return round(float(spec.get("download_mb") or 0.0) / 1024.0, 3)
        except (TypeError, ValueError):
            return 0.0
    return 0.0


def pick_fit_model(models, *, vram_gb: float | None = None,
                   ram_gb: float | None = None) -> str:
    """Pick the best-fitting model id from a server's listing.

    Safety-first ranking: a comfortably fitting small/medium model (<=14B)
    beats a fitting 30B+ model; comfortably fitting beats tight/marginal;
    only when nothing fits is the smallest overflow chosen (never an
    arbitrary huge first-listed entry). IDs with unparseable sizes retain
    their original relative order after sized candidates, and an empty
    listing returns ``""``.
    """
    ids = [str(item).strip() for item in (models or ())
           if str(item).strip()]
    if not ids:
        return ""
    ranked: list[tuple[tuple, int, str]] = []
    for index, model_id in enumerate(ids):
        info = model_fit_info(model_id, vram_gb=vram_gb, ram_gb=ram_gb)
        fits = info["fits"]
        total = float(info["total_params_b"] or 0.0)
        required = float(info["required_gb"] or 0.0)
        headroom = info.get("headroom_gb")
        try:
            headroom_f = float(headroom) if headroom is not None else 0.0
        except (TypeError, ValueError):
            headroom_f = 0.0
        tight = bool(
            fits is True and required > 0
            and headroom_f < max(1.0, required * 0.15))
        if total <= 0:
            band = 1
        elif total <= 14.0:
            band = 0
        elif total < 30.0:
            band = 1
        else:
            band = 2
        if fits is True:
            rank = (0 if not tight else 1, band,
                    -total if total > 0 else 0.0, index)
        elif fits is False:
            rank = (3, 0, required if required > 0 else float("inf"), index)
        elif total > 0:
            rank = (4, band, -total, index)
        else:
            rank = (5, 0.0, 0.0, index)
        ranked.append((rank, index, model_id))
    ranked.sort(key=lambda item: (item[0], item[1]))
    return ranked[0][2]


def _safe_fallback_model(models: list[str], *, vram_gb: float | None = None,
                         ram_gb: float | None = None) -> str:
    """Smallest-overflow fallback that never blindly takes models[0]."""
    ids = [str(m).strip() for m in (models or ()) if str(m).strip()]
    if not ids:
        return ""
    sized = []
    unsized = []
    for index, model_id in enumerate(ids):
        info = model_fit_info(model_id, vram_gb=vram_gb, ram_gb=ram_gb)
        fits = info["fits"]
        required = float(info["required_gb"] or 0.0)
        total = float(info["total_params_b"] or 0.0)
        if fits is True and total <= 20.0:
            sized.append((0, required, index, model_id))
        elif fits is True:
            sized.append((1, required, index, model_id))
        elif fits is False:
            sized.append((2, required if required > 0 else float("inf"),
                          index, model_id))
        else:
            unsized.append((3, 0.0, index, model_id))
    chosen = sorted(sized)[0][3] if sized else (
        unsized[0][3] if unsized else "")
    return chosen


def _pick_rec_for_models(models: list[str],
                         recs: tuple[ModelRecommendation, ...],
                         *, vram_gb: float | None = None,
                         ram_gb: float | None = None
                         ) -> tuple[str, str, dict | None]:
    if not models:
        return "", "", None
    chosen = pick_fit_model(models, vram_gb=vram_gb, ram_gb=ram_gb)
    if chosen:
        try:
            info = model_fit_info(chosen, vram_gb=vram_gb, ram_gb=ram_gb)
        except Exception:
            info = {}
        if info.get("fits") is False:
            alt = _safe_fallback_model(
                list(models), vram_gb=vram_gb, ram_gb=ram_gb)
            if alt:
                try:
                    alt_info = model_fit_info(
                        alt, vram_gb=vram_gb, ram_gb=ram_gb)
                except Exception:
                    alt_info = {}
                if alt_info.get("fits") is not False:
                    chosen = alt
    if not chosen:
        # Fit-safe fallback for stubs/odd listings: never blindly take an
        # oversized first-listed id when a smaller fitting model exists.
        chosen = _safe_fallback_model(
            list(models), vram_gb=vram_gb, ram_gb=ram_gb)
    chosen = chosen or str(models[0])
    matched = None
    for rec in reversed(recs):
        if rec.model_id == chosen:
            matched = asdict(rec)
            break
    if matched is None:
        key = _model_match_key(chosen)
        for rec in reversed(recs):
            if _model_match_key(rec.model_id) == key:
                matched = {**asdict(rec), "model_id": chosen}
                break
    tier = (matched or {}).get("tier") or config._guess_tier(
        chosen, {"model": chosen}) or (recs[-1].tier if recs else "")
    base = matched or (asdict(recs[-1]) if recs else {})
    return chosen, tier, {**base, "model_id": chosen, "tier": tier}


def _pick_live_server(servers, runtime: str = "", model: str = "") -> dict | None:
    """Pick a live server endpoint in caller order, preferring a model match.

    `servers` is the normalized reachable-server list. Callers pass explicit
    endpoints first (profile URLs / explicit scan URLs) and scanned defaults
    after, so an explicit override keeps winning over a default-port server.
    """
    want_rt = _normalize_runtime(runtime) or str(runtime or "")
    candidates = [
        srv for srv in _normalize_servers(servers)
        if not want_rt or str(srv.get("runtime") or "") == want_rt
    ]
    if not candidates:
        return None
    wanted = str(model or "").strip()
    if wanted:
        for srv in candidates:
            if wanted in (srv.get("models") or []):
                return srv
        want_key = _model_match_key(wanted)
        if want_key:
            for srv in candidates:
                if any(_model_match_key(m) == want_key
                       for m in srv.get("models") or []):
                    return srv
    return candidates[0]


def _annotate_fit_and_install(rec: dict, hw_obj,
                               *, installed: bool | None = None,
                               size_bytes: int = 0) -> dict:
    """Attach structured fit + honest installed fields to a recommendation or
    alternative payload (no network)."""
    vram = hw_obj.vram_gb if hw_obj.vram_gb and hw_obj.vram_gb > 0 else 0
    ram = hw_obj.ram_gb if hw_obj.ram_gb and hw_obj.ram_gb > 0 else 0
    model_id = str(rec.get("model_id") or rec.get("id") or "")
    fit = discovery.model_fit_classification(
        model_id=model_id, size_bytes=int(size_bytes or rec.get("size_bytes")
                                          or 0),
        vram_gb=vram, ram_gb=ram, auto_detect=False)
    rec.update({
        "fit": fit["classification"],
        "fit_class": fit["classification"],
        "fit_label": fit["fit_label"],
        "label": fit["fit_label"],
        "fits": fit["fits"],
        "fit_recommended": fit["recommended"],
        "fit_info": fit,
        "fit_basis": fit["fit_basis"],
    })
    if installed is None:
        installed = bool(rec.get("installed")
                         or rec.get("installed_locally")
                         or rec.get("source") in ("installed_model",
                                                  "reachable_server"))
    if installed:
        rec.update(discovery.install_fields(True))
    return rec


def _recs_payload(recs, hw_obj) -> list[dict]:
    """JSON-safe online/offline recommendations with fit labels."""
    return [_annotate_fit_and_install(asdict(r), hw_obj) for r in recs]


def recommend_configuration(hw, *, runtime: str = "", model: str = "",
                            installed_models=(), reachable_servers=(),
                            available_ram_gb: float | None = None,
                            disk_free_gb: float | None = None,
                            max_size_gb: float | None = None,
                            prefer_4b: bool = False) -> dict:
    """One explained local-model recommendation plus speed/quality alternatives.

    Deterministic and offline. Considers hardware (RAM/VRAM/disk), runtimes on
    PATH, installed models and reachable configured servers. Returns a plain
    JSON-serializable dict: ``recommended`` (one configuration), ``alternatives``
    (each with a speed/quality tradeoff and download/disk estimate),
    ``explanation``, ``next_action`` and the evidence used.

    ``max_size_gb`` caps the candidate catalog to models at or below that size
    and ``prefer_4b`` makes the default the smallest fitting 4B-class model
    (R13-010: users constrained to a small local model)."""
    hw_obj = hw
    if isinstance(hw, dict):
        hw_obj = HardwareProbe(
            os_name=str(hw.get("os_name") or hw.get("platform") or "unknown"),
            arch=str(hw.get("arch") or "unknown"),
            ram_gb=float(hw.get("ram_gb") or 0.0),
            vram_gb=hw.get("vram_gb"),
            vram_source=str(hw.get("vram_source") or "unknown"),
            disk_free_gb=float(hw.get("disk_free_gb") or 0.0),
            runtimes=tuple(hw.get("runtimes") or ()),
            running_servers=tuple(hw.get("running_servers") or ()),
        )
    chosen_rt = _pick_runtime(hw_obj, runtime)
    recs = recommend_models(hw_obj, runtime=chosen_rt,
                            max_size_gb=max_size_gb)
    servers = _normalize_servers(reachable_servers)
    seen_servers = {(s["runtime"], s["base_url"], tuple(s["models"]))
                    for s in servers}
    for srv in _normalize_servers(hw_obj.running_servers):
        key = (srv["runtime"], srv["base_url"], tuple(srv["models"]))
        if key not in seen_servers:
            seen_servers.add(key)
            servers.append(srv)
    running_models = [
        {"id": m, "runtime": srv.get("runtime", ""),
         "source": "running_server", "path": "", "size_bytes": 0}
        for srv in _normalize_servers(hw_obj.running_servers)
        for m in srv.get("models") or []
    ]
    installed = _normalize_installed([*installed_models, *running_models])

    selected_rec: dict | None = None
    chosen_model = ""
    chosen_tier = ""
    base_url = ""
    source = "catalog"
    source_note = ""
    installed_match: dict | None = None

    def _default_url(rt: str) -> str:
        return _RUNTIME_FIXED_URLS.get(rt, "http://127.0.0.1:11434/v1")

    if model:
        chosen_model = str(model).strip()
        matched = next((asdict(r) for r in recs
                        if r.model_id == chosen_model), None)
        chosen_tier = (matched or {}).get(
            "tier") or config._guess_tier(
                chosen_model, {"model": chosen_model}) or recs[-1].tier
        selected_rec = dict(matched or asdict(recs[-1]))
        selected_rec["model_id"] = chosen_model
        selected_rec["tier"] = chosen_tier
        selected_rec["runtime"] = chosen_rt
        server = _pick_live_server(servers, chosen_rt, chosen_model)
        if server is not None:
            base_url = server["base_url"]
        source = "explicit"
        source_note = "explicitly requested"
        # An explicitly requested model that is already installed locally or
        # listed by a live local server must never be described as a download.
        # Claim installation only on a full id match: a different tag (3b vs
        # 32b) is a different model, never a family-level install claim.
        direct_install = next(
            (item for item in installed
             if _same_model_id(str(item.get("id") or ""), chosen_model)),
            None)
        server_has = bool(
            server is not None and any(
                _same_model_id(str(m), chosen_model)
                for m in (server.get("models") or ())))
        if direct_install is not None:
            installed_match = direct_install
            source = "installed_model"
            chosen_rt = (_normalize_runtime(
                str(direct_install.get("runtime") or chosen_rt))
                or chosen_rt)
            source_note = (
                f"explicitly requested; {discovery.INSTALLED_LOCALLY_LABEL} "
                f"at {direct_install.get('path') or chosen_model}")
        elif server_has:
            source = "reachable_server"
            source_note = (
                f"explicitly requested; {discovery.INSTALLED_LOCALLY_LABEL} "
                f"at {server['base_url']}")
    else:
        # 1. A reachable configured/running server that already lists models.
        server = next((s for s in servers if s.get("models")
                       and s["runtime"] == chosen_rt), None)
        server = server or next((s for s in servers if s.get("models")), None)
        if server is not None:
            chosen_rt = server["runtime"] or chosen_rt
            chosen_model, chosen_tier, matched = _pick_rec_for_models(
                list(server.get("models") or []), recs,
                vram_gb=hw_obj.vram_gb, ram_gb=hw_obj.ram_gb)
            if matched:
                selected_rec = matched
                base_url = server["base_url"]
                source = "reachable_server"
                source_note = (f"already served at {server['base_url']} "
                               f"({server.get('label') or chosen_rt})")
        # 2. A model installed locally (manifest / gguf file).
        if selected_rec is None and installed:
            for item in installed:
                mid = str(item.get("id") or "")
                rt = str(item.get("runtime") or chosen_rt) or chosen_rt
                match = next((asdict(r) for r in recs
                              if _same_model_id(r.model_id, mid)), None)
                if match is None:
                    key = _model_match_key(mid)
                    match = next((asdict(r) for r in recs
                                  if _model_match_key(r.model_id) == key), None)
                if match is not None:
                    chosen_rt = _normalize_runtime(rt) or chosen_rt
                    chosen_model = mid
                    chosen_tier = str(match.get("tier") or "")
                    selected_rec = {**match, "model_id": mid,
                                    "runtime": chosen_rt}
                    installed_match = item
                    source = "installed_model"
                    source_note = (
                        f"already installed at {item.get('path') or mid} "
                        "(no model download)")
                    server = _pick_live_server(servers, chosen_rt, mid)
                    base_url = (server["base_url"] if server is not None
                                else _default_url(chosen_rt))
                    break
        # 3. Offline deterministic catalog recommendation.
        if selected_rec is None:
            default_rec = _default_recommendation(
                recs, vram_gb=hw_obj.vram_gb, ram_gb=hw_obj.ram_gb,
                prefer_4b=prefer_4b) \
                or recs[-1]
            selected_rec = asdict(default_rec)
            chosen_model = selected_rec["model_id"]
            chosen_tier = selected_rec["tier"]
            chosen_rt = selected_rec["runtime"]
            server = _pick_live_server(servers, chosen_rt, chosen_model)
            base_url = (server["base_url"] if server is not None
                        else _default_url(chosen_rt))
            source_note = "hardware-fit catalog recommendation"

    assert selected_rec is not None
    chosen_rt = _normalize_runtime(selected_rec.get("runtime", "")) or chosen_rt
    chosen_model = chosen_model or str(selected_rec.get("model_id") or "")
    chosen_tier = chosen_tier or str(selected_rec.get("tier") or "tiny")
    if not base_url:
        server = _pick_live_server(servers, chosen_rt, chosen_model)
        base_url = (server["base_url"] if server is not None
                    else _default_url(chosen_rt))

    if available_ram_gb is None:
        available_ram_gb = _LAST_HARDWARE_DETAILS.get("ram_available_gb")
    if disk_free_gb is None:
        disk_free_gb = hw_obj.disk_free_gb
    try:
        disk_free_gb = float(disk_free_gb) if disk_free_gb else 0.0
    except (TypeError, ValueError):
        disk_free_gb = 0.0

    estimates = _rec_estimates(chosen_tier, chosen_model, chosen_rt)
    installed_match = installed_match or next(
        (item for item in installed
         if _same_model_id(str(item.get("id") or ""), chosen_model)),
        None)
    is_installed = bool(
        installed_match
        or source in ("reachable_server", "installed_model"))
    if installed_match and installed_match.get("size_bytes"):
        try:
            actual_mb = int(installed_match["size_bytes"]) / (1024.0 ** 2)
            estimates["model_download_mb"] = 0
            estimates["model_disk_mb"] = int(round(actual_mb))
            estimates["download_mb"] = 0
            estimates["disk_mb"] = max(
                1, estimates["model_disk_mb"]
                + estimates["runtime_disk_mb"])
            estimates["download_gb"] = 0.0
            estimates["disk_gb"] = round(estimates["disk_mb"] / 1024.0, 2)
        except (TypeError, ValueError):
            pass
    if source == "reachable_server":
        estimates["model_download_mb"] = 0
        estimates["download_mb"] = 0
        estimates["download_gb"] = 0.0
    elif source == "installed_model":
        estimates["model_download_mb"] = 0
        runtime_known = chosen_rt in tuple(
            _hw_value(hw_obj, "runtimes") or ()) or bool(servers)
        estimates["download_mb"] = (
            0 if runtime_known else estimates["runtime_download_mb"])
        estimates["download_gb"] = round(
            estimates["download_mb"] / 1024.0, 2)
        estimates["disk_mb"] = max(
            1, estimates["model_disk_mb"] + estimates["runtime_disk_mb"])
        estimates["disk_gb"] = round(estimates["disk_mb"] / 1024.0, 2)
    disk_ok: bool | None = None
    disk_note = ""
    if disk_free_gb > 0:
        disk_ok = disk_free_gb * 1024.0 >= estimates["disk_mb"]
        if not disk_ok:
            need_gb = max(0.0, (estimates["disk_mb"] / 1024.0)
                          - disk_free_gb)
            disk_note = (f" Low disk: {disk_free_gb:.1f} GB free, about "
                         f"{estimates['disk_gb']:.1f} GB needed "
                         f"(free ~{need_gb:.1f} GB or pick a smaller tier).")

    if _hw_value(hw_obj, "vram_gb") is not None \
            and float(_hw_value(hw_obj, "vram_gb") or 0) > 0:
        hw_bits = (f"{float(_hw_value(hw_obj, 'vram_gb')):.1f} GB VRAM "
                   f"({_hw_value(hw_obj, 'vram_source')})")
    else:
        hw_bits = (f"{float(_hw_value(hw_obj, 'ram_gb') or 0.0):.1f} GB RAM "
                   f"(VRAM {_hw_value(hw_obj, 'vram_source') or 'unknown'})")
    speed_quality = _SPEED_QUALITY.get(chosen_tier, chosen_tier)
    reason = str(selected_rec.get("reason") or "").strip()
    if is_installed:
        download_bits = (
            f"{discovery.INSTALLED_LOCALLY_LABEL} (no download), "
            f"disk ~{estimates['disk_gb']:.2f} GB.")
    else:
        download_bits = (
            f"download ~{estimates['download_gb']:.2f} GB, "
            f"disk ~{estimates['disk_gb']:.2f} GB.")
    explanation = (
        f"{chosen_model} on {chosen_rt} ({chosen_tier}, "
        f"{selected_rec.get('quant', '')}, ctx "
        f"{selected_rec.get('context_tokens', 0)}, "
        f"{selected_rec.get('expected_tok_s', '')}): fits {hw_bits}; "
        f"{source_note}; {download_bits}{disk_note}"
    )
    recommended = {
        **selected_rec,
        "model_id": chosen_model,
        "runtime": chosen_rt,
        "tier": chosen_tier,
        "base_url": base_url,
        "source": source,
        "speed_quality": speed_quality,
        "explanation": explanation,
        "reason": (reason + f" {source_note}; {speed_quality}."
                   if reason else f"{source_note}; {speed_quality}."),
        **estimates,
        "download_size_mb": (0 if is_installed else estimates["download_mb"]),
        "disk_estimate_mb": estimates["disk_mb"],
        "requires_download": bool(estimates["download_mb"] > 0
                                  and not is_installed),
        "disk_free_gb": disk_free_gb,
        "disk_ok": disk_ok,
        "installed_model": dict(installed_match) if installed_match else None,
        "ram_available_gb": available_ram_gb,
    }
    if is_installed:
        recommended["model_download_mb"] = 0
        recommended["download_mb"] = 0
        recommended["download_gb"] = 0.0
        recommended["download_size_mb"] = 0
        recommended.update(discovery.install_fields(True))
    _annotate_fit_and_install(
        recommended, hw_obj, installed=is_installed,
        size_bytes=int((installed_match or {}).get("size_bytes") or 0))

    chosen_key = (chosen_model.lower(), chosen_rt)
    chosen_spec = _spec_for(chosen_tier, chosen_model, chosen_rt)
    try:
        chosen_rank = _TIER_SPECS.index(chosen_spec)
    except ValueError:
        chosen_rank = 0
    alternatives: list[dict] = []
    excluded_alternatives: list[dict] = []
    seen_alt: set[tuple[str, str]] = set()
    for rec in recs:
        key = (rec.model_id.lower(), rec.runtime)
        if key == chosen_key or key in seen_alt:
            continue
        seen_alt.add(key)
        spec = _spec_for(rec.tier, rec.model_id, rec.runtime)
        try:
            rank = _TIER_SPECS.index(spec)
        except ValueError:
            rank = chosen_rank
        if rank < chosen_rank:
            tradeoff = ("faster and smaller: less memory, disk and download; "
                        "lower capability")
        elif rank > chosen_rank:
            tradeoff = ("higher quality: slower and needs more memory, "
                        "disk and download")
        else:
            tradeoff = "same class with a different runtime/model"
        est = _rec_estimates(rec.tier, rec.model_id, rec.runtime)
        alt = {
            **asdict(rec),
            "base_url": _default_url(rec.runtime),
            "source": "catalog",
            "speed_quality": _SPEED_QUALITY.get(rec.tier, rec.tier),
            "tradeoff": tradeoff,
            "reason": f"{rec.reason} Tradeoff: {tradeoff}.",
            **est,
            "download_size_mb": est["download_mb"],
            "disk_estimate_mb": est["disk_mb"],
        }
        _annotate_fit_and_install(alt, hw_obj, installed=False)
        if alt.get("fit_class") == "too_large":
            excluded_alternatives.append(alt)
            continue
        alternatives.append(alt)
    # Installed/server models that were not chosen are useful zero-download
    # alternatives too -- but oversized weights are badged/filtered out of the
    # default list so a 4B-fit user is not tempted by 14B/27B/30B/72B models.
    for item in installed:
        mid = str(item.get("id") or "")
        rt = _normalize_runtime(str(item.get("runtime") or "")) or chosen_rt
        key = (mid.lower(), rt)
        if not mid or key == chosen_key or key in seen_alt:
            continue
        seen_alt.add(key)
        size_bytes = int(item.get("size_bytes") or 0)
        alt = {
            "tier": config._guess_tier(mid, {"model": mid}) or chosen_tier,
            "model_id": mid,
            "runtime": rt,
            "base_url": _default_url(rt),
            "source": "installed_model",
            "tradeoff": "Already installed locally: no model download",
            "speed_quality": "already available locally",
            "reason": (f"{mid} is {discovery.INSTALLED_LOCALLY_LABEL.lower()}; "
                       "choosing it avoids a model download."),
            "model_download_mb": 0,
            "model_disk_mb": int(round(size_bytes / (1024.0 ** 2)))
            if size_bytes else 0,
            "download_mb": 0,
            "disk_mb": _RUNTIME_INSTALL_ESTIMATES.get(rt, (0, 0))[1],
            "download_size_mb": 0,
            "disk_estimate_mb": _RUNTIME_INSTALL_ESTIMATES.get(
                rt, (0, 0))[1],
            "size_bytes": size_bytes,
        }
        alt.update(discovery.install_fields(True))
        _annotate_fit_and_install(alt, hw_obj, installed=True,
                                   size_bytes=size_bytes)
        if alt.get("fit_class") == "too_large":
            excluded_alternatives.append(alt)
            continue
        alternatives.append(alt)
    # Rank fitting alternatives before tight/unknown ones while preserving
    # relative order within each class.
    _fit_rank = {"fits": 0, "tight": 1, "unknown": 2, "too_large": 3}
    alternatives.sort(key=lambda a: _fit_rank.get(a.get("fit_class"), 2))

    if disk_ok is False:
        next_action = (
            "Free disk space (or choose a smaller alternative) and re-run "
            "`pdc setup`; the selected model needs about "
            f"{estimates['disk_gb']:.1f} GB."
        )
    elif source == "reachable_server":
        next_action = (
            "Use the reachable server: run `pdc config --check`, then "
            "`pdc ask` on a disposable project (or `pdc doctor` if blocked)."
        )
    elif source == "installed_model":
        next_action = (
            f"Start {chosen_rt} with the installed model, then run "
            "`pdc setup --yes` (no model download required)."
        )
    elif chosen_rt not in tuple(_hw_value(hw_obj, "runtimes") or ()) \
            and not servers:
        next_action = (
            f"Install {chosen_rt} for {_normalize_os_name(_hw_value(hw_obj, 'os_name'))} "
            "using the installation guidance, then run `pdc setup --yes`; "
            "or follow the manual/offline path."
        )
    else:
        next_action = (
            f"Run `pdc setup --yes` to configure {chosen_model} on "
            f"{chosen_rt}."
        )

    # Honest capacity warnings: a 30B+ default or an oversized selection is
    # never silent. Oversized alternatives were filtered out above; name them
    # plus any oversized recommended model so dry-run/CLI/GUI show the warning.
    warnings: list[str] = []
    try:
        rec_total = float(
            (recommended.get("fit_info") or {}).get("total_params_b")
            or model_fit_info(chosen_model).get("total_params_b") or 0.0)
    except Exception:
        rec_total = 0.0
    if recommended.get("fit_class") == "too_large" \
            or recommended.get("fits") is False:
        basis = recommended.get("fit_basis") or "memory"
        info = recommended.get("fit_info") or {}
        req = info.get("required_gb")
        avail = info.get("available_gb")
        detail = ""
        if req and avail:
            detail = (f" (needs about {req:.1f} GB, only {avail:.1f} GB "
                      f"usable on this {basis} budget)")
        warnings.append(
            f"Warning: {chosen_model} is too large for detected {basis} "
            f"capacity{detail}. Choose a smaller model or free memory "
            "before loading it.")
    elif rec_total >= 30.0:
        warnings.append(
            f"Warning: {chosen_model} is a large {rec_total:.0f}B+ model; "
            "it needs substantial VRAM/RAM and will be slower. Pick a "
            "smaller alternative if memory or speed is tight.")
    if excluded_alternatives:
        names = ", ".join(
            str(a.get("model_id") or "") for a in excluded_alternatives[:4])
        extra = (f" (+{len(excluded_alternatives) - 4} more)"
                 if len(excluded_alternatives) > 4 else "")
        warnings.append(
            f"Warning: skipped {len(excluded_alternatives)} model(s) too "
            f"large for detected capacity: {names}{extra}.")
    # Also warn when larger catalog tiers exceed capacity even though they
    # were filtered out of the recommendation list entirely.
    skipped_catalog: list[str] = []
    chosen_total = 0.0
    try:
        chosen_total = float(
            (recommended.get("fit_info") or {}).get("total_params_b")
            or model_fit_info(chosen_model).get("total_params_b") or 0.0)
    except Exception:
        chosen_total = 0.0
    for spec in _TIER_SPECS:
        mid = spec["models"].get(chosen_rt, spec["models"]["ollama"])
        info = model_fit_info(mid, vram_gb=hw_obj.vram_gb or 0,
                              ram_gb=hw_obj.ram_gb)
        total = float(info.get("total_params_b") or 0.0)
        if info.get("fits") is False and total > chosen_total and mid not in skipped_catalog:
            skipped_catalog.append(mid)
    if skipped_catalog:
        warnings.append(
            "Warning: larger models exceed detected capacity and were "
            "skipped: " + ", ".join(skipped_catalog[:4]) + ".")
    elif rec_total < 30.0:
        large_choices = []
        for rec in recs:
            info = model_fit_info(rec.model_id, vram_gb=hw_obj.vram_gb or 0,
                                  ram_gb=hw_obj.ram_gb)
            if float(info.get("total_params_b") or 0.0) >= 30.0:
                large_choices.append(rec.model_id)
        if large_choices:
            warnings.append(
                "Warning: larger 30B+ models also fit detected capacity "
                f"({', '.join(large_choices[:3])}); defaulted to the smaller "
                "fitting model above for better speed and headroom.")
    return {
        "version": 1,
        "recommended": recommended,
        "alternatives": alternatives,
        "excluded_alternatives": excluded_alternatives,
        "warnings": warnings,
        "explanation": explanation,
        "next_action": next_action,
        "hardware": _hw_as_dict(hw_obj),
        "installed_models": installed,
        "reachable_servers": servers,
        "source": source,
        "disk_ok": disk_ok,
        "disk_free_gb": disk_free_gb,
    }


# Alias with a shorter onboarding name.
recommend_setup = recommend_configuration


def installation_guidance(os_or_hw=None, *, rec=None, runtime: str = "",
                          model: str = "", tier: str = "",
                          disk_free_gb: float | None = None) -> dict:
    """Per-OS installation steps and download/disk estimates (offline data).

    Supports Linux, macOS and Windows with the recommended Ollama path plus
    runtime-specific model flags. Never runs a command or touches the network:
    callers show these steps and ask for consent before downloading anything."""
    os_name = _normalize_os_name(
        _hw_value(os_or_hw, "os_name") if not isinstance(os_or_hw, str)
        else os_or_hw)
    rec_dict: dict = {}
    if isinstance(rec, dict):
        rec_dict = dict(rec)
    elif rec is not None:
        try:
            rec_dict = asdict(rec)
        except TypeError:
            rec_dict = {}
    chosen_runtime = _normalize_runtime(
        runtime or rec_dict.get("runtime") or "ollama") or "ollama"
    chosen_model = str(model or rec_dict.get("model_id") or "")
    chosen_tier = str(tier or rec_dict.get("tier") or "small")
    estimates = _rec_estimates(chosen_tier, chosen_model, chosen_runtime)
    if rec_dict:
        for key in ("download_mb", "disk_mb", "model_download_mb",
                    "model_disk_mb", "runtime_download_mb",
                    "runtime_disk_mb"):
            if key in rec_dict and rec_dict[key] is not None:
                estimates[key] = int(rec_dict[key])
        estimates["download_gb"] = round(estimates["download_mb"] / 1024.0, 2)
        estimates["disk_gb"] = round(estimates["disk_mb"] / 1024.0, 2)
    installed_rec = bool(
        rec_dict.get("installed") or rec_dict.get("installed_locally")
        or rec_dict.get("available_locally")
        or rec_dict.get("source") in ("installed_model", "reachable_server"))
    if installed_rec:
        estimates["model_download_mb"] = 0
        if "download_mb" not in rec_dict:
            estimates["download_mb"] = 0
        estimates["download_gb"] = round(estimates["download_mb"] / 1024.0, 2)
    if disk_free_gb is None:
        disk_free_gb = (rec_dict.get("disk_free_gb")
                        if isinstance(rec_dict, dict)
                        else _hw_value(os_or_hw, "disk_free_gb"))
    try:
        disk_free = float(disk_free_gb) if disk_free_gb else 0.0
    except (TypeError, ValueError):
        disk_free = 0.0
    fits_disk: bool | None = None
    if disk_free > 0:
        fits_disk = disk_free * 1024.0 >= estimates["disk_mb"]

    model_cmd = chosen_model or "<model>"
    steps: list[dict] = []
    commands: list[str] = []
    official_url = ""
    if chosen_runtime == "ollama":
        official_url = "https://ollama.com/download"
        if os_name == "linux":
            install_cmd = "curl -fsSL https://ollama.com/install.sh | sh"
            steps.append({
                "title": "Install Ollama (Linux)",
                "command": install_cmd,
                "url": "https://ollama.com/download/linux",
                "note": ("official Linux install script; manual alternative: "
                         "download the archive from the same page"),
            })
            commands.append(install_cmd)
        elif os_name == "macos":
            install_cmd = "brew install ollama"
            steps.append({
                "title": "Install Ollama (macOS)",
                "command": install_cmd,
                "url": "https://ollama.com/download/mac",
                "note": "or download and open the macOS app",
            })
            commands.append(install_cmd)
        elif os_name == "windows":
            install_cmd = "winget install --id Ollama.Ollama -e"
            steps.append({
                "title": "Install Ollama (Windows)",
                "command": install_cmd,
                "url": "https://ollama.com/download/windows",
                "note": "or run the Windows installer from the download page",
            })
            commands.append(install_cmd)
        else:
            steps.append({
                "title": f"Install Ollama ({os_name})",
                "command": "",
                "url": "https://ollama.com/download",
                "note": "no tested automatic installer for this OS; use the "
                        "manual download page",
            })
        if os_name in ("linux", "macos"):
            steps.append({
                "title": "Start the local server",
                "command": "ollama serve",
                "url": "",
                "note": "the desktop app starts it automatically",
            })
            commands.append("ollama serve")
        if not installed_rec:
            steps.append({
                "title": f"Download the model ({model_cmd})",
                "command": f"ollama pull {model_cmd}",
                "url": "",
                "note": "consent-gated model download; skip if already installed",
            })
            commands.append(f"ollama pull {model_cmd}")
        else:
            steps.append({
                "title": f"Use the model ({model_cmd})",
                "command": f"ollama run {model_cmd}",
                "url": "",
                "note": f"{discovery.INSTALLED_LOCALLY_LABEL} — no download",
            })
    elif chosen_runtime == "llama.cpp":
        official_url = "https://github.com/ggml-org/llama.cpp/releases"
        if os_name == "macos":
            commands.append("brew install llama.cpp")
            steps.append({
                "title": "Install llama.cpp (macOS)",
                "command": "brew install llama.cpp",
                "url": official_url,
                "note": "or download a release binary",
            })
        elif os_name == "windows":
            steps.append({
                "title": "Install llama.cpp (Windows)",
                "command": "",
                "url": official_url,
                "note": "download a prebuilt release binary or build with CMake",
            })
        elif os_name == "linux":
            steps.append({
                "title": "Install llama.cpp (Linux)",
                "command": "",
                "url": official_url,
                "note": "download a release binary (CUDA/HIP/Vulkan/CPU) or "
                        "build from source",
            })
        else:
            steps.append({
                "title": f"Install llama.cpp ({os_name})",
                "command": "",
                "url": official_url,
                "note": "no tested automatic installer for this OS",
            })
        serve_cmd = (f"llama-server -m <path-to-{model_cmd}> --host 127.0.0.1 "
                     "--port 8080") if installed_rec else (
            f"llama-server -hf {model_cmd} --host 127.0.0.1 --port 8080")
        steps.append({
            "title": "Start llama-server",
            "command": serve_cmd,
            "url": "",
            "note": (f"{discovery.INSTALLED_LOCALLY_LABEL} — point `-m` at "
                     "the local model file (no download)"
                     if installed_rec else
                     (f"downloads {model_cmd} from Hugging Face if not local; "
                      "use `-m <file.gguf>` for an offline file")),
        })
        commands.append(serve_cmd)
    elif chosen_runtime == "lemonade":
        official_url = "https://github.com/lemonade-sdk/lemonade"
        steps.append({
            "title": f"Install Lemonade Server ({os_name})",
            "command": "pip install lemonade-server",
            "url": official_url,
            "note": ("follow the project's official instructions for your "
                     "OS/GPU backend, then start the server"),
        })
        commands.append("pip install lemonade-server")
        steps.append({
            "title": f"Start Lemonade and load {model_cmd}",
            "command": "lemonade-server serve",
            "url": "",
            "note": (f"{discovery.INSTALLED_LOCALLY_LABEL} — select it in the "
                     "server UI/API" if installed_rec else
                     "load the model from the server UI/API"),
        })
        commands.append("lemonade-server serve")
    else:
        official_url = "https://lmstudio.ai/download"
        steps.append({
            "title": f"Install LM Studio ({os_name})",
            "command": "",
            "url": official_url,
            "note": "download the app for Linux/macOS/Windows and load the model",
        })
        steps.append({
            "title": f"Start the local server and load {model_cmd}",
            "command": "",
            "url": official_url,
            "note": "Developer tab -> Start Server (default port 1234)",
        })

    tested = bool(os_name in ("linux", "macos", "windows")
                  and chosen_runtime in ("ollama", "llama.cpp"))
    steps_text = []
    for step in steps:
        text = str(step.get("title") or "")
        if step.get("command"):
            text += f": {step['command']}"
        if step.get("url"):
            text += f" ({step['url']})"
        if step.get("note"):
            text += f" -- {step['note']}"
        steps_text.append(text)
    return {
        "os": os_name,
        "supported_os": os_name in ("linux", "macos", "windows"),
        "runtime": chosen_runtime,
        "model": chosen_model,
        "tier": chosen_tier,
        "tested": tested,
        "official_url": official_url,
        "steps": steps,
        "steps_text": steps_text,
        "commands": commands,
        "estimated": True,
        "installed_locally": installed_rec,
        "installed_label": (discovery.INSTALLED_LOCALLY_LABEL
                            if installed_rec else ""),
        "estimate_note": (
            f"{discovery.INSTALLED_LOCALLY_LABEL}: no model download is "
            "needed; runtime/disk estimates are shown only where relevant."
            if installed_rec else
            "Approximate sizes; runtime binaries and GPU backends vary by "
            "version and platform. Model sizes are Q4_K_M weights; allow "
            "extra room for KV cache and temporary download files."),
        **estimates,
        "estimated_download_mb": estimates["download_mb"],
        "estimated_disk_mb": estimates["disk_mb"],
        "total_download_mb": estimates["download_mb"],
        "total_disk_mb": estimates["disk_mb"],
        "disk_free_gb": disk_free,
        "fits_disk": fits_disk,
    }


def manual_setup_path(os_or_hw=None, *, rec=None, config_path=None,
                      offline_dir=None) -> dict:
    """The preserved manual/offline path: no automatic download or install.

    Returns the exact config snippet, verification commands and the air-gapped
    bundle flow, so a user can configure a server that already exists (or was
    provisioned by hand) and use Pedacito with zero network calls."""
    rec_dict: dict = {}
    if isinstance(rec, dict):
        rec_dict = dict(rec)
    elif rec is not None:
        try:
            rec_dict = asdict(rec)
        except TypeError:
            rec_dict = {}
    runtime = _normalize_runtime(
        str(rec_dict.get("runtime") or "ollama")) or "ollama"
    model = str(rec_dict.get("model_id") or "<model-id>")
    tier = str(rec_dict.get("tier") or "small")
    base_url = str(rec_dict.get("base_url")
                   or _RUNTIME_FIXED_URLS.get(
                       runtime, "http://127.0.0.1:11434/v1"))
    vram = rec_dict.get("vram_gb")
    profile_name = config_editor.model_profile_name(model)
    lines = [
        f'default_profile = {config_editor.literal(profile_name)}',
        "",
        f"[profiles.{profile_name}]",
        f"base_url = {config_editor.literal(base_url)}",
        f"model    = {config_editor.literal(model)}",
        f"tier     = {config_editor.literal(tier)}",
    ]
    provider = _RUNTIME_PROVIDERS.get(runtime, "")
    if provider:
        lines.append(f"provider = {config_editor.literal(provider)}")
    if vram:
        lines.append(f"vram_gb  = {int(vram)}")
    snippet = "\n".join(lines) + "\n"
    target = (config_path.as_posix() if hasattr(config_path, "as_posix")
              else str(config_path or "~/.config/pedacito/config.toml"))
    offline_cmds = [
        "pdc bundle create ./pedacito-offline --include-wheels",
        "pdc bundle verify ./pedacito-offline",
        "pdc setup --offline ./pedacito-offline --non-interactive --json",
    ]
    if offline_dir:
        offline_cmds = [
            f"pdc bundle verify {Path(offline_dir).as_posix()}",
            f"pdc setup --offline {Path(offline_dir).as_posix()} "
            "--non-interactive --json",
        ]
    return {
        "available": True,
        "mode": "manual",
        "runtime": runtime,
        "model": model,
        "base_url": base_url,
        "config_path": target,
        "config_snippet": snippet,
        "steps": [
            "Install or start a local model server yourself, or use an "
            "existing offline model installation (no automatic download).",
            "Put the snippet below in the user or project config file.",
            "Run the verification commands; no hosted provider is contacted.",
        ],
        "verify_commands": [
            "pdc config --check",
            "pdc doctor",
            "pdc ask \"Explain this project\" --read-only",
        ],
        "offline_steps": [
            "On a connected machine, build the offline bundle with wheels "
            "(model weights are not bundled) and carry it across.",
            "Verify the bundle on the air-gapped machine, then run offline "
            "setup: it pins check_for_updates=false and "
            "auto_refresh_model_catalog=false and makes zero network calls.",
            "Copy or pre-install the model weights for your runtime, or "
            "point the profile at an existing local server/base_url.",
        ],
        "offline_commands": offline_cmds,
        "note": ("Manual/offline setup never downloads a model, starts a "
                 "server, or calls a hosted API. The offline flag is the "
                 "explicit consent to write the local profile."),
    }


def _conservative_vram_gb(hw: HardwareProbe) -> int:
    if hw.vram_gb is not None and hw.vram_gb > 0:
        return max(1, int(round(hw.vram_gb)))
    if hw.ram_gb >= 24.0:
        return 8
    if hw.ram_gb >= 12.0:
        return 6
    return 4


def _hardware_dict(hw: HardwareProbe) -> dict:
    out = {
        "os_name": hw.os_name,
        "arch": hw.arch,
        "ram_gb": hw.ram_gb,
        "vram_gb": hw.vram_gb,
        "vram_display": "unknown" if hw.vram_gb is None else f"{hw.vram_gb:.1f} GB",
        "vram_source": hw.vram_source,
        "disk_free_gb": hw.disk_free_gb,
        "runtimes": list(hw.runtimes),
        "running_servers": [dict(s) for s in hw.running_servers],
    }
    for key in ("ram_available_gb", "vram_free_gb"):
        value = _LAST_HARDWARE_DETAILS.get(key)
        if value is not None:
            out[key] = value
    return out


def _configured_endpoints(cfg_path: Path) -> tuple[list[str], dict]:
    """Read configured profile URLs/auth from `cfg_path` without mutating it.

    Returns `(profile_urls, auth_mapping)`; unreadable/invalid config is a
    silent no-op so setup still works on a fresh machine."""
    try:
        if not cfg_path.is_file():
            return [], {}
        text = cfg_path.read_text(encoding="utf-8-sig")
        flat, profiles = config_editor.validate_text(
            text, cfg_path.as_posix())
    except Exception:
        return [], {}
    urls: list[str] = []
    auth: dict = {}
    entries = [flat, *[body for body in profiles.values()
                        if isinstance(body, dict)]]
    for body in entries:
        base_url = str(body.get("base_url") or "").strip()
        if not base_url:
            continue
        if base_url not in urls:
            urls.append(base_url)
        key = str(body.get("api_key") or "").strip()
        if not key:
            env_name = str(body.get("api_key_env") or "").strip()
            if env_name:
                key = str(os.environ.get(env_name) or "").strip()
        if key:
            auth[servers.normalize_url(base_url)] = {
                "Authorization": f"Bearer {key}"}
    return urls, auth


def _lan_status(*, urls=(), lan_urls=(), profile_urls=(), ports=None,
                lan_consent: bool = False, lan_hosts=()) -> dict:
    """Describe LAN consent and which LAN candidates would be/were scanned."""
    try:
        probe_ports = discovery.DEFAULT_PORTS if ports is None else ports
        roots, skipped, scanned = discovery._candidate_plan(
            list(urls) + list(lan_urls), profile_urls, probe_ports,
            lan_consent=bool(lan_consent), lan_hosts=lan_hosts,
            lan_urls=())
    except Exception:
        skipped, scanned = [], []
    return {
        "consent": bool(lan_consent),
        "used": bool(lan_consent and scanned),
        "candidates": list(scanned),
        "skipped": list(skipped),
        "hosts": discovery._lan_host_list(lan_hosts)
        if lan_consent else [],
        "note": (
            "explicit LAN consent granted" if lan_consent
            else ("LAN candidates skipped without explicit consent"
                  if skipped else "loopback/local only; no LAN scan requested")),
    }


def _call_probe_hardware(*, discover: bool, lan_consent: bool = False,
                         lan_hosts=(), lan_urls=(), urls=(),
                         profile_urls=(), auth=None) -> HardwareProbe:
    """Call probe_hardware with optional LAN/profile args, staying compatible
    with older/simpler stubs that only accept `discover`."""
    extra: dict = {}
    if lan_consent:
        extra["lan_consent"] = True
    if lan_hosts:
        extra["lan_hosts"] = tuple(lan_hosts)
    if lan_urls:
        extra["lan_urls"] = tuple(lan_urls)
    if urls:
        extra["urls"] = tuple(urls)
    if profile_urls:
        extra["profile_urls"] = tuple(profile_urls)
    if auth:
        extra["auth"] = auth
    if not extra:
        return probe_hardware(discover=discover)
    try:
        return probe_hardware(discover=discover, **extra)
    except TypeError:
        return probe_hardware(discover=discover)


def _find_running_server(hw: HardwareProbe, rt: str,
                         model: str = "") -> dict | None:
    matches = [srv for srv in hw.running_servers
               if str(srv.get("runtime") or "") == rt]
    wanted = str(model or "").strip()
    if wanted:
        for srv in matches:
            if wanted in [str(m) for m in (srv.get("models") or ())]:
                return srv
    return matches[0] if matches else None


def _setup_base_url(rec_choice: dict | None, running: dict | None,
                    runtime: str, model: str = "") -> str:
    """Resolve the endpoint setup persists and calibrates against.

    A detected live server wins over the static runtime default, while an
    explicit non-default endpoint from the recommendation (profile URL or
    explicit override) is retained.
    """
    rt = _normalize_runtime(runtime) or runtime
    default_url = _RUNTIME_DEFAULT_URLS.get(
        rt, "http://127.0.0.1:11434/v1")
    default_key = discovery.normalize_url(default_url)
    rec_url = str((rec_choice or {}).get("base_url") or "").strip()
    running_url = str((running or {}).get("base_url") or "").strip()
    if rec_url:
        if discovery.normalize_url(rec_url) == default_key:
            if (running_url
                    and discovery.normalize_url(running_url) != default_key):
                return running_url
        return rec_url
    if running_url:
        return running_url
    return default_url


def _resolve_setup_model_in_text(text: str, label, model: str) -> str:
    """Resolve an explicit `setup --model` value that names an existing
    profile in `text` to that profile's real server model id.

    A scan registers sanitized profile names like
    `qwen3_5-4b-3d-coder-q8-0` while the server's real id (which calibration
    and doctor must use) is `Qwen3.5-4B-3D-Coder-Q8_0`. Passing the profile
    name to `setup --model` used to append a bogus lowercase profile whose
    model the server 404s; resolving it here reuses the scanned profile.
    """
    requested = str(model or "").strip()
    if not requested or not str(text or "").strip():
        return requested
    try:
        _flat, profiles = config_editor.validate_text(text, str(label))
    except config.ConfigError:
        return requested
    body = profiles.get(requested)
    if not isinstance(body, dict):
        low = requested.lower()
        for name, candidate in profiles.items():
            if str(name).lower() == low and isinstance(candidate, dict):
                body = candidate
                break
    real = str((body or {}).get("model") or "").strip()
    return real or requested


def _resolve_setup_model_reference(target: Path, model: str) -> str:
    """File wrapper for :func:`_resolve_setup_model_in_text` (best effort)."""
    requested = str(model or "").strip()
    if not requested or not target.is_file():
        return requested
    try:
        existing = target.read_text(encoding="utf-8-sig")
    except OSError:
        return requested
    return _resolve_setup_model_in_text(existing, target, requested)


def _write_setup_config(
    target: Path,
    *,
    base_url: str,
    model: str,
    tier: str,
    vram_gb: int,
    runtime: str,
    offline: bool = False,
) -> tuple[bool, str, str]:
    """Write or update `target` with the selected profile. Returns (ok, profile_name, error).

    The selected local model's profile always becomes `default_profile`, so
    `setup --model <id>` switches away from a previously scanned default (for
    example a 27B model) and `pedacito doctor` probes what setup selected.
    An explicit `model` matching an existing profile name resolves to that
    profile's real server model id.

    With ``offline=True`` the two network-warm settings are pinned off in the
    same write: ``check_for_updates`` (PyPI) and
    ``auto_refresh_model_catalog`` (models.dev).  The result is a config that
    never makes an outbound call on its own.
    """
    try:
        existing = (target.read_text(encoding="utf-8-sig")
                    if target.is_file() else "")
    except OSError as exc:
        return False, "", f"Cannot read {target.as_posix()}: {exc}"
    model = _resolve_setup_model_in_text(existing, target, model)

    provider = _RUNTIME_PROVIDERS.get(runtime, "")
    entry = {
        "base_url": base_url,
        "model": model,
        "tier": tier,
        "vram_gb": vram_gb,
        "provider": provider,
        "server_label": runtime,
    }
    try:
        if not existing.strip():
            extra: dict = {"provider": provider} if provider else {}
            text, profile_name = config_editor.starter_config_text(
                base_url, model, tier=tier, vram_gb=vram_gb,
                extra=extra, template=config.TEMPLATE)
        else:
            text = config_editor.upsert_profiles(existing, [entry])
            _flat, profiles = config_editor.validate_text(text, target.as_posix())
            norm_target = servers.normalize_url(base_url)
            profile_name = ""
            for pname, body in profiles.items():
                p_url = str(body.get("base_url") or _flat.get("base_url") or "")
                if str(body.get("model") or "") == model and servers.normalize_url(p_url) == norm_target:
                    profile_name = pname
                    break
            if not profile_name:
                profile_name = next(iter(profiles), "default")
            if profile_name:
                text = config_editor.set_values(
                    text, {"default_profile": profile_name})

        if offline:
            text = config_editor.set_values(
                text,
                {"check_for_updates": False,
                 "auto_refresh_model_catalog": False},
            )
        config_editor.validate_text(text, target.as_posix())
    except config.ConfigError as exc:
        # A pre-existing malformed config must never traceback or be
        # overwritten: return a structured config_write failure so setup can
        # report the path and a recovery action.
        return False, "", (
            f"Cannot update {target.as_posix()}: {exc}. "
            "The existing config was left untouched; fix the invalid TOML "
            "or rebuild the file before re-running setup."
        )

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            backup = target.with_name(target.name + ".bak")
            backup.write_bytes(target.read_bytes())
        fileio.write_bytes(target, text.encode("utf-8"))
    except OSError as exc:
        return False, "", f"Failed to write {target.as_posix()}: {exc}"

    return True, profile_name, ""


def _hosted_presets() -> tuple[dict, ...]:
    """The hosted-provider quick-add catalog (one source of truth: the GUI's
    presets), plus a `custom` entry for any OpenAI-compatible endpoint."""
    try:
        from . import providers as providers_mod
        presets = list(providers_mod.provider_presets())
    except Exception:
        presets = []
    return tuple(presets)


def _prompt_hosted_provider(ask_fn) -> dict:
    """Interactive step-1 Hosted Provider onboarding (CLI-02 / F-04): pick a
    provider preset (Mistral, DeepSeek, Gemini, OpenAI, Qwen/DashScope,
    OpenRouter, or a custom OpenAI-compatible URL), a model, and an
    `api_key_env` or OS keyring credential slot -- never asking for GPU VRAM."""
    presets = _hosted_presets()
    print("Hosted API providers:", file=sys.stdout)
    for i, p in enumerate(presets, 1):
        print(f"  {i}) {p['label']}  ({p['base_url']})", file=sys.stdout)
    custom_idx = len(presets) + 1
    print(f"  {custom_idx}) Custom OpenAI-compatible endpoint", file=sys.stdout)
    ans = str(ask_fn(
        f"Choose a provider [1-{custom_idx}, default 1]: ") or "1").strip()
    preset: dict = {}
    if ans.isdigit() and 1 <= int(ans) <= len(presets):
        preset = presets[int(ans) - 1]
    elif ans and ans != str(custom_idx):
        preset = {"id": str(ans).strip().lower(), "label": str(ans).strip(),
                  "base_url": "", "api_key_env": "", "model": ""}

    base_url = str(preset.get("base_url") or "")
    if not base_url:
        base_url = str(ask_fn(
            "API base URL (e.g. https://api.example.com/v1): ") or "").strip()
        if not base_url:
            raise config.ConfigError("A hosted provider needs a base URL.")
    model_default = str(preset.get("model")
                        or (preset.get("models") or [""])[0] or "")
    model_prompt = f"Model name [{model_default}]: " if model_default \
        else "Model name: "
    model = str(ask_fn(model_prompt) or "").strip() or model_default
    if not model:
        raise config.ConfigError("A hosted provider needs a model id.")

    provider = str(preset.get("provider") or preset.get("id") or "").strip()
    env_hint = str(preset.get("api_key_env") or "").strip()
    env_prompt = "Env var holding the API key (blank = store in the OS keyring)"
    if env_hint:
        env_prompt += f" [{env_hint}]"
    env = str(ask_fn(env_prompt + ": ") or "").strip()
    keyring = ""
    cred_id = ""
    credential: dict | None = None
    if env:
        pass
    else:
        # OS keyring path: prompt for the secret (never echo it) and record a
        # named credential slot so the key never lands in config.toml.
        from . import secrets_store
        try:
            secret = getpass.getpass("Paste the API key (input hidden): ").strip()
        except (EOFError, KeyboardInterrupt):
            secret = ""
        if not secret:
            raise config.ConfigError("No API key entered; storage cancelled.")
        slug = re.sub(r"[^A-Za-z0-9]+", "_", model).strip("_").lower() or "default"
        cred_id = f"{provider or 'custom'}:{slug}"
        try:
            keyring = secrets_store.store_named_credential(cred_id, secret)
        except secrets_store.SecretStoreError as exc:
            raise config.ConfigError(
                f"Could not store the key in the OS keyring: {exc}. "
                "Install `pedacito[keyring]` or re-run and give an env var.")
        credential = {
            "id": cred_id,
            "spec": {
                "provider": provider,
                "label": str(preset.get("label") or provider),
                "api_key_keyring": keyring,
                "billing_mode": "payg",
            },
        }

    return {
        "base_url": base_url,
        "model": model,
        "provider": provider,
        "api_key_env": env,
        "api_key_ref": cred_id or "",
        "credential": credential,
    }


def _write_hosted_config(
    target: Path,
    *,
    base_url: str,
    model: str,
    provider: str,
    api_key_env: str,
    api_key_ref: str,
    credential: dict | None,
) -> tuple[bool, str, str]:
    """Write a hosted provider profile (NO ``vram_gb``) and, for the keyring
    path, a ``[credentials.<id>]`` table plus ``api_key_ref``. Returns
    (ok, profile_name, error)."""
    try:
        existing = (target.read_text(encoding="utf-8-sig")
                    if target.is_file() else "")
    except OSError as exc:
        return False, "", f"Cannot read {target.as_posix()}: {exc}"

    entry = {
        "base_url": base_url,
        "model": model,
        "tier": "hosted",
    }
    if provider:
        entry["provider"] = provider
    # WP-91104: a hosted setup import carries the provider table's cache mode
    # plus the signed catalog's verified pricing, so strict_cost_budget works
    # out of the box (no unknown_pricing stop, no manual TOML pricing edit).
    try:
        from . import providers as _providers
        entry.update(_providers.profile_overrides(base_url, model))
        from . import model_catalog as _model_catalog
        entry.update(_model_catalog.verified_profile_prices(base_url, model))
    except Exception:
        pass
    if api_key_env:
        entry["api_key_env"] = api_key_env
    elif api_key_ref:
        entry["api_key_ref"] = api_key_ref

    try:
        if not existing.strip():
            extra: dict = {}
            if provider:
                extra["provider"] = provider
            if api_key_env:
                extra["api_key_env"] = api_key_env
            elif api_key_ref:
                extra["api_key_ref"] = api_key_ref
            text, profile_name = config_editor.starter_config_text(
                base_url, model, tier="hosted", vram_gb=None,
                extra=extra, template=config.TEMPLATE)
        else:
            text = config_editor.upsert_profiles(existing, [entry])
            _flat, profiles = config_editor.validate_text(text, target.as_posix())
            profile_name = ""
            norm_target = servers.normalize_url(base_url)
            for pname, body in profiles.items():
                p_url = str(body.get("base_url")
                            or _flat.get("base_url") or "")
                if str(body.get("model") or "") == model \
                        and servers.normalize_url(p_url) == norm_target:
                    profile_name = pname
                    break
            if not profile_name:
                profile_name = next(iter(profiles), "default")
            current_default = str(_flat.get("default_profile") or "").strip()
            if not current_default or current_default not in profiles:
                text = config_editor.set_values(
                    text, {"default_profile": profile_name})

        if credential and isinstance(credential, dict) and credential.get("id"):
            text = config_editor._set_table_values(
                text, ("credentials", str(credential["id"])),
                dict(credential.get("spec") or {}))

        config_editor.validate_text(text, target.as_posix())
    except config.ConfigError as exc:
        return False, "", (
            f"Cannot update {target.as_posix()}: {exc}. "
            "The existing config was left untouched; fix the invalid TOML "
            "or rebuild the file before re-running setup."
        )

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            backup = target.with_name(target.name + ".bak")
            backup.write_bytes(target.read_bytes())
        fileio.write_bytes(target, text.encode("utf-8"))
    except OSError as exc:
        return False, "", f"Failed to write {target.as_posix()}: {exc}"

    return True, profile_name, ""



_PRACTICE_CALC = (
    '"""Practice fixture for the first verified edit."""\n\n\n'
    'def add(a, b):\n'
    '    """Return the sum of a and b."""\n'
    '    return a - b\n'
)
_PRACTICE_TEST = (
    'import unittest\n\n'
    'from calc import add\n\n\n'
    'class TestAdd(unittest.TestCase):\n'
    '    def test_add(self):\n'
    '        self.assertEqual(add(2, 3), 5)\n\n\n'
    'if __name__ == "__main__":\n'
    '    unittest.main()\n'
)
_PRACTICE_TASK = ("Fix calc.py so add(a, b) returns a + b. Reply with "
                  "exactly one SEARCH/REPLACE edit block for calc.py.")
_PRACTICE_PROMPT = (
    "Fix the bug in calc.py. Reply with EXACTLY one edit block in this form "
    "and no prose:\n"
    "--- FILE: calc.py\n"
    "<<<<<<< SEARCH\n"
    "<exact old lines>\n"
    "=======\n"
    "<new lines>\n"
    ">>>>>>> REPLACE\n\n"
    "Current calc.py:\n"
    "----------------\n"
)


def _run_python_test(root: Path, timeout: float = 30.0) -> dict:
    """Run the disposable fixture's independent stdlib test in `root`."""
    argv = [sys.executable, "-B", "-m", "unittest",
            "test_calc.TestAdd.test_add"]
    started = time.monotonic()
    try:
        sp = subprocess.run(
            argv, cwd=str(root), shell=False, capture_output=True,
            text=True, encoding="utf-8", errors="replace",
            timeout=max(1.0, float(timeout or 30.0)))
        elapsed = time.monotonic() - started
        output = ((sp.stderr or "") + (sp.stdout or "")).strip()
        return {
            "ran": True,
            "ok": sp.returncode == 0,
            "exit_code": int(sp.returncode),
            "command": argv,
            "elapsed_seconds": round(elapsed, 6),
            "output_preview": output[-1000:],
        }
    except (OSError, subprocess.SubprocessError) as exc:
        elapsed = time.monotonic() - started
        return {
            "ran": False,
            "ok": False,
            "exit_code": None,
            "command": argv,
            "elapsed_seconds": round(elapsed, 6),
            "output_preview": "",
            "error": f"{type(exc).__name__}: {str(exc)[:300]}",
        }


def _sha256_file(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return ""


def _apply_practice_reply(root: Path, reply: str) -> tuple[list[str], list[dict]]:
    """Parse and apply one model reply with the real edit engine."""
    from . import edits as edits_mod
    parsed = edits_mod.parse_edits(reply or "")
    results = edits_mod.apply_edits(root, parsed, backup=False) if parsed else []
    changed: list[str] = []
    details: list[dict] = []
    for res in results:
        ok = bool(getattr(res, "ok", False))
        file = str(getattr(res, "file", "") or "")
        details.append({
            "ok": ok,
            "file": file,
            "message": str(getattr(res, "message", "") or "")[:400],
            "diff": str(getattr(res, "diff", "") or "")[:2000],
        })
        if ok and file and file not in changed:
            changed.append(file)
    return changed, details


def run_disposable_practice(client=None, *, edit_fn=None, cfg=None,
                            base_url: str = "", model: str = "",
                            provider: str = "", vram_gb: int = 8,
                            tier: str = "small", runtime: str = "",
                            workspace_root: Path | None = None,
                            keep_workspace: bool = False,
                            timeout: float = 60.0) -> dict:
    """Run a real disposable edit, independent test and Undo.

    Creates an isolated temporary project with a buggy ``calc.py`` and a
    failing stdlib test, snapshots it through the real checkpoint engine,
    applies an edit (from ``edit_fn`` or a one-shot local-model reply through
    the real SEARCH/REPLACE edit engine), runs the independent test, then calls
    the real ``undo_last_run`` path and verifies the pristine bytes are back.
    The workspace is deleted afterwards unless ``keep_workspace=True``.

    Only local inference is allowed: a hosted ``base_url`` is refused so a
    setup practice never spends hosted credit. The result carries separate
    ``coding``, ``test`` and ``undo`` timings and a concrete ``next_action``
    when blocked or failed."""
    result: dict = {
        "ok": False,
        "disposable": True,
        "workspace": "",
        "cleaned_up": False,
        "task": _PRACTICE_TASK,
        "method": "",
        "edit": {"ok": False, "changed_files": [], "results": []},
        "test": {"ran": False, "ok": False},
        "baseline_test": {"ran": False, "ok": False},
        "undo": {"ok": False, "restored": [], "pristine_restored": False},
        "verdict": {},
        "pristine_restored": False,
        "timings": {"coding": 0.0, "test": 0.0, "undo": 0.0},
        "error": "",
        "next_action": "",
    }
    effective_cfg = cfg
    if edit_fn is None:
        if client is None:
            if not (base_url or model):
                result["error"] = ("No local model client or edit callback "
                                   "is available for the practice task.")
                result["next_action"] = (
                    "Configure a local model with `pdc setup --yes`, then "
                    "re-run the practice task (no hosted inference).")
                return result
            check_url = str(base_url or "http://127.0.0.1:11434/v1")
            try:
                local = config._endpoint_is_local(check_url, provider)
            except Exception:
                local = False
            if not local:
                result["error"] = (
                    "Practice edits require a local model endpoint; refusing "
                    f"hosted URL {check_url!r} (zero hosted inference).")
                result["next_action"] = (
                    "Point setup at a local/LAN server with explicit consent, "
                    "then re-run.")
                return result
            effective_cfg = config.Config()
            effective_cfg.base_url = check_url
            effective_cfg.model = str(model or "")
            effective_cfg.vram_gb = max(1, int(vram_gb or 8))
            effective_cfg.tier = str(tier or "small")
            effective_cfg.provider = provider or _RUNTIME_PROVIDERS.get(
                _normalize_runtime(runtime), "")
            effective_cfg.timeout = 30.0
            effective_cfg.load_wait_seconds = 15
            try:
                client = LLMClient(effective_cfg)
            except Exception as exc:
                result["error"] = f"Could not create local client: {exc}"
                result["next_action"] = (
                    "Check the local server with `pdc config --check`, then "
                    "re-run the practice task.")
                return result
        elif effective_cfg is not None:
            try:
                if not config._endpoint_is_local(
                        effective_cfg.base_url,
                        getattr(effective_cfg, "provider", "")):
                    result["error"] = (
                        "Practice edits require a local model endpoint; "
                        "refusing hosted inference.")
                    result["next_action"] = (
                        "Configure a local model profile and re-run.")
                    return result
            except Exception:
                pass

    root = (Path(workspace_root).expanduser()
            if workspace_root is not None
            else Path(tempfile.mkdtemp(prefix="pedacito-practice-")))
    result["workspace"] = root.as_posix()
    result["method"] = ("callback" if edit_fn is not None
                        else "local_model_edit")
    try:
        root.mkdir(parents=True, exist_ok=True)
        calc = root / "calc.py"
        test_file = root / "test_calc.py"
        calc.write_text(_PRACTICE_CALC, encoding="utf-8")
        test_file.write_text(_PRACTICE_TEST, encoding="utf-8")
        pristine_calc = calc.read_bytes()
        pristine_test = test_file.read_bytes()
        pristine_sha = hashlib.sha256(pristine_calc).hexdigest()

        from . import checkpoints, diagnostics
        before = diagnostics.snapshot_existing_behavior(
            root, files=["calc.py", "test_calc.py"])

        baseline = _run_python_test(root, timeout=min(timeout, 30.0))
        result["baseline_test"] = baseline
        if baseline.get("ran") and baseline.get("ok"):
            result["error"] = (
                "Practice fixture was already passing before the edit; the "
                "independent test is not meaningful.")
            result["next_action"] = "Report this fixture bug to Pedacito."
            return result

        baseline_cp = checkpoints.ensure_baseline(
            root, "practice baseline")
        result["baseline_checkpoint"] = (
            baseline_cp.get("id") if isinstance(baseline_cp, dict) else "")

        coding_started = time.monotonic()
        reply = ""
        applied_details: list[dict] = []
        changed: list[str] = []
        if edit_fn is not None:
            outcome = edit_fn(root)
            if isinstance(outcome, str):
                reply = outcome
                changed, applied_details = _apply_practice_reply(root, reply)
            elif isinstance(outcome, dict):
                reply = str(outcome.get("reply") or "")
                if outcome.get("changed_files") is not None:
                    changed = [str(x) for x in outcome.get("changed_files") or []]
                elif outcome.get("apply_reply"):
                    changed, applied_details = _apply_practice_reply(root, reply)
                elif reply:
                    changed, applied_details = _apply_practice_reply(root, reply)
            elif isinstance(outcome, (list, tuple)):
                changed = [str(x) for x in outcome]
            if not reply:
                reply = str(
                    (outcome or {}).get("reply")
                    if isinstance(outcome, dict) else "") or ""
        else:
            messages = [
                {"role": "system",
                 "content": "You are a precise local coding model. Reply "
                            "with only the requested SEARCH/REPLACE block."},
                {"role": "user",
                 "content": _PRACTICE_PROMPT + _PRACTICE_CALC},
            ]
            try:
                reply = str(one_shot_completion(
                    client, messages, max_tokens=512, stream=False,
                    disable_thinking=True) or "")
            except Exception as exc:
                result["error"] = (
                    f"Model edit request failed: {type(exc).__name__}: "
                    f"{str(exc)[:300]}")
                result["next_action"] = (
                    "Check the server with `pdc config --check`, then try "
                    "`pdc setup` again; the configuration was written.")
                return result
            changed, applied_details = _apply_practice_reply(root, reply)
        coding_seconds = round(time.monotonic() - coding_started, 6)
        result["timings"]["coding"] = coding_seconds

        if not changed:
            # Infer a direct callback's changed files from hashes.
            for rel in ("calc.py", "test_calc.py"):
                old = (before.get("files") or {}).get(rel, {}).get("sha256", "")
                if old and old != _sha256_file(root / rel):
                    changed.append(rel)
        result["edit"] = {
            "ok": bool(changed) and all(
                d.get("ok") for d in applied_details) if applied_details
            else bool(changed),
            "changed_files": changed,
            "results": applied_details,
            "reply_preview": reply[:400],
        }
        if not changed:
            result["error"] = (
                "The model reply produced no applicable calc.py edit.")
            result["next_action"] = (
                "Choose a model with a reliable edit format (run "
                "`pdc calibrate`), or fix `calc.py` manually and re-run.")
            return result

        post_cp = checkpoints.create_checkpoint(
            root, "practice edit", mode="task")
        result["edit_checkpoint"] = (
            post_cp.get("id") if isinstance(post_cp, dict) else "")

        test_started = time.monotonic()
        test_result = _run_python_test(root, timeout=min(timeout, 30.0))
        result["timings"]["test"] = round(
            max(0.0, time.monotonic() - test_started), 6)
        result["test"] = test_result
        verdict = diagnostics.verify_first_edit(
            root, before=before, task=_PRACTICE_TASK, reply=reply,
            changed_files=changed,
            verification={"ran": test_result.get("ran"),
                          "ok": test_result.get("ok")})
        result["verdict"] = verdict

        undo_started = time.monotonic()
        try:
            undo = checkpoints.undo_last_run(root, force=False)
        except Exception as exc:
            undo = {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}
        result["timings"]["undo"] = round(
            time.monotonic() - undo_started, 6)
        restored_sha = _sha256_file(calc)
        pristine = (restored_sha == pristine_sha
                    and test_file.read_bytes() == pristine_test)
        restored = []
        if undo.get("ok"):
            restored = list(undo.get("restored") or undo.get("files") or [])
            if not restored and "calc.py" in str(undo):
                restored = ["calc.py"]
        result["undo"] = {
            "ok": bool(undo.get("ok")),
            "restored": restored,
            "pristine_restored": pristine,
            "detail": str(undo.get("detail") or "")[:300],
            "checkpoint_id": str(undo.get("from") or ""),
            "undone_to": str(undo.get("undone_to") or ""),
        }
        result["pristine_restored"] = bool(pristine)
        ok = bool(result["edit"]["ok"] and test_result.get("ran")
                  and test_result.get("ok") and verdict.get("ok")
                  and undo.get("ok") and pristine)
        result["ok"] = ok
        if not ok:
            if not test_result.get("ok"):
                result["next_action"] = (
                    "The plan edit did not pass the independent test; run "
                    "`pdc calibrate` or choose a stronger local model.")
            elif not undo.get("ok") or not pristine:
                result["next_action"] = (
                    "Undo did not restore the disposable baseline; inspect "
                    "`pdc checkpoints` before trusting edits.")
            elif verdict and not verdict.get("ok"):
                result["next_action"] = (
                    "The edit failed verification: "
                    + "; ".join(verdict.get("violations") or [])[:300])
            else:
                result["next_action"] = (
                    "Re-run setup with a different local model or check the "
                    "server with `pdc doctor`.")
        return result
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {str(exc)[:400]}"
        result["next_action"] = (
            "Inspect the error and re-run `pdc setup`; use the manual/offline "
            "path if the local server is unavailable.")
        return result
    finally:
        if not keep_workspace:
            shutil.rmtree(root, ignore_errors=True)
            result["cleaned_up"] = not root.exists()


def _calibrate_and_smoke(
    *,
    base_url: str,
    model: str,
    vram_gb: int,
    tier: str,
    runtime: str,
    skip_smoke: bool,
    max_seconds: float | None = None,
    setup_deadline: float | None = None,
    deadline: float | None = None,
    progress=None,
) -> tuple[dict, dict]:
    stage_start = time.monotonic()
    overall_deadline = (setup_deadline if setup_deadline is not None
                        else deadline)
    if max_seconds is not None:
        try:
            stage_seconds = max(0.1, float(max_seconds))
        except (TypeError, ValueError):
            stage_seconds = 30.0
        rel_deadline = stage_start + stage_seconds
        overall_deadline = (rel_deadline if overall_deadline is None
                            else min(overall_deadline, rel_deadline))

    cfg = config.Config()
    cfg.base_url = base_url
    cfg.model = model
    cfg.vram_gb = max(1, int(vram_gb))
    cfg.tier = tier
    cfg.provider = _RUNTIME_PROVIDERS.get(runtime, "")
    cfg.timeout = 30.0
    cfg.load_wait_seconds = 15
    if overall_deadline is not None:
        remaining = max(0.1, overall_deadline - time.monotonic())
        cfg.timeout = min(cfg.timeout, remaining)
        cfg.load_wait_seconds = max(1, min(int(cfg.load_wait_seconds),
                                            max(1, int(remaining))))
        try:
            cfg._task_deadline = overall_deadline
        except Exception:
            pass

    cal_info: dict = {"ok": False, "skipped": True, "reason": "server not reachable"}
    smoke_info: dict = (
        {"ok": True, "skipped": True, "reason": "--skip-smoke"}
        if skip_smoke
        else {"ok": False, "skipped": True, "reason": "server not reachable"}
    )

    stage = "check"
    try:
        client = LLMClient(cfg)
        client.check(warn=False)
        stage = "warmup"
        client.warmup()
    except (LLMError, OSError, ValueError) as exc:
        label = "server not reachable" if stage == "check" else "model warmup failed"
        reason = f"{label}: {str(exc)[:160]}"
        if "budget_exhausted" in str(exc).lower() or "deadline" in str(exc).lower():
            reason = f"setup budget exhausted during {stage}: {str(exc)[:160]}"
        cal_info["failed_stage"] = stage
        cal_info["reason"] = reason
        if not skip_smoke:
            smoke_info["reason"] = reason
        return cal_info, smoke_info

    # The calibration budget is what remains of the WHOLE setup deadline after
    # warmup/check, minus smoke + retry/teardown reserves. Capping at the
    # first-use budget keeps setup comfortably inside the frozen 120s deadline.
    now = time.monotonic()
    if overall_deadline is not None:
        remaining_total = max(0.0, overall_deadline - now)
        reserve = SETUP_CALIBRATION_DEADLINE_RESERVE
        if not skip_smoke:
            reserve += SETUP_SMOKE_RESERVE_SECONDS
        # A short overall budget should still leave some slice for probes
        # instead of spending the whole remainder on reserves.
        reserve = min(reserve, max(0.0, remaining_total * 0.35))
        cal_budget = max(0.0, remaining_total - reserve)
        cal_budget = min(cal_budget, SETUP_FIRST_USE_CALIBRATION_BUDGET)
    else:
        cal_budget = SETUP_FIRST_USE_CALIBRATION_BUDGET
    cal_deadline = time.monotonic() + cal_budget

    try:
        from . import isolation as _isolation
        cal_kwargs = dict(
            verbose=False, quick=True, budget_seconds=cal_budget,
            deadline=cal_deadline, bounded=True,
            source="setup_first_use")
        if callable(progress):
            try:
                card = modelcard.calibrate(
                    client, cfg, progress=progress, **cal_kwargs)
            except TypeError as exc:
                if "progress" not in str(exc):
                    raise
                card = modelcard.calibrate(client, cfg, **cal_kwargs)
        else:
            card = modelcard.calibrate(client, cfg, **cal_kwargs)
        with _isolation.owner_config_change():
            card_path = modelcard.save_card(card)
        prov = card.get("provenance") if isinstance(card, dict) else {}
        prov = prov if isinstance(prov, dict) else {}
        cal_info = {
            "ok": True,
            "skipped": False,
            "path": Path(card_path).as_posix(),
            "overall": (card.get("measured") or {}).get("overall"),
            "bounded": True,
            "budget_seconds": round(float(cal_budget), 3),
            "provenance": prov,
            "probe_status": card.get("probe_status") or {},
            "measured": list(prov.get("measured") or []),
            "unavailable": list(prov.get("unavailable") or []),
            "deferred": list(prov.get("deferred") or []),
            "partial": bool(prov.get("deferred")
                            or prov.get("unavailable")),
        }
    except Exception as exc:
        cal_info = {
            "ok": False,
            "skipped": False,
            "bounded": True,
            "budget_seconds": round(float(cal_budget), 3),
            "error": f"{type(exc).__name__}: {str(exc)[:160]}",
        }

    if not skip_smoke:
        smoke_remaining = (max(0.0, overall_deadline - time.monotonic())
                           if overall_deadline is not None else None)
        if smoke_remaining is not None and smoke_remaining <= 0.05:
            smoke_info = {
                "ok": False,
                "skipped": True,
                "reason": "setup budget exhausted before smoke task",
            }
        else:
            if smoke_remaining is not None:
                cfg.timeout = min(30.0, max(0.1, smoke_remaining))
                try:
                    cfg._task_deadline = overall_deadline
                except Exception:
                    pass
            try:
                reply = one_shot_completion(
                    client,
                    [{"role": "user", "content": "Reply with OK."}],
                    max_tokens=16,
                    stream=False,
                    disable_thinking=True,
                )
                reply_text = str(reply or "").strip()
                smoke_info = {
                    "ok": reply_text.casefold() in ("ok", "ok.", "ok!"),
                    "skipped": False,
                    "reply_preview": reply_text[:80],
                }
                if not smoke_info["ok"]:
                    smoke_info["error"] = ("Expected OK; received a different reply."
                                           if reply_text else "Model returned no answer.")
            except Exception as exc:
                smoke_info = {
                    "ok": False,
                    "skipped": False,
                    "error": f"{type(exc).__name__}: {str(exc)[:160]}",
                }

    return cal_info, smoke_info


def _announce_interactive(hw: HardwareProbe,
                          recs: tuple[ModelRecommendation, ...],
                          running: tuple[dict, ...],
                          out=None) -> None:
    """Print detected hardware, runtimes, running servers and the numbered
    tier/model choices BEFORE any prompt, so an interactive user actually sees
    the [1-N] options before being asked (CLI-02)."""
    out = out or sys.stdout

    def say(s=""):
        print(s, file=out)

    say("Detected hardware:")
    say(f"  OS      : {hw.os_name} / {hw.arch}")
    say(f"  RAM     : {hw.ram_gb:.1f} GB")
    vram = "unknown" if hw.vram_gb is None else f"{hw.vram_gb:.1f} GB"
    say(f"  VRAM    : {vram} (source: {hw.vram_source})")
    say(f"  Disk    : {hw.disk_free_gb:.1f} GB free")
    say(f"  Runtimes: {', '.join(hw.runtimes) or '(none detected on PATH)'}")
    if running:
        say("Running local model servers:")
        for i, srv in enumerate(running, 1):
            models = ", ".join(srv.get("models") or ()) or "(none listed)"
            say(f"  {i}) {srv.get('label')}  {srv.get('base_url')}  ({models})")
    say("\nRecommended local models (offline):")
    for i, rec in enumerate(recs, 1):
        say(f"  {i}) [{rec.tier}] {rec.model_id} ({rec.runtime}, {rec.quant}, "
            f"ctx {rec.context_tokens}, {rec.expected_tok_s}) -- {rec.reason}")
    say(f"{i18n.t('cli.setup.prefer_4b_prompt')} "
        "(type 4b at the tier prompt, or re-run with --prefer-4b / "
        "--max-size-gb N for a smaller model)")
    say()


def _prompt_interactive_choice(
    hw: HardwareProbe,
    recs: tuple[ModelRecommendation, ...],
    explicit_runtime: str,
    explicit_model: str,
    ask_fn,
    prefer_4b: bool = False,
) -> tuple[str, str, str, str]:
    rt = _pick_runtime(hw, explicit_runtime)
    running = _find_running_server(hw, rt, explicit_model)
    default_rec = _default_recommendation(
        recs, vram_gb=hw.vram_gb, ram_gb=hw.ram_gb,
        prefer_4b=prefer_4b) or recs[-1]

    if explicit_model:
        chosen_model = explicit_model
        chosen_tier = config._guess_tier(chosen_model, {"model": chosen_model}) or default_rec.tier
    elif running and running.get("models"):
        models = list(running["models"])
        safe = pick_fit_model(models, vram_gb=hw.vram_gb, ram_gb=hw.ram_gb)
        chosen_model = safe if safe in models else str(models[0])
        chosen_tier = config._guess_tier(chosen_model, {"model": chosen_model}) or default_rec.tier
        if len(models) > 1:
            default_idx = models.index(chosen_model) + 1 if chosen_model in models else 1
            print(f"Models on {rt}:", file=sys.stdout)
            for i, m in enumerate(models, 1):
                tag = " [recommended]" if m == chosen_model else ""
                print(f"  {i}) {m}{tag}", file=sys.stdout)
            ans = str(ask_fn(f"Select model on {rt} [1-{len(models)}, default {default_idx} ({chosen_model})]: ") or "").strip()
            if ans.isdigit() and 1 <= int(ans) <= len(models):
                chosen_model = str(models[int(ans) - 1])
                chosen_tier = config._guess_tier(chosen_model, {"model": chosen_model}) or default_rec.tier
            elif ans:
                chosen_model = ans
                chosen_tier = config._guess_tier(chosen_model, {"model": chosen_model}) or default_rec.tier
    else:
        try:
            default_idx = list(recs).index(default_rec) + 1
        except ValueError:
            default_idx = len(recs)
        print("Recommended tiers:", file=sys.stdout)
        for i, r in enumerate(recs, 1):
            print(f"  {i}) {r.tier}: {r.model_id}", file=sys.stdout)
        ans = str(
            ask_fn(
                f"Choose recommended tier [1-{len(recs)}, default {default_idx} ({default_rec.tier}: {default_rec.model_id})] "
                "(type 4b for the smallest 4B-class model): "
            )
            or ""
        ).strip()
        if ans.isdigit() and 1 <= int(ans) <= len(recs):
            picked = recs[int(ans) - 1]
            chosen_model = picked.model_id
            chosen_tier = picked.tier
            rt = picked.runtime
        elif ans.lower() in ("4b", "small", "tiny"):
            # R13-010: an explicit 4B-class answer always wins over the
            # largest-fitting default, so a constrained user is not pushed
            # onto a 14B download.
            picked = _default_recommendation(
                recs, vram_gb=hw.vram_gb, ram_gb=hw.ram_gb,
                prefer_4b=True) or recs[0]
            chosen_model = picked.model_id
            chosen_tier = picked.tier
            rt = picked.runtime
        elif ans:
            chosen_model = ans
            chosen_tier = config._guess_tier(chosen_model, {"model": chosen_model}) or default_rec.tier
        else:
            chosen_model = default_rec.model_id
            chosen_tier = default_rec.tier
            rt = default_rec.runtime

    base_url = _setup_base_url({}, running, rt, chosen_model)
    return rt, chosen_model, chosen_tier, base_url


def router_cache_status() -> dict:
    """Offline readiness for the optional CPU semantic router (WP-8301).

    Reports whether ``pedacito[router]`` (model2vec + numpy) is importable and
    the exact pre-cache argv that would download the default bilingual model
    into the local cache for 100% offline routing. Purely local: it probes
    with ``importlib.util.find_spec`` and a ``dry_run`` argv -- it never
    imports model2vec/numpy and never touches the network.
    """
    from . import deps as deps_mod

    preview = deps_mod.cache_router_model(
        deps_mod.ROUTER_DEFAULT_MODEL, dry_run=True)
    installed = bool(preview.get("installed", False))
    return {
        "installed": installed,
        "model": str(preview.get("model") or ""),
        "pre_cache_argv": list(preview.get("argv") or []),
        "hint": (
            "Install with `pdc deps install router --yes`, then run the "
            "pre-cache command once while online to download the model for "
            "offline use."
        ),
    }


def _config_option(path: Path | str | None) -> str:
    if not path or Path(path) == Path(config.USER_CONFIG):
        return ""
    return f" --config {shlex.quote(Path(path).as_posix())}"


def _config_write_recovery(cfg_err: str, target_cfg: Path,
                           config_option: str) -> str:
    """Actionable next step for a failed config write, including broken TOML."""
    err = str(cfg_err or "")
    if "invalid TOML" in err or "left untouched" in err:
        path_q = shlex.quote(target_cfg.as_posix())
        return (
            f"Fix the invalid TOML in {target_cfg.as_posix()} (setup left "
            "it untouched) or restore it from backup, then retry "
            f"`pdc setup{config_option}`. To rebuild it interactively, run "
            f"`pdc config --setup --force --path {path_q}`."
        )
    return (
        "Check the config path and write permissions, then retry "
        f"`pdc setup{config_option}`."
    )


def run_setup(
    *,
    non_interactive: bool = False,
    runtime: str = "",
    model: str = "",
    skip_smoke: bool = False,
    yes: bool = False,
    dry_run: bool = False,
    config_path: Path | None = None,
    root: Path | None = None,
    input_fn=None,
    offline: Path | None = None,
    max_seconds: float | None = None,
    timeout: float | None = None,
    lan_consent: bool = False,
    lan_hosts=(),
    lan_urls=(),
    manual: bool = False,
    practice: bool = True,
    progress=None,
    prefer_4b: bool = False,
    max_size_gb: float | None = None,
) -> dict:
    """Guided setup wizard: probe hardware, recommend models, consent-gated
    pull/serve, write config, auto-calibrate, and optional smoke task.

    Every result exposes bounded per-stage timings (``timings`` as a
    stage -> bounded-seconds map, ``stage_timings`` with raw/bounded/budget
    details) and classifies any failure as a setup failure
    (``failure_kind == "setup"``, ``failed_stage``).  ``max_seconds`` (alias
    ``timeout``) optionally bounds the whole setup on a monotonic budget and
    returns a structured setup failure instead of running past it.
    """
    budget = timeout if timeout is not None else max_seconds
    parsed_budget: float | None = None
    if budget is not None:
        try:
            parsed_budget = float(budget)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"max_seconds must be a positive number: {budget!r}") from exc
        if parsed_budget <= 0:
            raise ValueError("max_seconds must be positive")
    timer = _SetupTimer(parsed_budget)
    try:
        raw = _run_setup_impl(
            non_interactive=non_interactive,
            runtime=runtime,
            model=model,
            skip_smoke=skip_smoke,
            yes=yes,
            dry_run=dry_run,
            config_path=config_path,
            root=root,
            input_fn=input_fn,
            offline=offline,
            lan_consent=lan_consent,
            lan_hosts=lan_hosts,
            lan_urls=lan_urls,
            manual=manual,
            practice=practice,
            _timer=timer,
            progress=progress,
            prefer_4b=prefer_4b,
            max_size_gb=max_size_gb,
        )
    except _SetupBudgetExceeded as exc:
        timer.record(exc.stage, 0.0, status="timeout")
        raw = {
            "ok": False,
            "dry_run": bool(dry_run),
            "failure_kind": "setup",
            "failed_stage": exc.stage,
            "error": (f"Setup exceeded the {parsed_budget:g}s budget "
                      f"during {exc.stage!r}."),
        }
    return _attach_setup_timings(raw, timer)


def _run_setup_impl(
    *,
    non_interactive: bool = False,
    runtime: str = "",
    model: str = "",
    skip_smoke: bool = False,
    yes: bool = False,
    dry_run: bool = False,
    config_path: Path | None = None,
    root: Path | None = None,
    input_fn=None,
    offline: Path | None = None,
    lan_consent: bool = False,
    lan_hosts=(),
    lan_urls=(),
    manual: bool = False,
    practice: bool = True,
    _timer: _SetupTimer | None = None,
    progress=None,
    prefer_4b: bool = False,
    max_size_gb: float | None = None,
) -> dict:
    """Body of :func:`run_setup` (timings are attached by the wrapper)."""
    timer = _timer or _SetupTimer()
    _validate_started = time.monotonic()
    if runtime and not _normalize_runtime(runtime):
        timer.mark("validate_runtime", _validate_started, status="error")
        return {
            "ok": False,
            "dry_run": bool(dry_run),
            "failed_stage": "validate_runtime",
            "error": f"Unsupported runtime {runtime!r}; choose ollama, lemonade, llama.cpp, or lmstudio.",
        }
    timer.mark("validate_runtime", _validate_started)

    offline_dir = Path(offline).expanduser() if offline is not None else None
    offline_info: dict | None = None
    if offline_dir is not None:
        from . import bundle as bundle_mod

        verified, errors = timer.run(
            "bundle_verify", bundle_mod.verify_bundle, offline_dir)
        offline_info = {
            "bundle_dir": offline_dir.as_posix(),
            "verified": bool(verified),
            "discover": False,
            "network_calls": 0,
            "errors": list(errors),
        }
        if not verified:
            return {
                "ok": False,
                "dry_run": bool(dry_run),
                "offline": offline_info,
                "discover": False,
                "network_calls": 0,
                "failed_stage": "bundle_verify",
                "error": "Offline bundle verification failed; nothing was "
                         "installed or configured.",
            }

    target_cfg = (Path(config_path) if config_path is not None
                  else Path(config.USER_CONFIG))
    if model:
        # `setup --model` may name a scanned profile (sanitized profile name)
        # instead of the server's real model id; resolve before calibration
        # and config writing so the scanned profile is reused, not duplicated.
        model = _resolve_setup_model_reference(target_cfg, model)
    config_option = _config_option(target_cfg)
    is_interactive = (
        offline_dir is None
        and not non_interactive
        and not dry_run
        and (input_fn is not None or sys.stdin.isatty())
    )
    effective_lan_consent = bool(lan_consent)
    lan_consent_prompted = False
    if (not effective_lan_consent and (lan_urls or lan_hosts)
            and is_interactive and not yes):
        ask_lan = input_fn if input_fn is not None else input
        try:
            answer = str(ask_lan(
                "Scan your local network (LAN) for model servers? "
                "This contacts private LAN hosts. [y/N]: ") or "").strip().lower()
        except (EOFError, KeyboardInterrupt):
            answer = ""
        effective_lan_consent = answer in ("y", "yes")
        lan_consent_prompted = True
    lan_consent = effective_lan_consent
    profile_urls, profile_auth = (
        ([], {}) if offline_dir is not None
        else _configured_endpoints(target_cfg))
    _LAST_HARDWARE_DETAILS.clear()
    hw = timer.run(
        "hardware_probe", _call_probe_hardware,
        discover=offline_dir is None,
        lan_consent=bool(lan_consent),
        lan_hosts=lan_hosts,
        lan_urls=lan_urls,
        profile_urls=profile_urls,
        auth=profile_auth,
    )
    chosen_rt = _pick_runtime(hw, runtime)
    recs = timer.run("recommend_models", recommend_models, hw,
                     runtime=chosen_rt, max_size_gb=max_size_gb)
    running = _find_running_server(hw, chosen_rt)
    default_rec = _default_recommendation(
        recs, vram_gb=hw.vram_gb, ram_gb=hw.ram_gb,
        prefer_4b=bool(prefer_4b)) or recs[-1]
    installed_models = list(detect_installed_models())
    onboarding = recommend_configuration(
        hw, runtime=chosen_rt, model=model,
        installed_models=installed_models,
        reachable_servers=hw.running_servers,
        disk_free_gb=hw.disk_free_gb,
        max_size_gb=max_size_gb, prefer_4b=bool(prefer_4b))
    lan_info = _lan_status(
        urls=[], lan_urls=lan_urls, profile_urls=profile_urls,
        ports=discovery.DEFAULT_PORTS, lan_consent=bool(lan_consent),
        lan_hosts=lan_hosts)
    lan_info["prompted"] = bool(lan_consent_prompted)

    proj_root = Path(root) if root is not None else Path.cwd()

    hosted_setup: dict | None = None
    _select_started = time.monotonic()
    if is_interactive and not yes:
        ask_fn = input_fn if input_fn is not None else input
        _announce_interactive(hw, recs, hw.running_servers)
        ans = str(ask_fn(
            "Choose setup type: [1] Local model server  "
            "[2] Hosted API provider (default 1): ") or "1").strip()
        if ans == "2":
            try:
                hosted_setup = _prompt_hosted_provider(ask_fn)
            except config.ConfigError as exc:
                timer.mark("select", _select_started, status="error")
                return {
                    "ok": False,
                    "dry_run": False,
                    "failed_stage": "select",
                    "hardware": _hardware_dict(hw),
                    "recommendations": _recs_payload(recs, hw),
                    "error": str(exc),
                }
            chosen_rt = str(hosted_setup.get("provider") or "openai")
            chosen_model = str(hosted_setup["model"])
            chosen_tier = "hosted"
            base_url = str(hosted_setup["base_url"])
        else:
            chosen_rt, chosen_model, chosen_tier, base_url = _prompt_interactive_choice(
                hw, recs, runtime, model, ask_fn, prefer_4b=bool(prefer_4b)
            )
        running = _find_running_server(hw, chosen_rt, chosen_model)
    else:
        rec_choice = onboarding.get("recommended") or {}
        if model:
            chosen_model = str(model).strip()
            chosen_tier = config._guess_tier(chosen_model, {"model": chosen_model}) or default_rec.tier
        elif running and running.get("models"):
            running_models = list(running.get("models") or [])
            safe_pick = pick_fit_model(
                running_models, vram_gb=hw.vram_gb, ram_gb=hw.ram_gb)
            chosen_model = str(rec_choice.get("model_id")
                              or safe_pick or running_models[0])
            chosen_tier = str(rec_choice.get("tier")
                              or config._guess_tier(
                                  chosen_model,
                                  {"model": chosen_model})
                              or default_rec.tier)
        else:
            chosen_model = str(rec_choice.get("model_id")
                               or default_rec.model_id)
            chosen_tier = str(rec_choice.get("tier") or default_rec.tier)
            chosen_rt = str(rec_choice.get("runtime") or chosen_rt)
        running = _find_running_server(hw, chosen_rt, chosen_model)
        base_url = _setup_base_url(
            rec_choice, running, chosen_rt, chosen_model)
    timer.mark("select", _select_started)

    selection_advice = {
        **onboarding.get("recommended", {}),
        "runtime": chosen_rt,
        "model_id": chosen_model,
        "tier": chosen_tier,
        "base_url": base_url,
    }
    installation = installation_guidance(
        hw.os_name, rec=selection_advice, runtime=chosen_rt,
        model=chosen_model, tier=chosen_tier,
        disk_free_gb=hw.disk_free_gb)
    manual_info = manual_setup_path(
        hw.os_name, rec=selection_advice, config_path=target_cfg,
        offline_dir=offline_dir)
    onboarding_fields = {
        "recommendation": onboarding.get("recommended"),
        "recommendation_plan": onboarding,
        "alternatives": onboarding.get("alternatives", []),
        "recommendation_explanation": onboarding.get("explanation", ""),
        "warnings": onboarding.get("warnings", []),
        "installation": installation,
        "manual": manual_info,
        "lan": lan_info,
        "installed_models": installed_models,
        "reachable_servers": _hardware_dict(hw).get("running_servers", []),
        "prefer_4b": bool(prefer_4b),
        "max_size_gb": (float(max_size_gb)
                        if max_size_gb is not None else None),
    }

    running_models = list(running.get("models") or ()) if running else []
    model_already_present = chosen_model in running_models
    server_already_running = bool(running)
    supports_pull_serve = chosen_rt in ("ollama", "lemonade", "llama.cpp")

    selected = {
        "runtime": chosen_rt,
        "model": chosen_model,
        "tier": chosen_tier,
        "base_url": base_url,
        "config_path": target_cfg.as_posix(),
    }
    if hosted_setup is not None:
        selected["hosted"] = True
        selected["api_key_env"] = str(hosted_setup.get("api_key_env") or "")
        selected["api_key_ref"] = str(hosted_setup.get("api_key_ref") or "")
    else:
        selected["vram_gb"] = _conservative_vram_gb(hw)
        selected["vram_source"] = hw.vram_source
        rec_for_choice = onboarding.get("recommended") or {}
        srv_dirs = (hw.running_servers or ()) + tuple(
            onboarding.get("reachable_servers") or ())
        served_models = {
            str(m) for s in srv_dirs
            for m in (s.get("models") or ())}
        installed_now = bool(
            chosen_model in served_models
            or (str(rec_for_choice.get("model_id") or "") == chosen_model
                and rec_for_choice.get("installed_locally")))
        if installed_now:
            selected.update(discovery.install_fields(True))
        selected["requires_download"] = not installed_now

    if dry_run:
        _plan_started = time.monotonic()
        if offline_dir is not None:
            pull_plan = {"ok": True, "dry_run": True, "skipped": True,
                         "reason": "offline bundle: no model download"}
            serve_plan = {"ok": True, "dry_run": True, "skipped": True,
                          "reason": "offline bundle: no server launch"}
        elif manual:
            pull_plan = {"ok": True, "dry_run": True, "skipped": True,
                         "reason": "manual setup: no automatic download"}
            serve_plan = {"ok": True, "dry_run": True, "skipped": True,
                          "reason": "manual setup: no server launch"}
        else:
            pull_plan = timer.run(
                "plan",
                lambda: (
                    servers.pull_model(chosen_model, runtime=chosen_rt,
                                       dry_run=True)
                    if supports_pull_serve and not model_already_present
                    else {"ok": True, "dry_run": True, "skipped": True,
                          "reason": "already available or manual runtime"}
                ),
            ) if supports_pull_serve and not model_already_present else {
                "ok": True, "dry_run": True, "skipped": True,
                "reason": "already available or manual runtime"}
            serve_plan = timer.run(
                "plan",
                lambda: (
                    servers.serve_model(chosen_model, runtime=chosen_rt,
                                        dry_run=True, root=proj_root)
                    if supports_pull_serve and not server_already_running
                    else {"ok": True, "dry_run": True, "skipped": True,
                          "reason": "server already running or manual runtime"}
                ),
            ) if supports_pull_serve and not server_already_running else {
                "ok": True, "dry_run": True, "skipped": True,
                "reason": "server already running or manual runtime"}
        timer.mark("plan", _plan_started)
        router_info = timer.run("router", router_cache_status)
        result = {
            "ok": True,
            "dry_run": True,
            "hardware": _hardware_dict(hw),
            "recommendations": _recs_payload(recs, hw),
            "selected": selected,
            "pull": pull_plan,
            "serve": serve_plan,
            "config": {"written": False, "dry_run": True, "path": target_cfg.as_posix()},
            "calibration": {"ok": True, "skipped": True, "dry_run": True},
            "smoke": {"ok": True, "skipped": True, "dry_run": True},
            "practice": {"ok": True, "skipped": True, "dry_run": True,
                         "reason": "dry-run",
                         "disposable": True},
            "first_edit": {"ok": True, "skipped": True, "dry_run": True,
                           "reason": "dry-run",
                           "disposable": True},
            "next_action": onboarding.get("next_action", ""),
            "router": router_info,
            **onboarding_fields,
        }
        if offline_info is not None:
            result["offline"] = offline_info
            result["discover"] = False
            result["network_calls"] = 0
        return result

    if offline_dir is not None:
        # The explicit --offline flag is the consent to write the local
        # profile: no model is pulled, served or calibrated, and no prompt is
        # shown (there is nothing left to ask about).
        cfg_written, profile_name, cfg_err = timer.run(
            "config_write",
            _write_setup_config,
            target_cfg,
            base_url=base_url,
            model=chosen_model,
            tier=chosen_tier,
            vram_gb=_conservative_vram_gb(hw),
            runtime=chosen_rt,
            offline=True,
        )
        if not cfg_written:
            recovery = _config_write_recovery(cfg_err, target_cfg,
                                              config_option)
            return {
                "ok": False,
                "dry_run": False,
                "failed_stage": "config_write",
                "offline": offline_info,
                "discover": False,
                "network_calls": 0,
                "hardware": _hardware_dict(hw),
                "recommendations": _recs_payload(recs, hw),
                "selected": selected,
                "config": {
                    "written": False,
                    "path": target_cfg.as_posix(),
                    "error": cfg_err,
                },
                "error": cfg_err,
                "recovery": recovery,
                "next_action": recovery,
                **onboarding_fields,
            }
        return {
            "ok": True,
            "dry_run": False,
            "offline": offline_info,
            "discover": False,
            "network_calls": 0,
            "hardware": _hardware_dict(hw),
            "recommendations": _recs_payload(recs, hw),
            "selected": {**selected, "profile": profile_name},
            "pull": {"ok": True, "skipped": True,
                     "reason": "offline bundle: no model download"},
            "serve": {"ok": True, "skipped": True,
                      "reason": "offline bundle: no server launch"},
            "config": {
                "written": True,
                "path": target_cfg.as_posix(),
                "profile": profile_name,
                "offline": True,
                "check_for_updates": False,
                "auto_refresh_model_catalog": False,
            },
            "calibration": {"ok": True, "skipped": True,
                            "reason": "offline bundle"},
            "smoke": {"ok": True, "skipped": True,
                      "reason": "offline bundle"},
            "practice": {"ok": True, "skipped": True,
                         "reason": "offline bundle", "disposable": True},
            "first_edit": {"ok": True, "skipped": True,
                           "reason": "offline bundle", "disposable": True},
            "next_action": ("Verify the manual profile with "
                            "`pdc config --check` once the local server is "
                            "running; no network calls were made."),
            **onboarding_fields,
        }

    # Non-interactive (or non-TTY) without --yes refuses side effects.
    if not yes and not is_interactive:
        return {
            "ok": False,
            "refused": True,
            "dry_run": False,
            "failed_stage": "consent",
            "hardware": _hardware_dict(hw),
            "recommendations": _recs_payload(recs, hw),
            "selected": selected,
            "error": i18n.t("cli.setup.consent_required"),
            "next_action": ("Re-run with --yes to apply the recommendation, "
                            "or use --dry-run to preview; manual/offline "
                            "path is available via --offline or the config "
                            "snippet."),
            **onboarding_fields,
        }

    ask = input_fn if input_fn is not None else input

    def _ask_yes_no(prompt_text: str, default_yes: bool = False) -> bool:
        if yes:
            return True
        try:
            ans = str(ask(prompt_text) or "").strip().lower()
        except (EOFError, KeyboardInterrupt):
            return False
        if not ans:
            return default_yes
        return ans in ("y", "yes")

    # Consent-gated pull (only if needed and binary exists or user confirms)
    pull_result: dict = {"ok": True, "skipped": True, "reason": "model already available"}
    if manual:
        pull_result = {"ok": True, "skipped": True,
                       "reason": "manual setup: no automatic download"}
    elif supports_pull_serve and not model_already_present:
        if _ask_yes_no(f"Pull model '{chosen_model}' with {chosen_rt}? [y/N] ", default_yes=False):
            remaining = timer.remaining()
            pull_kwargs = {"runtime": chosen_rt, "yes": True}
            if remaining is not None:
                pull_kwargs["timeout"] = max(1.0, remaining)
            pull_result = timer.run(
                "pull", servers.pull_model, chosen_model, **pull_kwargs)
            if not pull_result.get("ok") and not servers._exe_available(
                (pull_result.get("argv") or [""])[0]
            ):
                pull_result["skipped"] = True
        else:
            pull_result = {"ok": False, "skipped": True, "refused": True, "reason": "user declined pull"}

    # Consent-gated serve (only if no matching server is running)
    serve_result: dict = {"ok": True, "skipped": True, "reason": "server already running"}
    if manual:
        serve_result = {"ok": True, "skipped": True,
                        "reason": "manual setup: no automatic server launch"}
    elif supports_pull_serve and not server_already_running:
        if _ask_yes_no(f"Start {chosen_rt} serving '{chosen_model}'? [y/N] ", default_yes=False):
            serve_result = timer.run(
                "serve", servers.serve_model, chosen_model,
                runtime=chosen_rt, yes=True, root=proj_root)
            if not serve_result.get("ok") and not servers._exe_available(
                (serve_result.get("argv") or [""])[0]
            ):
                serve_result["skipped"] = True
        else:
            serve_result = {"ok": False, "skipped": True, "refused": True, "reason": "user declined serve"}

    # Write config
    cfg_written = False
    profile_name = ""
    cfg_err = ""
    if _ask_yes_no(f"Write configuration to {target_cfg.as_posix()}? [Y/n] ", default_yes=True):
        if hosted_setup is not None:
            cfg_written, profile_name, cfg_err = timer.run(
                "config_write",
                _write_hosted_config,
                target_cfg,
                base_url=base_url,
                model=chosen_model,
                provider=str(hosted_setup.get("provider") or ""),
                api_key_env=str(hosted_setup.get("api_key_env") or ""),
                api_key_ref=str(hosted_setup.get("api_key_ref") or ""),
                credential=hosted_setup.get("credential"),
            )
        else:
            cfg_written, profile_name, cfg_err = timer.run(
                "config_write",
                _write_setup_config,
                target_cfg,
                base_url=base_url,
                model=chosen_model,
                tier=chosen_tier,
                vram_gb=_conservative_vram_gb(hw),
                runtime=chosen_rt,
            )
    else:
        cfg_err = "user declined config write"

    if not cfg_written and cfg_err != "user declined config write":
        recovery = _config_write_recovery(cfg_err, target_cfg, config_option)
        return {
            "ok": False,
            "dry_run": False,
            "failed_stage": "config_write",
            "hardware": _hardware_dict(hw),
            "recommendations": _recs_payload(recs, hw),
            "selected": selected,
            "pull": pull_result,
            "serve": serve_result,
            "config": {"written": False, "path": target_cfg.as_posix(), "error": cfg_err},
            "error": cfg_err or "Could not write the configuration.",
            "recovery": recovery,
            "next_action": recovery,
            **onboarding_fields,
        }

    # Declining the write is an explicit no-op (CLI-02): skip calibration and
    # smoke, and report a nonzero "declined" status instead of a fake ok.
    if cfg_err == "user declined config write":
        return {
            "ok": False,
            "declined": True,
            "dry_run": False,
            "failed_stage": "config_write",
            "hardware": _hardware_dict(hw),
            "recommendations": _recs_payload(recs, hw),
            "selected": selected,
            "pull": pull_result,
            "serve": serve_result,
            "config": {"written": False, "path": target_cfg.as_posix(),
                       "error": cfg_err},
            "error": cfg_err,
            "next_action": ("Re-run setup and accept the config write, or "
                            "apply the manual snippet yourself."),
            **onboarding_fields,
        }

    # A hosted provider has no local server to calibrate or smoke-test.
    if hosted_setup is not None:
        router_info = timer.run("router", router_cache_status)
        return {
            "ok": True,
            "dry_run": False,
            "hardware": _hardware_dict(hw),
            "recommendations": _recs_payload(recs, hw),
            "selected": {**selected, "profile": profile_name},
            "config": {
                "written": cfg_written,
                "path": target_cfg.as_posix(),
                "profile": profile_name,
                "hosted": True,
                "error": cfg_err,
            },
            "calibration": {"ok": True, "skipped": True,
                            "reason": "hosted provider"},
            "smoke": {"ok": True, "skipped": True, "reason": "hosted provider"},
            "practice": {"ok": True, "skipped": True,
                         "reason": "hosted provider", "disposable": True},
            "first_edit": {"ok": True, "skipped": True,
                           "reason": "hosted provider", "disposable": True},
            "next_action": ("Run `pdc config --check` to verify the hosted "
                            "profile."),
            "router": router_info,
            **{**onboarding_fields,
               "recommendation": {
                   **(onboarding.get("recommended") or {}),
                   "model_id": chosen_model, "runtime": chosen_rt,
                   "tier": "hosted", "base_url": base_url,
                   "source": "hosted"},
               "installation": {
                   "required": False, "os": _normalize_os_name(hw.os_name),
                   "note": "hosted provider selected; no local runtime "
                           "installation is needed"}},
        }

    remaining = timer.remaining()
    cal_kwargs = {
        "base_url": base_url,
        "model": chosen_model,
        "vram_gb": _conservative_vram_gb(hw),
        "tier": chosen_tier,
        "runtime": chosen_rt,
        "skip_smoke": skip_smoke,
    }
    if callable(progress):
        cal_kwargs["progress"] = progress
    if remaining is not None:
        cal_kwargs["max_seconds"] = max(0.1, remaining)
    setup_deadline = timer.deadline()
    if setup_deadline is not None:
        cal_kwargs["setup_deadline"] = setup_deadline
    try:
        cal_info, smoke_info = timer.run(
            "calibration", _calibrate_and_smoke, **cal_kwargs)
    except _SetupBudgetExceeded:
        # The profile is already on disk. Preserve its location on timeout.
        timer.record("calibration", 0.0, status="timeout")
        cal_info = {"ok": False, "skipped": True, "reason": "setup budget exhausted"}
        smoke_info = {"ok": skip_smoke, "skipped": True,
                      "reason": "--skip-smoke" if skip_smoke else cal_info["reason"]}
    failure = {}
    if not cal_info.get("ok") or not smoke_info.get("ok"):
        failed = cal_info if not cal_info.get("ok") else smoke_info
        stage = (cal_info.get("failed_stage", "calibration")
                 if failed is cal_info else "smoke")
        failure = {
            "failed_stage": stage,
            "error": failed.get("error") or failed.get("reason") or f"{stage} failed",
            "recovery": ("Check the model and card directory, then retry "
                         f"`pdc calibrate --recalibrate{config_option}`."
                         if stage == "calibration" else
                         f"Check the selected server and model with `pdc doctor{config_option}`, "
                         f"then retry `pdc setup{config_option}`."),
        }
        if "budget exhausted" not in str(failure["error"]):
            timer.record("calibration", 0.0, status="error")

    practice_info: dict = {
        "ok": True, "skipped": True, "disposable": True,
        "reason": "skipped",
    }
    if not practice:
        practice_info = {"ok": True, "skipped": True, "disposable": True,
                         "reason": "disabled"}
    elif skip_smoke:
        practice_info = {"ok": True, "skipped": True, "disposable": True,
                         "reason": "--skip-smoke"}
    elif not cal_info.get("ok"):
        practice_info = {
            "ok": False, "skipped": True, "disposable": True,
            "reason": failure["error"],
            "next_action": failure["recovery"],
        }
    elif manual:
        practice_info = {
            "ok": True, "skipped": True, "disposable": True,
            "reason": "manual setup",
            "next_action": ("Run `pdc config --check`, then `pdc ask` on a "
                            "disposable project."),
        }
    else:
        practice_remaining = timer.remaining()
        if practice_remaining is not None and practice_remaining <= 0.05:
            practice_info = {
                "ok": False, "skipped": True, "blocked": True,
                "disposable": True,
                "reason": "setup budget exhausted before practice task",
                "next_action": (f"Run `pdc setup{config_option}` again without a tight "
                                "`--max-seconds` budget to verify the first "
                                "edit, test and undo."),
            }
        else:
            p_kwargs = {
                "base_url": base_url,
                "model": chosen_model,
                "vram_gb": _conservative_vram_gb(hw),
                "tier": chosen_tier,
                "runtime": chosen_rt,
                "provider": _RUNTIME_PROVIDERS.get(chosen_rt, ""),
            }
            if practice_remaining is not None:
                p_kwargs["timeout"] = max(1.0, practice_remaining)
            practice_info = timer.run(
                "practice", run_disposable_practice, **p_kwargs)
    next_action = (
        practice_info.get("next_action")
        if isinstance(practice_info, dict) and practice_info.get("next_action")
        else onboarding.get("next_action", "")
    )
    try:
        router_info = timer.run("router", router_cache_status)
    except _SetupBudgetExceeded:
        timer.record("router", 0.0, status="timeout")
        router_info = {}
        if not failure:
            failure = {"failed_stage": "router", "error": "Setup budget exhausted before router check.",
                       "recovery": f"Check the saved configuration with `pdc doctor{config_option}`."}

    return {
        "ok": not failure,
        **failure,
        "dry_run": False,
        "hardware": _hardware_dict(hw),
        "recommendations": _recs_payload(recs, hw),
        "selected": {**selected, "profile": profile_name},
        "pull": pull_result,
        "serve": serve_result,
        "config": {
            "written": cfg_written,
            "path": target_cfg.as_posix(),
            "profile": profile_name,
            "error": cfg_err,
        },
        "calibration": cal_info,
        "smoke": smoke_info,
        "practice": practice_info,
        "first_edit": practice_info,
        "next_action": failure.get("recovery", next_action),
        "router": router_info,
        **onboarding_fields,
    }


def format_setup_report(result: dict) -> str:
    """Render a `run_setup` result dictionary as readable terminal text."""
    hw = result.get("hardware") or {}
    lines = [
        f"Pedacito setup ({hw.get('os_name', '?')} / {hw.get('arch', '?')})",
        f"  RAM     : {hw.get('ram_gb', 0)} GB",
        f"  VRAM    : {hw.get('vram_display', 'unknown')} (source: {hw.get('vram_source', 'unknown')})",
        f"  Disk    : {hw.get('disk_free_gb', 0)} GB free",
        f"  Runtimes: {', '.join(hw.get('runtimes') or ()) or '(none detected on PATH)'}",
    ]
    running = hw.get("running_servers") or []
    if running:
        lines.append("  Running servers:")
        for srv in running:
            models = ", ".join(srv.get("models") or ()) or "(none listed)"
            lines.append(f"    - {srv.get('label')} ({srv.get('base_url')}): {models}")
    recs = result.get("recommendations") or []
    if recs:
        lines.append("\nOffline recommendations:")
        for rec in recs:
            fit_bit = (f" [{rec['fit_label']}]"
                       if rec.get("fit_label") else "")
            lines.append(
                f"  - [{rec['tier']}]{fit_bit} {rec['model_id']} "
                f"({rec['runtime']}, "
                f"{rec['quant']}, ctx {rec['context_tokens']}, {rec['license']}, "
                f"{rec['expected_tok_s']}) -- {rec['reason']}"
            )
    sel = result.get("selected") or {}
    if sel:
        lines.append(
            f"\nSelected: {sel.get('model')} via {sel.get('runtime')} "
            f"[{sel.get('tier')}] -> {sel.get('base_url')}"
        )
    warnings = result.get("warnings") or []
    if warnings:
        lines.append("\nWarnings:")
        for warning in warnings:
            text = str(warning or "").strip()
            if text:
                if not text.lower().startswith("warning"):
                    text = "Warning: " + text
                lines.append(f"  - {text}")
    rec = result.get("recommendation") or {}
    if rec:
        lines.append(
            f"\nRecommended: {rec.get('model_id')} via {rec.get('runtime')} "
            f"[{rec.get('tier')}] -- {rec.get('explanation') or rec.get('reason', '')}"
        )
        installed_rec = bool(
            rec.get("installed_locally") or rec.get("installed")
            or rec.get("available_locally")
            or rec.get("source") in ("installed_model", "reachable_server"))
        if installed_rec:
            lines.append(f"  {rec.get('installed_label') or discovery.INSTALLED_LOCALLY_LABEL}")
        elif rec.get("download_mb") is not None:
            lines.append(
                f"  Estimate: download ~{rec.get('download_gb', 0)} GB, "
                f"disk ~{rec.get('disk_gb', 0)} GB"
            )
    alts = result.get("alternatives") or []
    if alts:
        lines.append("Alternatives:")
        for alt in alts:
            lines.append(
                f"  - {alt.get('model_id')} via {alt.get('runtime')} "
                f"[{alt.get('tier')}]: {alt.get('tradeoff', '')}"
            )
    inst = result.get("installation") or {}
    if inst.get("steps"):
        if inst.get("installed_locally"):
            lines.append(
                f"\nInstallation path ({inst.get('os', '?')}, "
                f"{discovery.INSTALLED_LOCALLY_LABEL}, disk ~"
                f"{inst.get('disk_gb', 0)} GB):")
        else:
            lines.append(
                f"\nInstallation path ({inst.get('os', '?')}, "
                f"download ~{inst.get('download_gb', 0)} GB, disk ~"
                f"{inst.get('disk_gb', 0)} GB):"
            )
        for step in inst.get("steps") or ():
            cmd = step.get("command") if isinstance(step, dict) else ""
            title = step.get("title") if isinstance(step, dict) else str(step)
            lines.append(f"  - {title}" + (f": `{cmd}`" if cmd else ""))
    lan = result.get("lan") or {}
    if lan:
        if lan.get("consent"):
            lines.append("LAN scan: explicit consent granted")
        elif lan.get("skipped"):
            lines.append(
                "LAN scan: skipped (explicit LAN consent required; "
                "re-run with --lan if trusted)"
            )
    practice = result.get("practice") or {}
    if practice and not practice.get("skipped"):
        state = "passed" if practice.get("ok") else "FAILED"
        lines.append(f"\nDisposable practice edit/test/undo: {state}")
        timings = practice.get("timings") or {}
        if timings:
            lines.append(
                "  times: coding={coding}s test={test}s undo={undo}s".format(
                    coding=timings.get("coding", 0),
                    test=timings.get("test", 0),
                    undo=timings.get("undo", 0)))
    elif practice.get("error"):
        lines.append(f"\nDisposable practice: {practice.get('error')}")
    if result.get("next_action"):
        lines.append(f"\nNext: {result['next_action']}")
    offline = result.get("offline") or {}
    if offline.get("bundle_dir"):
        state = "verified" if offline.get("verified") else "INVALID"
        lines.append(f"Offline bundle: {offline['bundle_dir']} ({state})")
        for error in offline.get("errors") or ():
            lines.append(f"  - {error}")
    router = result.get("router") or {}
    if router:
        state = "installed" if router.get("installed") else "not installed"
        lines.append(f"\nCPU router (pedacito[router]): {state} "
                     f"[{router.get('model') or '?'}]")
        if router.get("pre_cache_argv"):
            lines.append("  pre-cache: " + " ".join(router["pre_cache_argv"]))
    if result.get("dry_run") and not result.get("error"):
        lines.append("\nDry run (nothing executed or written):")
        for key in ("pull", "serve"):
            step = result.get(key) or {}
            if step.get("argv"):
                lines.append(f"  {key}: {' '.join(step['argv'])}  ({step.get('endpoint', '')})")
    elif result.get("declined"):
        lines.append("\nSetup declined: no configuration was written.")
    else:
        cfg = result.get("config") or {}
        if cfg.get("written"):
            lines.append(f"\nConfig written: {cfg.get('path')} (profile: {cfg.get('profile')})")
        cal = result.get("calibration") or {}
        if cal.get("ok") and not cal.get("skipped"):
            if cal.get("partial"):
                lines.append(f"Partial calibration: {cal.get('path')} "
                             f"({len(cal['measured'])} measured, {len(cal['deferred'])} deferred, "
                             f"{len(cal['unavailable'])} unavailable).")
                option = _config_option(cfg.get("path"))
                lines.append(f"For a full measurement, run `pdc calibrate --recalibrate{option}`.")
            else:
                lines.append(f"Calibrated: {cal.get('path')}")
        elif cal.get("skipped"):
            lines.append(f"Calibration skipped: {cal.get('reason')}")
        smoke = result.get("smoke") or {}
        if smoke.get("ok") and not smoke.get("skipped"):
            lines.append(f"Smoke task passed: {smoke.get('reply_preview', 'OK')}")
        elif smoke.get("skipped"):
            lines.append(f"Smoke task skipped: {smoke.get('reason')}")
        if result.get("error"):
            stage = result.get("failed_stage") or ""
            kind = result.get("failure_kind") or ""
            label = ""
            if kind or stage:
                label = " (" + " ".join(x for x in (kind, f"stage={stage}" if stage else "") if x) + ")"
            lines.append(f"\nError{label}: {result['error']}")
            if result.get("recovery") and result["recovery"] != result.get("next_action"):
                lines.append(result["recovery"])
    timings = result.get("timings") or {}
    if isinstance(timings, dict) and timings:
        parts = [f"{k}={v}s" for k, v in timings.items()
                 if k != "total" and isinstance(v, (int, float))]
        total = timings.get("total")
        if parts:
            lines.append("Setup timings: " + ", ".join(parts)
                         + (f" (total {total}s)" if total is not None else ""))
    return "\n".join(lines)

