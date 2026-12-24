"""R12-F3 regression: a dependency-free `--no-deps` install gives a
controlled diagnostic for commands that need the required `requests` package,
never an uncaught ModuleNotFoundError traceback (and offline commands still
work)."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_no_deps_missing_requests_gives_actionable_diagnostic(tmp_path):
    # Simulate `pip install --no-deps`: requests is absent from this
    # interpreter, without touching the real environment.
    blocker = tmp_path / "blocker"
    blocker.mkdir()
    (blocker / "sitecustomize.py").write_text(
        "import importlib.abc\n"
        "class _BlockRequests(importlib.abc.MetaPathFinder):\n"
        "    def find_spec(self, fullname, path=None, target=None):\n"
        "        if fullname == 'requests' or fullname.startswith('requests.'):\n"
        "            raise ModuleNotFoundError(\n"
        "                \"No module named 'requests'\", name='requests')\n"
        "        return None\n"
        "import sys\n"
        "sys.meta_path.insert(0, _BlockRequests())\n",
        encoding="utf-8")

    home = tmp_path / "home"
    cfg_path = home / ".config" / "pedacito" / "config.toml"
    cfg_path.parent.mkdir(parents=True)
    cfg_path.write_text(
        "[universal]\n"
        "vram_gb = 16\n"
        "base_url = \"http://127.0.0.1:11434/api/v1\"\n"
        "model = \"test-model\"\n"
        "provider = \"lemonade\"\n"
        "check_for_updates = false\n"
        "auto_refresh_model_catalog = false\n",
        encoding="utf-8")
    project = tmp_path / "project"
    project.mkdir()
    (project / "coremod.py").write_text(
        "def add(a, b):\n    return a + b\n", encoding="utf-8")

    env = {
        key: value for key, value in os.environ.items()
        if not key.startswith("PEDACITO_")
    }
    env.update({
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "APPDATA": str(home / ".config"),
        "PYTHONPATH": os.pathsep.join(
            [str(blocker), str(ROOT), env.get("PYTHONPATH", "")]),
        "PEDACITO_CHECK_FOR_UPDATES": "false",
        "PEDACITO_AUTO_REFRESH_MODEL_CATALOG": "false",
    })

    def run(*argv):
        return subprocess.run(
            [sys.executable, "-m", "pedacito", *argv],
            cwd=str(project), env=env, text=True, encoding="utf-8",
            errors="replace", capture_output=True, timeout=120, check=False)

    for argv in (("index", "."), ("doctor",)):
        done = run(*argv)
        assert done.returncode != 0, argv
        combined = done.stdout + done.stderr
        assert "requests" in combined, combined
        assert "requirements.txt" in combined, combined
        assert "pip install" in combined, combined
        assert "Traceback (most recent call last)" not in combined, combined
        assert "ModuleNotFoundError" not in combined, combined

    # Dependency-free commands keep working under --no-deps.
    status = run("deps", "status")
    assert status.returncode == 0, status.stderr
    assert "Optional extras" in status.stdout
