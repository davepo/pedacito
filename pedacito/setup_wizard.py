"""Guided first-run setup wizard (`pdc setup`): hardware/runtime probing,
offline model recommendations, consent-gated model pull/serve, config writing,
auto-calibration, and optional smoke verification.

Pure Python 3.11+ stdlib plus existing Pedacito modules. Zero Node.js, no
cloud dependency, no network call at import time.
"""

from __future__ import annotations

import getpass
import platform
import re
import shutil
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from . import config, config_editor, discovery, fileio, i18n, modelcard, profiler, servers
from .llm import LLMClient, LLMError, one_shot_completion

__all__ = [
    "HardwareProbe",
    "ModelRecommendation",
    "format_setup_report",
    "probe_hardware",
    "recommend_models",
    "router_cache_status",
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
    out["timings"] = timings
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


def probe_hardware(*, discover: bool = True) -> HardwareProbe:
    """Probe OS, CPU arch, RAM, VRAM (never 0 when unknown), disk, runtimes,
    and optionally running local model servers."""
    try:
        snap = profiler.snapshot()
    except Exception:
        snap = {}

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
        try:
            try:
                discovered = discovery.discover_servers(timeout=1.5, budget=3.0)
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


def recommend_models(hw: HardwareProbe, *, runtime: str = "") -> tuple[ModelRecommendation, ...]:
    """Return offline deterministic model recommendations for tiny/small/medium tiers."""
    chosen_rt = _pick_runtime(hw, runtime)
    known_vram = hw.vram_gb is not None and hw.vram_gb > 0
    recs: list[ModelRecommendation] = []

    for spec in _TIER_SPECS:
        model_id = spec["models"].get(chosen_rt, spec["models"]["ollama"])
        disk_note = ""
        if hw.disk_free_gb > 0 and hw.disk_free_gb < spec["min_vram_gb"] * 1.2:
            disk_note = f" Low disk warning ({hw.disk_free_gb:.1f} GB free)."

        if known_vram:
            assert hw.vram_gb is not None
            if hw.vram_gb < spec["min_vram_gb"]:
                continue
            reason = (
                f"Fits {hw.vram_gb:.1f} GB VRAM ({hw.vram_source}); "
                f"{spec['tier']} tier coding model.{disk_note}"
            )
            tok_s = spec["gpu_tok_s"]
        else:
            if hw.ram_gb < spec["min_ram_gb"]:
                continue
            reason = (
                f"VRAM unknown ({hw.vram_source}); conservative RAM-based "
                f"fit for {hw.ram_gb:.1f} GB RAM.{disk_note}"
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


def _conservative_vram_gb(hw: HardwareProbe) -> int:
    if hw.vram_gb is not None and hw.vram_gb > 0:
        return max(1, int(round(hw.vram_gb)))
    if hw.ram_gb >= 24.0:
        return 8
    if hw.ram_gb >= 12.0:
        return 6
    return 4


def _hardware_dict(hw: HardwareProbe) -> dict:
    return {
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


def _find_running_server(hw: HardwareProbe, rt: str) -> dict | None:
    for srv in hw.running_servers:
        if str(srv.get("runtime") or "") == rt:
            return srv
    return None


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

    provider = _RUNTIME_PROVIDERS.get(runtime, "")
    entry = {
        "base_url": base_url,
        "model": model,
        "tier": tier,
        "vram_gb": vram_gb,
        "provider": provider,
        "server_label": runtime,
    }
    if not existing.strip():
        text = config.TEMPLATE
        # Replace the example [profiles.default] block cleanly if present.
        sample = (
            '[profiles.default]\n'
            '# The fallback profile. Replace these with your server and model.\n'
            'base_url = "http://localhost:1234/v1"\n'
            'model    = "google/gemma-3-27b"\n'
        )
        lines = [
            "[profiles.default]",
            f"base_url = {config_editor.literal(base_url)}",
            f"model    = {config_editor.literal(model)}",
            f"tier     = {config_editor.literal(tier)}",
        ]
        if provider:
            lines.append(f"provider = {config_editor.literal(provider)}")
        lines.append(f"vram_gb  = {vram_gb}")
        if sample in text:
            text = text.replace(sample, "\n".join(lines) + "\n", 1)
            text = text.replace("vram_gb = 8\n", f"vram_gb = {vram_gb}\n", 1)
            text = text.replace('# default_profile = ""', 'default_profile = "default"', 1)
            profile_name = "default"
        else:
            text = config_editor.upsert_profiles(text, [entry])
            _flat, profiles = config_editor.validate_text(text, target.as_posix())
            profile_name = next(iter(profiles), "default")
    else:
        text = config_editor.upsert_profiles(existing, [entry])
        _flat, profiles = config_editor.validate_text(text, target.as_posix())
        norm_target = servers.normalize_url(base_url)
        profile_name = "default"
        for pname, body in profiles.items():
            p_url = str(body.get("base_url") or _flat.get("base_url") or "")
            if str(body.get("model") or "") == model and servers.normalize_url(p_url) == norm_target:
                profile_name = pname
                break

    if offline:
        text = config_editor.set_values(
            text,
            {"check_for_updates": False,
             "auto_refresh_model_catalog": False},
        )
    try:
        config_editor.validate_text(text, target.as_posix())
    except config.ConfigError as exc:
        return False, "", f"Generated config invalid: {exc}"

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
    provider preset (DeepSeek, Gemini, Anthropic, OpenAI, Qwen/DashScope,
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
    if api_key_env:
        entry["api_key_env"] = api_key_env
    elif api_key_ref:
        entry["api_key_ref"] = api_key_ref

    if not existing.strip():
        text = config.TEMPLATE
        sample = (
            '[profiles.default]\n'
            '# The fallback profile. Replace these with your server and model.\n'
            'base_url = "http://localhost:1234/v1"\n'
            'model    = "google/gemma-3-27b"\n'
        )
        lines = [
            "[profiles.default]",
            f"base_url = {config_editor.literal(base_url)}",
            f"model    = {config_editor.literal(model)}",
            'tier     = "hosted"',
        ]
        if provider:
            lines.append(f"provider = {config_editor.literal(provider)}")
        if api_key_env:
            lines.append(f"api_key_env = {config_editor.literal(api_key_env)}")
        elif api_key_ref:
            lines.append(f"api_key_ref = {config_editor.literal(api_key_ref)}")
        if sample in text:
            text = text.replace(sample, "\n".join(lines) + "\n", 1)
            text = text.replace('# default_profile = ""', 'default_profile = "default"', 1)
            profile_name = "default"
        else:
            text = config_editor.upsert_profiles(text, [entry])
            _flat, profiles = config_editor.validate_text(text, target.as_posix())
            profile_name = next(iter(profiles), "default")
    else:
        text = config_editor.upsert_profiles(existing, [entry])
        _flat, profiles = config_editor.validate_text(text, target.as_posix())
        profile_name = "default"
        for pname, body in profiles.items():
            if str(body.get("model") or "") == model \
                    and str(body.get("base_url") or "") == base_url:
                profile_name = pname
                break

    if credential and isinstance(credential, dict) and credential.get("id"):
        text = config_editor._set_table_values(
            text, ("credentials", str(credential["id"])),
            dict(credential.get("spec") or {}))

    try:
        config_editor.validate_text(text, target.as_posix())
    except config.ConfigError as exc:
        return False, "", f"Generated config invalid: {exc}"

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            backup = target.with_name(target.name + ".bak")
            backup.write_bytes(target.read_bytes())
        fileio.write_bytes(target, text.encode("utf-8"))
    except OSError as exc:
        return False, "", f"Failed to write {target.as_posix()}: {exc}"

    return True, profile_name, ""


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
        card = modelcard.calibrate(
            client, cfg, verbose=False, quick=True,
            budget_seconds=cal_budget, deadline=cal_deadline,
            bounded=True, source="setup_first_use")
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
    say()


def _prompt_interactive_choice(
    hw: HardwareProbe,
    recs: tuple[ModelRecommendation, ...],
    explicit_runtime: str,
    explicit_model: str,
    ask_fn,
) -> tuple[str, str, str, str]:
    rt = _pick_runtime(hw, explicit_runtime)
    running = _find_running_server(hw, rt)
    default_rec = recs[-1]

    if explicit_model:
        chosen_model = explicit_model
        chosen_tier = config._guess_tier(chosen_model, {"model": chosen_model}) or default_rec.tier
    elif running and running.get("models"):
        models = list(running["models"])
        chosen_model = str(models[0])
        chosen_tier = config._guess_tier(chosen_model, {"model": chosen_model}) or default_rec.tier
        if len(models) > 1:
            print(f"Models on {rt}:", file=sys.stdout)
            for i, m in enumerate(models, 1):
                print(f"  {i}) {m}", file=sys.stdout)
            ans = str(ask_fn(f"Select model on {rt} [1-{len(models)}, default 1 ({chosen_model})]: ") or "").strip()
            if ans.isdigit() and 1 <= int(ans) <= len(models):
                chosen_model = str(models[int(ans) - 1])
                chosen_tier = config._guess_tier(chosen_model, {"model": chosen_model}) or default_rec.tier
            elif ans:
                chosen_model = ans
                chosen_tier = config._guess_tier(chosen_model, {"model": chosen_model}) or default_rec.tier
    else:
        default_idx = len(recs)
        print("Recommended tiers:", file=sys.stdout)
        for i, r in enumerate(recs, 1):
            print(f"  {i}) {r.tier}: {r.model_id}", file=sys.stdout)
        ans = str(
            ask_fn(
                f"Choose recommended tier [1-{len(recs)}, default {default_idx} ({default_rec.tier}: {default_rec.model_id})]: "
            )
            or ""
        ).strip()
        if ans.isdigit() and 1 <= int(ans) <= len(recs):
            picked = recs[int(ans) - 1]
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

    base_url = (
        str(running.get("base_url") or "")
        if running and running.get("base_url")
        else _RUNTIME_DEFAULT_URLS.get(rt, "http://127.0.0.1:11434/v1")
    )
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
            _timer=timer,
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
    _timer: _SetupTimer | None = None,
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

    hw = timer.run("hardware_probe", probe_hardware,
                   discover=offline_dir is None)
    chosen_rt = _pick_runtime(hw, runtime)
    recs = timer.run("recommend_models", recommend_models, hw,
                     runtime=chosen_rt)
    running = _find_running_server(hw, chosen_rt)
    default_rec = recs[-1]

    target_cfg = Path(config_path) if config_path is not None else Path(config.USER_CONFIG)
    proj_root = Path(root) if root is not None else Path.cwd()

    is_interactive = (
        offline_dir is None
        and not non_interactive
        and not dry_run
        and (input_fn is not None or sys.stdin.isatty())
    )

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
                    "recommendations": [asdict(r) for r in recs],
                    "error": str(exc),
                }
            chosen_rt = str(hosted_setup.get("provider") or "openai")
            chosen_model = str(hosted_setup["model"])
            chosen_tier = "hosted"
            base_url = str(hosted_setup["base_url"])
        else:
            chosen_rt, chosen_model, chosen_tier, base_url = _prompt_interactive_choice(
                hw, recs, runtime, model, ask_fn
            )
        running = _find_running_server(hw, chosen_rt)
    else:
        if model:
            chosen_model = str(model).strip()
            chosen_tier = config._guess_tier(chosen_model, {"model": chosen_model}) or default_rec.tier
        elif running and running.get("models"):
            chosen_model = str(running["models"][0])
            chosen_tier = config._guess_tier(chosen_model, {"model": chosen_model}) or default_rec.tier
        else:
            chosen_model = default_rec.model_id
            chosen_tier = default_rec.tier
        base_url = (
            str(running.get("base_url") or "")
            if running and running.get("base_url")
            else _RUNTIME_DEFAULT_URLS.get(chosen_rt, "http://127.0.0.1:11434/v1")
        )
    timer.mark("select", _select_started)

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

    if dry_run:
        _plan_started = time.monotonic()
        if offline_dir is not None:
            pull_plan = {"ok": True, "dry_run": True, "skipped": True,
                         "reason": "offline bundle: no model download"}
            serve_plan = {"ok": True, "dry_run": True, "skipped": True,
                          "reason": "offline bundle: no server launch"}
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
            "recommendations": [asdict(r) for r in recs],
            "selected": selected,
            "pull": pull_plan,
            "serve": serve_plan,
            "config": {"written": False, "dry_run": True, "path": target_cfg.as_posix()},
            "calibration": {"ok": True, "skipped": True, "dry_run": True},
            "smoke": {"ok": True, "skipped": True, "dry_run": True},
            "router": router_info,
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
            return {
                "ok": False,
                "dry_run": False,
                "failed_stage": "config_write",
                "offline": offline_info,
                "discover": False,
                "network_calls": 0,
                "hardware": _hardware_dict(hw),
                "recommendations": [asdict(r) for r in recs],
                "selected": selected,
                "config": {
                    "written": False,
                    "path": target_cfg.as_posix(),
                    "error": cfg_err,
                },
                "error": cfg_err,
            }
        return {
            "ok": True,
            "dry_run": False,
            "offline": offline_info,
            "discover": False,
            "network_calls": 0,
            "hardware": _hardware_dict(hw),
            "recommendations": [asdict(r) for r in recs],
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
        }

    # Non-interactive (or non-TTY) without --yes refuses side effects.
    if not yes and not is_interactive:
        return {
            "ok": False,
            "refused": True,
            "dry_run": False,
            "failed_stage": "consent",
            "hardware": _hardware_dict(hw),
            "recommendations": [asdict(r) for r in recs],
            "selected": selected,
            "error": i18n.t("cli.setup.consent_required"),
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
    if supports_pull_serve and not model_already_present:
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
    if supports_pull_serve and not server_already_running:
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
        return {
            "ok": False,
            "dry_run": False,
            "failed_stage": "config_write",
            "hardware": _hardware_dict(hw),
            "recommendations": [asdict(r) for r in recs],
            "selected": selected,
            "pull": pull_result,
            "serve": serve_result,
            "config": {"written": False, "path": target_cfg.as_posix(), "error": cfg_err},
            "error": cfg_err or "Could not write the configuration.",
            "recovery": "Check the config path and write permissions, then retry `pdc setup`.",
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
            "recommendations": [asdict(r) for r in recs],
            "selected": selected,
            "pull": pull_result,
            "serve": serve_result,
            "config": {"written": False, "path": target_cfg.as_posix(),
                       "error": cfg_err},
            "error": cfg_err,
        }

    # A hosted provider has no local server to calibrate or smoke-test.
    if hosted_setup is not None:
        router_info = timer.run("router", router_cache_status)
        return {
            "ok": True,
            "dry_run": False,
            "hardware": _hardware_dict(hw),
            "recommendations": [asdict(r) for r in recs],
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
            "router": router_info,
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
            "recovery": ("Check the model and card directory, then retry `pdc calibrate --recalibrate`."
                         if stage == "calibration" else
                         "Check the selected server and model with `pdc doctor`, then retry `pdc setup`."),
        }
        if "budget exhausted" not in str(failure["error"]):
            timer.record("calibration", 0.0, status="error")
    try:
        router_info = timer.run("router", router_cache_status)
    except _SetupBudgetExceeded:
        timer.record("router", 0.0, status="timeout")
        router_info = {}
        if not failure:
            failure = {"failed_stage": "router", "error": "Setup budget exhausted before router check.",
                       "recovery": "Check the saved configuration with `pdc doctor`."}

    return {
        "ok": not failure,
        **failure,
        "dry_run": False,
        "hardware": _hardware_dict(hw),
        "recommendations": [asdict(r) for r in recs],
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
        "router": router_info,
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
            lines.append(
                f"  - [{rec['tier']}] {rec['model_id']} ({rec['runtime']}, "
                f"{rec['quant']}, ctx {rec['context_tokens']}, {rec['license']}, "
                f"{rec['expected_tok_s']}) -- {rec['reason']}"
            )
    sel = result.get("selected") or {}
    if sel:
        lines.append(
            f"\nSelected: {sel.get('model')} via {sel.get('runtime')} "
            f"[{sel.get('tier')}] -> {sel.get('base_url')}"
        )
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
                lines.append("For a full measurement, run `pdc calibrate --recalibrate`.")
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
            if result.get("recovery"):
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

