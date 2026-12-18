"""Desktop integration across memory, recovery, dispatch and model setup."""
# ruff: noqa: F811
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from pedacito import config, discovery, memory
from pedacito.gui import core, jobs, server
from test_gui import gui  # noqa: F401
from test_wp9314_revision_evidence_and_root_task_undo import _setup_two_root_task_runs


def test_memory_selection_and_redaction(gui, monkeypatch):
    monkeypatch.setattr(core.STATE, "root", gui.tmp)
    monkeypatch.setattr(memory, "global_file", lambda: gui.tmp / "global.md")
    url = "/api/memory"
    gui.post(url, {"action": "add", "text": "Global only", "scope": "global"})
    gui.post(url, {"action": "add", "text": "Run tests nightly"})
    _, data = gui.post(url, {"action": "add", "text": "Run tests"})
    row = next(r for r in data["records"] if r["text"] == "Run tests")
    target = dict(id=row["id"], scope="project", original=row["text"])
    assert gui.post(url, dict(target, action="edit", text="Run unit tests"))[1]["ok"]
    assert gui.post(url, dict(target, action="forget_record"))[0] == 409
    result = gui.post(url, {"action": "export"})[1]
    assert "Run unit tests" in result["markdown"] and "Global only" not in result["markdown"]
    assert "records" not in result
    target["original"] = "Run unit tests"
    data = gui.post(url, dict(target, action="forget_record"))[1]
    assert data["forgot"] == 1
    assert {r["text"] for r in data["records"]} == {"Run tests nightly", "Global only"}


def test_gui_selective_preview_refuses_overlap_even_with_force(gui, monkeypatch):
    root = gui.tmp / "repo"
    _setup_two_root_task_runs(root)
    monkeypatch.setattr(core.STATE, "root", root)
    body = dict(selective=True, root=str(root), root_task_id="root-task-1")
    status, preview = gui.post("/api/undo", body)
    assert status == 200 and "a.py" in preview["would_change"]
    assert (root / "a.py").read_text(encoding="utf-8") == "a = 2\n"
    (root / "a.py").write_text("outside\n", encoding="utf-8")
    status, conflict = gui.post("/api/undo", dict(body, apply=True, force=True))
    assert status == 409 and conflict["code"] == "overlap_conflict"
    assert "a.py" in conflict["conflict_paths"] and conflict["hint"]
    assert (root / "a.py").read_text(encoding="utf-8") == "outside\n"


def _local_config():
    cfg = config.Config()
    cfg.base_url = "http://127.0.0.1:9821/v1"
    cfg.model = "Qwen3-9B"
    cfg.active_profile = "small"
    cfg.allow_subagents = True
    cfg.profiles = {"small": {"model": cfg.model, "base_url": cfg.base_url},
                    "large": {"model": "Qwen3-27B", "base_url": cfg.base_url,
                              "chat_template": "{{ broken", "vram_gb": 2,
                              "model_size_bytes": 10 * 1024**3}}
    return cfg


def test_schedule_preflight_and_run_validation(gui, monkeypatch):
    cfg = _local_config()
    monkeypatch.setattr(core.STATE, "cfg", cfg)
    body = {"parent_ref": "small", "workers": [
        {"profile": name, "role": "explore", "brief": name}
        for name in cfg.profiles]}
    _, pf = gui.post("/api/delegation/preflight", body)
    assert pf["default_policy"]["mode"] == "baseline"
    assert pf["schedule"]["mode"] == "sequential_reuse"
    launch = {"delegation_plan_id": pf["plan_id"], "local_schedule_mode": "parallel_dispatch"}
    assert server._prepare_delegation_run_opts(launch, "task")[0][0] == 409
    launch["local_schedule_mode"] = "sequential_reuse"
    err, opts = server._prepare_delegation_run_opts(launch, "task")
    assert not err and opts["_local_schedule_mode"] == "sequential_reuse"
    assert not hasattr(cfg, "_local_schedule_mode")


