"""WP-91102B Slice 3C-part2: UX-polish + 4B-constrained-setup regression pins.

One focused, offline test per landed implementation slice:

* `pdc setup --prefer-4b` / `--max-size-gb GB` parse, forward into
  ``setup_wizard.run_setup``, and actually constrain the recommendation
  (``recommend_models`` size cap, ``_default_recommendation(prefer_4b=True)``,
  ``recommend_configuration(prefer_4b=True)``).
* Read-only edit paths: an edit addressed to ``project/hello.py`` for an
  EXISTING in-root ``hello.py`` folds onto the canonical relative path
  (``existing_path_alias`` + ``apply_edits``) instead of failing with
  "this path does not exist yet"; a genuine new file keeps its literal path.
* `pdc restore --baseline`: ``checkpoints.baseline_id`` returns the oldest
  parentless checkpoint, the CLI restores pristine bytes and reports the
  localized summary, ``--list`` keeps working, and a checkpoint-less project
  fails with a clear non-zero message.
* Hidden ``REPLACE_WITH_MODEL_ID`` placeholder: ``is_placeholder_model`` /
  ``is_placeholder_profile`` semantics, ``settings_api.known_profiles()`` and
  ``tools.schema.configured_profile_names`` exclude placeholder profiles, and
  the GUI settings JS carries the placeholder guard.
* Unclipped welcome / headless path entry: static contracts on
  ``components.css`` (``.hello`` wraps, never clips) and ``app.js`` (TopBar
  path input autofocus + Enter + enabled).
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import (  # noqa: E402
    checkpoints, cli, setup_wizard, workspace,
)
from pedacito.cli import cmd_tools  # noqa: E402
from pedacito.cli.parser import build_parser  # noqa: E402
from pedacito.config import (  # noqa: E402
    Config, is_placeholder_model, is_placeholder_profile,
)
# NOTE: the task brief says PLACEHOLDER_MODEL_ID is exported from
# pedacito/config/__init__.py, but only the two predicate functions are
# re-exported there; the constant lives in config.schema (single source of
# truth). Import it from schema and do NOT edit product code.
from pedacito.config.schema import PLACEHOLDER_MODEL_ID  # noqa: E402
from pedacito.edits import Edit, apply_edits  # noqa: E402
from pedacito.edits.validate_targets import existing_path_alias  # noqa: E402
from pedacito.setup_wizard import (  # noqa: E402
    HardwareProbe, PREFER_4B_MAX_PARAMS_B, recommend_models,
)
from pedacito.tools.schema import configured_profile_names  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "pedacito" / "gui" / "static"
APP_JS = STATIC / "app.js"
COMPONENTS_CSS = STATIC / "styles" / "components.css"
SETTINGS_PROVIDERS_JS = STATIC / "views" / "settings_providers.js"
LOCALES = ROOT / "pedacito" / "locales"


def _hw(*, ram: float = 16.0, vram=None, vram_source: str = "unknown",
        runtimes=("ollama",)) -> HardwareProbe:
    return HardwareProbe("linux", "x86_64", ram, vram, vram_source, 500.0,
                         tuple(runtimes), ())


# ===========================================================================
# A. `pdc setup --prefer-4b` / `--max-size-gb` (R13-010)
# ===========================================================================

def test_setup_parser_exposes_prefer_4b_and_max_size_gb():
    args = build_parser().parse_args(
        ["setup", "--prefer-4b", "--max-size-gb", "5"])
    assert args.prefer_4b is True
    assert args.max_size_gb == 5.0
    # Defaults stay off so existing behaviour is unchanged.
    plain = build_parser().parse_args(["setup"])
    assert plain.prefer_4b is False
    assert plain.max_size_gb is None


def test_restore_parser_exposes_baseline_flag_and_all_alias():
    assert build_parser().parse_args(["restore", "--baseline"]).baseline is True
    assert build_parser().parse_args(["restore", "--all"]).baseline is True
    assert build_parser().parse_args(["restore"]).baseline is False


def test_setup_wizard_source_and_locale_carry_the_prefer_4b_prompt():
    # `_announce_interactive` prints the localized prefer-4B prompt line ...
    src = (ROOT / "pedacito" / "setup_wizard.py").read_text(encoding="utf-8")
    assert "cli.setup.prefer_4b_prompt" in src
    # ... and every locale catalog ships the key (en checked explicitly).
    en = json.loads((LOCALES / "en.json").read_text(encoding="utf-8"))
    flat = {}

    def _flatten(obj, prefix=""):
        for key, value in obj.items():
            path = f"{prefix}{key}"
            if isinstance(value, dict):
                _flatten(value, path + ".")
            else:
                flat[path] = value

    _flatten(en)
    assert str(flat.get("cli.setup.prefer_4b_prompt", "")).strip()
    assert str(flat.get("cli.restore.baseline.summary", "")).strip()


def test_cmd_setup_forwards_prefer_4b_and_max_size_gb(monkeypatch):
    seen: dict = {}

    def fake_run_setup(**kwargs):
        seen.update(kwargs)
        return {"ok": True, "dry_run": True}

    monkeypatch.setattr(setup_wizard, "run_setup", fake_run_setup)
    args = build_parser().parse_args(
        ["setup", "--json", "--prefer-4b", "--max-size-gb", "5"])
    rc = cmd_tools._cmd_setup(args)
    assert rc == 0
    assert seen["prefer_4b"] is True
    assert seen["max_size_gb"] == 5.0
    # Without the flags, the neutral defaults are forwarded unchanged.
    seen.clear()
    args = build_parser().parse_args(["setup", "--json"])
    assert cmd_tools._cmd_setup(args) == 0
    assert seen["prefer_4b"] is False
    assert seen["max_size_gb"] is None


def test_recommend_models_max_size_gb_excludes_14b_and_30b_tiers():
    hw = _hw(ram=64.0, vram=32.0, vram_source="nvidia")
    # Uncapped on a 32 GB card the catalog does offer the 14B and 30B tiers.
    uncapped = {r.model_id for r in recommend_models(hw, runtime="ollama")}
    assert "qwen2.5-coder:14b" in uncapped
    assert "qwen3:30b-a3b" in uncapped
    # A 5 GB cap keeps only the tiny/small tiers: every offered model is at
    # or below the cap and no 14B+/30B+ id survives.
    capped = recommend_models(hw, runtime="ollama", max_size_gb=5)
    assert capped, "the tiny tier always fits a 5 GB cap"
    for rec in capped:
        size = setup_wizard.model_size_gb(rec.model_id)
        assert size <= 5.0, f"{rec.model_id} weighs {size} GB, over the cap"
        assert "14b" not in rec.model_id.lower()
        assert "30b" not in rec.model_id.lower()
    assert {r.model_id for r in capped} >= {"qwen2.5-coder:3b",
                                            "qwen2.5-coder:7b"}


def test_recommend_models_tiny_size_cap_falls_back_with_cap_note():
    # An absurdly small cap matches no catalog tier: the smallest tier is
    # shown instead, with an explicit note about the size cap.
    recs = recommend_models(_hw(ram=16.0), runtime="ollama", max_size_gb=0.5)
    assert len(recs) == 1
    assert recs[0].tier == "tiny"
    assert "cap" in recs[0].reason.lower()


def test_default_recommendation_prefer_4b_picks_smallest_4b_class():
    hw = _hw(ram=64.0)
    recs = recommend_models(hw, runtime="ollama")
    # Default (no preference): the largest fitting <=20B entry (the 14B one).
    default = setup_wizard._default_recommendation(recs, ram_gb=64.0)
    default_total = float(setup_wizard.model_fit_info(
        default.model_id, ram_gb=64.0).get("total_params_b") or 0.0)
    assert 4.0 < default_total <= 20.0
    # prefer_4b: the SMALLEST fitting 4B-class entry, never a 14B default.
    picked = setup_wizard._default_recommendation(recs, ram_gb=64.0,
                                                  prefer_4b=True)
    info = setup_wizard.model_fit_info(picked.model_id, ram_gb=64.0)
    total = float(info.get("total_params_b") or 0.0)
    assert 0.0 < total <= PREFER_4B_MAX_PARAMS_B
    assert info.get("fits") is not False


def test_recommend_configuration_prefer_4b_recommends_4b_class_model():
    payload = setup_wizard.recommend_configuration(
        _hw(ram=64.0), runtime="ollama", prefer_4b=True)
    recommended = payload["recommended"]
    info = recommended.get("fit_info") or {}
    total = float(info.get("total_params_b") or 0.0)
    assert 0.0 < total <= PREFER_4B_MAX_PARAMS_B
    assert recommended.get("fits") is not False
    assert "3b" in str(recommended.get("model_id", "")).lower()
    # The size cap flows through the same path: nothing over 5 GB is chosen.
    capped = setup_wizard.recommend_configuration(
        _hw(ram=64.0), runtime="ollama", max_size_gb=5)
    chosen = str(capped["recommended"].get("model_id", ""))
    assert setup_wizard.model_size_gb(chosen) <= 5.0


# ===========================================================================
# B. Read-only edits: project-prefixed paths fold onto existing files
# ===========================================================================

def test_apply_edits_folds_project_prefixed_path_onto_existing_file(tmp_path):
    (tmp_path / "hello.py").write_text("print('hello world')\n",
                                       encoding="utf-8")
    edits = [Edit(file="project/hello.py",
                  search="print('hello world')",
                  replace="print('hi')")]
    results = apply_edits(tmp_path, edits, backup=False, dry_run=True)
    assert len(results) == 1
    result = results[0]
    assert result.ok is True
    assert result.file == "hello.py"
    # The historical failure mode must never surface for an existing file.
    for r in results:
        assert "does not exist yet" not in str(r.message)


def test_existing_path_alias_resolver_semantics(tmp_path):
    (tmp_path / "hello.py").write_text("x = 1\n", encoding="utf-8")
    root = tmp_path.resolve()
    # The literal path is already right -> no alias.
    assert existing_path_alias(root, "hello.py") is None
    # A project-folder-prefixed miss folds onto the real file.
    assert existing_path_alias(root, "project/hello.py") == "hello.py"
    # A genuine new file (nothing on disk under any alias) is NOT rewritten.
    assert existing_path_alias(root, "project/newfile.py") is None
    assert existing_path_alias(root, "") is None
    assert existing_path_alias(root, "a/b/hello.py") == "hello.py"


def test_genuine_new_file_path_is_not_rewritten(tmp_path):
    edits = [Edit(file="project/newfile.py", search="", replace="x = 1\n")]
    results = apply_edits(tmp_path, edits, backup=False, dry_run=True)
    assert len(results) == 1
    result = results[0]
    assert result.ok is True
    # The literal (new) path survives: only EXISTING files are folded.
    assert result.file == "project/newfile.py"
    assert not (tmp_path / "project" / "newfile.py").exists()


# ===========================================================================
# C. `pdc restore --baseline`
# ===========================================================================

def test_baseline_id_returns_oldest_parentless_checkpoint(tmp_path):
    (tmp_path / "a.txt").write_text("one\n", encoding="utf-8")
    first = checkpoints.create_checkpoint(tmp_path, "pristine")
    (tmp_path / "a.txt").write_text("two\n", encoding="utf-8")
    checkpoints.create_checkpoint(tmp_path, "second")
    assert checkpoints.baseline_id(tmp_path) == first["id"]
    # A project with no checkpoint history has no baseline.
    empty = tmp_path / "empty"
    empty.mkdir()
    assert checkpoints.baseline_id(empty) == ""


def test_restore_baseline_cli_restores_pristine_bytes(tmp_path, capsys):
    (tmp_path / "a.txt").write_text("one\n", encoding="utf-8")
    first = checkpoints.create_checkpoint(tmp_path, "pristine")
    (tmp_path / "a.txt").write_text("two\n", encoding="utf-8")
    (tmp_path / "junk.txt").write_text("created later\n", encoding="utf-8")
    checkpoints.create_checkpoint(tmp_path, "second")

    rc = cli.main(["restore", "--baseline", "--root", str(tmp_path)])
    assert rc == 0
    err = capsys.readouterr().err
    # The pristine baseline summary is announced and the checkpoint id shown.
    assert "pristine baseline restore" in err.lower()
    assert first["id"] in err
    # The full restore reverts to the baseline bytes and drops later files.
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "one\n"
    assert not (tmp_path / "junk.txt").exists()


def test_restore_list_still_works(tmp_path, capsys):
    # With a backup snapshot, `--list` exits 0 and names the snapshot.
    (tmp_path / "keep.py").write_text("A = 1\n", encoding="utf-8")
    bdir = workspace.new_backup_dir(tmp_path)
    apply_edits(tmp_path,
                [Edit(file="keep.py", search="A = 1", replace="A = 2")],
                backup=True, backup_dir=bdir)
    assert workspace.list_backups(tmp_path) == [bdir]
    capsys.readouterr()
    rc = cli.main(["restore", str(tmp_path), "--list"])
    assert rc == 0
    captured = capsys.readouterr()
    assert bdir.name in (captured.out + captured.err)
    # With no backups at all, `--list` keeps its documented exit 1 + message.
    # (--root pins the project: infer_root would otherwise walk up out of
    # the empty dir and re-anchor at the tmp_path that DOES have backups.)
    bare = tmp_path / "bare"
    bare.mkdir()
    rc = cli.main(["restore", "--root", str(bare), "--list"])
    assert rc == 1
    assert "No backups" in capsys.readouterr().err


def test_restore_baseline_without_checkpoints_fails_with_message(
        tmp_path, capsys):
    bare = tmp_path / "bare"
    bare.mkdir()
    rc = cli.main(["restore", "--baseline", "--root", str(bare)])
    assert rc == 1
    err = capsys.readouterr().err
    assert "no checkpoint" in err.lower()


# ===========================================================================
# D. Hidden REPLACE_WITH_MODEL_ID placeholder
# ===========================================================================

def test_placeholder_model_and_profile_semantics():
    assert PLACEHOLDER_MODEL_ID == "REPLACE_WITH_MODEL_ID"
    assert is_placeholder_model(PLACEHOLDER_MODEL_ID) is True
    assert is_placeholder_model(" replace_with_model_id ") is True
    assert is_placeholder_model("qwen2.5-coder:3b") is False
    assert is_placeholder_model("") is False
    assert is_placeholder_model(None) is False
    assert is_placeholder_profile(
        {"model": PLACEHOLDER_MODEL_ID}) is True
    assert is_placeholder_profile(
        {"model_id": PLACEHOLDER_MODEL_ID}) is True
    assert is_placeholder_profile({"model": "qwen2.5-coder:3b"}) is False
    assert is_placeholder_profile({"url": "http://x"}) is False
    assert is_placeholder_profile(None) is False


def test_known_profiles_excludes_placeholder_profiles(tmp_path, monkeypatch):
    from pedacito.gui import settings_api
    user_config = tmp_path / "config.toml"
    user_config.write_text(
        '[profiles.real]\n'
        'model = "qwen2.5-coder:3b"\n\n'
        '[profiles.stub]\n'
        f'model = "{PLACEHOLDER_MODEL_ID}"\n',
        encoding="utf-8")
    monkeypatch.setattr(settings_api, "USER_CONFIG", user_config)
    monkeypatch.setattr(settings_api.STATE, "cfg", None)
    assert settings_api.known_profiles() == ["real"]


def test_configured_profile_names_excludes_placeholder():
    cfg = Config()
    cfg.profiles = {
        "real": {"model": "qwen2.5-coder:3b"},
        "stub": {"model": PLACEHOLDER_MODEL_ID},
    }
    assert configured_profile_names(cfg) == ["real"]
    assert configured_profile_names(None) == []


def test_settings_providers_js_has_placeholder_guard():
    text = SETTINGS_PROVIDERS_JS.read_text(encoding="utf-8")
    assert "function isPlaceholderProfile" in text
    assert "REPLACE_WITH_MODEL_ID" in text
    # The guard is actually wired into the profile surfaces, not just defined.
    assert text.count("isPlaceholderProfile(") >= 3


# ===========================================================================
# E. Unclipped welcome / headless path entry (static contracts)
# ===========================================================================

def test_hello_welcome_block_wraps_and_never_clips():
    text = COMPONENTS_CSS.read_text(encoding="utf-8")
    match = re.search(r"\.hello\s*\{([^}]*)\}", text)
    assert match is not None, "components.css must keep a .hello rule"
    block = match.group(1)
    # Long tokens wrap instead of overflowing the welcome card.
    assert "overflow-wrap: anywhere" in block
    assert "min-width: 0" in block and "max-width: 100%" in block
    # Nothing in the block clips: no hidden overflow / ellipsis / fixed
    # height (line-height / min-height / max-height are fine).
    assert "overflow: hidden" not in block
    assert "text-overflow" not in block
    assert not re.search(r"(?<![-\w])height:", block)


def test_topbar_path_input_autofocus_enter_and_enabled():
    text = APP_JS.read_text(encoding="utf-8")
    # The path input exists, is never disabled, and Enter opens the project.
    assert 'id="path"' in text
    assert "disabled=${false}" in text
    assert "if (e.key === 'Enter') { e.preventDefault(); open(); }" in text
    # Headless fallback: the path input autofocuses whenever the
    # open-project UI appears with no project and no job running.
    assert "!s.root && !j && document.activeElement !== el" in text
    assert "el.focus()" in text

# ===========================================================================
# F. WP-91102B closeout: 7-locale parity + localized placeholder/toasts
# ===========================================================================

_WP91102B_CLOSEOUT_KEYS = (
    "gui.browse_unavailable",
    "settings.profiles.placeholder.tag",
    "settings.profiles.placeholder.body",
    "settings.profiles.placeholder.pill",
    "settings.profiles.placeholder.pill_title",
    "settings.profiles.placeholder.calibrate_toast",
)


def test_wp91102b_closeout_locale_parity_and_js_wiring():
    import re as _re
    placeholders = lambda v: sorted(_re.findall(r"\{([A-Za-z0-9_]+)\}", v))
    catalogs = {}
    for code in ("en", "es", "fr", "de", "pt-br", "ja", "zh"):
        data = json.loads(
            (LOCALES / f"{code}.json").read_text(encoding="utf-8"))
        catalogs[code] = data
        for key in _WP91102B_CLOSEOUT_KEYS:
            val = data.get(key)
            assert isinstance(val, str) and val.strip(), (code, key)
            assert placeholders(val) == placeholders(catalogs["en"][key]),                 (code, key, val)
    # German typo fix preserved and localized copy is non-English.
    de = catalogs["de"]
    assert "Modellempfehlungen" in de["cli.setup.max_size_gb"]
    assert "Modempfehlungen" not in de["cli.setup.max_size_gb"]
    es = catalogs["es"]
    assert es["gui.browse_unavailable"] != catalogs["en"]["gui.browse_unavailable"]
    assert es["settings.profiles.placeholder.body"] !=         catalogs["en"]["settings.profiles.placeholder.body"]
    # JS surfaces resolve the new keys instead of raw English literals.
    app = APP_JS.read_text(encoding="utf-8")
    assert "PDC.t('gui.browse_unavailable'" in app
    sp = SETTINGS_PROVIDERS_JS.read_text(encoding="utf-8")
    for key in ("settings.profiles.placeholder.tag",
                "settings.profiles.placeholder.body",
                "settings.profiles.placeholder.pill",
                "settings.profiles.placeholder.pill_title",
                "settings.profiles.placeholder.calibrate_toast"):
        assert key in sp, key

