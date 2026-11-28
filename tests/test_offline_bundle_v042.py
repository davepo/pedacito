"""WP-4203C: air-gapped offline bundle v1 (`pdc bundle`) and
`pdc setup --offline`.

Covers the interface contracts directly:

* the frozen ``BundleManifest`` schema and field order;
* deterministic ``create_bundle`` output (docs, EN/ES locales, parser and
  pack metadata, optional wheels) with a SHA-256 manifest written through
  ``fileio.write_bytes``;
* ``verify_bundle`` rejecting malformed schemas, traversal, absolute and
  backslash paths, symlinks/junctions, missing files, extra files and digest
  mismatches, while accepting an untouched bundle;
* ``run_setup(offline=...)`` verifying first, using ``discover=False``,
  skipping pull/serve/calibration, and writing ``check_for_updates = false``
  plus ``auto_refresh_model_catalog = false``;
* CLI dispatch and exit codes for ``bundle create|verify`` and
  ``setup --offline``;
* the zero-network guarantee under monkeypatched sockets/urlopen.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import tomllib
import urllib.request
from pathlib import Path, PurePosixPath

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import bundle as bundle_mod  # noqa: E402
from pedacito import cli, setup_wizard  # noqa: E402
from pedacito.bundle import (  # noqa: E402
    BundleManifest,
    MANIFEST_FILENAME,
    SCHEMA_VERSION,
    create_bundle,
    verify_bundle,
)


# --- helpers -----------------------------------------------------------------


def _manifest_dict(bundle_dir: Path) -> dict:
    return json.loads((bundle_dir / MANIFEST_FILENAME).read_text(encoding="utf-8"))


def _write_manifest(bundle_dir: Path, data: dict) -> None:
    (bundle_dir / MANIFEST_FILENAME).write_text(
        json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _fresh_bundle(tmp_path: Path) -> Path:
    out = tmp_path / "bundle"
    create_bundle(out)
    return out


def _fake_hw(**overrides):
    values = dict(
        os_name="linux", arch="x86_64", ram_gb=16.0, vram_gb=8.0,
        vram_source="nvidia-smi", disk_free_gb=100.0,
        runtimes=("ollama",), running_servers=(),
    )
    values.update(overrides)
    return setup_wizard.HardwareProbe(**values)


# --- dataclass and constants -------------------------------------------------


def test_bundle_manifest_is_frozen_with_exact_contract_fields():
    fields = list(BundleManifest.__dataclass_fields__)
    assert fields == ["schema_version", "pedacito_version", "created_at",
                      "platform", "python_version", "files"]
    manifest = BundleManifest(1, "0.4.1", "2026-01-01T00:00:00Z", "linux",
                              "3.11.0", {"README.md": "0" * 64})
    with pytest.raises(Exception):
        manifest.schema_version = 2  # type: ignore[misc]  # frozen


def test_bundle_constants():
    assert MANIFEST_FILENAME == "bundle-manifest.json"
    assert SCHEMA_VERSION == 1
    assert "BundleManifest" in bundle_mod.__all__


# --- create_bundle -----------------------------------------------------------


def test_create_bundle_packages_docs_locales_parser_and_pack_metadata(tmp_path):
    manifest = create_bundle(tmp_path / "bundle")
    bundle_dir = tmp_path / "bundle"

    assert manifest.schema_version == SCHEMA_VERSION
    assert manifest.pedacito_version
    assert manifest.created_at.endswith("Z")
    assert manifest.platform and manifest.python_version
    assert manifest.files

    # Docs, both catalogs, grammar metadata and pack metadata are present.
    for expected in (
        "README.md",
        "docs/USAGE.md",
        "docs/es/USAGE.md",
        "locales/en.json",
        "locales/es.json",
        "parsers/grammars.json",
        "packs/prompt-packs.json",
    ):
        assert expected in manifest.files, expected
        assert (bundle_dir / expected).is_file(), expected

    # Every key is a normalised POSIX relative path and the manifest is not
    # self-referential.
    for rel in manifest.files:
        assert "\\" not in rel
        assert not PurePosixPath(rel).is_absolute()
        assert PurePosixPath(rel).as_posix() == rel
    assert MANIFEST_FILENAME not in manifest.files
    assert manifest.files != {}

    # Every digest matches the shipped bytes.
    import hashlib
    for rel, digest in manifest.files.items():
        assert hashlib.sha256((bundle_dir / rel).read_bytes()).hexdigest() == digest

    stored = _manifest_dict(bundle_dir)
    assert stored["schema_version"] == SCHEMA_VERSION
    assert stored["files"] == manifest.files


def test_create_bundle_manifest_is_written_atomically(tmp_path):
    bundle_dir = tmp_path / "bundle"
    create_bundle(bundle_dir)
    assert (bundle_dir / MANIFEST_FILENAME).is_file()
    assert not list(bundle_dir.rglob("*.pedacito-tmp"))


def test_create_bundle_flags_control_optional_sections(tmp_path):
    no_parsers = create_bundle(tmp_path / "a", include_parsers=False)
    assert not any(rel.startswith("parsers/") for rel in no_parsers.files)
    assert "locales/en.json" in no_parsers.files
    assert "docs/USAGE.md" in no_parsers.files

    no_packs = create_bundle(tmp_path / "b", include_packs=False)
    assert not any(rel.startswith("packs/") for rel in no_packs.files)
    assert "parsers/grammars.json" in no_packs.files

    no_wheels = create_bundle(tmp_path / "c")
    assert not any(rel.startswith("wheels/") for rel in no_wheels.files)


def test_create_bundle_includes_local_wheels_when_asked(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    wheel_dir = tmp_path / "dist"
    wheel_dir.mkdir()
    wheel_bytes = b"PK\x03\x04 fake wheel bytes"
    (wheel_dir / "pedacito-0.4.1-py3-none-any.whl").write_bytes(wheel_bytes)

    manifest = create_bundle(tmp_path / "bundle", include_wheels=True)
    rel = "wheels/pedacito-0.4.1-py3-none-any.whl"
    assert rel in manifest.files
    assert (tmp_path / "bundle" / rel).read_bytes() == wheel_bytes

    plain = create_bundle(tmp_path / "bundle-plain")
    assert rel not in plain.files


def test_create_bundle_reuse_removes_stale_manifest_files(tmp_path):
    wheel_dir = tmp_path / "dist"
    wheel_dir.mkdir()
    (wheel_dir / "demo-0.1-py3-none-any.whl").write_bytes(b"PK\x03\x04 wheel")
    out = tmp_path / "bundle"
    first = create_bundle(out, include_wheels=True)
    assert "wheels/demo-0.1-py3-none-any.whl" in first.files

    second = create_bundle(out, include_wheels=False)
    assert "wheels/demo-0.1-py3-none-any.whl" not in second.files
    ok, errors = verify_bundle(out)
    assert ok is True, errors


def test_create_bundle_is_deterministic_with_source_date_epoch(monkeypatch, tmp_path):
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1700000000")
    first = create_bundle(tmp_path / "first")
    second = create_bundle(tmp_path / "second")
    assert first.created_at == "2023-11-14T22:13:20Z"
    assert second.created_at == first.created_at
    assert first.files == second.files
    assert first.pedacito_version == second.pedacito_version
    assert first.platform == second.platform
    assert first.python_version == second.python_version


def test_create_bundle_rejects_symlink_in_source(monkeypatch, tmp_path):
    source = tmp_path / "source"
    (source / "docs").mkdir(parents=True)
    (source / "README.md").write_text("# docs\n", encoding="utf-8")
    (source / "QUICKSTART.md").write_text("# start\n", encoding="utf-8")
    (source / "docs" / "guide.md").write_text("# guide\n", encoding="utf-8")
    target = tmp_path / "outside.md"
    target.write_text("outside\n", encoding="utf-8")
    try:
        os.symlink(target, source / "docs" / "linked.md")
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation needs privileges on this platform")
    monkeypatch.setattr(bundle_mod, "_source_root", lambda: source)
    with pytest.raises(ValueError, match="symlink"):
        create_bundle(tmp_path / "out")


def test_create_bundle_rejects_symlinked_output(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    try:
        os.symlink(real, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation needs privileges on this platform")
    with pytest.raises(ValueError, match="symlink"):
        create_bundle(link)


# --- verify_bundle -----------------------------------------------------------


def test_verify_bundle_accepts_an_untouched_bundle(tmp_path):
    bundle_dir = _fresh_bundle(tmp_path)
    ok, errors = verify_bundle(bundle_dir)
    assert ok is True
    assert errors == []


def test_verify_bundle_detects_digest_mismatch(tmp_path):
    bundle_dir = _fresh_bundle(tmp_path)
    (bundle_dir / "README.md").write_text("tampered\n", encoding="utf-8")
    ok, errors = verify_bundle(bundle_dir)
    assert ok is False
    assert any("sha256 mismatch" in error for error in errors), errors


def test_verify_bundle_detects_missing_file(tmp_path):
    bundle_dir = _fresh_bundle(tmp_path)
    (bundle_dir / "README.md").unlink()
    ok, errors = verify_bundle(bundle_dir)
    assert ok is False
    assert any("missing file" in error for error in errors), errors


def test_verify_bundle_detects_unlisted_extra_file(tmp_path):
    bundle_dir = _fresh_bundle(tmp_path)
    (bundle_dir / "extra.txt").write_text("surprise\n", encoding="utf-8")
    ok, errors = verify_bundle(bundle_dir)
    assert ok is False
    assert any("unlisted file" in error for error in errors), errors


def test_verify_bundle_detects_missing_and_malformed_manifest(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    ok, errors = verify_bundle(empty)
    assert ok is False
    assert any("missing" in error for error in errors)

    malformed = tmp_path / "malformed"
    malformed.mkdir()
    (malformed / MANIFEST_FILENAME).write_text("{not json", encoding="utf-8")
    ok, errors = verify_bundle(malformed)
    assert ok is False
    assert any("not valid JSON" in error for error in errors)


def test_verify_bundle_rejects_schema_drift(tmp_path):
    bundle_dir = _fresh_bundle(tmp_path)
    data = _manifest_dict(bundle_dir)
    data["schema_version"] = 99
    _write_manifest(bundle_dir, data)
    ok, errors = verify_bundle(bundle_dir)
    assert ok is False
    assert any("schema_version" in error for error in errors), errors

    data = _manifest_dict(bundle_dir)
    data["schema_version"] = SCHEMA_VERSION
    data["unexpected"] = "field"
    _write_manifest(bundle_dir, data)
    ok, errors = verify_bundle(bundle_dir)
    assert ok is False
    assert any("unknown field" in error for error in errors), errors


def test_verify_bundle_rejects_traversal_and_unsafe_paths(tmp_path):
    for bad in ("../outside.txt", "/absolute.txt", "docs\\..\\evil.txt",
                "C:/outside.txt", "./README.md", ""):
        bundle_dir = tmp_path / f"bad-{abs(hash(bad))}"
        create_bundle(bundle_dir)
        data = _manifest_dict(bundle_dir)
        data["files"][bad] = "0" * 64
        _write_manifest(bundle_dir, data)
        ok, errors = verify_bundle(bundle_dir)
        assert ok is False, bad
        assert any("invalid manifest path" in error
                   or "path escapes" in error for error in errors), (bad, errors)


def test_verify_bundle_rejects_symlinked_file(tmp_path):
    bundle_dir = _fresh_bundle(tmp_path)
    target = bundle_dir / "CHANGELOG.md"
    victim = bundle_dir / "README.md"
    victim.unlink()
    try:
        os.symlink(target, victim)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation needs privileges on this platform")
    ok, errors = verify_bundle(bundle_dir)
    assert ok is False
    assert any("symlink" in error for error in errors), errors


def test_verify_bundle_rejects_non_directory(tmp_path):
    path = tmp_path / "file.txt"
    path.write_text("x", encoding="utf-8")
    ok, errors = verify_bundle(path)
    assert ok is False
    assert errors


# --- run_setup(offline=...) --------------------------------------------------


def test_setup_offline_verifies_bundle_writes_zero_network_flags(
        monkeypatch, tmp_path):
    bundle_dir = _fresh_bundle(tmp_path)
    cfg = tmp_path / "config.toml"
    seen: dict = {}

    def fake_probe(*, discover=True):
        seen["discover"] = discover
        return _fake_hw()

    monkeypatch.setattr(setup_wizard, "probe_hardware", fake_probe)

    def forbidden(*args, **kwargs):
        raise AssertionError("offline setup must not touch the network")

    monkeypatch.setattr(setup_wizard.servers, "pull_model", forbidden)
    monkeypatch.setattr(setup_wizard.servers, "serve_model", forbidden)
    monkeypatch.setattr(setup_wizard, "_calibrate_and_smoke", forbidden)

    result = setup_wizard.run_setup(
        offline=bundle_dir, non_interactive=True, config_path=cfg)

    assert result["ok"] is True
    assert result["offline"]["verified"] is True
    assert result["offline"]["errors"] == []
    assert seen["discover"] is False
    assert result["config"]["written"] is True
    assert result["pull"]["skipped"] is True
    assert result["serve"]["skipped"] is True
    assert result["calibration"]["skipped"] is True
    assert result["smoke"]["skipped"] is True

    text = cfg.read_text(encoding="utf-8")
    data = tomllib.loads(text)
    assert data["universal"]["check_for_updates"] is False
    assert data["universal"]["auto_refresh_model_catalog"] is False
    assert "check_for_updates = false" in text
    assert "auto_refresh_model_catalog = false" in text


def test_setup_offline_rejects_tampered_bundle_before_probing(
        monkeypatch, tmp_path):
    bundle_dir = _fresh_bundle(tmp_path)
    (bundle_dir / "README.md").write_text("tampered\n", encoding="utf-8")
    cfg = tmp_path / "config.toml"

    def fail_probe(**kwargs):
        raise AssertionError("a bad bundle must be rejected before probing")

    monkeypatch.setattr(setup_wizard, "probe_hardware", fail_probe)
    result = setup_wizard.run_setup(
        offline=bundle_dir, non_interactive=True, config_path=cfg)

    assert result["ok"] is False
    assert result["offline"]["verified"] is False
    assert any("sha256 mismatch" in error
               for error in result["offline"]["errors"])
    assert not cfg.exists()


def test_setup_offline_dry_run_verifies_without_writing(
        monkeypatch, tmp_path):
    bundle_dir = _fresh_bundle(tmp_path)
    cfg = tmp_path / "config.toml"
    monkeypatch.setattr(setup_wizard, "probe_hardware",
                        lambda **kwargs: _fake_hw())
    result = setup_wizard.run_setup(
        offline=bundle_dir, dry_run=True, config_path=cfg)
    assert result["ok"] is True and result["dry_run"] is True
    assert result["offline"]["verified"] is True
    assert result["config"]["written"] is False
    assert not cfg.exists()


def test_setup_offline_makes_zero_network_calls(monkeypatch, tmp_path):
    bundle_dir = _fresh_bundle(tmp_path)
    cfg = tmp_path / "config.toml"

    def forbidden(*args, **kwargs):
        raise AssertionError("offline setup attempted a network call")

    monkeypatch.setattr(socket, "socket", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(urllib.request, "urlopen", forbidden)

    result = setup_wizard.run_setup(
        offline=bundle_dir, non_interactive=True, config_path=cfg)
    assert result["ok"] is True
    assert cfg.is_file()


# --- CLI dispatch ------------------------------------------------------------


def test_cli_bundle_create_and_verify_json(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(cli, "USER_CONFIG",
                        tmp_path / "no-config.toml")
    out = tmp_path / "cli-bundle"
    rc = cli.main(["bundle", "create", str(out), "--json"])
    captured = capsys.readouterr()
    assert rc == 0
    data = json.loads(captured.out)
    assert data["schema_version"] == SCHEMA_VERSION
    assert "README.md" in data["files"]
    assert data["files"] == _manifest_dict(out)["files"]

    rc = cli.main(["bundle", "verify", str(out), "--json"])
    captured = capsys.readouterr()
    assert rc == 0
    assert json.loads(captured.out) == {"ok": True, "errors": []}


def test_cli_bundle_verify_invalid_exits_1(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(cli, "USER_CONFIG", tmp_path / "no-config.toml")
    out = tmp_path / "cli-bundle"
    create_bundle(out)
    (out / "README.md").write_text("tampered\n", encoding="utf-8")
    rc = cli.main(["bundle", "verify", str(out), "--json"])
    captured = capsys.readouterr()
    data = json.loads(captured.out)
    assert rc == 1
    assert data["ok"] is False
    assert data["errors"]


def test_cli_bundle_verify_missing_exits_1(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(cli, "USER_CONFIG", tmp_path / "no-config.toml")
    rc = cli.main(["bundle", "verify", str(tmp_path / "missing"), "--json"])
    captured = capsys.readouterr()
    assert rc == 1
    assert json.loads(captured.out)["ok"] is False


def test_cli_setup_offline_json(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(cli, "USER_CONFIG", tmp_path / "no-config.toml")
    bundle_dir = _fresh_bundle(tmp_path)
    cfg = tmp_path / "cli-config.toml"

    def fake_probe(*, discover=True):
        assert discover is False
        return _fake_hw()

    monkeypatch.setattr(setup_wizard, "probe_hardware", fake_probe)
    rc = cli.main(["setup", "--offline", str(bundle_dir),
                   "--non-interactive", "--json", "--config", str(cfg)])
    captured = capsys.readouterr()
    data = json.loads(captured.out)
    assert rc == 0
    assert data["ok"] is True
    assert data["offline"]["verified"] is True
    assert data["config"]["written"] is True
    assert cfg.is_file()


def test_cli_setup_offline_tampered_exits_1_and_keeps_config(
        monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(cli, "USER_CONFIG", tmp_path / "no-config.toml")
    bundle_dir = _fresh_bundle(tmp_path)
    (bundle_dir / "README.md").write_text("tampered\n", encoding="utf-8")
    cfg = tmp_path / "cli-config.toml"
    rc = cli.main(["setup", "--offline", str(bundle_dir),
                   "--non-interactive", "--json", "--config", str(cfg)])
    captured = capsys.readouterr()
    data = json.loads(captured.out)
    assert rc == 1
    assert data["ok"] is False
    assert data["offline"]["verified"] is False
    assert not cfg.exists()
