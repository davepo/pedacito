"""ACC-3: oversized W057 CLI prompts refuse before any wire POST."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from tests._v096_r07_helpers import (  # noqa: E402
    _env,
    _make_project,
    _write_cli_config,
)
from tests.helpers.v092_harnesses import (  # noqa: E402
    LoopbackMultiProviderServer,
    isolated_xdg_env,
)


def test_acc3_w057_cli_oversized_task_refuses_zero_wire_ask_and_auto(tmp_path):
    big = ("Please analyze this large requirement in detail: "
           + ("the quick brown fox jumps over the lazy dog " * 380))
    for subcmd in ("ask", "auto"):
        root = tmp_path / f"w057-{subcmd}"
        _make_project(root / "proj")
        with LoopbackMultiProviderServer(default_scenario={
            "provider": "openai", "model": "gpt-mock",
            "text": "should never be dispatched",
            "usage": {"prompt_tokens": 1000, "completion_tokens": 200},
        }) as srv:
            cfg_path = _write_cli_config(root / "config.toml",
                                          srv.openai_base_url)
            text = cfg_path.read_text(encoding="utf-8").replace(
                "context_tokens = 8192", "context_tokens = 4096")
            cfg_path.write_text(text, encoding="utf-8")
            env = isolated_xdg_env(root / "env")
            env = _env(env)
            if subcmd == "ask":
                cmd = [sys.executable, "-m", "pedacito", "ask",
                       str(root / "proj"), "--profile", "mock", "--json",
                       "--config", str(cfg_path),
                       "--execution-mode", "two_phase", "-t", big]
            else:
                cmd = [sys.executable, "-m", "pedacito", "auto",
                       str(root / "proj"), "--profile", "mock",
                       "--config", str(cfg_path), "--max-tasks", "1",
                       "-y", "-t", big]
            proc = subprocess.run(
                cmd, cwd=str(root), env=env, capture_output=True, text=True,
                encoding="utf-8", timeout=60)
            posts = [r for r in srv.requests if r.get("method") == "POST"]
        out = (proc.stdout or "") + (proc.stderr or "")
        assert proc.returncode != 0, (subcmd, out)
        assert posts == [], (subcmd, out)
        assert "Reduce ONE OR MORE" in out or "prompt would be" in out, out


