"""R05 regression: chain confirmation gating + stable policy ledger identity.

Two C10 R05 findings are covered in one focused end-to-end CLI test:

* ``cutover edit`` / ``cutover disable`` must require explicit confirmation
  (``--yes`` or TTY prompt), returning exit 4 and changing nothing in both
  plain and ``--json`` modes without it.
* The cutover chain must keep a stable policy identity independent of the
  newest billing-ledger mtime: a newer scheduler/failed-ask ledger must not
  orphan a saved policy (rev 0 / no-chain), and a pre-existing chain ledger
  without the durable project reference must still be adopted with its
  revision preserved (no ambiguous guessing when several policy ledgers
  exist).

Loopback/isolated fixture only; no model calls or network.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

from pedacito import billing
from pedacito import instance_paths
from pedacito import session_cutover as sc

_CONFIG_TOML = '''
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
'''

_POLICY = {
    "schema": sc.POLICY_SCHEMA, "revision": 0, "enabled": True,
    "initial_route": "astra",
    "rules": [
        {"id": "ctx", "metric": "next_input_tokens", "operator": "gte",
         "threshold": 270000, "destination": "neon"},
    ],
}


def _run(root: Path, *extra: str) -> int:
    from pedacito.cli import dispatch
    return dispatch.main(["cutover", *extra, "--profile", "astra",
                          "--root", str(root)])


def test_r05_chain_confirmation_and_stable_policy_identity(tmp_path, capsys):
    root = tmp_path / "proj"
    root.mkdir()
    (root / ".pedacito.toml").write_text(_CONFIG_TOML, encoding="utf-8")
    policy_json = json.dumps(_POLICY)

    rc = _run(root, "save", "--policy", policy_json, "--json", "--yes")
    assert rc == 0
    saved = json.loads(capsys.readouterr().out)
    assert saved["policy_revision"] == 1

    # A scheduler / failed-ask ledger lands later with a newer mtime.
    stray = billing.create_task_ledger(
        "task_failed_ask_scheduler", workspace_root=root, project_id="proj")
    future = time.time() + 120
    os.utime(stray.ledger_path, (future, future))

    # Chain visibility is independent of the newest billing-ledger mtime.
    rc = _run(root, "status", "--json")
    assert rc == 0
    status = json.loads(capsys.readouterr().out)
    assert status["policy_enabled"] is True
    assert status["policy_revision"] == 1
    assert status["active_route"] == "astra"

    # Legacy migration: an existing chain without the project ref is adopted
    # from the unique policy-bearing ledger, preserving its revision even
    # with a newer unrelated ledger present.
    ref = instance_paths.project_state_dir(root) / "cutover_ref.json"
    if ref.exists():
        ref.unlink()
    rc = _run(root, "status", "--json")
    assert rc == 0
    status = json.loads(capsys.readouterr().out)
    assert status["policy_enabled"] is True
    assert status["policy_revision"] == 1

    # edit without --yes: plain mode gates (exit 4), nothing mutated.
    rc = _run(root, "edit", "--policy", policy_json,
              "--expected-revision", "1", "--stage", "1")
    assert rc == 4
    plain = capsys.readouterr().out
    assert "--yes" in plain
    rc = _run(root, "status", "--json")
    assert rc == 0
    status = json.loads(capsys.readouterr().out)
    assert status["policy_revision"] == 1
    assert status["stage"] == 0

    # edit without --yes: JSON mode gates (exit 4), nothing mutated.
    rc = _run(root, "edit", "--policy", policy_json, "--json",
              "--expected-revision", "1", "--stage", "1")
    assert rc == 4
    pending = json.loads(capsys.readouterr().out)
    assert pending["needs_confirmation"] is True
    assert pending["state_changed"] is False
    rc = _run(root, "status", "--json")
    assert rc == 0
    status = json.loads(capsys.readouterr().out)
    assert status["policy_revision"] == 1
    assert status["stage"] == 0

    # edit with --yes applies and re-binds the stable project reference.
    rc = _run(root, "edit", "--policy", policy_json, "--json",
              "--expected-revision", "1", "--stage", "1", "--yes")
    assert rc == 0
    edited = json.loads(capsys.readouterr().out)
    assert edited["policy_revision"] == 2
    assert edited["stage"] == 1
    assert edited["active_route"] == "neon"

    # Another later ledger must not orphan the edited chain.
    stray2 = billing.create_task_ledger(
        "task_failed_ask_scheduler2", workspace_root=root, project_id="proj")
    os.utime(stray2.ledger_path, (future + 120, future + 120))
    rc = _run(root, "status", "--json")
    assert rc == 0
    status = json.loads(capsys.readouterr().out)
    assert status["policy_revision"] == 2
    assert status["active_route"] == "neon"

    # disable without --yes: JSON and plain both gate (exit 4), state intact.
    rc = _run(root, "disable", "--json", "--expected-revision", "2")
    assert rc == 4
    pending = json.loads(capsys.readouterr().out)
    assert pending["needs_confirmation"] is True
    assert pending["state_changed"] is False
    rc = _run(root, "status", "--json")
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["policy_enabled"] is True

    rc = _run(root, "disable", "--expected-revision", "2")
    assert rc == 4
    assert "--yes" in capsys.readouterr().out

    # disable with --yes applies while preserving history/liability/caps.
    rc = _run(root, "disable", "--json", "--expected-revision", "2", "--yes")
    assert rc == 0
    disabled = json.loads(capsys.readouterr().out)
    assert disabled["enabled"] is False
    assert disabled["policy_revision"] == 3
    rc = _run(root, "status", "--json")
    assert rc == 0
    status = json.loads(capsys.readouterr().out)
    assert status["policy_revision"] == 3
    assert status["policy_enabled"] is False
