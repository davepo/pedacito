"""WP-4205B: prompt recipes, redacted doctor bundles and global safe mode.

Everything here is offline: recipe list/show/dry-run never builds an index or
contacts a model, the doctor bundle is built from local state only, and safe
mode is applied after the config stack so neither ``.pedacito.toml`` nor a
``PEDACITO_*`` variable can weaken it.
"""
from __future__ import annotations

import dataclasses
import json
import os
import sys
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import (  # noqa: E402
    cli, config as config_mod, deps, env_resolve, export, how_index, loop,
    profiler, recipes, sandbox,
)
from pedacito.config import Config, apply_safe_mode  # noqa: E402

SECRET = "ghp_1a2B3c4D5e6F7g8H9i0J1k2L3m4N5o6P7q8R"


def _clear_pedacito_env(monkeypatch) -> None:
    for key in list(os.environ):
        if key.startswith("PEDACITO_"):
            monkeypatch.delenv(key, raising=False)


@pytest.fixture
def isolated_user_config(monkeypatch, tmp_path):
    cfg_path = tmp_path / "user" / "config.toml"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config_mod, "USER_CONFIG", cfg_path)
    monkeypatch.setattr(cli, "USER_CONFIG", cfg_path)
    _clear_pedacito_env(monkeypatch)
    return cfg_path


# ------------------------------------------------------------------ recipes ---

def test_bundled_recipe_contract():
    assert dataclasses.is_dataclass(recipes.Recipe)
    recipe = recipes.get_recipe("review-pr")
    assert recipe.name == "review-pr"
    assert recipe.source == "bundled"
    assert recipe.mode == "ask"
    assert recipe.params == ("base",)
    assert "{base}" in recipe.prompt_template
    assert recipes.get_recipe("fix-lint").params == ()
    names = [r.name for r in recipes.list_recipes()]
    for name in ("review-pr", "add-tests", "fix-lint", "explain-arch"):
        assert name in names
    with pytest.raises(recipes.RecipeError):
        recipes.get_recipe("no-such-recipe")
    with pytest.raises(dataclasses.FrozenInstanceError):
        recipe.name = "changed"


def test_render_recipe_substitutes_and_names_mistakes():
    recipe = recipes.get_recipe("review-pr")
    rendered = recipes.render_recipe(recipe, {"base": "main"})
    assert "`main`" in rendered and "{base}" not in rendered
    with pytest.raises(recipes.RecipeError) as missing:
        recipes.render_recipe(recipe, {})
    assert "--var base=VALUE" in str(missing.value)
    with pytest.raises(recipes.RecipeError):
        recipes.render_recipe(recipe, {"base": "main", "extra": "x"})


def test_user_and_project_recipes_load_with_precedence(
        isolated_user_config, tmp_path):
    user_dir = isolated_user_config.parent / "recipes"
    user_dir.mkdir(parents=True)
    (user_dir / "shared.toml").write_text(
        'name = "shared"\ndescription = "user version"\n'
        "params = [\"x\"]\nprompt = \"user {x}\"\n", encoding="utf-8")
    (user_dir / "user-only.toml").write_text(
        'description = "personal"\nprompt = "personal prompt"\n',
        encoding="utf-8")

    root = tmp_path / "project"
    project_dir = root / ".pedacito" / "recipes"
    project_dir.mkdir(parents=True)
    (project_dir / "shared.toml").write_text(
        'name = "shared"\ndescription = "project version"\n'
        'mode = "plan"\nparams = ["x"]\nprompt = "project {x}"\n',
        encoding="utf-8")
    (project_dir / "project-only.toml").write_text(
        'name = "project-only"\nprompt = "project-only prompt"\n',
        encoding="utf-8")

    project_shared = recipes.get_recipe("shared", root)
    assert project_shared.source == "project"
    assert project_shared.prompt_template == "project {x}"
    assert project_shared.mode == "plan"
    assert recipes.get_recipe("shared").source == "user"
    assert recipes.get_recipe("user-only", root).source == "user"
    assert recipes.get_recipe("project-only", root).source == "project"
    by_name = {r.name: r for r in recipes.list_recipes(root)}
    assert by_name["shared"].source == "project"


