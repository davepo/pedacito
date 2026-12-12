"""Consent-gated, optional model training and verified distillation helpers.

No training framework is imported here. Backends are invoked only after an
explicit confirmation, using an argv list and the same scrubbed child
environment used for other external commands.
"""

from __future__ import annotations

import hashlib
import platform
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import safety, security

TRAIN_BACKENDS = ("unsloth", "mlx", "llama_factory", "axolotl")
# First-class dataset/curriculum recipes exportable via pure-Python generation
# (no GPU/torch): the three trajectory formats plus the decomposition
# curriculum introduced by WP-9020.
DATASET_RECIPES = ("chatml", "sharegpt", "tool_calls",
                   "decomposition_curriculum")
_GIB = 1024 ** 3
_LICENSE_ALLOW = ("apache-2.0", "apache 2.0", "mit", "bsd", "llama",
                  "gemma", "qwen", "cc-by-4.0", "cc-by 4.0")
_LICENSE_RESTRICT = ("non-commercial", "noncommercial", "cc-by-nc",
                     "research only", "research-only", "restricted")
_BACKEND_MODULES = {
    "unsloth": "unsloth",
    "mlx": "mlx_lm.lora",
    "llama_factory": "llamafactory.cli",
    "axolotl": "axolotl.cli.train",
}


@dataclass(frozen=True)
class TrainPlan:
    backend: str
    base_model: str
    dataset_train: Path
    dataset_val: Path
    output_dir: Path
    qlora_r: int = 16
    qlora_alpha: int = 32
    max_seq_len: int = 8192
    estimated_vram_gb: float = 0.0
    available_vram_gb: float = 0.0
    vram_fits: bool = True
    license_ok: bool = True
    license_note: str = ""
    backend_note: str = ""
    argv: tuple[str, ...] = ()


@dataclass(frozen=True)
class PromotionDecision:
    promoted: bool
    base_pass_at_1: float
    candidate_pass_at_1: float
    delta: float
    min_gain: float
    card_path: str = ""
    pack_path: str = ""
    reason: str = ""


@dataclass(frozen=True)
class DistillReport:
    teacher_profile: str
    tasks_total: int
    tasks_attempted: int
    tasks_verified: int
    cost_usd: float
    budget_cap_usd: float
    stopped_by_budget: bool
    trajectory_paths: tuple[str, ...]


