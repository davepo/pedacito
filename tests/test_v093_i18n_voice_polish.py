"""RP-07: Checkpoints modal i18n, honest offline voice status and scan parity."""
from __future__ import annotations

import json
import re
from pathlib import Path

from pedacito import config, voice
from pedacito.config.schema import Config

ROOT = Path(__file__).resolve().parents[1]
LOCALES = ROOT / "pedacito" / "locales"
LANGS = ("en", "es", "fr", "de", "pt-br", "ja", "zh")
PLACEHOLDER_RE = re.compile(r"\{([^{}]+)\}")

CP_KEYS = (
    "gui.cp.add_btn",
    "gui.cp.name_ph",
    "gui.cp.name_required",
    "gui.cp.created",
    "gui.cp.create_failed",
    "gui.cp.reload_title",
    "gui.cp.empty",
    "gui.cp.revert_external",
    "gui.cp.revert_external_confirm",
    "gui.cp.revert",
    "gui.cp.untitled",
    "gui.cp.files_count",
    "gui.cp.base_parent",
    "gui.cp.base_workspace",
    "gui.cp.toggle_base_title",
    "gui.cp.branch_here",
    "gui.cp.loading_diff",
    "gui.cp.select_file",
    "gui.cp.loading_file",
    "gui.cp.binary_no_diff",
    "gui.cp.load_file_failed",
    "gui.cp.no_diff",
    "gui.cp.against_parent",
    "gui.cp.against_workspace",
    "gui.cp.all_files",
    "gui.cp.mode.manual",
    "gui.cp.mode.task",
    "gui.cp.mode.auto",
    "gui.cp.mode.cancelled",
    "gui.cp.mode.safety",
    "gui.cp.status.added",
    "gui.cp.status.modified",
    "gui.cp.status.deleted",
    "gui.cp.ext_remove_created",
    "gui.cp.ext_restore_preimage",
)


def _catalog(lang: str) -> dict[str, str]:
    return json.loads((LOCALES / f"{lang}.json").read_text(encoding="utf-8"))


def test_checkpoints_keys_exist_in_all_locales_with_matching_placeholders():
    catalogs = {lang: _catalog(lang) for lang in LANGS}
    for lang, catalog in catalogs.items():
        missing = [key for key in CP_KEYS if key not in catalog]
        assert not missing, f"{lang}.json is missing: {missing}"
        for key in CP_KEYS:
            assert catalog[key].strip(), f"{lang}.json: {key} is empty"
    en = catalogs["en"]
    for lang in LANGS[1:]:
        other = catalogs[lang]
        mismatches = []
        for key in CP_KEYS:
            if set(PLACEHOLDER_RE.findall(en[key])) != set(
                    PLACEHOLDER_RE.findall(other[key])):
                mismatches.append((key, en[key], other[key]))
        assert not mismatches, f"{lang}.json placeholder mismatch: {mismatches}"


def test_checkpoints_modal_has_no_hardcoded_english_labels():
    js = (ROOT / "pedacito" / "gui" / "static" / "views" / "review.js").read_text(
        encoding="utf-8")
    start = js.index("function openCheckpointsDialog() {")
    end = js.index("function openArena()", start)
    modal = js[start:end]
    for needle in (
        "Branch Prompt From Here",
        "Base: parent",
        "Base: workspace",
        "All files (",
        "file(s)",
        "Loading diff\u2026",
        "Select a file above to load its diff",
        "(untitled)",
    ):
        assert needle not in modal, f"Checkpoints modal still hardcodes {needle!r}"
    for key in CP_KEYS:
        if key.startswith(("gui.cp.mode.", "gui.cp.status.")):
            continue
        assert key in modal
    assert "'gui.cp.mode.' + mode" in modal
    assert "'gui.cp.status.' + f.status" in modal


def _fake_find_spec(name: str):
    return object() if name == "faster_whisper" else None


def test_voice_status_offline_faster_whisper_reports_missing_snapshot(
        tmp_path, monkeypatch):
    hub = tmp_path / "hf-hub"
    hub.mkdir()
    monkeypatch.setenv("HF_HUB_CACHE", str(hub))
    monkeypatch.delenv("HF_HOME", raising=False)
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    monkeypatch.setattr(voice.importlib.util, "find_spec", _fake_find_spec)
    cfg = Config(voice_backend="faster-whisper", voice_model="base")
    status = voice.voice_status(cfg)
    assert status.available is False
    assert status.backend == "faster-whisper"
    assert status.model == "base"
    assert "not cached for offline use" in status.detail
    assert "Pre-cache" in status.install_hint
    assert voice._faster_whisper_model_cached("base") is False


def test_voice_status_cached_snapshot_and_local_dir_are_available(
        tmp_path, monkeypatch):
    hub = tmp_path / "hf-hub"
    snapshot = (hub / "models--Systran--faster-whisper-base"
                / "snapshots" / "abc123")
    snapshot.mkdir(parents=True)
    (snapshot / "model.bin").write_bytes(b"weights")
    monkeypatch.setenv("HF_HUB_CACHE", str(hub))
    monkeypatch.delenv("HF_HOME", raising=False)
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    monkeypatch.setattr(voice.importlib.util, "find_spec", _fake_find_spec)
    cfg = Config(voice_backend="faster-whisper", voice_model="base")
    status = voice.voice_status(cfg)
    assert status.available is True
    assert status.backend == "faster-whisper"
    assert status.detail == "Using local faster-whisper backend."

    local_model = tmp_path / "local-model"
    local_model.mkdir()
    assert voice._faster_whisper_model_cached(str(local_model)) is True
    local_cfg = Config(voice_backend="faster-whisper",
                       voice_model=str(local_model))
    assert voice.voice_status(local_cfg).available is True


def test_config_load_preserves_scanned_labels_and_recipe(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "USER_CONFIG", tmp_path / "absent-user.toml")
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(
        "[profiles.vision-scan]\n"
        'base_url = "http://127.0.0.1:9/v1"\n'
        'model = "Qwen3.5-4B-3D-Coder-Q8_0"\n'
        'modality = "text"\n'
        'labels = ["chat", "custom", "tool-calling", "vision"]\n'
        'recipe = "llamacpp"\n',
        encoding="utf-8",
    )
    cfg = config.load(explicit=cfg_file, use_env=False, require_hardware=False,
                      warn_budgets=False, upgrade_user_config=False)
    body = cfg.profiles["vision-scan"]
    assert body["labels"] == ["chat", "custom", "tool-calling", "vision"]
    assert body["recipe"] == "llamacpp"
