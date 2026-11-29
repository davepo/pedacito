"""WP-5203: the static package registry (registry.json) and its install path."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import config as config_mod  # noqa: E402
from pedacito import packages, pkg_manifest, registry, webfetch  # noqa: E402
from pedacito.cli import build_parser, cmd_tools  # noqa: E402
from pedacito.config import Config  # noqa: E402

SECRET = "ghp_1a2B3c4D5e6F7g8H9i0J1k2L3m4N5o6P7q8R"


def _package(path: Path, *, name: str = "sample", version: str = "1.0.0",
             kind: str = "command", caps=("read_workspace",)) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    caps_text = ", ".join(f'"{cap}"' for cap in caps)
    (path / pkg_manifest.MANIFEST_FILENAME).write_text(
        f'schema_version = 1\nname = "{name}"\nversion = "{version}"\n'
        f'kind = "{kind}"\ncapabilities = [{caps_text}]\n\n'
        '[assets]\ncommands = ["commands"]\n',
        encoding="utf-8",
    )
    commands = path / "commands"
    commands.mkdir(exist_ok=True)
    (commands / "greet.md").write_text("Hello $1\n", encoding="utf-8")
    return path


def _entry(pkg_dir: Path, **overrides) -> dict:
    manifest = pkg_manifest.load_manifest(pkg_dir)
    entry = {
        "name": manifest.name,
        "version": manifest.version,
        "kind": "starter-pack",
        "description": "Greeting commands for tests",
        "source": pkg_dir.name,
        "sha256": packages._tree_sha256(pkg_dir),
        "capabilities": list(manifest.capabilities),
        "tags": ["python"],
    }
    entry.update(overrides)
    return entry


def _index(directory: Path, packages_list: list, *, name: str = "test-registry") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / registry.INDEX_FILENAME
    path.write_text(json.dumps({
        "schema_version": 1,
        "name": name,
        "updated_at": "2026-11-29T00:00:00Z",
        "packages": packages_list,
    }), encoding="utf-8")
    return path


def _valid_entry() -> dict:
    return {
        "name": "sample", "version": "1.0.0", "kind": "starter-pack",
        "description": "d", "source": "/abs/sample", "sha256": "a" * 64,
        "capabilities": ["prompts"], "tags": ["python"],
    }


# --- schema --------------------------------------------------------------

def test_parse_index_accepts_a_valid_document(tmp_path):
    doc = {"schema_version": 1, "name": "official", "packages": [_valid_entry()]}
    loaded = registry.parse_index(doc, origin="local", base=tmp_path)
    assert loaded.name == "official"
    assert loaded.packages[0].tags == ("python",)
    assert loaded.packages[0].sha256 == "a" * 64


@pytest.mark.parametrize("mutate", [
    lambda doc: doc.update(schema_version=2),
    lambda doc: doc.update(schema_version=True),
    lambda doc: doc.pop("schema_version"),
    lambda doc: doc.update(packages="not-a-list"),
    lambda doc: doc["packages"][0].update(name="../escape"),
    lambda doc: doc["packages"][0].update(sha256="ABC"),
    lambda doc: doc["packages"][0].update(kind="Bad Kind"),
    lambda doc: doc["packages"][0].update(source="-rm"),
    lambda doc: doc["packages"][0].update(capabilities=["Write Workspace"]),
    lambda doc: doc["packages"][0].update(tags="python"),
    lambda doc: doc["packages"].append(dict(doc["packages"][0])),
    lambda doc: doc["packages"][0].pop("version"),
])
def test_parse_index_rejects_malformed_documents(mutate):
    doc = {"schema_version": 1, "packages": [_valid_entry()]}
    mutate(doc)
    with pytest.raises(registry.RegistryError):
        registry.parse_index(doc, origin="local", base=Path.cwd())


def test_remote_index_refuses_relative_package_sources():
    doc = {"schema_version": 1, "packages": [_valid_entry()]}
    doc["packages"][0]["source"] = "sample"
    with pytest.raises(registry.RegistryError, match="absolute or a Git URL"):
        registry.parse_index(doc, origin="remote", base=None)


def test_normalize_source_rules(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert registry.normalize_source("https://example.com/registry.json") \
        == "https://example.com/registry.json"
    assert registry.normalize_source("git+https://example.com/reg.git") \
        == "git+https://example.com/reg.git"
    local = registry.normalize_source("reg/registry.json")
    assert Path(local).is_absolute()
    for bad in ("http://example.com/r.json",
                "https://user:secret@example.com/r.json",
                "-x", "", "bad\x01path"):
        with pytest.raises(registry.RegistryError):
            registry.normalize_source(bad)


# --- local registries, search and resolution ----------------------------

def test_local_registry_resolves_sources_against_its_directory(tmp_path):
    reg_dir = tmp_path / "reg"
    pkg = _package(reg_dir / "sample", caps=("read_workspace",))
    _index(reg_dir, [_entry(pkg)])
    loaded = registry.load_registry(str(reg_dir))
    entry = loaded.packages[0]
    assert Path(entry.source) == pkg.resolve()
    assert entry.registry == registry.display_source(
        registry.normalize_source(str(reg_dir)))


def test_search_matches_name_description_tag_and_capability(tmp_path):
    reg_dir = tmp_path / "reg"
    pkg = _package(reg_dir / "sample", caps=("read_workspace",))
    _index(reg_dir, [_entry(pkg)])
    loaded = [registry.load_registry(str(reg_dir))]
    assert [e.name for e in registry.search(loaded, "sample")] == ["sample"]
    assert [e.name for e in registry.search(loaded, "greeting")] == ["sample"]
    assert [e.name for e in registry.search(loaded, "", tag="python")] == ["sample"]
    assert registry.search(loaded, "", tag="rust") == []
    assert [e.name for e in registry.search(
        loaded, "", capability="read_workspace")] == ["sample"]
    assert registry.search(loaded, "", capability="write_workspace") == []
    assert registry.search(loaded, "nothing-matches") == []


def test_resolve_entry_reports_missing_packages(tmp_path):
    reg_dir = tmp_path / "reg"
    pkg = _package(reg_dir / "sample")
    _index(reg_dir, [_entry(pkg)])
    cfg = Config(package_registries=(str(reg_dir),))
    assert registry.resolve_entry("sample", cfg=cfg).name == "sample"
    with pytest.raises(registry.RegistryNotFound):
        registry.resolve_entry("absent", cfg=cfg)
    with pytest.raises(registry.RegistryNotFound, match="no registries"):
        registry.resolve_entry("absent", cfg=Config())


def test_load_registries_collects_per_source_errors(tmp_path):
    good = tmp_path / "good"
    _index(good, [_entry(_package(good / "sample"))])
    loaded, errors = registry.load_registries(
        [str(good), str(tmp_path / "missing")])
    assert [r.packages[0].name for r in loaded] == ["sample"]
    assert len(errors) == 1 and "no registry.json" in errors[0]


def test_user_registries_add_list_and_remove(tmp_path):
    reg_dir = tmp_path / "reg"
    _index(reg_dir, [_entry(_package(reg_dir / "sample"))])
    shown = registry.add_source(str(reg_dir))
    canonical = registry.normalize_source(str(reg_dir))
    assert shown == registry.display_source(canonical)
    assert registry.user_sources() == [canonical]
    assert registry.configured_sources(Config()) == [canonical]
    assert registry.remove_source(str(reg_dir)) is True
    assert registry.remove_source(str(reg_dir)) is False
    assert registry.user_sources() == []


def test_add_refuses_a_source_that_does_not_load(tmp_path):
    with pytest.raises(registry.RegistryError):
        registry.add_source(str(tmp_path / "nothing-here"))
    assert registry.user_sources() == []


def test_configured_sources_keeps_config_first_and_drops_duplicates(tmp_path):
    reg_dir = tmp_path / "reg"
    _index(reg_dir, [])
    registry.add_source(str(reg_dir))
    cfg = Config(package_registries=(str(reg_dir), "https://example.com/r.json"))
    sources = registry.configured_sources(cfg)
    assert sources[0] == str(reg_dir)
    assert "https://example.com/r.json" in sources
    assert len(sources) == len(set(sources))


# --- installs ------------------------------------------------------------

def test_install_verifies_digest_and_records_registry_origin(tmp_path):
    reg_dir = tmp_path / "reg"
    _index(reg_dir, [_entry(_package(reg_dir / "sample"))])
    store = tmp_path / "store"
    cfg = Config(package_registries=(str(reg_dir),))
    installed = registry.install_from_registry(
        "sample", scope="user", root=store, cfg=cfg)
    assert installed.path == store / "sample"
    assert installed.trusted is False
    lock = json.loads((store / packages.LOCK_FILENAME).read_text(encoding="utf-8"))
    record = lock["packages"]["sample"]
    assert record["source"].startswith("registry:")
    assert ".pdc-registry-" not in record["source"]
    assert record["sha256"] == installed.sha256


def test_install_hard_fails_on_sha256_mismatch(tmp_path):
    reg_dir = tmp_path / "reg"
    _index(reg_dir, [_entry(_package(reg_dir / "sample"), sha256="0" * 64)])
    store = tmp_path / "store"
    with pytest.raises(registry.RegistryError, match="sha256 mismatch"):
        registry.install_from_registry(
            "sample", root=store, cfg=Config(package_registries=(str(reg_dir),)))
    assert not (store / "sample").exists()


def test_install_detects_content_changed_after_indexing(tmp_path):
    reg_dir = tmp_path / "reg"
    pkg = _package(reg_dir / "sample")
    _index(reg_dir, [_entry(pkg)])
    (pkg / "commands" / "greet.md").write_text("tampered\n", encoding="utf-8")
    store = tmp_path / "store"
    with pytest.raises(registry.RegistryError, match="sha256 mismatch"):
        registry.install_from_registry(
            "sample", root=store, cfg=Config(package_registries=(str(reg_dir),)))
    assert not (store / "sample").exists()


def test_install_refuses_a_package_whose_name_differs_from_the_entry(tmp_path):
    reg_dir = tmp_path / "reg"
    pkg = _package(reg_dir / "sample", name="other")
    _index(reg_dir, [_entry(pkg, name="sample")])
    with pytest.raises(registry.RegistryError, match="declares 'other'"):
        registry.install_from_registry(
            "sample", root=tmp_path / "store",
            cfg=Config(package_registries=(str(reg_dir),)))


def test_install_refuses_high_risk_packages_until_confirmed(tmp_path):
    reg_dir = tmp_path / "reg"
    pkg = _package(reg_dir / "sample", caps=("write_workspace",))
    _index(reg_dir, [_entry(pkg, capabilities=["write_workspace"])])
    cfg = Config(package_registries=(str(reg_dir),))
    store = tmp_path / "store"
    with pytest.raises(registry.RegistryError, match="allow-untrusted"):
        registry.install_from_registry("sample", root=store, cfg=cfg)
    assert not (store / "sample").exists()
    installed = registry.install_from_registry(
        "sample", root=store, cfg=cfg, allow_untrusted=True)
    assert installed.path == store / "sample"


def test_dry_run_validates_without_writing(tmp_path):
    reg_dir = tmp_path / "reg"
    _index(reg_dir, [_entry(_package(reg_dir / "sample"))])
    store = tmp_path / "not-created"
    result = registry.install_from_registry(
        "sample", root=store, dry_run=True,
        cfg=Config(package_registries=(str(reg_dir),)))
    assert result.name == "sample"
    assert not store.exists()


def test_registry_url_option_limits_the_lookup_to_one_index(tmp_path):
    reg_dir = tmp_path / "reg"
    _index(reg_dir, [_entry(_package(reg_dir / "sample"))])
    entry = registry.resolve_entry("sample", registry_url=str(reg_dir))
    assert entry.name == "sample"
    with pytest.raises(registry.RegistryError):
        registry.resolve_entry("sample", registry_url=str(tmp_path / "nope"))


# --- https and git indexes (network is stubbed) ---------------------------

class _FakeResponse:
    def __init__(self, status: int, body: bytes = b"", headers=None):
        self.status_code = status
        self._body = body
        self.headers = headers or {}
        self.closed = False

    def iter_content(self, size):
        for start in range(0, len(self._body), size):
            yield self._body[start:start + size]

    def close(self):
        self.closed = True


def _https_doc() -> bytes:
    return json.dumps({"schema_version": 1, "name": "remote",
                       "packages": []}).encode("utf-8")


def test_https_index_is_fetched_pinned_and_cached(monkeypatch):
    calls: list[tuple[str, str]] = []

    def fake_get(url, host, ip):
        calls.append((url, ip))
        return _FakeResponse(200, _https_doc())

    monkeypatch.setattr(webfetch, "_pinned_get", fake_get)
    url = "https://93.184.216.34/registry.json"
    loaded = registry.load_registry(url)
    assert loaded.name == "remote"
    assert calls == [(url, "93.184.216.34")]
    cache = Path(config_mod.USER_STATE_DIR) / registry.CACHE_DIRNAME
    assert any(cache.glob("*.json"))

    registry.load_registry(url)
    assert len(calls) == 1, "a cached index is not refetched"

    registry.load_registry(url, sync=True)
    assert len(calls) == 2


def test_https_index_refuses_redirects_errors_and_private_hosts(monkeypatch):
    monkeypatch.setattr(webfetch, "_pinned_get",
                        lambda url, host, ip: _FakeResponse(302, b"", {"Location": "x"}))
    with pytest.raises(registry.RegistryError, match="redirected"):
        registry.load_registry("https://93.184.216.34/a.json", sync=True)

    monkeypatch.setattr(webfetch, "_pinned_get",
                        lambda url, host, ip: _FakeResponse(500))
    with pytest.raises(registry.RegistryError, match="HTTP 500"):
        registry.load_registry("https://93.184.216.35/b.json", sync=True)

    monkeypatch.setattr(webfetch, "_pinned_get", lambda url, host, ip: pytest.fail(
        "a loopback registry must never be fetched"))
    with pytest.raises(registry.RegistryError):
        registry.load_registry("https://127.0.0.1/registry.json", sync=True)


def test_oversized_index_is_refused(monkeypatch):
    big = b"x" * (registry.MAX_INDEX_BYTES + 1)
    monkeypatch.setattr(webfetch, "_pinned_get",
                        lambda url, host, ip: _FakeResponse(200, big))
    with pytest.raises(registry.RegistryError, match="too large"):
        registry.load_registry("https://93.184.216.36/big.json", sync=True)


def test_credential_bearing_index_is_never_cached(monkeypatch):
    doc = json.dumps({"schema_version": 1, "name": "leaky",
                      "packages": [], "note": SECRET}).encode("utf-8")
    monkeypatch.setattr(webfetch, "_pinned_get",
                        lambda url, host, ip: _FakeResponse(200, doc))
    with pytest.raises(registry.RegistryError, match="credential-like"):
        registry.load_registry("https://93.184.216.37/leaky.json", sync=True)
    cache = Path(config_mod.USER_STATE_DIR) / registry.CACHE_DIRNAME
    assert not cache.exists() or not any(cache.glob("*.json"))


def test_git_index_is_staged_then_cached(monkeypatch):
    calls: list[str] = []

    def fake_stage(source, staging):
        calls.append(source)
        _index(staging, [])
        return staging, source

    monkeypatch.setattr(packages, "_stage_source", fake_stage)
    source = "git+https://example.com/registry.git"
    assert registry.load_registry(source).packages == ()
    registry.load_registry(source)
    assert calls == ["https://example.com/registry.git"]
    registry.load_registry(source, sync=True)
    assert len(calls) == 2


def test_git_index_refuses_relative_package_sources(monkeypatch):
    relative = _valid_entry()
    relative["source"] = "sample"

    def fake_stage(source, staging):
        _index(staging, [relative])
        return staging, source

    monkeypatch.setattr(packages, "_stage_source", fake_stage)
    with pytest.raises(registry.RegistryError, match="absolute or a Git URL"):
        registry.load_registry("git+https://example.com/registry.git", sync=True)


def test_sync_reports_each_source(tmp_path):
    good = tmp_path / "good"
    _index(good, [])
    cfg = Config(package_registries=(str(good), str(tmp_path / "missing")))
    rows = registry.sync_sources(cfg)
    assert [row["ok"] for row in rows] == [True, False]
    assert rows[0]["packages"] == 0
    assert "error" in rows[1]


# --- CLI wiring -----------------------------------------------------------

def _parse(*argv):
    return build_parser().parse_args(list(argv))


def test_cli_search_prints_json_hits(tmp_path, monkeypatch, capsys):
    reg_dir = tmp_path / "reg"
    _index(reg_dir, [_entry(_package(reg_dir / "sample"))])
    monkeypatch.setattr(cmd_tools, "_registry_config",
                        lambda args: Config(package_registries=(str(reg_dir),)))
    assert cmd_tools._cmd_pkg(_parse("pkg", "search", "sample", "--json")) == 0
    payload = json.loads(capsys.readouterr().out)
    assert [row["name"] for row in payload["results"]] == ["sample"]
    assert payload["errors"] == []


def test_cli_registry_add_list_remove(tmp_path, monkeypatch, capsys):
    reg_dir = tmp_path / "reg"
    _index(reg_dir, [])
    monkeypatch.setattr(cmd_tools, "_registry_config", lambda args: Config())
    assert cmd_tools._cmd_pkg(_parse("pkg", "registry", "add", str(reg_dir))) == 0
    capsys.readouterr()
    assert cmd_tools._cmd_pkg(_parse("pkg", "registry", "list", "--json")) == 0
    listed = json.loads(capsys.readouterr().out)
    assert [row["scope"] for row in listed] == ["user"]
    assert cmd_tools._cmd_pkg(_parse("pkg", "registry", "remove", str(reg_dir))) == 0
    capsys.readouterr()
    assert cmd_tools._cmd_pkg(_parse("pkg", "registry", "remove", str(reg_dir))) == 1


def test_cli_install_by_name_uses_registry_then_reports_sha_failure(
        tmp_path, monkeypatch, capsys):
    reg_dir = tmp_path / "reg"
    _index(reg_dir, [_entry(_package(reg_dir / "sample"), sha256="0" * 64)])
    monkeypatch.setattr(cmd_tools, "_registry_config",
                        lambda args: Config(package_registries=(str(reg_dir),)))
    monkeypatch.chdir(tmp_path)
    code = cmd_tools._cmd_pkg(_parse(
        "pkg", "install", "sample", "--root", str(tmp_path / "store")))
    assert code == 2
    assert "sha256 mismatch" in capsys.readouterr().err


def test_install_prefers_starter_packs_over_registries(monkeypatch, tmp_path):
    calls: list[str] = []
    monkeypatch.setattr(packages, "starter_pack_path",
                        lambda name: tmp_path if name == "pedacito-python" else None)
    monkeypatch.setattr(packages, "install_package",
                        lambda source, **kwargs: calls.append(str(source)) or "starter")
    monkeypatch.setattr(registry, "install_from_registry", lambda *a, **k: pytest.fail(
        "a starter pack must not reach the registry"))
    args = _parse("pkg", "install", "pedacito-python", "--dry-run")
    assert cmd_tools._install_package_or_registry(
        args, "user", None, packages) == "starter"
    assert calls == ["pedacito-python"]


def test_install_with_a_path_skips_the_registry(monkeypatch, tmp_path):
    source = _package(tmp_path / "local")
    monkeypatch.setattr(registry, "install_from_registry", lambda *a, **k: pytest.fail(
        "a path source must not reach the registry"))
    args = _parse("pkg", "install", str(source), "--dry-run")
    result = cmd_tools._install_package_or_registry(args, "user", tmp_path / "s", packages)
    assert result.name == "sample"