def _token_match(value: str, terms: tuple[str, ...]) -> bool:
    return any(
        re.search(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", value)
        for term in terms
    )


def _license_status(license_id: str) -> tuple[bool, str]:
    value = str(license_id or "").strip().lower()
    if not value:
        return False, "License unspecified; supply --license <id> to satisfy provenance gate."
    if _token_match(value, _LICENSE_RESTRICT):
        return False, f"License {license_id!r} is non-commercial or restricted."
    if _token_match(value, _LICENSE_ALLOW):
        return True, f"Recognized permissive/open-weights license: {license_id}."
    return False, f"Unrecognized license {license_id!r}; verify provenance."


def _parameter_count(model: str) -> float:
    match = re.search(r"(?<![\w.])(\d+(?:\.\d+)?)\s*([bm])\b",
                      str(model or ""), re.IGNORECASE)
    if not match:
        return 0.0
    return float(match.group(1)) * (1_000_000_000 if match.group(2).lower()
                                     == "b" else 1_000_000)


def _float(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _total_params_b(cfg, base_model: str) -> float:
    """MoE TOTAL weights in billions for VRAM / offload / training math.

    Never the active experts: an explicit ``model_params_b`` wins, then
    ``tiers.model_param_counts`` (which parses ``35B-A3B`` / ``104B`` / ``27B``
    cleanly), then a raw regex on the model id.
    """
    total = _float(getattr(cfg, "model_params_b", 0))
    if total > 0:
        return total
    try:
        from . import tiers
        total = tiers.model_param_counts(cfg)[0]
        if total > 0:
            return total
    except Exception:
        pass
    raw = _parameter_count(base_model)
    return raw / 1e9 if raw > 0 else 0.0


def _estimate_vram(cfg, base_model: str, max_seq_len: int) -> float:
    params_b = _total_params_b(cfg, base_model)
    # Four-bit base weights, adapters, activations and allocator headroom.
    weights_gb = (params_b * 1e9 * 0.58 / _GIB) if params_b else 0.0
    kv_per_token = 0
    try:
        from . import profiler
        arch = profiler.resolve_architecture(cfg, fetch=False)
        kv_per_token = profiler.kv_bytes_per_token(
            kv_cache_bytes_per_token=int(getattr(
                cfg, "kv_cache_bytes_per_token", 0) or 0),
            n_layers=int(arch.get("n_layers") or 0),
            n_kv_heads=int(arch.get("n_kv_heads") or 0),
            head_dim=int(arch.get("head_dim") or 0),
            weight_bytes_per_param=0.58,
            k_cache_quant=str(getattr(cfg, "k_cache_quant", "") or ""),
            v_cache_quant=str(getattr(cfg, "v_cache_quant", "") or ""))
    except (ImportError, TypeError, ValueError, AttributeError):
        kv_per_token = int(getattr(cfg, "kv_cache_bytes_per_token", 0) or 0)
    kv_gb = kv_per_token * max_seq_len / _GIB
    if not params_b and not kv_per_token:
        return 0.0
    return round(weights_gb + kv_gb + 2.0, 2)


def _training_argv(backend: str, base_model: str, train: Path, val: Path,
                   output: Path, rank: int, alpha: int, seq_len: int
                   ) -> tuple[str, ...]:
    prefix = (sys.executable, "-m", _BACKEND_MODULES[backend])
    common = ("--model", base_model, "--train-file", str(train),
              "--validation-file", str(val), "--output-dir", str(output),
              "--qlora-r", str(rank), "--qlora-alpha", str(alpha),
              "--max-seq-len", str(seq_len))
    return prefix + common


def _machine() -> str:
    """The normalized CPU architecture ('' when unknown)."""
    try:
        return (platform.machine() or "").lower()
    except Exception:
        return ""


def _have_cuda() -> bool:
    """Best-effort, detection-only CUDA presence (never imports torch)."""
    return bool(shutil.which("nvidia-smi") or shutil.which("nvcc"))


def _have_rocm() -> bool:
    """Best-effort, detection-only ROCm presence (never imports torch)."""
    return bool(shutil.which("rocm-smi") or shutil.which("hipcc"))


def backend_preflight(backend: str) -> tuple[bool, str]:
    """``(ok, warning)`` for a training backend on this OS/accelerator.

    ``ok`` is False only when the backend cannot run here at all (mlx outside
    macOS Apple Silicon). Otherwise ``warning`` is a clear, actionable note
    for a suboptimal host (empty when the host is fully supported): Unsloth
    targets Linux/CUDA/ROCm, LLaMA-Factory is tested on Linux, Axolotl targets
    Linux/CUDA. Detection-only: no imports and no subprocess.
    """
    backend = str(backend or "").strip().lower()
    plat = sys.platform
    is_mac = plat == "darwin"
    is_linux = plat.startswith("linux")
    apple_silicon = _machine() in ("arm64", "aarch64")
    if backend == "mlx":
        if not is_mac:
            return False, (
                "the mlx backend (MLX-LM) requires macOS on Apple Silicon "
                "(arm64); use unsloth or llama_factory on a Linux/CUDA machine")
        if not apple_silicon:
            return False, (
                "the mlx backend (MLX-LM) requires Apple Silicon (arm64); "
                "this Mac is Intel, where MLX-LM has no GPU acceleration")
        return True, ""
    if backend == "unsloth":
        if not is_linux:
            return True, (
                "unsloth targets Linux with a CUDA (or ROCm) GPU; this host "
                f"is {plat!r} -- use mlx on Apple Silicon or "
                "llama_factory/axolotl on Linux")
        if not (_have_cuda() or _have_rocm()):
            return True, (
                "no CUDA/ROCm GPU detected (nvidia-smi/rocm-smi); unsloth on "
                "CPU-only Linux will be very slow -- install an NVIDIA or AMD "
                "driver first")
        return True, ""
    if backend == "llama_factory":
        if not is_linux:
            return True, (
                "llama_factory is tested on Linux (CUDA/ROCm); this host is "
                f"{plat!r} -- expect a slower CPU/other-OS path")
        return True, ""
    if backend == "axolotl":
        if not is_linux:
            return True, (
                "axolotl targets Linux with a CUDA GPU; this host is "
                f"{plat!r}")
        return True, ""
    return True, ""


def plan_training(cfg, *, backend: str, base_model: str,
                  dataset_dir: Path, output_dir: Path, qlora_r: int = 16,
                  max_seq_len: int = 8192,
                  license_id: str = "") -> TrainPlan:
    """Create an offline training plan, including licensing and memory gates."""
    backend = str(backend or "").strip().lower()
    if backend not in TRAIN_BACKENDS:
        raise ValueError(f"unsupported training backend {backend!r}")
    ok, backend_note = backend_preflight(backend)
    if not ok:
        raise ValueError(backend_note)
    if qlora_r < 1 or max_seq_len < 1:
        raise ValueError("qlora_r and max_seq_len must be positive")
    dataset_dir = Path(dataset_dir).expanduser()
    output_dir = Path(output_dir).expanduser()
    license_ok, license_note = _license_status(license_id)
    estimated = _estimate_vram(cfg, base_model, max_seq_len)
    available = 0.0
    try:
        from . import profiler
        snapshot = profiler.snapshot()
        available = float((snapshot.get("vram") or {}).get("free_gb") or 0.0)
        if available <= 0 and snapshot.get("unified_memory"):
            available = float((snapshot.get("ram") or {}).get("free_gb") or 0.0)
    except (ImportError, TypeError, ValueError, AttributeError):
        available = 0.0
    fits = available <= 0 or estimated <= 0 or estimated <= available
    return TrainPlan(
        backend=backend, base_model=str(base_model),
        dataset_train=dataset_dir / "train.jsonl",
        dataset_val=dataset_dir / "val.jsonl", output_dir=output_dir,
        qlora_r=int(qlora_r), qlora_alpha=int(qlora_r) * 2,
        max_seq_len=int(max_seq_len), estimated_vram_gb=estimated,
        available_vram_gb=available, vram_fits=fits,
        license_ok=license_ok, license_note=license_note,
        backend_note=backend_note,
        argv=_training_argv(backend, str(base_model),
                            dataset_dir / "train.jsonl",
                            dataset_dir / "val.jsonl", output_dir,
                            int(qlora_r), int(qlora_r) * 2,
                            int(max_seq_len)))


def _training_warnings(plan: TrainPlan) -> list[str]:
    """Non-fatal plan problems that a dry run must still surface."""
    warnings: list[str] = []
    if not plan.license_ok:
        warnings.append(plan.license_note or "license gate failed")
    if plan.backend_note:
        warnings.append(plan.backend_note)
    if not plan.vram_fits:
        warnings.append(
            f"estimated VRAM {plan.estimated_vram_gb:.2f} GB exceeds "
            f"available {plan.available_vram_gb:.2f} GB")
    try:
        train_size = (plan.dataset_train.stat().st_size
                      if plan.dataset_train.is_file() else 0)
    except OSError:
        train_size = 0
    if not plan.dataset_train.exists():
        warnings.append(f"training dataset is missing: {plan.dataset_train}")
    elif train_size <= 0:
        warnings.append(
            f"training dataset is empty (0 bytes): {plan.dataset_train}")
    try:
        val_size = (plan.dataset_val.stat().st_size
                    if plan.dataset_val.is_file() else 0)
    except OSError:
        val_size = 0
    if plan.dataset_val.exists() and val_size <= 0:
        warnings.append(
            f"validation dataset is empty (0 bytes): {plan.dataset_val}")
    return warnings


def run_training(plan: TrainPlan, *, confirm: bool = False,
                 dry_run: bool = False, timeout_s: int = 14400) -> dict:
    """Run the selected optional backend only with explicit user consent."""
    argv = list(plan.argv)
    warnings = _training_warnings(plan)
    if dry_run:
        # A dry run is a plan preview: report every gate, never abort before
        # the user can see the argv, VRAM estimate and warnings.
        return {"ok": True, "dry_run": True, "argv": argv,
                "estimated_vram_gb": plan.estimated_vram_gb,
                "available_vram_gb": plan.available_vram_gb,
                "vram_fits": plan.vram_fits,
                "license_ok": plan.license_ok,
                "license_note": plan.license_note,
                "warnings": warnings}
    if not plan.license_ok:
        return {"ok": False, "refused": True,
                "error": plan.license_note or "license gate failed",
                "warnings": warnings}
    if not plan.vram_fits:
        return {"ok": False, "refused": True,
                "error": "estimated VRAM exceeds available VRAM",
                "warnings": warnings}
    if not confirm:
        return {"ok": False, "refused": True,
                "error": "training requires explicit confirmation",
                "warnings": warnings}
    if timeout_s <= 0:
        raise ValueError("timeout_s must be positive")
    env = safety.child_env()
    try:
        completed = subprocess.run(
            argv, shell=False, env=env, timeout=int(timeout_s),
            check=False, capture_output=True, text=True, encoding="utf-8",
            errors="replace")
    except subprocess.TimeoutExpired:
        return {"ok": False, "timeout": True, "argv": argv,
                "error": f"training timed out after {timeout_s} seconds"}
    except OSError as exc:
        return {"ok": False, "argv": argv,
                "error": f"could not launch training backend: {exc}"}
    return {"ok": completed.returncode == 0,
            "returncode": completed.returncode, "argv": argv,
            "stdout": completed.stdout or "", "stderr": completed.stderr or ""}


def _pass_rate(result: Any) -> float:
    if isinstance(result, (int, float)):
        return max(0.0, min(1.0, float(result)))
    if isinstance(result, dict):
        for key in ("pass_at_1", "pass@1", "pass_rate", "score"):
            if key in result:
                return max(0.0, min(1.0, float(result[key])))
        passed, total = result.get("passed"), result.get("total")
        if total:
            return max(0.0, min(1.0, float(passed or 0) / float(total)))
    if isinstance(result, tuple) and len(result) == 2:
        return max(0.0, min(1.0, float(result[0]) / float(result[1])))
    raise ValueError("evaluator must return pass@1 or passed/total")


def _default_eval(cfg, profile: str, holdout_ids: tuple[str, ...]) -> float:
    from . import benchmarks
    from .config import load as load_config
    from .llm import LLMClient

    candidate_cfg = load_config(profile=profile, require_hardware=False,
                                 warn_budgets=False)
    client = LLMClient(candidate_cfg)
    benchmark_ids = holdout_ids or tuple(
        item["id"] for item in benchmarks.list_benchmarks())
    passed = total = 0
    for benchmark_id in benchmark_ids:
        result = benchmarks.run_benchmark(
            profile=profile, benchmark_id=benchmark_id,
            cfg=candidate_cfg, client=client)
        passed += int(result.rubric.passed)
        total += int(result.rubric.total)
    return passed / total if total else 0.0


def evaluate_and_promote(cfg, *, base_profile: str,
                         candidate_profile: str,
                         holdout_ids: tuple[str, ...] = (),
                         min_gain: float = 0.02,
                         export_pack_name: str = "",
                         evaluator=None) -> PromotionDecision:
    """Promote only when held-out pass@1 improves by at least ``min_gain``."""
    if min_gain < 0:
        raise ValueError("min_gain must be non-negative")
    evaluate = evaluator or (lambda profile: _default_eval(
        cfg, profile, tuple(holdout_ids)))
    base_score = _pass_rate(evaluate(base_profile))
    candidate_score = _pass_rate(evaluate(candidate_profile))
    delta = candidate_score - base_score
    if delta < min_gain:
        return PromotionDecision(
            False, base_score, candidate_score, delta, min_gain,
            reason="held-out pass@1 did not meet the minimum gain")
    from . import model_packs, modelcard

    profiles = getattr(cfg, "profiles", {}) or {}
    profile_data = profiles.get(candidate_profile, {}) \
        if isinstance(profiles, dict) else {}
    base_url = str(profile_data.get("base_url")
                   or getattr(cfg, "base_url", "") or "").rstrip("/")
    model_id = str(profile_data.get("model") or candidate_profile)
    card = {
        "version": modelcard.CARD_VERSION,
        "key": f"{base_url}|{model_id}",
        "profile": candidate_profile,
        "model": candidate_profile,
        "ts": time.time(),
        "measured": {"overall": candidate_score,
                     "pass_at_1": candidate_score,
                     "base_pass_at_1": base_score,
                     "delta": delta,
                     "holdout_ids": list(holdout_ids)},
        "choices": {},
        "calibrated": True,
        "provenance": "Pedacito held-out pass@1 promotion gate",
    }
    card_path = str(modelcard.save_card(card))
    pack_path = ""
    if export_pack_name:
        out_path = model_packs.model_pack_directory() / f"{export_pack_name}.json"
        exported = model_packs.export_model_pack(
            cfg, export_pack_name, [candidate_profile], out_path)
        pack_path = str(exported)
    return PromotionDecision(True, base_score, candidate_score, delta,
                             min_gain, card_path, pack_path,
                             "held-out pass@1 improvement passed")


def _invoke_runner(runner, task: str, teacher_profile: str, cfg):
    try:
        return runner(task, teacher_profile=teacher_profile, cfg=cfg)
    except TypeError:
        return runner(task)


_PYTHON_FENCE_TAGS = {"python", "py", "python3", "py3"}
_FENCE_RE = re.compile(r"```[ \t]*([A-Za-z0-9_+.-]*)[^\n]*\n(.*?)```",
                       flags=re.S)


def _deterministic_verify_reply(content: str) -> bool:
    """Deterministic gate for distilled teacher replies: non-empty and any
    Python or unlabeled fenced code blocks must parse with ``ast.parse``.

    An unlabeled fence is treated as a Python candidate (that is the shape a
    model uses for code it forgot to tag), while fences explicitly tagged as
    another language are left untouched.
    """
    import ast

    text = str(content or "").strip()
    if not text:
        return False
    for tag, block in _FENCE_RE.findall(text):
        if tag and tag.lower() not in _PYTHON_FENCE_TAGS:
            continue
        try:
            ast.parse(block)
        except (SyntaxError, ValueError):
            return False
    return True


def _load_teacher_cfg(teacher_profile: str):
    """The teacher profile config, loaded once for budget pre-flight."""
    from .config import load as load_config

    return load_config(profile=teacher_profile, require_hardware=False,
                       warn_budgets=False)


def _distill_prompt_tokens(task: str) -> int:
    """Rough prompt-token estimate for one teacher task: the task text plus a
    small fixed chat-scaffolding overhead."""
    return max(1, (len(task) + 3) // 4) + 8


def _preflight_distill(task: str, teacher_cfg, cap: float,
                       spent: float) -> tuple[int | None, bool]:
    """Pre-call budget check for the default distill runner.

    Returns ``(max_tokens, refuse)``. ``max_tokens`` is the completion budget
    to hand the runner (``None`` means "keep the runner's default"); ``refuse``
    is True when even the cheapest possible call cannot fit the remaining
    budget, in which case the caller must stop without spending anything.
    """
    rem = cap - spent
    if rem <= 0:
        return None, True
    price_in = float(getattr(teacher_cfg, "price_input_per_mtok", 0) or 0)
    price_out = float(getattr(teacher_cfg, "price_output_per_mtok", 0) or 0)
    prompt_cost = _distill_prompt_tokens(task) * price_in / 1_000_000
    if price_out <= 0:
        # No completion pricing: a call's cost cannot be bounded up front, so
        # leave it to the runner (the post-call check still enforces the cap).
        return None, False
    configured_max = max(256, int(getattr(
        teacher_cfg, "max_tokens_answer", 2048) or 2048))
    full_cost = prompt_cost + configured_max * price_out / 1_000_000
    if full_cost <= rem + 1e-12:
        return None, False                     # a full call fits within `rem`
    min_tokens = 128
    min_cost = prompt_cost + min_tokens * price_out / 1_000_000
    if min_cost > rem + 1e-12:
        return None, True                      # prompt + 128 tokens overruns
    affordable = int((rem - prompt_cost) * 1_000_000 / price_out)
    clamped = max(min_tokens, min(configured_max, affordable))
    return clamped, False


def _default_distill_runner(task: str, *, teacher_profile: str, cfg,
                            max_tokens: int | None = None):
    """One explicit teacher completion; deterministic validity gate is local."""
    from .llm import LLMClient

    teacher_cfg = _load_teacher_cfg(teacher_profile)
    client = LLMClient(teacher_cfg)
    messages = [{"role": "user", "content": task}]
    if max_tokens is None:
        max_tokens = max(256, int(getattr(
            teacher_cfg, "max_tokens_answer", 2048) or 2048))
    reply = client.chat(messages, max_tokens=max_tokens)
    if isinstance(reply, dict):
        content = str(reply.get("content") or reply.get("text") or "")
        usage = reply.get("usage") or {}
    else:
        content = str(reply or "")
        usage = {}
    transcript = [*messages, {"role": "assistant", "content": content}]
    # Use the server's usage if supplied; otherwise estimate from client stats.
    stats = getattr(client, "stats", {}) or {}
    prompt_tokens = int(usage.get("prompt_tokens")
                        or stats.get("prompt_tokens") or 0)
    completion_tokens = int(usage.get("completion_tokens")
                            or stats.get("completion_tokens") or 0)
    cost = ((prompt_tokens * float(getattr(teacher_cfg, "price_input_per_mtok", 0)
                                   or 0)
             + completion_tokens * float(getattr(
                 teacher_cfg, "price_output_per_mtok", 0) or 0)) / 1_000_000)
    return {"messages": transcript,
            "verify_passed": _deterministic_verify_reply(content),
            "cost_usd": cost,
            "metadata": {"prompt_tokens": prompt_tokens,
                         "completion_tokens": completion_tokens}}


def _redact_and_scan(value: Any) -> tuple[Any, bool]:
    if isinstance(value, str):
        result = safety.redact(value)
        for finding in security.scan_text_for_secrets(result):
            raw = finding.secret or finding.raw_match
            if raw:
                result = result.replace(raw, "[REDACTED]")
        return result, bool(security.scan_text_for_secrets(result))
    if isinstance(value, list):
        out, bad = [], False
        for item in value:
            clean, residual = _redact_and_scan(item)
            out.append(clean)
            bad = bad or residual
        return out, bad
    if isinstance(value, dict):
        out, bad = {}, False
        for key, item in value.items():
            clean_key, key_bad = _redact_and_scan(str(key))
            clean, residual = _redact_and_scan(item)
            out[clean_key] = clean
            bad = bad or key_bad or residual
        return out, bad
    if isinstance(value, tuple):
        clean, bad = _redact_and_scan(list(value))
        return clean, bad
    return value, False


def run_distillation(root: Path, cfg, *, teacher_profile: str,
                     tasks: list[str], max_cost_usd: float = 5.0,
                     dry_run: bool = False, runner=None) -> DistillReport:
    """Run teacher tasks under a budget cap and retain verified transcripts."""
    from . import trajectories

    cap = float(max_cost_usd)
    if cap < 0:
        raise ValueError("max_cost_usd must be non-negative")
    task_list = [str(task) for task in tasks]
    if dry_run:
        return DistillReport(str(teacher_profile), len(task_list), 0, 0, 0.0,
                             cap, False, ())
    runner = runner or _default_distill_runner
    default_runner = runner is _default_distill_runner
    teacher_cfg = _load_teacher_cfg(str(teacher_profile)) if default_runner else None
    cost = 0.0
    attempted = verified = 0
    paths: list[str] = []
    stopped = False
    for task in task_list:
        if cost >= cap:
            stopped = True
            break
        max_tokens = None
        if default_runner:
            # Pre-flight the budget BEFORE making a billable call: clamp the
            # completion budget to what the remaining cap can afford, or
            # refuse outright (spending $0.00) when even the cheapest call
            # would overrun.
            max_tokens, refuse = _preflight_distill(
                task, teacher_cfg, cap, cost)
            if refuse:
                stopped = True
                break
        attempted += 1
        if default_runner:
            result = _default_distill_runner(
                task, teacher_profile=str(teacher_profile), cfg=cfg,
                max_tokens=max_tokens)
        else:
            result = _invoke_runner(runner, task, str(teacher_profile), cfg)
        if not isinstance(result, dict):
            continue
        task_cost = max(0.0, float(result.get("cost_usd", 0.0) or 0.0))
        prev_cost = cost
        cost += task_cost
        if cost > cap + 1e-9 and prev_cost < cap:
            # The call exceeded the authorized remaining budget: stop without
            # persisting this over-budget result.
            stopped = True
            break
        if result.get("verify_passed") is not True:
            if cost >= cap:
                stopped = True
                break
            continue
        messages = result.get("messages")
        if not isinstance(messages, list):
            continue
        clean, residual = _redact_and_scan(messages)
        if residual:
            continue
        metadata = dict(result.get("metadata") or {})
        metadata.update({
            "verify_passed": True, "teacher_profile": str(teacher_profile),
            "task_hash": hashlib.sha256(task.encode("utf-8")).hexdigest(),
            "cost_usd": task_cost, "distilled": True,
        })
        payload = {"metadata": metadata, "messages": clean}
        payload, residual = _redact_and_scan(payload)
        if residual:
            continue
        path = trajectories._write_payload(
            trajectories.directory(root), payload)
        if path is not None:
            paths.append(str(path))
            verified += 1
        if cost >= cap:
            stopped = True
            break
    return DistillReport(str(teacher_profile), len(task_list), attempted,
                         verified, cost, cap, stopped, tuple(paths))


def build_curriculum_dataset(root, out_path, *, max_examples: int = 500,
                             include_synthetic: bool = True) -> dict:
    """Export a decomposition-curriculum dataset (WP-9020).

    A first-class, pure-Python dataset/curriculum recipe (see
    :data:`DATASET_RECIPES`): pulls verified multi-step / RLM /
    gather-then-edit / map-reduce trajectories from a project's ``.pedacito/``
    and writes compact ShareGPT/ChatML JSONL ordered by progressive difficulty
    stages. No GPU or torch is imported during generation.
    """
    from . import dataset

    return dataset.export_decomposition_curriculum(
        root, out_path, max_examples=max_examples,
        include_synthetic=include_synthetic)


__all__ = [
    "TRAIN_BACKENDS", "DATASET_RECIPES", "TrainPlan", "PromotionDecision",
    "DistillReport",
    "plan_training", "run_training", "backend_preflight",
    "evaluate_and_promote", "run_distillation", "build_curriculum_dataset",
]
