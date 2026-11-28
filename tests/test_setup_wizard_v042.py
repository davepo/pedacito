"""WP-4203B: guided setup wizard (`pdc setup`) and consent-gated
`pdc models pull` / `pdc models serve`.

Covers the exact interface contracts:

* ``HardwareProbe`` and ``ModelRecommendation`` frozen dataclasses.
* ``probe_hardware`` reusing ``profiler.snapshot`` / ``shutil.which`` /
  ``discovery.discover_servers``, with unknown VRAM reported as ``None``
  (never ``0``) and a conservative RAM-based fallback.
* ``recommend_models`` offline deterministic tiny/small/medium table.
* ``run_setup`` dry-run and consent-gated non-interactive refusal.
* ``servers.pull_model`` / ``servers.serve_model`` consent gating, argv-only
  subprocesses with ``shell=False``, and validation.
* CLI dispatch for ``setup``, ``models pull`` and ``models serve``.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import cli, servers, setup_wizard  # noqa: E402
from pedacito.setup_wizard import (  # noqa: E402
    HardwareProbe,
    ModelRecommendation,
    probe_hardware,
    recommend_models,
    run_setup,
)


# --- helpers -----------------------------------------------------------------


def _snap(*, platform: str = "linux", ram: float = 16.0, vram=None,
          vram_src: str = "nvidia-smi") -> dict:
    snap = {
        "platform": platform,
        "ram_total_gb": ram,
        "sources": {},
    }
    if vram:
        snap["vram_total_gb"] = float(vram)
        snap["sources"] = {"vram_total_gb": vram_src}
    else:
        snap["vram_total_gb"] = 0.0
    return snap


def _isolate_probe(monkeypatch, *, ram: float = 16.0, vram=None,
                   runtimes=(), discovered=()):
    """Point the probe at deterministic hardware/runtime/server facts."""
    from pedacito import discovery, profiler
    monkeypatch.setattr(profiler, "snapshot",
                        lambda *a, **k: _snap(ram=ram, vram=vram))
    monkeypatch.setattr(discovery, "discover_servers",
                        lambda *a, **k: list(discovered))

    def fake_which(name):
        for binary, rt_name in (("ollama", "ollama"),
                                ("llama-server", "llama.cpp"),
                                ("lemonade-server", "lemonade"),
                                ("lms", "lmstudio")):
            if name == binary and rt_name in runtimes:
                return f"/usr/bin/{binary}"
        return None

    import shutil as _shutil
    monkeypatch.setattr(_shutil, "which", fake_which)


def _hw(*, ram: float = 16.0, vram=None, vram_source: str = "unknown",
        runtimes=("ollama",), running_servers=()) -> HardwareProbe:
    return HardwareProbe("linux", "x86_64", ram, vram, vram_source, 200.0,
                         tuple(runtimes), tuple(running_servers))


# --- dataclass contracts -----------------------------------------------------


def test_hardware_probe_dataclass_is_frozen_with_contract_fields():
    fields = list(HardwareProbe.__dataclass_fields__)
    assert fields == ["os_name", "arch", "ram_gb", "vram_gb", "vram_source",
                      "disk_free_gb", "runtimes", "running_servers"]
    hw = HardwareProbe("linux", "x86_64", 16.0, None, "unknown", 100.0, (), ())
    with pytest.raises(Exception):
        hw.ram_gb = 32.0  # type: ignore[misc]  # frozen


def test_model_recommendation_dataclass_is_frozen_with_contract_fields():
    fields = list(ModelRecommendation.__dataclass_fields__)
    assert fields == ["tier", "model_id", "runtime", "quant", "context_tokens",
                      "license", "expected_tok_s", "min_vram_gb", "min_ram_gb",
                      "reason"]
    rec = ModelRecommendation("tiny", "m", "ollama", "Q4_K_M", 8192,
                              "Apache-2.0", "10 tok/s", 2.5, 4.0, "reason")
    with pytest.raises(Exception):
        rec.tier = "small"  # type: ignore[misc]  # frozen


# --- probe_hardware ----------------------------------------------------------


def test_probe_hardware_reports_unknown_vram_never_zero(monkeypatch):
    _isolate_probe(monkeypatch, vram=None, runtimes=())
    hw = probe_hardware(discover=True)
    assert hw.vram_gb is None
    assert hw.vram_source == "unknown"
    assert hw.ram_gb == 16.0
    assert hw.runtimes == ()


def test_probe_hardware_keeps_known_vram_and_source(monkeypatch):
    _isolate_probe(monkeypatch, vram=8.0, runtimes=("ollama", "llama.cpp"))
    hw = probe_hardware(discover=True)
    assert hw.vram_gb == 8.0
    assert hw.vram_source == "nvidia-smi"
    assert "ollama" in hw.runtimes and "llama.cpp" in hw.runtimes


def test_probe_hardware_maps_running_servers_to_runtime(monkeypatch):
    _isolate_probe(
        monkeypatch, vram=8.0, runtimes=("ollama",),
        discovered=[("LM Studio", "http://127.0.0.1:1234/v1", ["model-a"])],
    )
    hw = probe_hardware(discover=True)
    assert hw.running_servers == (
        {"label": "LM Studio", "runtime": "lmstudio",
         "base_url": "http://127.0.0.1:1234/v1", "models": ["model-a"]},
    )


def test_probe_hardware_discover_false_skips_servers(monkeypatch):
    _isolate_probe(monkeypatch, vram=None, runtimes=(), discovered=())
    hw = probe_hardware(discover=False)
    assert hw.running_servers == ()


# --- recommend_models --------------------------------------------------------


def test_recommend_models_filters_by_known_vram():
    recs = recommend_models(_hw(vram=6.0, vram_source="nvidia-smi"))
    assert [r.tier for r in recs] == ["tiny", "small"]  # medium needs 10 GB


def test_recommend_models_unknown_vram_falls_back_to_ram():
    recs = recommend_models(_hw(vram=None, ram=16.0))
    assert [r.tier for r in recs] == ["tiny", "small"]  # medium needs 24 GB


def test_recommend_models_unknown_vram_low_ram_tiny_only():
    recs = recommend_models(_hw(vram=None, ram=8.0))
    assert [r.tier for r in recs] == ["tiny"]


def test_recommend_models_always_returns_at_least_tiny():
    recs = recommend_models(_hw(vram=1.0, ram=2.0))
    assert [r.tier for r in recs] == ["tiny"]
    assert recs[0].tier == "tiny"


def test_recommend_models_is_deterministic_and_offline():
    hw = _hw(vram=8.0, vram_source="nvidia-smi")
    a = recommend_models(hw)
    b = recommend_models(hw)
    assert a == b
    assert all(r.min_vram_gb >= 0 and r.min_ram_gb >= 0 for r in a)
    assert all(isinstance(r.context_tokens, int) for r in a)
    assert all(r.license and r.expected_tok_s for r in a)


def test_recommend_models_honours_explicit_runtime():
    recs = recommend_models(_hw(vram=8.0), runtime="llama.cpp")
    assert recs and all(r.runtime == "llama.cpp" for r in recs)
    assert all("Qwen" in r.model_id for r in recs)


# --- servers.pull_model / serve_model consent gate ----------------------------


def test_pull_model_dry_run_prints_argv_list_without_executing():
    res = servers.pull_model("qwen2.5-coder:7b", runtime="ollama", dry_run=True)
    assert res["ok"] is True and res["dry_run"] is True
    assert isinstance(res["argv"], list)
    assert res["argv"] == ["ollama", "pull", "qwen2.5-coder:7b"]
    assert res["endpoint"].endswith("/api/pull")
    assert res["confirmed"] is False


def test_pull_model_refuses_without_consent_non_interactive():
    res = servers.pull_model("qwen2.5-coder:7b", runtime="ollama",
                             interactive=False)
    assert res["ok"] is False and res["refused"] is True
    assert res["confirmed"] is False


def test_pull_model_decline_via_confirm_fn_is_refused():
    res = servers.pull_model("qwen2.5-coder:7b", runtime="ollama",
                             confirm_fn=lambda prompt: "n")
    assert res["ok"] is False and res["refused"] is True


def test_pull_model_uses_argv_only_and_shell_false(monkeypatch):
    captured = {}

    class _Done:
        returncode = 0
        stdout = "done"
        stderr = ""

    def fake_run(argv, **kwargs):
        captured["argv"] = argv
        captured["kwargs"] = kwargs
        return _Done()

    monkeypatch.setattr(servers, "_exe_available", lambda cmd0: True)
    monkeypatch.setattr(servers.subprocess, "run", fake_run)
    res = servers.pull_model("qwen2.5-coder:7b", runtime="ollama", yes=True,
                             interactive=False)
    assert res["ok"] is True
    assert captured["kwargs"]["shell"] is False
    assert isinstance(captured["argv"], list)
    assert captured["argv"] == ["ollama", "pull", "qwen2.5-coder:7b"]


def test_pull_model_rejects_invalid_model_identifiers():
    for bad in ("", "  ", "-leading-dash", "has\nnewline", "bad\x07ctl"):
        res = servers.pull_model(bad, runtime="ollama", yes=True)
        assert res["ok"] is False
        assert res["error"]


def test_pull_model_rejects_unsupported_runtime():
    res = servers.pull_model("m", runtime="lmstudio", yes=True)
    assert res["ok"] is False
    assert "runtime" in res["error"].lower() or "Unsupported" in res["error"]


def test_serve_model_dry_run_prints_argv_and_endpoint():
    res = servers.serve_model("qwen2.5-coder:7b", runtime="ollama",
                              port=11434, dry_run=True)
    assert res["ok"] is True and res["dry_run"] is True
    assert isinstance(res["argv"], list)
    assert res["argv"] == ["ollama", "serve"]
    assert res["endpoint"] == "http://127.0.0.1:11434/v1"
    assert res["port"] == 11434


def test_serve_model_refuses_without_consent_non_interactive():
    res = servers.serve_model("qwen2.5-coder:7b", runtime="ollama",
                              interactive=False)
    assert res["ok"] is False and res["refused"] is True


def test_serve_model_rejects_bad_port():
    res = servers.serve_model("qwen2.5-coder:7b", runtime="ollama", port=0,
                              yes=True)
    assert res["ok"] is False and res["error"]


def test_serve_model_uses_processes_start_argv_only(monkeypatch, tmp_path):
    captured = {}
    monkeypatch.setattr(servers, "_exe_available", lambda cmd0: True)
    monkeypatch.setattr(servers, "_probe_server",
                        lambda *a, **k: {"online": False})

    def fake_start(root, command, **kwargs):
        captured["command"] = command
        captured["kwargs"] = kwargs
        return {"name": "model-ollama", "command": " ".join(command),
                "pid": 4242, "cwd": str(root),
                "log": str(Path(root) / "model-ollama.log"),
                "status": "running"}

    from pedacito import processes
    monkeypatch.setattr(processes, "start", fake_start)
    res = servers.serve_model("qwen2.5-coder:7b", runtime="ollama",
                              port=11434, yes=True, interactive=False,
                              root=tmp_path)
    assert res["ok"] is True
    assert res["method"] == "processes.start"
    assert isinstance(captured["command"], list)
    assert captured["command"] == ["ollama", "serve"]
    # argv-only: `processes.start` receives a list, never a shell string.
    assert "shell" not in captured["kwargs"]


def test_pull_serve_plans_cover_all_runtimes():
    p = servers._pull_plan("repo/model", "ollama")
    assert isinstance(p[0], list) and p[0][1] == "pull"
    p = servers._pull_plan("repo/model", "lemonade")
    assert isinstance(p[0], list)
    p = servers._pull_plan("org/repo", "llama.cpp")
    assert isinstance(p[0], list)

    s = servers._serve_plan("repo/model", "ollama", 11434)
    assert s[1] == "http://127.0.0.1:11434/v1"
    s = servers._serve_plan("repo/model", "lemonade", 8000)
    assert "--port" in s[0] and "8000" in s[0]
    s = servers._serve_plan("org/repo", "llama.cpp", 8080)
    assert "-hf" in s[0]  # remote repo -> HuggingFace flag


# --- run_setup ---------------------------------------------------------------


def test_run_setup_dry_run_probes_and_previews(monkeypatch):
    _isolate_probe(monkeypatch, ram=32.0, vram=None, runtimes=("ollama",))
    res = run_setup(dry_run=True)
    assert res["ok"] is True and res["dry_run"] is True
    assert res["hardware"]["vram_gb"] is None
    assert res["recommendations"]
    assert res["config"]["written"] is False
    assert "argv" in res["pull"] or res["pull"].get("skipped")


def test_run_setup_non_interactive_without_yes_is_refused(monkeypatch):
    _isolate_probe(monkeypatch, ram=32.0, vram=None, runtimes=("ollama",))
    res = run_setup(non_interactive=True)
    assert res["ok"] is False and res["refused"] is True


def test_run_setup_non_interactive_yes_runs_side_effects(monkeypatch):
    _isolate_probe(monkeypatch, ram=32.0, vram=None, runtimes=("ollama",))
    pulled = []
    served = []

    def fake_pull(model, **kwargs):
        pulled.append(model)
        return {"ok": True, "skipped": False, "model": model}

    def fake_serve(model, **kwargs):
        served.append(model)
        return {"ok": True, "skipped": False, "model": model}

    monkeypatch.setattr(servers, "pull_model", fake_pull)
    monkeypatch.setattr(servers, "serve_model", fake_serve)
    monkeypatch.setattr(setup_wizard, "_write_setup_config",
                        lambda target, **k: (True, "default", ""))
    monkeypatch.setattr(setup_wizard, "_calibrate_and_smoke",
                        lambda **k: ({"ok": True, "skipped": True},
                                     {"ok": True, "skipped": True}))
    res = run_setup(non_interactive=True, yes=True, skip_smoke=True)
    assert res["ok"] is True
    assert res["config"]["written"] is True
    assert res["config"]["profile"] == "default"
    assert pulled and served


def test_run_setup_rejects_unsupported_runtime(monkeypatch):
    _isolate_probe(monkeypatch, vram=None)
    res = run_setup(runtime="bogus")
    assert res["ok"] is False
    assert "Unsupported runtime" in res["error"]


# --- CLI dispatch ------------------------------------------------------------


def test_cli_models_pull_missing_model_exits_2(capsys):
    assert cli.main(["models", "pull"]) == 2
    captured = capsys.readouterr()
    assert captured.err or captured.out


def test_cli_models_serve_missing_model_exits_2(capsys):
    assert cli.main(["models", "serve"]) == 2
    captured = capsys.readouterr()
    assert captured.err or captured.out


def test_cli_models_pull_dry_run_json(monkeypatch, capsys):
    monkeypatch.setattr(cli, "USER_CONFIG",
                        Path(str(cli.USER_CONFIG)).parent / "no-config.toml")
    import shutil as _shutil
    monkeypatch.setattr(_shutil, "which", lambda name: None)
    rc = cli.main(["models", "pull", "qwen2.5-coder:7b",
                   "--runtime", "ollama", "--dry-run", "--json"])
    out = capsys.readouterr().out
    data = json.loads(out)
    assert rc == 0
    assert data["dry_run"] is True
    assert data["argv"] == ["ollama", "pull", "qwen2.5-coder:7b"]


def test_cli_setup_dry_run_json(monkeypatch, capsys):
    monkeypatch.setattr(cli, "USER_CONFIG",
                        Path(str(cli.USER_CONFIG)).parent / "no-config.toml")
    _isolate_probe(monkeypatch, ram=32.0, vram=None, runtimes=("ollama",))
    rc = cli.main(["setup", "--dry-run", "--json"])
    out = capsys.readouterr().out
    data = json.loads(out)
    assert rc == 0
    assert data["dry_run"] is True
    assert data["hardware"]["vram_gb"] is None


def test_cli_setup_non_interactive_without_yes_exits_2(monkeypatch, capsys):
    monkeypatch.setattr(cli, "USER_CONFIG",
                        Path(str(cli.USER_CONFIG)).parent / "no-config.toml")
    _isolate_probe(monkeypatch, ram=32.0, vram=None, runtimes=("ollama",))
    rc = cli.main(["setup", "--non-interactive", "--json"])
    out = capsys.readouterr().out
    data = json.loads(out)
    assert rc == 2
    assert data["ok"] is False and data["refused"] is True
