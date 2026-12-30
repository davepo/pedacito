"""WP-5001A: import-cycle and monkeypatch-forwarding guards for `pedacito.config`.

The former single-module `pedacito/config.py` is now a package. These tests
pin two properties the split must keep:

* every module imports in a fresh interpreter (no circular-import failures),
  and the module-level dependency graph inside the package stays acyclic;
* collaborators read live from `pedacito.config`, so tests and callers that
  monkeypatch `config.USER_CONFIG` (or another attribute) keep working.
"""
from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CONFIG_DIR = ROOT / "pedacito" / "config"

CONFIG_MODULES = (
    "pedacito.config",
    "pedacito.config.paths",
    "pedacito.config.schema",
    "pedacito.config.endpoints",
    "pedacito.config.budgets",
    "pedacito.config.loader",
    "pedacito.config.templates",
    "pedacito.config.profile_alias",
)


def _run_fresh(code: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = (str(ROOT) + os.pathsep + existing) if existing else str(ROOT)
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(ROOT),
        env=env,
        shell=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )


def test_config_module_list_covers_every_file():
    on_disk = {
        "pedacito.config" if path.name == "__init__.py"
        else f"pedacito.config.{path.stem}"
        for path in CONFIG_DIR.glob("*.py")
    }
    assert on_disk == set(CONFIG_MODULES)


@pytest.mark.parametrize("module", CONFIG_MODULES)
def test_config_module_imports_in_a_fresh_interpreter(module):
    code = (
        "import importlib\n"
        f"mod = importlib.import_module({module!r})\n"
        "import pedacito.config as pkg\n"
        "assert mod is not None\n"
        "assert pkg.Config is not None\n"
        "print('WP5001A-OK')\n"
    )
    proc = _run_fresh(code)
    assert proc.returncode == 0, proc.stderr
    assert "WP5001A-OK" in proc.stdout
    assert "circular import" not in (proc.stderr or "").lower()


def test_config_subpackage_import_graph_is_acyclic():
    """Only module-level imports count; lazy in-function imports cannot cycle."""
    package = "pedacito.config"
    files = sorted(CONFIG_DIR.glob("*.py"))
    assert files
    graph: dict[str, set[str]] = {}
    for path in files:
        module = f"{package}.{path.stem}"
        graph[module] = set()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in tree.body:
            if not isinstance(node, ast.ImportFrom) or not node.level:
                continue
            # Relative import from a module inside pedacito.config:
            # level 1 -> pedacito.config, level 2 -> pedacito.
            base = ["pedacito", "config"][: 3 - node.level]
            if node.module:
                base.append(node.module)
            target = ".".join(base)
            if target.startswith(package + ".") and target in graph:
                graph[module].add(target)
            else:
                for alias in node.names:
                    candidate = f"{target}.{alias.name}"
                    if candidate in graph:
                        graph[module].add(candidate)

    visiting: set[str] = set()
    done: set[str] = set()

    def walk(module: str, chain: tuple[str, ...]) -> None:
        if module in done:
            return
        assert module not in visiting, "cycle: " + " -> ".join(chain + (module,))
        visiting.add(module)
        for dep in graph.get(module, ()):
            walk(dep, chain + (module,))
        visiting.remove(module)
        done.add(module)

    for module in graph:
        walk(module, ())


def test_user_config_monkeypatch_reaches_paths_and_loader(tmp_path, monkeypatch):
    import pedacito.config as config

    cfg_path = tmp_path / "user" / "config.toml"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(
        '[universal]\n'
        'base_url = "https://api.deepseek.com/v1"\n'
        'model = "hosted-test-model"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(config, "USER_CONFIG", cfg_path)

    # paths._trust_path reads the live package attribute.
    assert config._trust_path() == cfg_path.parent / config.TRUST_FILE

    # loader.load reads the live package attribute too.
    cfg = config.load(use_env=False, require_hardware=False,
                      warn_budgets=False, upgrade_user_config=False)
    assert cfg.model == "hosted-test-model"
    assert cfg.sources["model"] == f"user config ({cfg_path})"


def test_user_config_monkeypatch_reaches_template_writer(tmp_path, monkeypatch):
    import pedacito.config as config

    target = tmp_path / "starter.toml"
    monkeypatch.setattr(config, "USER_CONFIG", target)
    written = config.write_template()
    assert written == target
    assert target.is_file()
    assert target.read_text(encoding="utf-8") == config.TEMPLATE
