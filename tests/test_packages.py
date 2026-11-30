"""WP-5203: package installs record the origin they were given."""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import packages, pkg_manifest  # noqa: E402


def _package(path: Path, *, name: str = "sample") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / pkg_manifest.MANIFEST_FILENAME).write_text(
        f'schema_version = 1\nname = "{name}"\nversion = "1.0.0"\n'
        'kind = "command"\ncapabilities = ["prompts"]\n\n'
        '[assets]\ncommands = ["commands"]\n',
        encoding="utf-8",
    )
    commands = path / "commands"
    commands.mkdir(exist_ok=True)
    (commands / "greet.md").write_text("Hello $1\n", encoding="utf-8")
    return path


def _lock(store: Path) -> dict:
    return json.loads((store / packages.LOCK_FILENAME).read_text(encoding="utf-8"))


def test_install_records_the_local_source_by_default(tmp_path):
    source = _package(tmp_path / "source")
    store = tmp_path / "store"
    packages.install_package(source, root=store)
    recorded = _lock(store)["packages"]["sample"]["source"]
    assert recorded == source.resolve().as_posix()


def test_source_label_replaces_the_recorded_source(tmp_path):
    source = _package(tmp_path / "source")
    store = tmp_path / "store"
    installed = packages.install_package(
        source, root=store, source_label="registry:https://example.com/r.json")
    assert installed.source == "registry:https://example.com/r.json"
    assert _lock(store)["packages"]["sample"]["source"] \
        == "registry:https://example.com/r.json"


def test_source_label_does_not_change_the_checksum(tmp_path):
    source = _package(tmp_path / "source")
    plain = packages.install_package(source, root=tmp_path / "a")
    labelled = packages.install_package(source, root=tmp_path / "b",
                                        source_label="registry:x")
    assert plain.sha256 == labelled.sha256
    assert len(plain.sha256) == 64
