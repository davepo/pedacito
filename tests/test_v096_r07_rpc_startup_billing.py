"""R07: fresh-project RPC startup must not issue unledgered billable POSTs."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests._v096_r07_helpers import (  # noqa: E402
    _env,
    _make_project,
    _write_cli_config,
)
from tests.helpers.v092_harnesses import (  # noqa: E402
    LoopbackMultiProviderServer,
    isolated_xdg_env,
)


def _billable_posts(srv) -> list[dict]:
    return [
        r for r in srv.requests
        if r.get("method") == "POST"
        and str(r.get("path", "")).split("?", 1)[0].endswith(
            ("/chat/completions", "/responses"))
    ]


def _rpc_frame(method: str, params: dict | None = None) -> str:
    frame = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        frame["params"] = params
    return json.dumps(frame) + "\n"


def _run_rpc(root: Path, proj: Path, cfg_path: Path, frame: str,
             *, timeout: int = 60) -> subprocess.CompletedProcess:
    env = _env(isolated_xdg_env(root / "env"))
    return subprocess.run(
        [sys.executable, "-m", "pedacito", "rpc", str(proj),
         "--profile", "mock", "--config", str(cfg_path)],
        cwd=str(root), env=env, capture_output=True, text=True,
        encoding="utf-8", input=frame, timeout=timeout)


def _project(root: Path) -> Path:
    proj = root / "proj"
    _make_project(proj)
    (proj / ".pedacitoignore").touch()
    return proj


def _receipts(proj: Path) -> list[Path]:
    return sorted((proj / ".pedacito" / "receipts").glob("*.json"))


def test_fresh_project_rpc_status_makes_no_billable_startup_post(tmp_path):
    root = tmp_path / "rpc-status"
    proj = _project(root)
    with LoopbackMultiProviderServer(default_scenario={
        "provider": "openai", "model": "gpt-mock",
        "text": "No changes needed.",
        "usage": {"prompt_tokens": 1000, "completion_tokens": 200},
    }) as srv:
        cfg_path = _write_cli_config(root / "config.toml",
                                     srv.openai_base_url)
        proc = _run_rpc(root, proj, cfg_path, _rpc_frame("status"))
        assert proc.returncode == 0, proc.stderr
        assert _billable_posts(srv) == [], (
            "fresh RPC startup must not issue an unledgered billable POST: "
            f"{_billable_posts(srv)!r}"
        )
        assert _receipts(proj) == []


def test_fresh_project_rpc_strict_refusal_records_refusal_and_no_post(tmp_path):
    root = tmp_path / "rpc-refusal"
    proj = _project(root)
    with LoopbackMultiProviderServer(default_scenario={
        "provider": "openai", "model": "gpt-mock",
        "text": "should not dispatch",
        "usage": {"prompt_tokens": 1000, "completion_tokens": 200},
    }) as srv:
        cfg_path = _write_cli_config(root / "config.toml",
                                     srv.openai_base_url)
        frame = _rpc_frame("ask", {
            "task": "Report the current value of LIMIT in app.py.",
            "apply": False,
            "events": False,
            "strict_cost": True,
            "max_cost": 0.000001,
        })
        proc = _run_rpc(root, proj, cfg_path, frame)
        assert proc.returncode == 0, proc.stderr
        assert _billable_posts(srv) == [], (
            "strict RPC refusal must issue zero billable POSTs: "
            f"{_billable_posts(srv)!r}"
        )
        receipts = _receipts(proj)
        assert receipts, "strict refusal must persist a receipt"
        totals = json.loads(receipts[-1].read_text(encoding="utf-8"))["totals"]
        assert totals["refused_attempts"] >= 1
        assert totals["settled_attempts"] == 0


def test_fresh_project_rpc_priced_ask_ledgers_every_billable_post(tmp_path):
    root = tmp_path / "rpc-priced"
    proj = _project(root)
    with LoopbackMultiProviderServer(default_scenario={
        "provider": "openai", "model": "gpt-mock",
        "text": "No changes needed.",
        "usage": {"prompt_tokens": 1000, "completion_tokens": 200},
    }) as srv:
        cfg_path = _write_cli_config(root / "config.toml",
                                     srv.openai_base_url)
        frame = _rpc_frame("ask", {
            "task": "Report the current value of LIMIT in app.py.",
            "apply": False,
            "events": False,
            "strict_cost": True,
            "max_cost": 1.0,
        })
        proc = _run_rpc(root, proj, cfg_path, frame)
        assert proc.returncode == 0, proc.stderr
        posts = _billable_posts(srv)
        assert posts, "priced RPC ask must still reach the model"
        receipts = _receipts(proj)
        assert receipts, "priced RPC ask must persist a receipt"
        totals = json.loads(receipts[-1].read_text(encoding="utf-8"))["totals"]
        assert totals["settled_attempts"] >= 1
        assert totals["refused_attempts"] == 0
        assert totals["wire_posts"] == len(posts)