def test_project_recipe_symlink_escape_is_skipped(tmp_path):
    root = tmp_path / "project"
    recipe_dir = root / ".pedacito" / "recipes"
    recipe_dir.mkdir(parents=True)
    outside = tmp_path / "outside.toml"
    outside.write_text('name = "outside"\nprompt = "secret"\n', encoding="utf-8")
    link = recipe_dir / "outside.toml"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are unavailable on this platform")
    names = {r.name for r in recipes.list_recipes(root)}
    assert "outside" not in names


def test_recipe_cli_list_show_and_dry_run_are_offline(
        isolated_user_config, tmp_path, monkeypatch, capsys):
    from pedacito import llm

    def forbidden(*_a, **_k):
        raise AssertionError("recipe list/show/dry-run must not build a client")

    monkeypatch.setattr(llm, "LLMClient", forbidden)
    monkeypatch.chdir(tmp_path)

    assert cli.main(["recipe", "list", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert {r["name"] for r in payload["recipes"]} >= {
        "review-pr", "add-tests", "fix-lint", "explain-arch"}

    assert cli.main(["recipe", "show", "review-pr", "--json"]) == 0
    shown = json.loads(capsys.readouterr().out)["recipe"]
    assert shown["name"] == "review-pr" and "{base}" in shown["prompt_template"]

    assert cli.main(["recipe", "run", "review-pr", "--var", "base=main",
                     "--dry-run", "--json"]) == 0
    rendered = json.loads(capsys.readouterr().out)
    assert rendered["dry_run"] is True
    assert "`main`" in rendered["prompt"]
    assert rendered["safe_mode"] is False

    assert cli.main(["recipe", "run", "review-pr", "--dry-run"]) == 2
    assert "missing value" in capsys.readouterr().err

    assert cli.main(["recipe", "run", "fix-lint", "--dry-run"]) == 0
    assert "linter" in capsys.readouterr().out
    assert not (tmp_path / ".pedacito").exists()


def test_recipe_run_rewrites_to_an_ask_task(isolated_user_config, monkeypatch,
                                            tmp_path):
    monkeypatch.chdir(tmp_path)
    args = cli.build_parser().parse_args(
        ["recipe", "run", "add-tests", "--var", "target=src/sync.py"])
    recipe, task = cli._prepare_recipe_run(args)
    assert recipe.name == "add-tests"
    assert "src/sync.py" in task
    assert args.cmd == "ask"
    assert args.task == task
    assert args.apply is True
    assert args.paths == [str(tmp_path)]


# --------------------------------------------------------------- safe mode ---

def test_apply_safe_mode_forces_every_capability_off():
    cfg = Config()
    cfg.permission_mode = "danger"
    cfg.allow_shell = True
    cfg.allow_write = True
    cfg.allow_mcp = True
    cfg.enable_mcp = True
    cfg.enable_web = True
    cfg.allow_fetch = True
    cfg.hooks = {"post_edit": ["python -c 'print(1)'"]}
    cfg.use_skills = True
    cfg.use_project_instructions = True
    assert cfg.safe_mode is False

    returned = apply_safe_mode(cfg)
    assert returned is cfg
    assert cfg.safe_mode is True
    assert cfg.permission_mode == "plan"
    assert cfg.allow_shell is False
    assert cfg.allow_write is False
    assert cfg.allow_mcp is False
    assert cfg.enable_mcp is False
    assert cfg.enable_web is False
    assert cfg.allow_fetch is False
    assert cfg.hooks == {}
    assert cfg.use_skills is False
    assert cfg.use_project_instructions is False
    assert cfg.sources["safe_mode"] == "--safe-mode"


def test_safe_mode_is_never_read_from_config_or_environment(
        isolated_user_config, tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    (root / ".pedacito.toml").write_text(
        "safe_mode = true\n"
        '[universal]\nsafe_mode = true\n'
        '[profiles.default]\nsafe_mode = true\n',
        encoding="utf-8")
    monkeypatch.setenv("PEDACITO_SAFE_MODE", "true")
    cfg = config_mod.load(root=root, require_hardware=False,
                          warn_budgets=False, upgrade_user_config=False)
    assert cfg.safe_mode is False
    assert "safe_mode" not in cfg.sources


def test_safe_mode_parser_works_before_and_after_the_subcommand():
    parser = cli.build_parser()
    before = parser.parse_args(["--safe-mode", "recipe", "list"])
    assert before.safe_mode is True and before.cmd == "recipe"
    after = parser.parse_args(["ask", "--safe-mode", "-t", "task", "."])
    assert after.safe_mode is True and after.cmd == "ask"
    assert parser.parse_args(["recipe", "list"]).safe_mode is False


def test_cli_config_applies_safe_mode_after_every_layer(
        isolated_user_config, monkeypatch):
    isolated_user_config.write_text(
        "[universal]\n"
        'permission_mode = "danger"\n'
        "allow_shell = true\n"
        "allow_write = true\n"
        "allow_mcp = true\n"
        "enable_mcp = true\n"
        "enable_web = true\n"
        "allow_fetch = true\n"
        "use_skills = true\n"
        "use_project_instructions = true\n",
        encoding="utf-8")
    monkeypatch.setenv("PEDACITO_ALLOW_SHELL", "true")
    args = cli.build_parser().parse_args(
        ["--safe-mode", "config", "--root", str(isolated_user_config.parent)])
    cfg = cli._config(args)
    assert cfg.safe_mode is True
    assert cfg.permission_mode == "plan"
    assert cfg.allow_shell is False
    assert cfg.allow_write is False
    assert cfg.allow_mcp is False
    assert cfg.enable_mcp is False
    assert cfg.enable_web is False
    assert cfg.allow_fetch is False
    assert cfg.use_skills is False
    assert cfg.use_project_instructions is False

    report = cli._ask_json_report(cfg, {}, ok=True, files_changed=[],
                                  diff="", verify_passed=None)
    assert report["safe_mode"] is True


def test_cli_safe_mode_notice_and_recipe_json(isolated_user_config, capsys,
                                              monkeypatch):
    monkeypatch.chdir(isolated_user_config.parent.parent)
    assert cli.main(["--safe-mode", "recipe", "list", "--json"]) == 0
    captured = capsys.readouterr()
    assert "[safe mode]" in captured.err
    payload = json.loads(captured.out)
    assert payload["safe_mode"] is True


def test_loop_run_verify_refuses_shell_in_safe_mode(monkeypatch, tmp_path):
    from pedacito import proc

    def forbidden(*_a, **_k):
        raise AssertionError("safe mode must not spawn a verification command")

    monkeypatch.setattr(proc, "run", forbidden)
    cfg = Config()
    apply_safe_mode(cfg)
    passed, detail = loop.run_verify(tmp_path, "pytest -q", cfg=cfg)
    assert passed is False
    assert "safe mode" in detail


# ----------------------------------------------------------- doctor bundle ---

def _fixed_environment(root: Path):
    return env_resolve.ResolvedEnvironment(
        root=root, kind="venv", python=root / ".venv" / "bin" / "python",
        bin_dirs=(root / ".venv" / "bin",), package_manager="pip",
        workspace_root=root, evidence=("pyproject.toml",))


def test_doctor_bundle_is_redacted_deterministic_and_secret_free(
        tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    (root / "app.py").write_text("def login():\n    return True\n",
                                 encoding="utf-8")
    (root / ".env").write_text(f"TOKEN={SECRET}\n", encoding="utf-8")
    events_dir = root / ".pedacito" / "events"
    events_dir.mkdir(parents=True)
    for index in range(7):
        (events_dir / f"{index}.jsonl").write_text(json.dumps({
            "kind": "step", "n": index, "model": f"model-{SECRET}"
        }) + "\n", encoding="utf-8")

    monkeypatch.setattr(profiler, "snapshot",
                        lambda **_kw: {"ok": True, "ram_total_gb": 32.0,
                                       "time": 1.0})
    monkeypatch.setattr(deps, "all_extras_status", lambda: ())
    monkeypatch.setattr(sandbox, "status",
                        lambda *_a, **_k: ("active", "test sandbox"))
    monkeypatch.setattr(env_resolve, "resolve_environment",
                        lambda path: _fixed_environment(Path(path)))

    cfg = Config()
    cfg.api_key = SECRET
    cfg.api_key_env = "SOME_KEY"
    cfg.base_url = f"http://user:{SECRET}@example.com/v1?token={SECRET}"
    cfg.sampler = {"api_key": SECRET, "top_k": 40}
    cfg.mcp_servers = {"leaky": {"command": "run", "env": {"TOKEN": SECRET}}}
    cfg.hooks = {"post_edit": [f"echo {SECRET}"]}
    apply_safe_mode(cfg)

    first = root / "one.zip"
    second = root / "two.zip"
    meta = export.create_doctor_bundle(root, cfg, first)
    export.create_doctor_bundle(root, cfg, second)
    assert first.read_bytes() == second.read_bytes()
    assert meta["schema"] == export.BUNDLE_SCHEMA
    assert meta["safe_mode"] is True

    with zipfile.ZipFile(first) as archive:
        names = archive.namelist()
        assert names == sorted(names)
        for name in names:
            info = archive.getinfo(name)
            assert info.date_time == (1980, 1, 1, 0, 0, 0)
            text = archive.read(name).decode("utf-8")
            assert SECRET not in text, name
            assert "TOKEN=" not in text or name == "README.txt"
        report = json.loads(archive.read("doctor.json"))
        cfg_doc = json.loads(archive.read("config.json"))
        events_doc = json.loads(archive.read("events.json"))
        sandbox_doc = json.loads(archive.read("sandbox.json"))
        assert report["schema"] == export.BUNDLE_SCHEMA
        assert report["safe_mode"] is True
        assert sandbox_doc == {"state": "active", "detail": "test sandbox"}
        assert len(events_doc) == 5
        assert "api_key" not in cfg_doc
        assert "api_key_env" not in cfg_doc
        assert "mcp_servers" not in cfg_doc
        assert "hooks" not in cfg_doc
        assert cfg_doc["safe_mode"] is True
        assert cfg_doc["base_url"] == (
            "http://example.com/v1?token=%3Credacted%3E")
        assert cfg_doc["sampler"] == {"top_k": 40}
        assert report["config"]["safe_mode"] is True
        assert "config_origins" in report

    # The bundle never embeds project source or the .env file.
    with zipfile.ZipFile(first) as archive:
        for name in archive.namelist():
            assert archive.read(name).decode("utf-8") != \
                (root / "app.py").read_text(encoding="utf-8")
            assert archive.read(name).decode("utf-8") != \
                (root / ".env").read_text(encoding="utf-8")


@pytest.mark.parametrize("target", [
    ".env", "doctor.zip.py", "../escape.zip", ".pedacito/bundle.zip",
])
def test_doctor_bundle_refuses_unsafe_targets(tmp_path, target):
    root = tmp_path / "project"
    root.mkdir()
    cfg = Config()
    with pytest.raises(export.ExportError):
        export.create_doctor_bundle(root, cfg, Path(target))
    assert not (root.parent / "escape.zip").exists()


def test_doctor_bundle_cli_offline_and_safe_mode_metadata(
        isolated_user_config, tmp_path, monkeypatch, capsys):
    from pedacito import llm

    def forbidden(*_a, **_k):
        raise AssertionError("doctor --bundle must not connect to a model")

    monkeypatch.setattr(llm, "LLMClient", forbidden)
    root = tmp_path / "project"
    root.mkdir()
    (root / "app.py").write_text("x = 1\n", encoding="utf-8")

    out = root / "doctor.zip"
    assert cli.main(["doctor", str(root), "--bundle", str(out),
                     "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True and payload["safe_mode"] is False
    assert out.is_file()

    safe_out = root / "safe.zip"
    assert cli.main(["--safe-mode", "doctor", str(root), "--bundle",
                     str(safe_out), "--json"]) == 0
    captured = capsys.readouterr()
    assert "[safe mode]" in captured.err
    safe_payload = json.loads(captured.out)
    assert safe_payload["ok"] is True and safe_payload["safe_mode"] is True
    assert safe_out.is_file()


# --------------------------------------------------------- docs / how index ---

def test_how_index_cards_cover_recipe_bundle_and_safe_mode():
    cards = {c["name"]: c for c in how_index.CLI_COMMANDS}
    assert "recipe" in cards
    assert "--bundle [OUT_ZIP]" in {
        f["flag"] for f in cards["doctor"]["flags"]}
    settings = {s["key"]: s for s in how_index.settings_dictionary()}
    assert "safe_mode" in settings
    assert settings["safe_mode"]["default_text"] == "false"
    assert "Settings" in settings["safe_mode"]["gui"]


@pytest.mark.parametrize("rel", [
    "docs/USAGE.md", "docs/es/USAGE.md", "docs/CONFIG.md",
    "docs/es/CONFIG.md", "docs/SECURITY.md", "docs/es/SECURITY.md",
])
def test_docs_name_the_new_surfaces(rel):
    text = (Path(__file__).resolve().parents[1] / rel).read_text(
        encoding="utf-8")
    for needle in ("recipe", "--bundle", "safe_mode", "--safe-mode"):
        assert needle in text, (rel, needle)
