"""Shared isolated fixtures for WP-9621 visual workstream tests."""
from __future__ import annotations

import io
import json
from pathlib import Path

from pedacito import billing
from pedacito import session_cutover as sc
from pedacito.config.loader import load as load_config
from pedacito.session_store import SessionStore
from pedacito.tui import TuiSession

CONFIG_TOML = '''
tier = "hosted"

[profiles.astra]
base_url = "http://127.0.0.1:9/v1"
provider = "openai"
model = "astra-model"
api_key = "sk-astra-loopback-000000000000"
price_input_per_mtok = 1.0
price_output_per_mtok = 0.0
context_tokens = 400000

[profiles.neon]
base_url = "http://127.0.0.1:9/v1"
provider = "openai"
model = "neon-model"
api_key = "sk-neon-loopback-000000000000"
price_input_per_mtok = 2.0
price_output_per_mtok = 1.0
context_tokens = 400000

[profiles.flash]
base_url = "http://127.0.0.1:9/v1"
provider = "openai"
model = "flash-model"
api_key = "sk-flash-loopback-000000000000"
price_input_per_mtok = 0.5
price_output_per_mtok = 1.25
context_tokens = 400000
'''

POLICY = {
    "schema": sc.POLICY_SCHEMA, "revision": 0, "enabled": True,
    "initial_route": "astra",
    "rules": [
        {"id": "ctx", "metric": "next_input_tokens", "operator": "gte",
         "threshold": 270000, "destination": "neon"},
        {"id": "spend", "metric": "settled_micro_usd", "operator": "gte",
         "threshold": 10000000, "mode": "settled", "destination": "flash"},
    ],
}


def project(tmp_path: Path, *, ledger: bool = True) -> Path:
    root = tmp_path / "proj"
    root.mkdir()
    (root / ".pedacito.toml").write_text(CONFIG_TOML, encoding="utf-8")
    if ledger:
        billing.create_task_ledger(
            "task_visual", workspace_root=root, project_id="proj_visual")
    return root


def cfg_for(root: Path):
    cfg = load_config(
        root=root, explicit=root / ".pedacito.toml", profile="astra",
        require_hardware=False, warn_budgets=False)
    cfg.check_for_updates = False
    cfg.log_sessions = False
    cfg.log_events = False
    cfg.circuit_breaker = False
    return cfg


def policy_json(policy: dict | None = None) -> str:
    return json.dumps(policy or POLICY, separators=(",", ":"))


def stored_session(root: Path, title: str = "visual", mode: str = "tui") -> str:
    with SessionStore(root) as store:
        return store.create_session(title=title, mode=mode).session_id


def tui_session(root: Path, cfg, sid: str, *, width: int = 48,
                screen_reader: bool = False, lang: str = "en") -> TuiSession:
    session = TuiSession(
        root, cfg, headless=True, stdin=io.StringIO(""), stdout=io.StringIO(),
        width=width, height=30, lang=lang, screen_reader=screen_reader)
    session._store_sid = sid
    return session


def transcript(session: TuiSession) -> str:
    """Transcript text normalized across intentional narrow-width wrapping."""
    return " ".join("\n".join(
        text for _kind, text in session.transcript).split())


def forbid_model(monkeypatch) -> None:
    def boom(*args, **kwargs):
        raise AssertionError("visual cutover path constructed or called a model")

    from pedacito import llm
    from pedacito.gui import jobs
    monkeypatch.setattr(llm, "LLMClient", boom)
    monkeypatch.setattr(jobs, "LLMClient", boom)
    monkeypatch.setattr(TuiSession, "_ensure_client", boom)
    monkeypatch.setattr(TuiSession, "_ensure_backend", boom)


def billing_bytes(root: Path) -> dict[str, bytes]:
    from pedacito import instance_paths
    directory = instance_paths.project_state_dir(root) / "billing"
    return {path.name: path.read_bytes() for path in directory.glob("*.json")}
