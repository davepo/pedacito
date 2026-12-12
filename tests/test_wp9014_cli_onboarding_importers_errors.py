"""WP-9014: CLI daily-driver ergonomics, onboarding, importers and hints.

Offline only: no model server, no network. The bare-`pdc` launch, grouped
help, `pdc init`, `pdc doctor --fix`, MCP recipes, `.mcp.json`/Claude Desktop
importers and every auth/server error hint are exercised through their local
seams.
"""
from __future__ import annotations

import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import cli, config as config_mod, importers  # noqa: E402
from pedacito.cli import cmd_tools, dispatch, parser as parser_mod  # noqa: E402


def _iso_user_config(monkeypatch, tmp_path):
    path = tmp_path / "user" / "config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config_mod, "USER_CONFIG", path)
    return path


# --------------------------------------------------------------- parser/help
def test_bare_pdc_defaults_to_tui_with_config(monkeypatch, tmp_path):
    cfg = _iso_user_config(monkeypatch, tmp_path)
    cfg.write_text('[universal]\n', encoding="utf-8")
    ns = parser_mod.build_parser().parse_args([])
    assert ns.cmd == "tui"


def test_bare_pdc_defaults_to_setup_without_config(monkeypatch, tmp_path):
    _iso_user_config(monkeypatch, tmp_path)
    ns = parser_mod.build_parser().parse_args([])
    assert ns.cmd == "setup"


def test_bare_pdc_with_global_flags_still_launches(monkeypatch, tmp_path):
    _iso_user_config(monkeypatch, tmp_path)
    ns = parser_mod.build_parser().parse_args(["--safe-mode"])
    assert ns.cmd == "setup" and ns.safe_mode is True


def test_help_flag_and_version_still_work():
    with pytest.raises(SystemExit) as help_exc:
        parser_mod.build_parser().parse_args(["--help"])
    assert help_exc.value.code == 0
    with pytest.raises(SystemExit) as version_exc:
        parser_mod.build_parser().parse_args(["--version"])
    assert version_exc.value.code == 0


def test_help_is_grouped_and_puts_daily_commands_first():
    text = parser_mod.build_parser(lang="en").format_help()
    order = ["Core Daily Commands", "Planning & Campaigns",
             "Sessions & Checkpoints", "Models & Config",
             "Advanced & Power Tools"]
    positions = [text.index(title) for title in order]
    assert positions == sorted(positions)
    core = text[text.index("Core Daily Commands"):text.index(
        "Planning & Campaigns")]
    for name in ("ask", "explain", "tui", "gui", "init", "setup", "auto",
                 "campaign", "plan"):
        assert name in core


def test_new_flags_are_parsed_but_absent_from_the_default_namespace():
    p = parser_mod.build_parser()
    assert p.parse_args(["ask", "-p", "fix", "."]).print_mode is True
    assert p.parse_args(["ask", "."]).__dict__.get("print_mode") is None
    tui = p.parse_args(["tui", "--resume", "abc", "--yes",
                        "--execution-mode", "interleaved"])
    assert tui.resume == "abc" and tui.yes is True
    assert tui.execution_mode == "interleaved"
    doctor = p.parse_args(["doctor", "--fix", "--dry-run"])
    assert doctor.fix is True and doctor.dry_run is True


def test_index_scope_is_a_shadow_subcommand_and_normal_index_still_parses():
    p = parser_mod.build_parser()
    assert p.parse_args(["index", "."]).paths == ["."]
    scope = p.parse_args(["index", "scope", "add", ".github/"])
    assert scope.cmd == "index" and scope.index_scope is True
    assert scope.scope_action == "add" and scope.patterns == [".github/"]


# ---------------------------------------------------------------- ask/stdin
def test_ask_takes_a_single_positional_prompt(tmp_path):
    ns = SimpleNamespace(task=None, task_file=None, paths=["fix the bug"])
    assert dispatch._resolve_ask_task(ns) is None
    assert ns.task == "fix the bug"
    assert ns.paths == ["."]


def test_ask_keeps_an_existing_path_as_a_project_target(tmp_path):
    target = tmp_path / "pkg"
    target.mkdir()
    ns = SimpleNamespace(task=None, task_file=None, paths=[str(target)])
    assert dispatch._resolve_ask_task(ns) == 2
    assert ns.task in (None, "")


