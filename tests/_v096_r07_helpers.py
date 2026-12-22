"""Shared loopback-only helpers for v0.9.6 R07 accounting repair tests."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito.config import Config  # noqa: E402
from tests.helpers.v092_harnesses import isolated_xdg_env  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]


def _hosted_cfg(
    base_url: str,
    *,
    tmp_path: Path | None = None,
    price_in: float = 2.0,
    price_out: float = 8.0,
    price_cached: float = 0.5,
    **extra,
) -> Config:
    cfg = Config()
    cfg.base_url = base_url
    cfg.provider = "openai"
    cfg.model = "gpt-mock"
    cfg.tier = "hosted"
    cfg.active_tier = "hosted"
    cfg.active_profile = "mock"
    cfg.api_key = "sk-mock-v096-r07-000000000000"
    cfg.log_sessions = False
    cfg.log_events = False
    cfg.circuit_breaker = False
    cfg.auto_route_allow_hosted = False
    cfg.auto_refresh_model_catalog = False
    cfg.check_for_updates = False
    cfg.stream_usage = True
    cfg.price_input_per_mtok = price_in
    cfg.price_output_per_mtok = price_out
    cfg.price_cached_per_mtok = price_cached
    for key in ("price_input_per_mtok", "price_output_per_mtok",
                "price_cached_per_mtok"):
        cfg.sources[key] = "profile 'mock' (explicit)"
    if tmp_path is not None:
        cfg._root = str(tmp_path)
    for key, value in extra.items():
        setattr(cfg, key, value)
    return cfg


def _env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    old = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(REPO_ROOT) if not old else (
        str(REPO_ROOT) + os.pathsep + old)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if extra:
        env.update(extra)
    return env


WORKER_SRC = r'''
import json, sys, time
from pathlib import Path
from pedacito import billing
from pedacito.config import Config
from pedacito.llm import LLMClient

args = json.loads(sys.argv[1])
root = Path(args["root"])
root.mkdir(parents=True, exist_ok=True)
cfg = Config()
cfg.base_url = args["base_url"]
cfg.provider = "openai"
cfg.model = "gpt-mock"
cfg.tier = "hosted"
cfg.active_tier = "hosted"
cfg.active_profile = "lastcent"
cfg.api_key = "sk-mock-local-only"
cfg.price_input_per_mtok = 2.0
cfg.price_output_per_mtok = 8.0
cfg.price_cached_per_mtok = 0.5
for key in ("price_input_per_mtok", "price_output_per_mtok",
            "price_cached_per_mtok"):
    cfg.sources[key] = "test synthetic"
cfg.log_sessions = False
cfg.log_events = False
cfg.circuit_breaker = False
cfg.auto_route_allow_hosted = False
cfg.auto_refresh_model_catalog = False
cfg.check_for_updates = False
cfg._root = str(root)
ledger = billing.BillingLedger(
    Path(args["ledger"]), root_task_id=args["job"],
    max_cost_usd=float(args["cap"]), strict=True)
if args.get("ready"):
    Path(args["ready"]).write_text("ready")
    go = Path(args["go"])
    for _ in range(600):
        if go.exists():
            break
        time.sleep(0.05)
out = err = None
with billing.use_ledger(ledger, cfg):
    client = LLMClient(cfg)
    client.echo_stream = False
    try:
        out = client.chat(
            [{"role": "user", "content": args.get("prompt", "quote")}],
            int(args.get("max_tokens", 500)), stream=False)
    except Exception as exc:
        err = type(exc).__name__ + ": " + str(exc)
Path(args["done"]).write_text(json.dumps({"output": out, "error": err}), encoding="utf-8")
'''


def _spawn_worker(worker: Path, args: dict) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, str(worker), json.dumps(args)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        encoding="utf-8", env=_env(), cwd=str(REPO_ROOT))


def _write_cli_config(path: Path, url: str) -> Path:
    lines = [
        "auto_route_allow_hosted = false",
        "auto_route_specialties = false",
        "check_for_updates = false",
        "auto_refresh_model_catalog = false",
        "refresh_summaries = 0",
        "log_sessions = false",
        "log_events = false",
        "backup = false",
        "review = false",
        "verify_tests = false",
        'auto_verify = ""',
        "auto_micro_calibrate = false",
        "profile_probe_on_load = false",
        "auto_fit = false",
        "auto_detect_context = false",
        "use_memory = false",
        "use_skills = false",
        "use_project_instructions = false",
        "allow_write = false",
        "allow_shell = false",
        "sandbox = false",
        'permission_mode = "plan"',
        'approval_policy = "never"',
        "circuit_breaker = false",
        "max_consecutive_failures = 1",
        "timeout = 20.0",
        "load_wait_seconds = 1",
        "context_tokens = 8192",
        "reserve_tokens = 1024",
        "max_tokens_answer = 128",
        "max_tokens_step = 64",
        "max_tokens_build = 128",
        "max_output_tokens = 128",
        "request_max_tokens_cap = 128",
        "strict_cost_budget = false",
        "max_cost = 5.0",
        "",
        "[profiles.mock]",
        f'base_url = "{url}"',
        'model = "gpt-mock"',
        'provider = "openai"',
        'tier = "hosted"',
        'api_key = "sk-mock-local-only"',
        "auto_route_allow_hosted = false",
        "auto_resume_rate_limits = false",
        "context_tokens = 8192",
        "reserve_tokens = 1024",
        "max_tokens_answer = 128",
        "max_tokens_step = 64",
        "max_tokens_build = 128",
        "max_output_tokens = 128",
        "request_max_tokens_cap = 128",
        "auto_fit = false",
        "auto_detect_context = false",
        "auto_micro_calibrate = false",
        "profile_probe_on_load = false",
        "auto_refresh_model_catalog = false",
        "circuit_breaker = false",
        "max_consecutive_failures = 1",
        "timeout = 20.0",
        'price_version = "test-synthetic"',
        "price_input_per_mtok = 2.0",
        "price_output_per_mtok = 8.0",
        "price_cached_per_mtok = 0.5",
        "price_cache_write_per_mtok = 0.0",
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _make_project(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "app.py").write_text(
        "LIMIT = 10\n\n\ndef check(n):\n    return n < LIMIT\n",
        encoding="utf-8")


def _run_cli(root: Path, args: list[str], *, timeout: int = 60):
    env = _env(isolated_xdg_env(root / "env"))
    proc = subprocess.run(
        [sys.executable, "-m", "pedacito", *args],
        cwd=str(root), env=env, capture_output=True, text=True,
        encoding="utf-8", timeout=timeout)
    return proc, (proc.stdout or "") + (proc.stderr or "")