def test_model_recovery_and_opt_in(gui, monkeypatch):
    cfg = _local_config()
    gui.cfg_path.parent.mkdir(exist_ok=True)
    gui.cfg_path.write_text(f'''default_profile = "small"
vram_gb = 2
[profiles.small]
base_url = "{cfg.base_url}"
model = "Qwen3-9B"
[profiles.large]
base_url = "{cfg.base_url}"
model = "Qwen3-27B"
chat_template = "{{{{ broken"
model_size_bytes = {10 * 1024**3}
''', encoding="utf-8")
    calls = []
    monkeypatch.setattr(discovery, "scan_servers", lambda **kw: calls.append("scan") or
                        {"servers": [], "unreachable": [cfg.base_url]})
    monkeypatch.setattr(jobs, "LLMClient", lambda cfg: SimpleNamespace(
        chat=lambda *args: calls.append("trial") or "no code"))
    url = "/api/models/diagnostics"
    report = gui.post(url, {"action": "report"})[1]
    assert report["report"]["profiles"][0]["compatibility"]["digest"]
    trial = {"action": "trial", "profile": "small"}
    assert gui.post(url, trial)[0] == 400
    assert calls == []
    report = gui.post(url, {"action": "scan"})[1]
    findings = {f["check"]: f["action"] for f in report["doctor"]["findings"]}
    assert {"chat_templates", "vram_fit", "server_reachability"} <= findings.keys()
    assert calls == ["scan"]
    assert not gui.post(url, dict(trial, consent=True))[1]["trial"]["ok"]
    assert calls == ["scan", "trial"]
    gui.cfg_path.write_text(
        gui.cfg_path.read_text(encoding="utf-8").replace(
            "{{ broken", "{{ messages }}").replace("vram_gb = 2", "vram_gb = 24"),
        encoding="utf-8")
    monkeypatch.setattr(discovery, "scan_servers", lambda **kw: {"servers": []})
    after = gui.post(url, {"action": "scan"})[1]
    assert not any(f["check"] in {"chat_templates", "vram_fit", "server_reachability"}
                   for f in after["doctor"]["findings"])


def test_profile_preview_and_add_only_import(gui):
    url = "/api/models/diagnostics"
    body = {"action": "import", "payload": {"profiles": {"portable": {
        "model": "tiny", "api_key": "never-copy", "allow_shell": True,
        "base_url": "http://localhost:8000/v1"}}}}
    before = gui.cfg_path.read_bytes() if gui.cfg_path.exists() else None
    preview = gui.post(url, body)[1]["preview"]
    assert "never-copy" not in json.dumps(preview) and preview["stripped"]
    assert (gui.cfg_path.read_bytes() if gui.cfg_path.exists() else None) == before
    assert gui.post(url, dict(body, apply=True))[1]["preview"]["added"] == ["portable"]
    assert "never-copy" not in gui.cfg_path.read_text(encoding="utf-8")
    assert gui.post(url, dict(body, apply=True))[1]["preview"]["skipped"] == ["portable"]
    assert gui.post(url, {"action": "export"})[1]["portable"]["profiles"]["portable"]["model"] == "tiny"


def test_diagnostics_keyboard_and_contrast(gui):
    pw = pytest.importorskip("playwright.sync_api")
    gui.post("/api/settings/setup", {"base_url": "http://127.0.0.1:1/v1",
                                     "model": "tiny", "vram_gb": "8"})
    with pw.sync_playwright() as p:
        if not Path(p.chromium.executable_path).exists():
            pytest.skip("Chromium unavailable")
        browser = p.chromium.launch()
        page = browser.new_page(forced_colors="active")
        page.set_default_timeout(8000)
        page.goto(f"http://127.0.0.1:{gui.port}/")
        page.wait_for_function("() => window.PDC?.i18n?.en?.['gui.tools.diagnostics']")
        page.locator("#projMenuBtn").press("Enter")
        page.get_by_text("Model setup and diagnostics", exact=True).first.press("Enter")
        page.get_by_role("button", name="Download diagnostics").wait_for()
        assert page.locator(".modal [role=status]").first.inner_text()
        page.keyboard.press("Escape")
        page.locator(".overlay").wait_for(state="detached")
        page.evaluate("() => PDC.setLang('es', false)")
        page.locator("#projMenuBtn").press("Enter")
        page.get_by_text("Configuración y diagnóstico de modelos", exact=True).first.press("Enter")
        page.get_by_role("button", name="Descargar diagnóstico").wait_for()
        page.keyboard.press("Escape")
        page.locator(".overlay").wait_for(state="detached")
        browser.close()