def test_ask_reads_a_piped_prompt(monkeypatch):
    monkeypatch.setattr(sys, "stdin", io.StringIO("fix the tests\n"))
    ns = SimpleNamespace(task=None, task_file=None, paths=[])
    assert dispatch._resolve_ask_task(ns) is None
    assert ns.task == "fix the tests"


def test_ask_print_flag_is_script_friendly():
    ns = parser_mod.build_parser().parse_args(["ask", "-p", "do it"])
    assert ns.print_mode is True


# --------------------------------------------------------------------- init
def test_init_dry_run_writes_nothing(tmp_path, monkeypatch, capsys):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "app.py").write_text("x = 1\n", encoding="utf-8")
    (root / "pyproject.toml").write_text("[tool.ruff]\n", encoding="utf-8")

    code = cli.main(["init", str(root), "--yes", "--dry-run", "--json"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["dry_run"] is True
    assert "Python" in payload["languages"]
    assert payload["linter"] == "ruff check ."
    assert not (root / "AGENTS.md").exists()
    assert not (root / ".pedacitoignore").exists()
    assert not (root / ".pedacito.toml").exists()


def test_init_writes_onboarding_files_and_never_clobbers(tmp_path, capsys):
    root = tmp_path / "proj"
    (root / ".git" / "info").mkdir(parents=True)
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n",
                                       encoding="utf-8")
    (root / "app.py").write_text("x = 1\n", encoding="utf-8")
    (root / "AGENTS.md").write_text("# hand written\n", encoding="utf-8")

    assert cli.main(["init", str(root), "--yes", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert (root / "AGENTS.md").read_text(encoding="utf-8") == \
        "# hand written\n"
    assert (root / ".pedacitoignore").is_file()
    assert (root / ".pedacito.toml").is_file()
    exclude = (root / ".git" / "info" / "exclude").read_text(encoding="utf-8")
    assert ".pedacito/" in exclude and "PLAN.md" in exclude
    assert any(a["file"] == "AGENTS.md" and a["action"] == "skip"
               for a in payload["actions"])

    assert cli.main(["init", str(root), "--yes", "--force", "--json"]) == 0
    assert "AGENTS.md" in (root / "AGENTS.md").read_text(encoding="utf-8")


def test_init_toml_uses_the_detected_test_command(tmp_path, capsys):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "pyproject.toml").write_text("[tool.pytest.ini_options]\n",
                                        encoding="utf-8")
    (root / "tests").mkdir()
    (root / "tests" / "test_a.py").write_text("def test_a():\n    pass\n",
                                             encoding="utf-8")
    assert cli.main(["init", str(root), "--yes", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["test_command"]
    assert "test_command" in (root / ".pedacito.toml").read_text(
        encoding="utf-8")


# ----------------------------------------------------------------- mcp add
def test_mcp_recipes_are_offline_and_never_write_tokens(tmp_path, capsys):
    root = tmp_path / "proj"
    root.mkdir()
    assert cli.main(["mcp", "--list-recipes"]) == 0
    out = capsys.readouterr().out
    for name in ("filesystem", "github", "sqlite", "postgres", "playwright",
                 "fetch"):
        assert name in out

    assert cli.main(["mcp", "add", "github", "--project", "--root",
                     str(root)]) == 0
    text = (root / ".pedacito.toml").read_text(encoding="utf-8")
    assert "[mcp_servers.github]" in text
    assert "trusted = false" in text
    assert "GITHUB_PERSONAL_ACCESS_TOKEN" in text
    assert "ghp_" not in text and "Bearer " not in text


def test_mcp_add_unknown_recipe_exits_two(tmp_path, capsys):
    assert cli.main(["mcp", "add", "nope", "--project",
                     "--root", str(tmp_path)]) == 2
    assert "Available" in capsys.readouterr().err


# ------------------------------------------------------------- index scope
def test_index_scope_init_defaults_and_add_remove(tmp_path, capsys):
    root = tmp_path / "proj"
    root.mkdir()
    assert cli.main(["index", "scope", "init-defaults", "--root",
                     str(root)]) == 0
    ignore = (root / ".pedacitoignore").read_text(encoding="utf-8")
    for entry in (".git/", ".venv/", "node_modules/", ".pedacito/"):
        assert entry in ignore

    assert cli.main(["index", "scope", "add", "docs/old/", "--root",
                     str(root)]) == 0
    assert "docs/old/" in (root / ".pedacitoignore").read_text(encoding="utf-8")
    assert cli.main(["index", "scope", "remove", "docs/old/", "--root",
                     str(root)]) == 0
    assert "docs/old/" not in (root / ".pedacitoignore").read_text(
        encoding="utf-8")
    capsys.readouterr()


# ------------------------------------------------------------ doctor --fix
def test_doctor_fix_removes_stale_context_pin(monkeypatch, tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    cfg_file = root / ".pedacito.toml"
    cfg_file.write_text(
        '[profiles.default]\ncontext_tokens = 2048\n', encoding="utf-8")
    user = _iso_user_config(monkeypatch, tmp_path)
    assert not user.exists()

    cfg = config_mod.Config()
    cfg.context_tokens = 2048
    cfg.sources = {"context_tokens": "file:.pedacito.toml"}
    monkeypatch.setattr(config_mod, "USER_CONFIG", user)
    monkeypatch.setattr(
        "pedacito.modelcard.load",
        lambda *_a, **_k: {"choices": {"context_tokens": 8192}})

    entries = cmd_tools._doctor_fix_entries(root, cfg)
    assert any(e["id"] == "context_pin" for e in entries)

    args = SimpleNamespace(root=str(root), dry_run=False, json=False)
    assert cmd_tools._cmd_doctor_fix(args, cfg) == 0
    assert "context_tokens" not in cfg_file.read_text(encoding="utf-8")


def test_doctor_fix_dry_run_changes_nothing(monkeypatch, tmp_path):
    root = tmp_path / "proj"
    (root / ".pedacito").mkdir(parents=True)
    lock = root / ".pedacito" / "run.lock"
    lock.write_text(json.dumps({"version": 2, "pid": 999999,
                                "start_time": 0.0}), encoding="utf-8")
    _iso_user_config(monkeypatch, tmp_path)
    cfg = config_mod.Config()
    cfg.context_tokens = 0
    cfg.sources = {}

    args = SimpleNamespace(root=str(root), dry_run=True, json=False)
    assert cmd_tools._cmd_doctor_fix(args, cfg) == 0
    assert lock.exists()


def test_doctor_fix_removes_an_orphaned_lock_and_registers_git_exclude(
        monkeypatch, tmp_path):
    root = tmp_path / "proj"
    (root / ".pedacito").mkdir(parents=True)
    (root / ".git" / "info").mkdir(parents=True)
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n",
                                       encoding="utf-8")
    lock = root / ".pedacito" / "run.lock"
    lock.write_text(json.dumps({"version": 2, "pid": 999999,
                                "start_time": 0.0}), encoding="utf-8")
    _iso_user_config(monkeypatch, tmp_path)
    cfg = config_mod.Config()
    cfg.context_tokens = 0
    cfg.sources = {}

    args = SimpleNamespace(root=str(root), dry_run=False, json=False)
    assert cmd_tools._cmd_doctor_fix(args, cfg) == 0
    assert not lock.exists()
    exclude = (root / ".git" / "info" / "exclude").read_text(encoding="utf-8")
    assert ".pedacito/" in exclude


def test_doctor_fix_backs_up_a_corrupt_card_store(monkeypatch, tmp_path):
    user = _iso_user_config(monkeypatch, tmp_path)
    cards = user.parent / "model_cards.json"
    cards.write_text("{not json", encoding="utf-8")
    cfg = config_mod.Config()
    cfg.context_tokens = 0
    cfg.sources = {}
    ok, detail = cmd_tools._fix_model_cards(tmp_path, cfg)
    assert ok is True and "corrupt" in detail
    assert not cards.exists()
    assert (user.parent / "model_cards.json.corrupt").is_file()


# -------------------------------------------------------------- importers
def test_mcp_json_import_scrubs_secret_env(tmp_path):
    (tmp_path / ".mcp.json").write_text(json.dumps({
        "mcpServers": {
            "github": {
                "command": "npx",
                "args": ["-y", "@modelcontextprotocol/server-github"],
                "env": {"GITHUB_PERSONAL_ACCESS_TOKEN": "ghp_secretvalue"},
            }
        }
    }), encoding="utf-8")

    plan = importers.plan_import(tmp_path, "mcp")
    item, = plan.items
    assert item.target_path == ".pedacito/mcp_servers.toml.example"
    result = importers.apply_import(tmp_path, plan)
    assert result["created"] == [item.target_path]
    text = (tmp_path / item.target_path).read_text(encoding="utf-8")
    assert "[mcp_servers.github]" in text
    assert "trusted = false" in text
    assert "ghp_secretvalue" not in text
    assert 'GITHUB_PERSONAL_ACCESS_TOKEN = ""' in text


def test_opencode_json_mcp_import_converts_a_command_list(tmp_path):
    (tmp_path / "opencode.json").write_text(json.dumps({
        "mcp": {"fetch": {"type": "local",
                          "command": ["uvx", "mcp-server-fetch"],
                          "environment": {"API_KEY": "sk-verysecret"}}}
    }), encoding="utf-8")
    plan = importers.plan_import(tmp_path, "opencode")
    mcp_items = [i for i in plan.items if i.kind == "mcp"]
    assert len(mcp_items) == 1
    importers.apply_import(tmp_path, plan)
    text = (tmp_path / mcp_items[0].target_path).read_text(encoding="utf-8")
    assert 'command = "uvx"' in text
    assert "mcp-server-fetch" in text
    assert "sk-verysecret" not in text


def test_claude_desktop_config_import_is_read_only_and_allowed(
        tmp_path, monkeypatch):
    desktop = tmp_path / "desktop" / "claude_desktop_config.json"
    desktop.parent.mkdir()
    desktop.write_text(json.dumps({
        "mcpServers": {"fs": {"command": "npx", "args": ["server-fs"]}}}),
        encoding="utf-8")
    monkeypatch.setattr(importers, "_desktop_config_path", lambda: desktop)
    root = tmp_path / "proj"
    root.mkdir()

    plan = importers.plan_import(root, "mcp")
    item, = plan.items
    result = importers.apply_import(root, plan)
    assert result["created"] == [item.target_path]
    assert desktop.read_text(encoding="utf-8")  # source untouched


def test_claude_command_templates_are_secret_scrubbed(tmp_path):
    secret = "ghp_1a2B3c4D5e6F7g8H9i0J1k2L3m4N5o6P7q8R"
    command = tmp_path / ".claude" / "commands" / "review.md"
    command.parent.mkdir(parents=True)
    command.write_text(f"# review\nuse {secret}\n", encoding="utf-8")
    plan = importers.plan_import(tmp_path, "claude")
    item = next(i for i in plan.items if i.kind == "command")
    importers.apply_import(tmp_path, plan)
    text = (tmp_path / item.target_path).read_text(encoding="utf-8")
    assert secret not in text


# ------------------------------------------------------------- error hints
def _hosted_cfg(**over):
    cfg = config_mod.Config()
    cfg.base_url = "https://api.deepseek.com/v1"
    cfg.provider = "deepseek"
    cfg.model = "deepseek-chat"
    for key, value in over.items():
        setattr(cfg, key, value)
    return cfg


def test_missing_api_key_env_on_a_hosted_profile_names_the_variable(monkeypatch):
    from pedacito.llm import LLMError, _api_key
    monkeypatch.delenv("PDC_TEST_MISSING_KEY", raising=False)
    cfg = _hosted_cfg(api_key_env="PDC_TEST_MISSING_KEY")
    with pytest.raises(LLMError) as exc:
        _api_key(cfg)
    msg = str(exc.value)
    assert "PDC_TEST_MISSING_KEY" in msg
    assert "pdc config --keys" in msg
    assert "export PDC_TEST_MISSING_KEY" in msg


def test_missing_api_key_env_on_a_local_profile_does_not_raise(monkeypatch):
    from pedacito.llm import _api_key
    monkeypatch.delenv("PDC_TEST_LOCAL_KEY", raising=False)
    cfg = config_mod.Config()
    cfg.base_url = "http://127.0.0.1:1234/v1"
    cfg.api_key_env = "PDC_TEST_LOCAL_KEY"
    assert _api_key(cfg) == ""


class _Resp:
    def __init__(self, status_code=200, text="", json_data=None,
                 raise_json=False):
        self.status_code = status_code
        self.text = text
        self.headers = {}
        self.encoding = "utf-8"
        self._json = json_data
        self._raise_json = raise_json

    def json(self):
        if self._raise_json:
            raise ValueError("not json")
        return self._json

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests
            raise requests.exceptions.HTTPError(
                f"{self.status_code} error", response=self)

    def close(self):
        pass


def _patch_post(monkeypatch, fn):
    monkeypatch.setattr("pedacito.llm.requests.post", fn)


def test_openai_compat_401_points_at_api_key_env_and_keyring(monkeypatch):
    from pedacito.llm import LLMClient, LLMError
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-present")
    cfg = _hosted_cfg(api_key_env="DEEPSEEK_API_KEY", api_key="x")
    _patch_post(monkeypatch, lambda *a, **k: _Resp(401, text="bad key"))
    with pytest.raises(LLMError) as exc:
        LLMClient(cfg)._post({"model": cfg.model, "messages": []})
    msg = str(exc.value)
    assert "401" in msg
    assert "DEEPSEEK_API_KEY" in msg and "pdc config --keys" in msg


def test_openai_compat_404_names_models_show_and_doctor(monkeypatch):
    from pedacito.llm import LLMClient, LLMError
    cfg = _hosted_cfg()
    _patch_post(monkeypatch, lambda *a, **k: _Resp(404, text="not found"))
    with pytest.raises(LLMError) as exc:
        LLMClient(cfg)._post({"model": cfg.model, "messages": []})
    msg = str(exc.value)
    assert "404" in msg and "pdc models show" in msg and "pdc doctor" in msg


def test_openai_compat_timeout_names_pdc_timeout(monkeypatch):
    import requests

    from pedacito.llm import LLMClient, LLMError

    def boom(*a, **k):
        raise requests.exceptions.ReadTimeout("slow")

    cfg = _hosted_cfg()
    _patch_post(monkeypatch, boom)
    with pytest.raises(LLMError) as exc:
        LLMClient(cfg)._post({"model": cfg.model, "messages": []})
    assert "PEDACITO_TIMEOUT" in str(exc.value)


def test_check_401_hint_uses_api_key_env_not_plaintext(monkeypatch):
    from pedacito.llm import LLMClient, LLMError
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-present")
    cfg = _hosted_cfg(api_key_env="DEEPSEEK_API_KEY", api_key="x")
    monkeypatch.setattr(
        "pedacito.llm.requests.get",
        lambda *a, **k: _Resp(401, text="invalid api key"))
    with pytest.raises(LLMError) as exc:
        LLMClient(cfg).check()
    msg = str(exc.value)
    assert "DEEPSEEK_API_KEY" in msg
    assert "pdc config --keys" in msg
    assert "api_key in your config" not in msg


def test_check_non_json_answer_is_not_reported_as_unreachable(monkeypatch):
    from pedacito.llm import LLMClient, LLMError
    cfg = _hosted_cfg()
    monkeypatch.setattr(
        "pedacito.llm.requests.get",
        lambda *a, **k: _Resp(200, text="<html>login</html>",
                              raise_json=True))
    with pytest.raises(LLMError) as exc:
        LLMClient(cfg).check()
    msg = str(exc.value)
    assert "Cannot reach" not in msg
    assert "not with JSON" in msg


def test_connect_help_names_lemonade_and_llama_server():
    from pedacito.llm.diagnostics import CONNECT_HELP
    assert "Lemonade" in CONNECT_HELP and "8000" in CONNECT_HELP
    assert "13305" in CONNECT_HELP
    assert "llama-server" in CONNECT_HELP and "8080" in CONNECT_HELP


# ------------------------------------------------------------------ explain
def test_explain_without_an_index_exits_nonzero(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert cli.main(["explain", ".", "-q", "what is this?"]) == 2
    assert "No index found" in capsys.readouterr().err
