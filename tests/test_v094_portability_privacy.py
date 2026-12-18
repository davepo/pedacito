"""WP07: memory export portability/privacy and passive endpoint consent.

Hermetic: no real model server, network, or product user config is touched.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import config as config_mod  # noqa: E402
from pedacito import discovery, memory, modelcard, profiles, servers  # noqa: E402
from pedacito.cli import common as cli_common  # noqa: E402
from pedacito.config import Config  # noqa: E402


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_CONFIG",
                        tmp_path / "home" / "config.toml")
    (tmp_path / "home").mkdir()
    monkeypatch.setattr(modelcard, "_path",
                        lambda: tmp_path / "home" / "model_cards.json")
    return tmp_path / "home"


def _git_repo(tmp_path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "a@b.c"], cwd=root,
                   check=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=root,
                   check=True)
    (root / "src").mkdir()
    (root / "src" / "api.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=root, check=True)
    return root


# ----------------------------------------------------------- memory export

def test_export_redacted_only_exports_visible_memory(home, tmp_path):
    root = _git_repo(tmp_path)
    assert memory.remember(root, "fact: visible-main-marker")[0]
    assert memory.remember(root, "fact: hidden-branch-marker",
                           branch="release")[0]
    assert memory.remember(root, "note: foreign-worktree-marker",
                           worktree="/other/worktree")[0]
    assert memory.remember(root, "note: expired-marker", ttl=60)[0]
    # Mark one record expired directly (rather than sleeping).
    rec_path = memory.records_file(root, "project")
    data = json.loads(rec_path.read_text(encoding="utf-8"))
    for row in data["records"].values():
        if row.get("text") == "expired-marker":
            row["expires_at"] = 1.0
    rec_path.write_text(json.dumps(data), encoding="utf-8")
    # Superseded and contradicted records are hidden too.
    assert memory.remember(root, "fact: old-port 8080", key="port")[0]
    assert memory.remember(root, "fact: new-port 9090", key="port")[0]
    assert memory.remember(root, "note: contradicted-marker")[0]
    assert memory.contradict_record(root, "contradicted-marker") == 1

    for fmt in ("markdown", "json"):
        exported = memory.export_redacted(root, fmt)
        assert "visible-main-marker" in exported
        for hidden in ("hidden-branch-marker", "foreign-worktree-marker",
                       "expired-marker", "old-port 8080",
                       "contradicted-marker"):
            assert hidden not in exported, (fmt, hidden)
    payload = json.loads(memory.export_redacted(root, "json"))
    assert any("visible-main-marker" in r["text"]
               for r in payload["records"])
    assert all("hidden-branch-marker" not in r["text"]
               for r in payload["records"])
    assert "old-port 8080" not in payload["project"]["facts"]


def test_export_redacted_sanitizes_private_paths_everywhere(home, tmp_path):
    root = _git_repo(tmp_path)
    # Embedded POSIX path in a visible fact, plus an absolute source path.
    assert memory.remember(
        root,
        "note: local notes live at /home/secretuser/private/notes.txt",
        sources=["/home/secretuser/private/source.py"])[0]
    # Global memory, hand-added raw markdown and Windows paths also leak
    # through the old export unless every representation is sanitized.
    assert memory.remember(
        root,
        "note: global cache at C:\\Users\\winprivate\\cache\\blob.bin",
        scope="global")[0]
    with memory.project_file(root).open("a", encoding="utf-8") as fh:
        fh.write("- raw marker at /home/secretuser/raw/leak.txt\n")
    with (home / "memory.md").open("a", encoding="utf-8") as fh:
        fh.write("- global raw at ~/secretuser/leak.txt\n")

    for fmt in ("markdown", "json"):
        exported = memory.export_redacted(root, fmt, include_global=True)
        for secret in ("secretuser", "winprivate", str(root.resolve())):
            assert secret not in exported, (fmt, secret)
        assert "[REDACTED]" in exported, fmt
    payload = json.loads(memory.export_redacted(root, "json"))
    for row in payload["records"]:
        assert "secretuser" not in json.dumps(row)


# --------------------------------------------------- endpoint consent (R11.2)

def _cfg() -> Config:
    cfg = Config()
    cfg.base_url = "http://127.0.0.1:8001/v1"
    cfg.model = "selected-model"
    cfg.active_profile = "selected"
    cfg.profiles = {
        "selected": {
            "base_url": "http://127.0.0.1:8001/v1",
            "model": "selected-model",
            "provider": "lemonade",
        },
        "imported": {
            "base_url": "http://127.0.0.1:8099/v1",
            "model": "imported-model",
            "provider": "strata",
        },
    }
    cfg.sources = {"base_url": "profile 'selected'"}
    return cfg


def test_passive_enumeration_and_probing_only_reach_selected_profile():
    cfg = _cfg()
    rows = servers.configured_local_servers(cfg)
    assert [r["base_url"] for r in rows] == ["http://127.0.0.1:8001/v1"]
    assert rows[0]["profiles"] == ["selected"]
    assert servers.configured_local_servers(cfg, include_inactive=True)

    probed = []

    def fake_probe(server, timeout=servers.PROBE_TIMEOUT):
        probed.append(server["base_url"])
        return {**server, "online": True, "status": "online",
                "models": [], "loaded_models": []}

    # list_server_states / server_summary are passive status surfaces.
    original = servers._probe_server
    servers._probe_server = fake_probe
    try:
        states = servers.list_server_states(cfg)
        assert [s["base_url"] for s in states] == [
            "http://127.0.0.1:8001/v1"]
        assert probed == ["http://127.0.0.1:8001/v1"]
        probed.clear()
        mem = {
            "ram": {"total_gb": 8.0, "used_gb": 1.0, "percent": 12.5},
            "vram": {"total_gb": 8.0, "used_gb": 1.0, "percent": 12.5,
                     "cards": []},
            "ram_total_gb": 8.0, "ram_used_gb": 1.0,
            "vram_total_gb": 8.0, "vram_used_gb": 1.0, "available": True,
        }
        summary = servers.server_summary(cfg, memory=mem)
        assert [s["base_url"] for s in summary["servers"]] == [
            "http://127.0.0.1:8001/v1"]
        assert probed == ["http://127.0.0.1:8001/v1"]
    finally:
        servers._probe_server = original

    # An ordinary ask's eviction helper must not probe the imported endpoint.
    contacted = []

    def fail_get(*args, **kwargs):
        contacted.append(args)
        raise AssertionError("passive path contacted an endpoint")

    original_get = servers.requests.get
    servers.requests.get = fail_get
    try:
        assert cli_common._evict_other_local_servers(cfg) is False
        rows = profiles.list_profiles(cfg)
        assert {r["name"] for r in rows} == {"selected", "imported"}
        assert contacted == []
    finally:
        servers.requests.get = original_get


def test_explicit_discovery_may_reach_inactive_endpoints():
    cfg = _cfg()
    all_rows = servers.configured_local_servers(cfg, include_inactive=True)
    assert {r["base_url"] for r in all_rows} == {
        "http://127.0.0.1:8001/v1", "http://127.0.0.1:8099/v1"}
    # An explicit action can still resolve its named profile.
    assert servers._resolve_server("imported", cfg)["base_url"] == \
        "http://127.0.0.1:8099/v1"

    # Explicit discovery receives its candidates from the caller, never from
    # passive enumeration: passing the inactive URL does probe it.
    roots = []
    original = discovery._probe_root
    discovery._probe_root = lambda root, *a, **k: (
        roots.append(root), None)[1]
    try:
        discovery.discover_servers(urls=[], profile_urls=[
            "http://127.0.0.1:8099/v1"], ports=())
        assert roots == ["http://127.0.0.1:8099"]
    finally:
        discovery._probe_root = original


def test_profile_safety_detects_embedded_private_paths():
    assert profiles.has_private_path("see /home/alice/private/model.gguf")
    assert profiles.has_private_path("C:\\Users\\alice\\model.gguf")
    assert profiles.has_private_path("~/models/qwen.gguf")
    assert not profiles.has_private_path("https://api.example.com/v1")
    body, notes = profiles.sanitize_profile_body("p", {
        "model": "see /home/alice/private/model.gguf",
        "base_url": "https://api.example.com/v1",
        "chat_template": "plain",
    })
    assert "model" not in body
    assert body["base_url"] == "https://api.example.com/v1"
    assert body["chat_template"] == "plain"
    assert any("private filesystem path" in n for n in notes)
