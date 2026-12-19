#!/usr/bin/env python3
"""WP-9501 slice 01d: freeze matched v0.9.4 development tasks + comparison manifest.

Generates a sealed JSON manifest for local comparison of Pedacito 0.9.4
against available compatible Pi, OpenCode and Aider on development fixtures
only. The v0.9.8 unseen holdout is never read or embedded. No hosted inference
is attempted: server metadata comes from the loopback Lemonade endpoint and
comparator probes are PATH/offline-version lookups only.

Usage:
    python scripts/freeze_v094_manifest.py \
        --out /mnt/hdd/projects/reference/v095-runs/run-001/bench/v094_local_comparison_manifest.json
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from pedacito import comparison  # noqa: E402

DEFAULT_OUT = Path(
    "/mnt/hdd/projects/reference/v095-runs/run-001/bench/"
    "v094_local_comparison_manifest.json"
)
MODEL_ROOT = Path("/mnt/secondary/models/hf_models")

# Frozen v0.9.4 tier matrix (matches the v0.9.3/v0.9.4 protocol model families
# available on this host). Weight SHA-256 values are computed live from disk.
TIER_SPECS = (
    {
        "tier": "4B",
        "band": "<=14b",
        "model_id": "Qwen3.5-4B-3D-Coder-Q8_0",
        "checkpoint": "ccore/Qwen3.5-4B-3D-Coder:Q8_0",
        "quantization": "Q8_0",
        "family": "qwen3.5",
        "model_file": (
            "models--ccore--Qwen3.5-4B-3D-Coder/snapshots/"
            "4b9f05f3a0382725b679c5e32a338b88acaf0064/"
            "Qwen3.5-4B-3D-Coder-Q8_0.gguf"
        ),
        "vram_gb": 5.15,
    },
    {
        "tier": "9B",
        "band": "<=14b",
        "model_id": "Qwopus3.5-9B-Coder-GGUF-Q6_K",
        "checkpoint": "Jackrong/Qwopus3.5-9B-Coder-GGUF:Q6_K",
        "quantization": "Q6_K",
        "family": "qwen3.5",
        "model_file": (
            "models--Jackrong--Qwopus3.5-9B-Coder-GGUF/snapshots/"
            "0a758aadac96f341f2f6554a615040e5d39a6e38/"
            "Qwopus3.5-9B-coder-Exp-Q6_K.gguf"
        ),
        "vram_gb": 8.28,
    },
    {
        "tier": "27B-35B+",
        "band": "15b-39b",
        "model_id": (
            "Qwen3.8-27B-GSQ-RCO-GGUF-Qwen3.8-27B-GSQ-RCO-IQ3_S"
        ),
        "checkpoint": (
            "ISTA-DASLab/Qwen3.8-27B-GSQ-RCO-GGUF:"
            "Qwen3.8-27B-GSQ-RCO-IQ3_S"
        ),
        "quantization": "IQ3_S",
        "family": "qwen3.8",
        "model_file": (
            "models--ISTA-DASLab--Qwen3.8-27B-GSQ-RCO-GGUF/snapshots/"
            "d562806dbafae37109975e970aae91b43e73b440/"
            "Qwen3.8-27B-GSQ-RCO-IQ3_S.gguf"
        ),
        "vram_gb": 12.67,
    },
)


def _template_for(family: str) -> dict:
    path = REPO_ROOT / "pedacito" / "data" / "arch_library.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        entries = data.get("library") or []
    except (OSError, ValueError):
        entries = []
    entry = next((e for e in entries
                  if str(e.get("family", "")).lower() == family.lower()), {})
    return {
        "family": str(entry.get("family") or family),
        "native_tool_format": str(entry.get("native_tool_format") or ""),
        "thinking_spec": entry.get("thinking_spec") or {},
        "sampler": entry.get("sampler") or {},
        "source": "pedacito/data/arch_library.json",
    }


def _discover_known_cli_paths() -> dict[str, str]:
    found: dict[str, str] = {}
    env_path = os.environ.get("OPENCODE_CLI_PATH", "").strip()
    candidates = [env_path] if env_path else []
    candidates.extend(sorted(glob.glob(str(
        Path.home() / ".var/app/ai.opencode.opencode/config/ai.opencode.desktop"
        "/cli/*/opencode-cli"))))
    for candidate in reversed(candidates):
        if candidate and Path(candidate).is_file():
            found["opencode"] = candidate
            break
    return found


def build_local_manifest(
    *,
    repo_root: Path = REPO_ROOT,
    base_commit: str = comparison.FROZEN_BASE_COMMIT,
    server_url: str = "http://127.0.0.1:11434",
    seed: int = comparison.DEFAULT_SEED,
    repetitions: int = comparison.DEFAULT_REPETITIONS,
    timeout_s: int = comparison.DEFAULT_TIMEOUT_S,
    retry_cap: int = comparison.DEFAULT_RETRY_CAP,
    frozen_at: str | None = None,
) -> dict:
    env = comparison.collect_local_environment(server_url)
    hardware = env["hardware"]
    server = env["server"]
    server_models = {m["id"]: m for m in server.get("models", [])
                     if m.get("id")}
    tasks = comparison.freeze_development_tasks()
    plan = comparison.comparison_plan(
        [item["id"] for item in tasks["items"]],
        seed=seed, repetitions=repetitions,
        contexts=comparison.DEFAULT_CONTEXTS,
    )
    limits = {
        "wall_clock_timeout_s": int(timeout_s),
        "holdout_timeout_s": int(timeout_s),
        "retry_cap": int(retry_cap),
        "max_repair_rounds": int(retry_cap),
        "hosted_spend_cap_usd": 0.0,
        "max_concurrent_tasks": 1,
    }
    tool_permissions = {
        "mode": "sandboxed_local_only",
        "workspace": "disposable per-task copy under /tmp/opencode",
        "read": ["task fixture files"],
        "write": ["task workspace copy only"],
        "execute": [
            "declared fixture grader test command only",
            "python/pytest for generated tests in workspace copy",
        ],
        "network": "denied",
        "hosted_network": "denied",
        "shell": "bounded to workspace copy; no host commands",
        "personal_config": "must not be reused; isolated HOME/XDG required",
        "approval": "never for fixture grader commands",
    }
    tiers = []
    for spec in TIER_SPECS:
        model_path = MODEL_ROOT / spec["model_file"]
        model_sha = (comparison.sha256_file(model_path)
                     if model_path.is_file() else "")
        model_meta = server_models.get(spec["model_id"], {})
        recipe_options = model_meta.get("recipe_options") or {}
        ctx = int(recipe_options.get("ctx_size")
                  or model_meta.get("context_length") or 0)
        server_entry = {
            "name": server.get("name", "lemonade"),
            "version": server.get("version", ""),
            "endpoint": server.get("endpoint", server_url),
            "backend": server.get("backend", "llamacpp"),
            "recipe_options": recipe_options,
            "status": server.get("status", "UNAVAILABLE"),
        }
        tiers.append({
            "tier": spec["tier"],
            "band": spec["band"],
            "model_id": spec["model_id"],
            "checkpoint": spec["checkpoint"],
            "quantization": spec["quantization"],
            "model_file": str(model_path),
            "model_sha256": model_sha if model_sha else "MISSING",
            "vram_gb": spec["vram_gb"],
            "template": _template_for(spec["family"]),
            "server": server_entry,
            "context": {
                "evaluation_context_budgets": list(comparison.DEFAULT_CONTEXTS),
                "server_context_tokens": ctx,
                "max_context_window": model_meta.get("max_context_window"),
                "effective_band_context_tokens": (
                    16384 if spec["band"] == "<=14b" else 24576
                ),
            },
            "limits": dict(limits),
        })
    protocol = {
        "seed": int(seed),
        "paired_repetitions": int(repetitions),
        "cold_warm_order": plan["cold_warm_order"],
        "cold_warm_policy": plan["cold_warm_policy"],
        "task_order": plan["task_order"],
        "task_order_sha256": plan["task_order_sha256"],
        "task_order_policy": plan["task_order_policy"],
        "context_budgets": plan["context_budgets"],
        "limits": limits,
        "tool_permissions": tool_permissions,
    }
    comparators_entry = comparison.probe_comparators(
        comparison.COMPARATOR_HARNESSES,
        known_paths=_discover_known_cli_paths(),
    )
    # A desktop-bundled OpenCode CLI found outside PATH is recorded, but it is
    # still incompatible until an isolated local-only profile is supplied.
    pedacito_baseline = {
        "harness": "pedacito",
        "version": comparison.FROZEN_BASE_VERSION,
        "source_commit": base_commit,
        "published_wheel": comparison.PUBLISHED_V094_WHEEL,
        "published_wheel_sha256": comparison.PUBLISHED_V094_WHEEL_SHA256,
        "status": "PENDING_VERIFIED_WHEEL",
        "reason": (
            "independent wheel digest must be verified before scored runs; "
            "local rc wheels do not match the published digest"
        ),
    }
    comparators = {
        "probe_mode": "local PATH + offline --version only; no model calls",
        "entry": comparators_entry,
        "pedacito_baseline": pedacito_baseline,
        "comparison_runs": [],
        "run_status": "BLOCKED_NO_COMPATIBLE_LOCAL_COMPARATOR",
        "notes": (
            "No available compatible Pi/OpenCode/Aider installation with an "
            "isolated local-only profile was found. Missing/incompatible "
            "harnesses are recorded and not replaced by hosted inference."
        ),
    }
    return comparison.build_manifest(
        repo_root=repo_root,
        base_commit=base_commit,
        tasks=tasks,
        tiers=tiers,
        hardware=hardware,
        protocol=protocol,
        comparators=comparators,
        baseline_pedacito=pedacito_baseline,
        frozen_at=frozen_at,
    )


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    parser.add_argument("--repo", default=str(REPO_ROOT))
    parser.add_argument("--base-commit", default=comparison.FROZEN_BASE_COMMIT)
    parser.add_argument("--server-url", default="http://127.0.0.1:11434")
    parser.add_argument("--seed", type=int, default=comparison.DEFAULT_SEED)
    parser.add_argument("--repetitions", type=int,
                        default=comparison.DEFAULT_REPETITIONS)
    parser.add_argument("--timeout-s", type=int,
                        default=comparison.DEFAULT_TIMEOUT_S)
    parser.add_argument("--retry-cap", type=int,
                        default=comparison.DEFAULT_RETRY_CAP)
    parser.add_argument("--frozen-at", default=None)
    parser.add_argument("--json", action="store_true",
                        help="print the full manifest to stdout")
    args = parser.parse_args(argv)
    try:
        manifest = build_local_manifest(
            repo_root=Path(args.repo), base_commit=args.base_commit,
            server_url=args.server_url, seed=args.seed,
            repetitions=args.repetitions, timeout_s=args.timeout_s,
            retry_cap=args.retry_cap, frozen_at=args.frozen_at,
        )
        written = comparison.write_manifest(Path(args.out), manifest)
    except (ValueError, comparison.LocalOnlyViolation) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(manifest, indent=2, ensure_ascii=False,
                         sort_keys=True))
    else:
        summary = {
            "manifest": str(written),
            "manifest_sha256": manifest["manifest_sha256"],
            "base_commit": manifest["base"]["base_commit"],
            "development_tasks": manifest["tasks"]["count"],
            "suite_counts": manifest["tasks"]["suite_counts"],
            "tiers": [t["tier"] for t in manifest["tiers"]],
            "comparators": {
                k: v["status"]
                for k, v in manifest["comparators"]["entry"].items()
            },
            "run_status": manifest["comparators"]["run_status"],
            "hosted_product_calls": manifest["policy"]["hosted_product_calls"],
        }
        print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
