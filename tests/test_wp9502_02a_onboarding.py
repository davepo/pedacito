"""WP-9502 slice 02a: discovery, setup and doctor onboarding integration.

Hermetic tests for the non-visual core: one explained recommendation with
speed/quality alternatives, per-OS installation guidance and download/disk
estimates, explicit LAN consent, manual/offline paths, separate timings, and a
real disposable edit/test/Undo practice task.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import discovery, doctor, setup_wizard  # noqa: E402

FROZEN = 1_700_000_000.0


def _hw(**kw):
    values = dict(
        os_name="linux", arch="x86_64", ram_gb=16.0, vram_gb=8.0,
        vram_source="nvidia-smi", disk_free_gb=100.0,
        runtimes=("ollama",), running_servers=(),
    )
    values.update(kw)
    return setup_wizard.HardwareProbe(**values)


def _reply_fix_calc() -> str:
    return (
        "--- FILE: calc.py\n"
        "<<<<<<< SEARCH\n"
        "def add(a, b):\n"
        '    """Return the sum of a and b."""\n'
        "    return a - b\n"
        "=======\n"
        "def add(a, b):\n"
        '    """Return the sum of a and b."""\n'
        "    return a + b\n"
        ">>>>>>> REPLACE\n"
    )


# ------------------------------------------------------------ recommendation


def test_recommend_configuration_one_choice_explained_with_alternatives():
    plan = setup_wizard.recommend_configuration(_hw())
    rec = plan["recommended"]
    assert rec["model_id"] == "qwen2.5-coder:7b"
    assert rec["tier"] == "small" and rec["runtime"] == "ollama"
    assert rec["download_mb"] > 0 and rec["disk_estimate_mb"] > 0
    assert rec["download_gb"] > 0 and rec["disk_gb"] > 0
    assert "fits 8.0 GB VRAM" in plan["explanation"]
    assert rec["explanation"] == plan["explanation"]
    assert plan["alternatives"]
    alt = plan["alternatives"][0]
    assert alt["tier"] == "tiny"
    assert "faster" in alt["tradeoff"] and "smaller" in alt["tradeoff"]
    assert alt["download_mb"] < rec["download_mb"]
    assert plan["next_action"]
    assert json.dumps(plan)  # plain JSON-serializable


def test_recommend_configuration_prefers_reachable_server_without_download():
    plan = setup_wizard.recommend_configuration(
        _hw(running_servers=()),
        reachable_servers=[(
            "Ollama", "http://127.0.0.1:11434/v1",
            ["qwen2.5-coder:7b"])],
    )
    rec = plan["recommended"]
    assert rec["source"] == "reachable_server"
    assert rec["base_url"] == "http://127.0.0.1:11434/v1"
    assert rec["download_mb"] == 0
    assert "reachable server" in plan["next_action"].lower()


def test_recommend_configuration_prefers_installed_model_with_no_download():
    plan = setup_wizard.recommend_configuration(
        _hw(runtimes=("ollama",)),
        installed_models=[{
            "id": "qwen2.5-coder:7b", "runtime": "ollama",
            "source": "ollama_manifests", "path": "/tmp/manifest",
            "size_bytes": 4 * 1024 ** 3}],
    )
    rec = plan["recommended"]
    assert rec["source"] == "installed_model"
    assert rec["model_id"] == "qwen2.5-coder:7b"
    assert rec["download_mb"] == 0
    assert rec["installed_model"]["id"] == "qwen2.5-coder:7b"


def test_recommend_configuration_reports_low_disk_and_next_action():
    plan = setup_wizard.recommend_configuration(_hw(disk_free_gb=1.0))
    rec = plan["recommended"]
    assert rec["disk_ok"] is False
    assert "Low disk" in plan["explanation"]
    assert "Free disk space" in plan["next_action"]
    assert plan["disk_ok"] is False


# ------------------------------------------------------------ installation


@pytest.mark.parametrize("os_name,needle", [
    ("linux", "ollama.com/install.sh"),
    ("darwin", "brew install ollama"),
    ("windows", "winget install"),
])
def test_installation_guidance_per_supported_os_has_steps_and_sizes(
        os_name, needle):
    plan = setup_wizard.recommend_configuration(_hw())
    guide = setup_wizard.installation_guidance(
        os_name, rec=plan["recommended"], disk_free_gb=100.0)
    assert guide["supported_os"] is True
    assert guide["tested"] is True
    assert guide["steps"] and guide["commands"]
    assert any(needle in str(step) for step in guide["steps"])
    assert guide["download_mb"] > 0 and guide["disk_mb"] > 0
    assert guide["estimated_download_mb"] == guide["download_mb"]
    assert guide["total_disk_mb"] >= guide["model_disk_mb"]
    assert guide["fits_disk"] is True
    assert guide["estimated"] is True


def test_installation_guidance_unsupported_os_keeps_manual_download_path():
    guide = setup_wizard.installation_guidance("plan9", tier="tiny")
    assert guide["supported_os"] is False
    assert guide["steps"]
    assert guide["download_mb"] > 0 and guide["disk_mb"] > 0


def test_manual_setup_path_has_snippet_and_offline_commands():
    plan = setup_wizard.recommend_configuration(_hw())
    manual = setup_wizard.manual_setup_path(
        "linux", rec=plan["recommended"], offline_dir="/tmp/offline")
    assert "[profiles.qwen2_5-coder-7b]" in manual["config_snippet"]
    assert 'default_profile = "qwen2_5-coder-7b"' in manual["config_snippet"]
    assert "[profiles.default]" not in manual["config_snippet"]
    assert "qwen2.5-coder:7b" in manual["config_snippet"]
    assert "pdc config --check" in manual["verify_commands"]
    assert any("setup --offline" in c for c in manual["offline_commands"])
    assert any("bundle verify" in c for c in manual["offline_commands"])
    assert "zero network calls" in " ".join(manual["offline_steps"])
    assert manual["available"] is True


def test_detect_installed_models_scans_ollama_and_gguf_dirs(
        tmp_path, monkeypatch):
    manifests = (tmp_path / "ollama" / "manifests" / "registry.ollama.ai"
                 / "library" / "qwen2.5-coder")
    manifests.mkdir(parents=True)
    (manifests / "7b").write_text("{}", encoding="utf-8")
    model_dir = tmp_path / "models"
    model_dir.mkdir()
    (model_dir / "my-model.gguf").write_bytes(b"GGUF" + b"0" * 1024)
    monkeypatch.setenv("OLLAMA_MODELS", str(tmp_path / "ollama"))
    monkeypatch.setenv("PEDACITO_MODEL_DIRS", str(model_dir))
    monkeypatch.setenv("LMSTUDIO_MODELS_DIR", "")
    monkeypatch.setenv("LEMONADE_MODEL_DIRS", "")
    items = setup_wizard.detect_installed_models()
    by_id = {item["id"]: item for item in items}
    assert "qwen2.5-coder:7b" in by_id
    assert by_id["qwen2.5-coder:7b"]["runtime"] == "ollama"
    assert "my-model.gguf" in by_id
    assert by_id["my-model.gguf"]["runtime"] == "llama.cpp"
    assert by_id["my-model.gguf"]["size_bytes"] > 0


# ------------------------------------------------------------ LAN consent


def test_scan_servers_requires_explicit_lan_consent(monkeypatch):
    url = "http://192.168.1.50:11434"
    calls = []

    def forbidden(*a, **k):
        calls.append(a)
        raise AssertionError("LAN candidate must not be probed without consent")

    monkeypatch.setattr(discovery, "_listening", forbidden)
    monkeypatch.setattr(discovery, "_probe_root", forbidden)
    scan = discovery.scan_servers(urls=[url], ports=(), lan_consent=False)
    assert calls == []
    assert scan["servers"] == []
    assert scan["unreachable"] == [] and scan["no_answer"] == []
    assert scan["lan"]["consent"] is False
    assert discovery.normalize_url(url) in scan["lan"]["skipped"]
    cand = next(c for c in scan["candidates"]
                if c["status"] == "lan-consent-required")
    assert cand["evidence"]["consent_required"] is True

    probed = []

    def fake_probe(root, *a, **k):
        probed.append(root)
        return ("Ollama", root + "/v1", ["qwen2.5-coder:7b"])

    monkeypatch.setattr(discovery, "_listening", lambda *a, **k: True)
    monkeypatch.setattr(discovery, "_probe_root", fake_probe)
    scan2 = discovery.scan_servers(urls=[url], ports=(), lan_consent=True)
    assert probed == [discovery.normalize_url(url)]
    assert scan2["servers"] == [(
        "Ollama", url + "/v1", ["qwen2.5-coder:7b"])]
    assert scan2["lan"]["consent"] is True
    assert url in scan2["lan"]["scanned"]


def test_lan_hosts_and_env_are_only_expanded_with_consent(monkeypatch):
    monkeypatch.setenv("PEDACITO_LAN_HOSTS", "192.168.1.77")
    monkeypatch.setattr(discovery, "local_lan_addresses", lambda: [])
    roots, skipped, scanned = discovery._candidate_plan(
        [], [], [11434], lan_consent=False)
    assert roots == ["http://127.0.0.1:11434"]
    assert skipped == [] and scanned == []
    roots2, skipped2, scanned2 = discovery._candidate_plan(
        [], [], [11434], lan_consent=True)
    assert "http://127.0.0.1:11434" in roots2
    assert "http://192.168.1.77:11434" in roots2
    assert skipped2 == []
    assert "http://192.168.1.77:11434" in scanned2


# ------------------------------------------------------------ setup integration


def test_setup_dry_run_includes_recommendation_installation_manual_and_lan(
        monkeypatch, tmp_path):
    hw = _hw(vram_gb=None, vram_source="unknown", ram_gb=16.0,
             disk_free_gb=100.0, runtimes=(), running_servers=())
    monkeypatch.setattr(setup_wizard, "probe_hardware",
                        lambda **k: hw)
    monkeypatch.setattr(setup_wizard, "detect_installed_models", lambda: ())
    lan_url = "http://192.168.1.50:11434"
    res = setup_wizard.run_setup(
        dry_run=True, config_path=tmp_path / "none.toml",
        lan_urls=[lan_url])
    assert res["ok"] is True and res["dry_run"] is True
    rec = res["recommendation"]
    assert rec["model_id"] and rec["runtime"] == "ollama"
    assert rec["download_mb"] > 0 and rec["disk_estimate_mb"] > 0
    assert res["alternatives"]
    assert res["recommendation_plan"]["explanation"]
    assert res["installation"]["steps"] and res["installation"]["commands"]
    assert res["installation"]["download_mb"] > 0
    assert res["manual"]["config_snippet"]
    assert res["lan"]["consent"] is False
    assert discovery.normalize_url(lan_url) in res["lan"]["skipped"]
    assert res["practice"]["skipped"] is True
    assert res["next_action"]


def test_setup_lan_consent_allows_lan_candidates_and_manual_skips_actions(
        monkeypatch, tmp_path):
    hw = _hw(runtimes=("ollama",))
    monkeypatch.setattr(setup_wizard, "probe_hardware",
                        lambda **k: hw)
    monkeypatch.setattr(setup_wizard, "detect_installed_models", lambda: ())
    lan_url = "http://192.168.1.50:11434"
    res = setup_wizard.run_setup(
        dry_run=True, manual=True, config_path=tmp_path / "none.toml",
        lan_urls=[lan_url], lan_consent=True)
    assert res["lan"]["consent"] is True
    assert list(res["lan"]["candidates"])
    assert res["pull"]["skipped"] is True
    assert "manual" in res["pull"]["reason"]
    assert res["serve"]["skipped"] is True
    assert "manual" in res["serve"]["reason"]


def test_setup_offline_includes_onboarding_fields(zero_bundle_factory):
    bundle_dir, hw, monkeypatch = zero_bundle_factory
    cfg = hw.parent / "config.toml"
    res = setup_wizard.run_setup(
        offline=bundle_dir, non_interactive=True, config_path=cfg)
    assert res["ok"] is True and res["network_calls"] == 0
    assert res["recommendation"]["model_id"]
    assert res["alternatives"] is not None
    assert res["manual"]["offline_commands"]
    assert res["practice"]["skipped"] is True


@pytest.fixture
def zero_bundle_factory(tmp_path, monkeypatch):
    from pedacito.bundle import create_bundle
    bundle_dir = tmp_path / "bundle"
    create_bundle(bundle_dir)
    hw = _hw(vram_gb=None, vram_source="unknown")
    monkeypatch.setattr(setup_wizard, "probe_hardware",
                        lambda **k: hw)
    monkeypatch.setattr(setup_wizard, "detect_installed_models", lambda: ())
    return bundle_dir, tmp_path, monkeypatch


def test_setup_timing_breakdown_separates_download_loading_calibration_coding(
        monkeypatch, tmp_path):
    hw = _hw(running_servers=(
        {"label": "Ollama", "runtime": "ollama",
         "base_url": "http://127.0.0.1:11434/v1",
         "models": ["qwen2.5-coder:7b"]},
    ))
    monkeypatch.setattr(setup_wizard, "probe_hardware", lambda **k: hw)
    monkeypatch.setattr(setup_wizard, "detect_installed_models", lambda: ())
    monkeypatch.setattr(setup_wizard, "_write_setup_config",
                        lambda target, **k: (True, "default", ""))
    monkeypatch.setattr(setup_wizard, "_calibrate_and_smoke",
                        lambda **k: ({"ok": True, "skipped": False},
                                     {"ok": True, "skipped": False}))
    monkeypatch.setattr(
        setup_wizard, "run_disposable_practice",
        lambda **k: {
            "ok": True, "skipped": False, "disposable": True,
            "timings": {"coding": 0.25, "test": 0.1, "undo": 0.05},
            "test": {"ran": True, "ok": True},
            "undo": {"ok": True, "pristine_restored": True},
            "next_action": "",
        })
    res = setup_wizard.run_setup(
        non_interactive=True, yes=True, skip_smoke=False,
        runtime="ollama", model="qwen2.5-coder:7b",
        config_path=tmp_path / "config.toml")
    assert res["ok"] is True
    timings = res["timings"]
    for key in ("download", "loading", "calibration", "coding"):
        assert key in timings
    breakdown = res["duration_breakdown"]
    assert set(breakdown) == {"download", "loading", "calibration",
                              "coding", "total"}
    assert breakdown["coding"] == pytest.approx(0.25)
    assert res["practice"] is res["first_edit"]
    assert res["practice"]["ok"] is True


# ------------------------------------------------------------ practice task


def test_disposable_practice_real_edit_test_and_undo():
    res = setup_wizard.run_disposable_practice(
        edit_fn=lambda root: {"reply": _reply_fix_calc()})
    assert res["ok"] is True
    assert res["disposable"] is True
    assert res["method"] == "callback"
    assert res["edit"]["ok"] is True
    assert "calc.py" in res["edit"]["changed_files"]
    assert res["baseline_test"]["ran"] and res["baseline_test"]["ok"] is False
    assert res["test"]["ran"] and res["test"]["ok"] is True
    assert res["undo"]["ok"] is True
    assert res["undo"]["pristine_restored"] is True
    assert res["pristine_restored"] is True
    assert res["verdict"]["ok"] is True
    assert res["timings"]["coding"] >= 0
    assert res["cleaned_up"] is True
    assert not Path(res["workspace"]).exists()


def test_disposable_practice_uses_local_model_one_shot(monkeypatch):
    calls = []

    def fake_one_shot(client, messages, **kwargs):
        calls.append(messages)
        return _reply_fix_calc()

    monkeypatch.setattr(setup_wizard, "one_shot_completion", fake_one_shot)
    monkeypatch.setattr(setup_wizard, "LLMClient", lambda cfg: object())
    res = setup_wizard.run_disposable_practice(
        base_url="http://127.0.0.1:11434/v1",
        model="qwen2.5-coder:7b", runtime="ollama")
    assert res["ok"] is True
    assert res["method"] == "local_model_edit"
    assert calls and "calc.py" in calls[0][1]["content"]
    assert res["pristine_restored"] is True


def test_disposable_practice_refuses_hosted_inference():
    res = setup_wizard.run_disposable_practice(
        base_url="https://api.openai.com/v1", model="gpt-x")
    assert res["ok"] is False
    assert "hosted" in res["error"].lower()
    assert res["next_action"]


def test_disposable_practice_blocked_without_model_gives_next_action():
    res = setup_wizard.run_disposable_practice()
    assert res["ok"] is False
    assert res["error"]
    assert "local model" in res["next_action"].lower()


def test_disposable_practice_no_edit_reply_fails_with_next_action():
    res = setup_wizard.run_disposable_practice(
        edit_fn=lambda root: {"reply": "I cannot edit files."})
    assert res["ok"] is False
    assert res["error"]
    assert res["cleaned_up"] is True
    assert "edit" in res["next_action"].lower() or "model" in res["next_action"].lower()


# ------------------------------------------------------------ doctor integration


def _scan_no_servers(skipped_lan=()):
    return {
        "version": discovery.SCAN_VERSION,
        "servers": [],
        "candidates": [],
        "unreachable": [],
        "no_answer": [],
        "lan": {"consent": False, "scanned": [],
                "skipped": list(skipped_lan), "hosts": []},
    }


def test_doctor_reports_one_recommendation_install_and_lan_consent():
    hw = {
        "os_name": "linux", "arch": "x86_64", "ram_gb": 16.0,
        "vram_gb": 8.0, "vram_source": "nvidia-smi", "disk_free_gb": 100.0,
        "runtimes": [], "running_servers": [],
    }
    lan_url = "http://192.168.1.50:11434"
    scan = _scan_no_servers([discovery.normalize_url(lan_url)])
    report = doctor.run_checks(
        bodies={}, cards={}, scan=scan, hardware=hw, now=FROZEN)
    by_id = {f["id"]: f for f in report["findings"]}
    assert "setup_recommendation" in report["checks"]
    assert "setup:no-server" in by_id
    assert "setup:lan-consent" in by_id
    no_server = by_id["setup:no-server"]
    ev = no_server["evidence"]
    assert ev["recommended"]["model_id"]
    assert ev["alternatives"]
    assert ev["installation"]["steps"] and ev["installation"]["download_mb"] > 0
    assert ev["installation"]["disk_mb"] > 0
    assert ev["manual"]["config_snippet"]
    assert ev["offline"]["commands"]
    assert "LAN" in by_id["setup:lan-consent"]["action"]
    advice = report["advice"]
    assert advice["recommendation"]["model_id"] == ev["recommended"]["model_id"]
    assert advice["blocked"] is True
    assert report["next_action"]
    assert doctor.report_json(report) == doctor.report_json(
        doctor.run_checks(bodies={}, cards={}, scan=scan, hardware=hw,
                          now=FROZEN))


def test_doctor_healthy_scan_keeps_no_warning_for_setup():
    scan = {
        "version": discovery.SCAN_VERSION,
        "servers": [("Ollama", "http://127.0.0.1:11434/v1",
                     ["qwen2.5-coder:7b"])],
        "candidates": [],
        "unreachable": [],
        "no_answer": [],
        "lan": {"consent": False, "scanned": [],
                "skipped": ["http://192.168.1.50:11434"], "hosts": []},
    }
    report = doctor.run_checks(bodies={}, cards={}, scan=scan, now=FROZEN)
    assert [f["id"] for f in report["findings"]] == ["setup:lan-consent"]
    assert report["summary"]["healthy"] is True


def test_doctor_flags_disk_and_failed_practice_with_next_action():
    hw = {
        "os_name": "linux", "arch": "x86_64", "ram_gb": 16.0,
        "vram_gb": 8.0, "vram_source": "nvidia-smi", "disk_free_gb": 1.0,
        "runtimes": ["ollama"], "running_servers": [],
    }
    practice = {
        "ok": False, "skipped": False,
        "error": "model returned no edit",
        "next_action": "Run `pdc calibrate` and re-run `pdc setup`.",
    }
    report = doctor.run_checks(
        bodies={"p": {"model": "qwen2.5-coder:7b",
                      "base_url": "http://127.0.0.1:11434/v1"}},
        cards={}, scan=None, hardware=hw, now=FROZEN, practice=practice)
    ids = {f["id"] for f in report["findings"]}
    assert "setup:disk" in ids
    assert "setup:practice" in ids
    assert "Run `pdc calibrate`" in report["next_action"]


# ------------------------------------------------------------ report text


def test_format_setup_report_renders_onboarding_sections():
    plan = setup_wizard.recommend_configuration(_hw())
    guide = setup_wizard.installation_guidance(
        "linux", rec=plan["recommended"], disk_free_gb=100.0)
    text = setup_wizard.format_setup_report({
        "ok": True,
        "recommendation": plan["recommended"],
        "alternatives": plan["alternatives"],
        "installation": guide,
        "lan": {"consent": False, "skipped": ["http://192.168.1.50:11434"]},
        "manual": {"config_snippet": "[profiles.default]"},
        "practice": {"ok": True, "skipped": False,
                     "timings": {"coding": 1.0, "test": 0.2, "undo": 0.1}},
        "next_action": "Run `pdc config --check`.",
    })
    assert "Recommended:" in text
    assert "Alternatives:" in text
    assert "Installation path" in text
    assert "explicit LAN consent" in text
    assert "Disposable practice edit/test/undo: passed" in text
    assert "Next:" in text
