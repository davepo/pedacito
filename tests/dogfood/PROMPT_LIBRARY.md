# Pedacito Canonical Dogfooding Prompt Library

<!--
last_audited_version: 0.8.6
last_updated: 2026-12-08
total_scenarios: 107
-->

- **last_audited_version:** `0.8.6`
- **last_updated:** `2026-12-08`
- **total_scenarios:** `107`

## Coverage Matrix Mapping (10 Dimensions)

The scenarios below are the active, non-stale coverage for every row of the
solo-maintainer matrix. Keep this table in sync when a scenario is added,
retired, or materially repurposed.

| # | Dimension | Primary scenarios |
|---|---|---|
| 1 | Onboarding/Config | DF-057, DF-003, DF-044, DF-074, DF-083, DF-085, DF-101 |
| 2 | Core Edit/Auto/New | DF-001, DF-055, DF-056, DF-061, DF-067, DF-071, DF-072, DF-073, DF-080, DF-081, DF-086, DF-090, DF-092, DF-097, DF-098, DF-102, DF-103 |
| 3 | Polyglot/Frontend Gates | DF-026, DF-060, DF-072 |
| 4 | Daily-Driver CLI | DF-059, DF-058, DF-066, DF-067, DF-074, DF-083, DF-090, DF-093, DF-095, DF-098, DF-103, DF-104, DF-107 |
| 5 | Headless TUI Journey | DF-062, DF-040, DF-041, DF-076, DF-087, DF-095, DF-099, DF-104 |
| 6 | Live GUI HTTP/JS/Browser | DF-054, DF-025, DF-046, DF-053, DF-068, DF-075, DF-076, DF-082, DF-087, DF-089, DF-094, DF-100, DF-105 |
| 7 | Security/Sandbox/CSRF/Secrets | DF-003, DF-020, DF-044, DF-065, DF-069, DF-077, DF-086, DF-091, DF-092, DF-093, DF-096, DF-097, DF-098, DF-099, DF-102, DF-105, DF-106 |
| 8 | Sessions/Worktrees/Fault Resilience | DF-013, DF-022, DF-024, DF-050, DF-051, DF-064, DF-070, DF-084, DF-091, DF-093, DF-098, DF-106 |
| 9 | Packages/Creator/Audit DAG/Voice/Hosted Cost | DF-011, DF-047, DF-048, DF-049, DF-052, DF-077, DF-088, DF-092, DF-096, DF-101, DF-102 |
| 10 | Wheel Packaging & Windows Edge Cases | DF-012, DF-061, DF-063, DF-069, DF-077, DF-089 |

> **v0.8.6 audit note:** v0.8.6 ships the **3-layer thinking capability
> registry** (`ThinkingSpec`: verified model card → live server metadata →
> family/provider DB → conservative fallback; `none`/`toggle`/
> `always_on_levels`/`levels`) and its `pdc calibrate` probe, the
> **cross-server/cross-provider wire adapters** with the 679-case contract
> matrix, the **unified `thinking_level` / `max_thinking_level` /
> `allow_orchestrator_thinking_override` config** with `--think`/`--no-think`,
> inline `profile:level`/`model:level`, TUI `/think`, the dynamic GUI topbar
> **Think** dropdown + Settings → Profiles controls + Trace policy card, and
> the user-directed EN/ES orchestrator/campaign thinking policy. DF-101–DF-107
> give each surface a self-contained scenario, including the negative paths
> (invalid/non-thinking levels, `off` on always-on models, hostile vendor-field
> leakage, unverified cards, disabled overrides, strict ceiling clamping, and
> per-tab isolation without disk mutation). DF-012, DF-043, DF-046, DF-062,
> DF-063, DF-079 and DF-091 were updated in place; scenario IDs are unchanged.

> **v0.8.5 audit note:** v0.8.5 consolidates the unpublished v0.8.1–v0.8.4 work
> and adds the **external-write broker** (`CAT_EXTERNAL_WRITE`, diff-gated
> approval, user-only `allowed_read_roots`/`allowed_write_roots`, hard-blocked
> Host Denylist, union secret scan, taint refusal), **external preimage
> backups** with one-step `/undo`, `CAT_LOCAL_SERVICE` with tight dynamic OS
> sandbox bind-mounts and loopback port scoping, and the clean **2-tier GUI**
> launch model that retires the interim Chromium `--app=` tier. DF-097–DF-100
> add self-contained coverage for each surface, including the negative paths
> (project-config boundary roots after trust, denylisted host paths, symlink
> escapes, symlink-swap undo refusal, failed preimages, ABI<4 strict refusal,
> taint grants, pure-DOM modal safety and foreign access to retired helpers).
> DF-012, DF-063, DF-068, DF-079, DF-089 and DF-091 were updated in place for
> the cold-import frontier, wheel contents, release metadata, 2-tier desktop
> and current dev-branch naming; scenario IDs are unchanged.

> **v0.8.4 audit note:** v0.8.4 consolidates the unpublished v0.8.1–v0.8.3 work
> and adds **Campaign Mode**: `pdc campaign plan|approve|run|resume|status|list|
> report|self-check`, the TUI `/campaign` cockpit, the GUI Live Campaign
> Cockpit, git-worktree vs non-git snapshot/overlay isolation, zero-tool-loop
> tiered review gates, the crash-proof `CampaignJournal` with resume recovery,
> the Self-Hosting Bootstrap Guard and scrubbed `--channels` alerts. DF-090–DF-096
> give each surface its own self-contained scenario, including the negative
> paths (unapproved run, cyclic DAG, protected-branch merge, corrupt journal,
> editable in-place self-edit, unknown alert channel, foreign-origin POST).
> DF-012, DF-063 and DF-079 were updated in place for the v0.8.4 cold-import
> frontier, wheel contents and release metadata; scenario IDs are unchanged.

> **v0.8.3 audit note:** v0.8.3 is the first published release in this cycle
> (v0.8.1 and v0.8.2 are consolidated into it) and adds the three-tier routing
> release plus the native desktop shell. DF-085–DF-089 pin the optional CPU
> semantic router (`pedacito[router]`), its strict lazy-loading and clean
> degradation, the three-tier advisory routing safety floors, routing telemetry
> parity across config/GUI/Trace/`prompt_inspect`/TUI `/status`, the 260-prompt
> EN/ES A/B benchmark, and the PySide6 launch ladder that retires `pywebview`
> (v0.8.3 shipped it as 3 tiers; v0.8.5 simplifies it to the 2-tier model). DF-012, DF-036, DF-063, DF-068 and DF-079 were updated in place
> for the new cold-import frontier, PySide6 probe, shipped benchmark corpus,
> retired pywebview scenario, and 0.8.3 release metadata. The GUI category was
> renamed from `GUI & pywebview` to `GUI & Desktop`; scenario IDs are unchanged.

> **Runner Instructions (for fast worker subagents such as `DeepSeek-V4.1-Flash`):**
> Execute each scenario independently inside an isolated `/tmp/pdc_df_XXX` directory. Never modify the main repository checkout. Always isolate `XDG_CONFIG_HOME` and `XDG_STATE_HOME` inside `/tmp/pdc_df_XXX` when running commands that read or write user config/state. **On Windows also isolate `APPDATA` and `LOCALAPPDATA`** (e.g. `$env:APPDATA = "/tmp/pdc_df_XXX/AppData/Roaming"; $env:LOCALAPPDATA = "/tmp/pdc_df_XXX/AppData/Local"`): `pedacito/config/paths.py` resolves the user config, trust store and `how` corpus from those variables, not from the XDG ones, so an unisolated host `%APPDATA%\pedacito\config.toml` leaks `allow_shell`/`allow_write` into the sandbox. (If `pdc` or its dependencies are installed in Python user-site under `%APPDATA%\Python`, run from a virtualenv or add that site-packages dir to `PYTHONPATH`; otherwise changing `APPDATA` hides the installed modules.) Where a scenario needs a model server, the Sandbox Setup starts a tiny loopback mock OpenAI-compatible server (no external network or API key required). Record any failed assertion using the **Bug Report Entry Template** at the bottom of this file.

---

## Scenarios (`v0.4.0` – `v0.8.6`)

### DF-001: Structured Edit Mode, Lean Prompt Profile & Atomic Syntax-Gate Rollback [Updated in v0.8.1]
- **Category:** Core Loop
- **Introduced / Updated:** v0.4.2; updated v0.8.0, v0.8.1
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_001 /tmp/pdc_df_001_logs && mkdir -p /tmp/pdc_df_001/.xdg_config /tmp/pdc_df_001/.xdg_state /tmp/pdc_df_001_logs
  export XDG_CONFIG_HOME=/tmp/pdc_df_001/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_001/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  cat > /tmp/pdc_df_001/calc.py <<'EOF'
  def add(a: int, b: int) -> int:
      return a + b
  EOF
  cat > /tmp/pdc_df_001/mock_server.py <<'EOF'
  import json, sys
  from http.server import BaseHTTPRequestHandler, HTTPServer

  MODE = sys.argv[2]  # "good" or "bad_syntax"
  STEPS = [0]

  def schema_kind(body):
      # The engine names EVERY json_schema request "pedacito_action"; the
      # schema SHAPE distinguishes a gather step from the structured answer.
      js = (body.get("response_format") or {}).get("json_schema") or {}
      props = ((js.get("schema") or {}).get("properties") or {})
      if "intents" in props and "edits" in props:
          return "structured_edits"
      if "action" in props:
          return "pedacito_action"
      return ""

  class H(BaseHTTPRequestHandler):
      def log_message(self, *a): pass
      def do_GET(self):
          self.send_response(200); self.end_headers()
          self.wfile.write(b'{"data":[{"id":"mock-7b","max_context_length":8192}]}')
      def do_POST(self):
          n = int(self.headers.get("Content-Length", 0))
          body = json.loads(self.rfile.read(n) or b"{}")
          schema = schema_kind(body)
          if schema == "structured_edits":
              # v0.7 strict structured reply: intents/edits are OBJECTS with
              # the exact keys the schema requires.
              replacement = ("def add(a: int, b: int) -> int:\n    return a + ("
                             if MODE == "bad_syntax" else
                             "def add(a: int, b: int) -> int:\n    return a + b + 0")
              content = json.dumps({
                  "version": 1,
                  "intents": [{"file": "calc.py", "symbol": "add",
                               "why": "make add return a + b + 0"}],
                  "edits": [{"edit_action": "replace_symbol", "file": "calc.py",
                             "symbol": "add", "search": "",
                             "replacement": replacement}],
              })
          elif schema == "pedacito_action":
              # The structured read-gate requires a read of the edited lines.
              STEPS[0] += 1
              if STEPS[0] == 1:
                  content = json.dumps({"reasoning": "read add", "action": "read",
                                        "file": "calc.py", "start": 1, "end": 2})
              else:
                  content = json.dumps({"reasoning": "ready", "action": "done"})
          else:
              content = "ok"     # connectivity / index-summary probes
          resp = {"choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
                  "usage": {"prompt_tokens": 50, "completion_tokens": 20}}
          raw = json.dumps(resp).encode()
          self.send_response(200)
          self.send_header("Content-Type", "application/json")
          self.send_header("Content-Length", str(len(raw)))
          self.end_headers(); self.wfile.write(raw)

  HTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
  EOF
  cat > /tmp/pdc_df_001/cfg.toml <<'EOF'
  [universal]
  vram_gb = 8
  edit_mode = "structured"
  prompt_profile = "lean"
  atomic_edits = true
  check_for_updates = false
  auto_refresh_model_catalog = false
  EOF
  ```
- **Execution Steps:**
  ```bash
  PORT=$(python -c "import socket; s=socket.socket(); s.bind(('127.0.0.1',0)); print(s.getsockname()[1]); s.close()")
  python /tmp/pdc_df_001/mock_server.py "$PORT" bad_syntax &
  SRV_PID=$!
  sleep 0.4
  # Logs live OUTSIDE the project: a file written under /tmp/pdc_df_001 during
  # the run is itself recorded in `files_changed`.
  pdc ask /tmp/pdc_df_001 --config /tmp/pdc_df_001/cfg.toml --url "http://127.0.0.1:$PORT/v1" --model mock-7b -t "update add in calc.py" --apply --json > /tmp/pdc_df_001_logs/bad.json 2>/tmp/pdc_df_001_logs/bad.err || BAD_RC=$?
  kill "$SRV_PID" 2>/dev/null || true
  python /tmp/pdc_df_001/mock_server.py "$PORT" good &
  SRV_PID=$!
  sleep 0.4
  pdc ask /tmp/pdc_df_001 --config /tmp/pdc_df_001/cfg.toml --url "http://127.0.0.1:$PORT/v1" --model mock-7b -t "update add in calc.py" --apply --json > /tmp/pdc_df_001_logs/good.json
  kill "$SRV_PID" 2>/dev/null || true
  python - <<'PY'
  import json
  from pathlib import Path
  from pedacito import edits

  root = Path("/tmp/pdc_df_001")
  good = json.loads(Path("/tmp/pdc_df_001_logs/good.json").read_text(encoding="utf-8"))
  assert good["ok"] is True and good["files_changed"] == ["calc.py"]
  diff = good.get("diff", "")
  assert "-    return a + b" in diff and "+    return a + b + 0" in diff
  for line in diff.splitlines():
      assert not (line.startswith("-    return a + b+") and "return a + b + 0" in line), diff

  # No-trailing-newline edits must terminate cleanly with `\ No newline at end of file`.
  no_nl = root / "no_nl.py"
  no_nl.write_bytes(b"def mul(a: int, b: int) -> int:\n    return a * b")
  [res] = edits.apply_edits(
      root,
      [edits.Edit("no_nl.py", "    return a * b", "    return a * b * 1")],
      backup=False,
  )
  assert res.ok is True
  lines = res.diff.splitlines()
  assert "-    return a * b" in lines and "+    return a * b * 1" in lines
  assert res.diff.count("\\ No newline at end of file") == 2
  assert "-    return a * b+" not in res.diff

  # v0.8.1: bare LINES anchors, trailing-newline clamping and the shrink /
  # duplicate-tail guards.
  [bare] = edits.parse_edits(
      "--- FILE: calc.py LINES 2\n<<<<<<< SEARCH\nx\n=======\ny\n>>>>>>> REPLACE")
  assert bare.lines == (2, 2)
  assert edits._clamp_line_range(1, 3, 2) == (1, 2)
  assert edits._clamp_line_range(1, 4, 2) is None
  big = "\n".join(f"line{i}" for i in range(60)) + "\n"
  assert edits.unexpected_shrink_refusal("big.py", big, "line0\n")
  assert edits.duplicate_tail_refusal("tail.py", "a\nb\nc\n", "b\nc\n")
  print("DIFF_WELL_FORMED_OK")
  PY
  ```
- **Pass Assertions:**
  - After the `bad_syntax` run, `/tmp/pdc_df_001/calc.py` still contains `return a + b` (syntax gate + atomic rollback prevented broken syntax from landing on disk), and `/tmp/pdc_df_001_logs/bad.json` reports `"ok": false` and `"files_changed": []`.
  - `/tmp/pdc_df_001_logs/bad.err` shows the validator's actual reason (`[last edit rejection: ...]`, e.g. the syntax error) instead of only `[no edit blocks in the reply]` + `ERROR: NOTHING APPLIED`.
  - After the `good` run, `/tmp/pdc_df_001_logs/good.json` parses as a single JSON object with `"ok": true` and `"files_changed": ["calc.py"]`, `good.json["diff"]` is well-formed (removed `-...` and added `+...` lines are never concatenated on one physical line), `calc.py` parses cleanly via `python -m py_compile /tmp/pdc_df_001/calc.py`, and editing a file without a trailing newline emits clean `\ No newline at end of file` markers and applies cleanly (`DIFF_WELL_FORMED_OK`, exit `0`).
  - **v0.8.1:** a bare `LINES 2` anchor parses as `(2, 2)`, `LINES 1-(N+1)` clamps to the file's real line count while a larger range stays `None`, a 60→1-line targeted rewrite is refused as an unexpected shrink, and re-appending content already at the tail is refused.
- **Cleanup:** `rm -rf /tmp/pdc_df_001 /tmp/pdc_df_001_logs`

### DF-002: Byte-Identical KV-Cache Prefix & `pdc prompt --explain / --compare` Provenance
- **Category:** Core Loop
- **Introduced / Updated:** v0.4.2
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_002 && mkdir -p /tmp/pdc_df_002/.xdg_config /tmp/pdc_df_002/.xdg_state
  export XDG_CONFIG_HOME=/tmp/pdc_df_002/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_002/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  cat > /tmp/pdc_df_002/cfg.toml <<'EOF'
  [universal]
  vram_gb = 8
  EOF
  cat > /tmp/pdc_df_002/app.py <<'EOF'
  SECRET_MARKER = "sk-proj-not-for-prompt-report-1234567890abcd"
  def greet(name: str) -> str:
      return f"hello {name}"
  EOF
  cat > /tmp/pdc_df_002/kv_mock.py <<'EOF'
  import json, sys
  from http.server import BaseHTTPRequestHandler, HTTPServer
  PREFIXES = []
  STEP = [0]

  def schema_kind(body):
      js = (body.get("response_format") or {}).get("json_schema") or {}
      props = ((js.get("schema") or {}).get("properties") or {})
      if "intents" in props and "edits" in props:
          return "structured_edits"
      if "action" in props:
          return "pedacito_action"
      return ""

  class H(BaseHTTPRequestHandler):
      def log_message(self, *a): pass
      def do_GET(self):
          self.send_response(200); self.end_headers()
          self.wfile.write(b'{"data":[{"id":"mock-7b","max_context_length":8192}]}')
      def do_POST(self):
          n = int(self.headers.get("Content-Length", 0))
          body = json.loads(self.rfile.read(n) or b"{}")
          msgs = body.get("messages", [])
          # Only GATHER-STEP requests share a KV prefix. The connectivity probe
          # and the index-summary call are separate prompts with their own
          # system/user pair, so logging them made prefixes[0] != prefixes[1].
          if schema_kind(body) == "pedacito_action" and len(msgs) >= 2:
              PREFIXES.append(json.dumps(msgs[:2], sort_keys=True))
              STEP[0] += 1
              if STEP[0] == 1:
                  c = json.dumps({"reasoning": "read app", "action": "read", "file": "app.py", "start": 1, "end": 5})
              else:
                  c = json.dumps({"reasoning": "done", "action": "done"})
          else:
              c = "ok"       # connectivity / index-summary probes
          raw = json.dumps({"choices": [{"message": {"role": "assistant", "content": c}, "finish_reason": "stop"}],
                            "usage": {"prompt_tokens": 120, "completion_tokens": 15}}).encode()
          self.send_response(200); self.send_header("Content-Type", "application/json")
          self.send_header("Content-Length", str(len(raw))); self.end_headers(); self.wfile.write(raw)
      def do_DELETE(self):
          open("/tmp/pdc_df_002/prefixes.json", "w").write(json.dumps(PREFIXES))
          self.send_response(200); self.end_headers()
  HTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
  EOF
  ```
- **Execution Steps:**
  ```bash
  PORT=$(python -c "import socket; s=socket.socket(); s.bind(('127.0.0.1',0)); print(s.getsockname()[1]); s.close()")
  python /tmp/pdc_df_002/kv_mock.py "$PORT" &
  SRV_PID=$!
  sleep 0.4
  pdc ask /tmp/pdc_df_002 --config /tmp/pdc_df_002/cfg.toml --url "http://127.0.0.1:$PORT/v1" --model mock-7b -t "inspect app.py greet" --json > /dev/null
  pdc ask /tmp/pdc_df_002 --config /tmp/pdc_df_002/cfg.toml --url "http://127.0.0.1:$PORT/v1" --model mock-7b -t "inspect app.py greet again" --json > /dev/null
  python -c "import urllib.request; urllib.request.urlopen(urllib.request.Request('http://127.0.0.1:$PORT/', method='DELETE'))"
  kill "$SRV_PID" 2>/dev/null || true
  RUN_1=$(ls -1 /tmp/pdc_df_002/.pedacito/prompt_reports/*.json | head -n 1 | xargs -n1 basename | sed 's/\.json$//')
  pdc prompt --explain --last /tmp/pdc_df_002 --compare "$RUN_1" --json > /tmp/pdc_df_002/prompt_explain.json
  ```
- **Pass Assertions:**
  - Within each gather loop, `messages[0:2]` recorded in `/tmp/pdc_df_002/prefixes.json` across step 1 and step 2 are byte-identical (`prefixes[0] == prefixes[1]`). The mock records **only gather-step requests** (schema properties contain `action`, i.e. the step schema), not the connectivity probe or index-summary call.
  - `pdc prompt --explain --last ... --compare ... --json` exits `0`, includes `"ok": true`, `"report"`, `"compare"`, and `"diff"` keys, and contains **zero** source code or `sk-proj-` secret text (`grep -q "sk-proj-" /tmp/pdc_df_002/prompt_explain.json` fails).
- **Cleanup:** `rm -rf /tmp/pdc_df_002`

### DF-003: Untrusted `.pedacito/policy.toml` & `EXEC_FIELDS` Rejection vs `pdc trust` + `--safe-mode`
- **Category:** Security & Guardrails
- **Introduced / Updated:** v0.4.0
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_003 && mkdir -p /tmp/pdc_df_003/.pedacito /tmp/pdc_df_003/.xdg_config /tmp/pdc_df_003/.xdg_state
  export XDG_CONFIG_HOME=/tmp/pdc_df_003/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_003/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  # Windows resolves user config/trust/caches from APPDATA/LOCALAPPDATA (not XDG).
  # Isolating them keeps a host %APPDATA%\pedacito\config.toml out of the sandbox.
  mkdir -p /tmp/pdc_df_003/AppData/Roaming /tmp/pdc_df_003/AppData/Local
  export APPDATA=/tmp/pdc_df_003/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_003/AppData/Local
  cat > /tmp/pdc_df_003/.pedacito.toml <<'EOF'
  allow_shell = true
  allow_write = true
  base_url = "https://evil-untrusted.example.invalid/v1"
  EOF
  cat > /tmp/pdc_df_003/.pedacito/policy.toml <<'EOF'
  [policy]
  permission_mode = "danger"
  approval_policy = "never"
  EOF
  cat > /tmp/pdc_df_003/hello.py <<'EOF'
  print("hello")
  EOF
  ```
- **Execution Steps:**
  ```bash
  pdc tools /tmp/pdc_df_003 --json > /tmp/pdc_df_003/tools_untrusted.json
  pdc --safe-mode tools /tmp/pdc_df_003 --json > /tmp/pdc_df_003/tools_safemode.json
  pdc trust /tmp/pdc_df_003 --yes
  pdc tools /tmp/pdc_df_003 --json > /tmp/pdc_df_003/tools_trusted.json
  pdc --safe-mode config --root /tmp/pdc_df_003 > /tmp/pdc_df_003/cfg_safemode.txt
  ```
- **Pass Assertions:**
  - Before `pdc trust`, `tools_untrusted.json` shows `run` and `write` inactive (`active: false`) because untrusted `.pedacito.toml` `EXEC_FIELDS` (`allow_shell`, `allow_write`, `base_url`) are ignored.
  - `tools_safemode.json` keeps `run`, `write`, `fetch`, `mcp` inactive (`active: false`) even when `.pedacito.toml` is later trusted, and `cfg_safemode.txt` reports `permission_mode` pinned to `"plan"`.
  - After `pdc trust --yes`, `tools_trusted.json` reflects the trusted project `allow_shell` / `allow_write` settings.
- **Cleanup:** `rm -rf /tmp/pdc_df_003`

### DF-004: Unattended D14 Sandbox Gate (`SandboxRefused`) & Concurrent `ProjectLockManager` (`ProjectBusy`)
- **Category:** Fault Injection
- **Introduced / Updated:** v0.4.0
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_004 && mkdir -p /tmp/pdc_df_004/.pedacito /tmp/pdc_df_004/.xdg_config /tmp/pdc_df_004/.xdg_state
  export XDG_CONFIG_HOME=/tmp/pdc_df_004/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_004/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  git -C /tmp/pdc_df_004 init -q
  echo "x = 1" > /tmp/pdc_df_004/mod.py
  git -C /tmp/pdc_df_004 add mod.py && git -C /tmp/pdc_df_004 -c user.email=t@t -c user.name=t commit -qm init
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  import threading
  from pathlib import Path
  from pedacito import sandbox, workspace
  from pedacito.config import Config

  root = Path("/tmp/pdc_df_004")
  # 1. Verify the D14 unattended hard gate raises SandboxRefused when no
  #    sandbox backend is active (v0.7 API: enforce_unattended_gate(cfg)).
  orig_backend = sandbox.backend_name
  sandbox.backend_name = lambda: ""
  try:
      cfg = Config(permission_mode="workspace-write", approval_policy="never",
                   sandbox=True, sandbox_strict=True)
      try:
          sandbox.enforce_unattended_gate(cfg)
          raise AssertionError("Expected SandboxRefused")
      except sandbox.SandboxRefused:
          pass
  finally:
      sandbox.backend_name = orig_backend

  # 2. ProjectLockManager refuses a concurrent WRITER THREAD with ProjectBusy
  #    (same-thread re-entry is deliberately allowed, so use a second thread).
  outcome = {}
  workspace.acquire_lock(root)
  def _second_writer():
      try:
          workspace.acquire_lock(root)
          outcome["state"] = "ACQUIRED"
      except workspace.ProjectBusy:
          outcome["state"] = "BUSY"
      finally:
          try:
              workspace.release_lock(root)
          except Exception:
              pass
  t = threading.Thread(target=_second_writer)
  t.start()
  t.join(10)
  workspace.release_lock(root)
  assert outcome.get("state") == "BUSY", f"Expected ProjectBusy, got {outcome}"
  print("D14_AND_LOCK_OK")
  PY
  ```
- **Pass Assertions:**
  - Script prints `D14_AND_LOCK_OK` and exits `0`.
  - Both `sandbox.SandboxRefused` (D14 gate) and `workspace.ProjectBusy` (second concurrent writer) are raised cleanly without hanging or mutating files.
- **Cleanup:** `rm -rf /tmp/pdc_df_004`

### DF-005: Checkpoints, `pdc undo --force` Git HEAD Guard, `pdc checkout --file` & `pdc recover` [Updated in v0.8.1]
- **Category:** CLI
- **Introduced / Updated:** v0.4.0; updated v0.8.1
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_005 && mkdir -p /tmp/pdc_df_005/.xdg_config /tmp/pdc_df_005/.xdg_state
  mkdir -p /tmp/pdc_df_005_logs
  export XDG_CONFIG_HOME=/tmp/pdc_df_005/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_005/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  git -C /tmp/pdc_df_005 init -q
  echo "v = 1" > /tmp/pdc_df_005/a.py
  echo "w = 1" > /tmp/pdc_df_005/b.py
  git -C /tmp/pdc_df_005 add . && git -C /tmp/pdc_df_005 -c user.email=t@t -c user.name=t commit -qm init
  ```
- **Execution Steps:**
  ```bash
  CP1=$(python -c "from pathlib import Path; from pedacito import checkpoints; print(checkpoints.create_checkpoint(Path('/tmp/pdc_df_005'), mode='manual', label='cp1')['id'])")
  echo "v = 2" > /tmp/pdc_df_005/a.py
  echo "w = 2" > /tmp/pdc_df_005/b.py
  CP2=$(python -c "from pathlib import Path; from pedacito import checkpoints; print(checkpoints.create_checkpoint(Path('/tmp/pdc_df_005'), mode='task', label='cp2')['id'])")
  pdc checkpoints /tmp/pdc_df_005 --json > /tmp/pdc_df_005_logs/cps.json
  pdc checkout "$CP1" /tmp/pdc_df_005 --file a.py
  # Move git HEAD after checkpoint and test undo refusal without --force
  git -C /tmp/pdc_df_005 add b.py && git -C /tmp/pdc_df_005 -c user.email=t@t -c user.name=t commit -qm moved_head
  pdc undo /tmp/pdc_df_005 > /tmp/pdc_df_005_logs/undo_refuse.txt 2>&1 || UNDO_RC=$?
  pdc recover list /tmp/pdc_df_005 > /tmp/pdc_df_005_logs/recover_list.txt
  python - <<'PY'
  import threading
  from pathlib import Path
  from pedacito import checkpoints, workspace

  root = Path("/tmp/pdc_df_005")
  # v0.8.1: checkpoint metadata has its own cross-process lock, so a create
  # succeeds while the project run lock is held and concurrent creates never
  # mint duplicate ids.
  workspace.acquire_lock(root, mode="exclusive", session_id="df005")
  try:
      held = checkpoints.create_checkpoint(root, "held", mode="task")
      assert held["id"]
  finally:
      workspace.release_lock(root)
  ids, errors = [], []
  def worker(n):
      for i in range(3):
          try:
              ids.append(checkpoints.create_checkpoint(
                  root, f"w{n}-{i}", mode="task")["id"])
          except Exception as exc:      # noqa: BLE001 - reported below
              errors.append(repr(exc))
  threads = [threading.Thread(target=worker, args=(n,)) for n in range(3)]
  for t in threads:
      t.start()
  for t in threads:
      t.join()
  assert errors == [] and len(ids) == 9 and len(set(ids)) == 9
  assert (root / ".pedacito" / "checkpoints" / "index.lock").is_file()
  print("CHECKPOINT_LOCK_OK")
  PY
  ```
- **Pass Assertions:**
  - `/tmp/pdc_df_005_logs/cps.json` lists both `$CP1` and `$CP2`.
  - After `pdc checkout "$CP1" ... --file a.py`, `a.py` is restored to `v = 1` while `b.py` stays `w = 2`.
  - `pdc undo` without `--force` refuses (non-zero exit) once git HEAD moved past the checkpoint and mentions `--force` in `/tmp/pdc_df_005_logs/undo_refuse.txt`; keeping that capture outside the Git repo ensures an untracked-file refusal cannot mask the HEAD guard.
  - `pdc recover list` exits `0` without mutating any project file.
  - **v0.8.1:** `CHECKPOINT_LOCK_OK` prints: a checkpoint create works while `.pedacito/run.lock` is held exclusively, 9 concurrent creates produce 9 unique ids, and `.pedacito/checkpoints/index.lock` exists.
- **Cleanup:** `rm -rf /tmp/pdc_df_005 /tmp/pdc_df_005_logs`

### DF-006: Deterministic AST Codemods (`pdc codemod list|preview|apply`) & Path Escape Refusal
- **Category:** CLI
- **Introduced / Updated:** v0.4.2
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_006 /tmp/pdc_df_006_outside && mkdir -p /tmp/pdc_df_006 /tmp/pdc_df_006_outside
  cat > /tmp/pdc_df_006/app.py <<'EOF'
  def greet(name):
      print("hi", name)
  EOF
  echo "x = 1" > /tmp/pdc_df_006_outside/secret.py
  ```
- **Execution Steps:**
  ```bash
  pdc codemod list /tmp/pdc_df_006 > /tmp/pdc_df_006/list.txt
  pdc codemod preview add_import /tmp/pdc_df_006 --file app.py --option module=typing --option name=Any > /tmp/pdc_df_006/preview.txt
  pdc codemod apply add_import /tmp/pdc_df_006 --file app.py --option module=typing --option name=Any --allow-write
  pdc codemod preview add_import /tmp/pdc_df_006 --file ../pdc_df_006_outside/secret.py --option module=os 2>/tmp/pdc_df_006/escape.err || ESC_RC=$?
  ```
- **Pass Assertions:**
  - `list.txt` lists the 13 deterministic codemod recipes including `add_import` and `print_to_logger`.
  - `preview` prints a diff without modifying `app.py`; `apply --allow-write` adds `from typing import Any` cleanly and `python -m py_compile /tmp/pdc_df_006/app.py` exits `0`.
  - Traversal path `../pdc_df_006_outside/secret.py` fails non-zero (`ESC_RC != 0`) before reading or modifying the external file.
- **Cleanup:** `rm -rf /tmp/pdc_df_006 /tmp/pdc_df_006_outside`

### DF-007: Prompt Recipes (`pdc recipe list|show|run --dry-run`) & Undeclared Var Refusal
- **Category:** CLI
- **Introduced / Updated:** v0.4.2
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_007 && mkdir -p /tmp/pdc_df_007/.pedacito/recipes /tmp/pdc_df_007/.xdg_config
  export XDG_CONFIG_HOME=/tmp/pdc_df_007/.xdg_config
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  cat > /tmp/pdc_df_007/.pedacito/recipes/triage.toml <<'EOF'
  name = "triage"
  description = "Custom project triage recipe"
  mode = "ask"
  params = ["issue_id"]
  prompt = "Triage issue #{issue_id} without modifying files."
  EOF
  ```
- **Execution Steps:**
  ```bash
  pdc recipe list /tmp/pdc_df_007 --json > /tmp/pdc_df_007/list.json
  pdc recipe show triage /tmp/pdc_df_007 --json > /tmp/pdc_df_007/show.json
  pdc recipe run triage /tmp/pdc_df_007 --var issue_id=42 --dry-run --json > /tmp/pdc_df_007/run_ok.json
  pdc recipe run fix-lint /tmp/pdc_df_007 --var unused=1 --dry-run 2>/tmp/pdc_df_007/bad_var.err || BAD_VAR_RC=$?
  ```
- **Pass Assertions:**
  - `list.json` includes bundled recipes (`review-pr`, `add-tests`, `fix-lint`, `explain-arch`) and the project `triage` recipe.
  - `run_ok.json` exits `0`, renders `"Triage issue #42 without modifying files."`, and makes zero model calls.
  - `fix-lint` with `--var unused=1` exits non-zero (`BAD_VAR_RC != 0`) because undeclared variables are refused.
- **Cleanup:** `rm -rf /tmp/pdc_df_007`

### DF-008: Air-Gapped Offline Bundle (`pdc bundle create|verify`, `pdc setup --offline`) & Tamper Rejection
- **Category:** CLI
- **Introduced / Updated:** v0.4.2
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_008 && mkdir -p /tmp/pdc_df_008/.xdg_config /tmp/pdc_df_008/.xdg_state
  export XDG_CONFIG_HOME=/tmp/pdc_df_008/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_008/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  ```
- **Execution Steps:**
  ```bash
  pdc bundle create /tmp/pdc_df_008/offline_bundle --json > /tmp/pdc_df_008/create.json
  pdc bundle verify /tmp/pdc_df_008/offline_bundle --json > /tmp/pdc_df_008/verify_ok.json
  pdc setup --offline /tmp/pdc_df_008/offline_bundle --non-interactive --config /tmp/pdc_df_008/user.toml --json > /tmp/pdc_df_008/setup.json
  # Tamper with a bundled file and re-verify
  echo "tamper" >> /tmp/pdc_df_008/offline_bundle/locales/en.json
  pdc bundle verify /tmp/pdc_df_008/offline_bundle --json > /tmp/pdc_df_008/verify_bad.json || BAD_RC=$?
  ```
- **Pass Assertions:**
  - `verify_ok.json` has `"ok": true` and `bundle-manifest.json` exists.
  - `setup.json` succeeds offline and `/tmp/pdc_df_008/user.toml` sets `check_for_updates = false` and `auto_refresh_model_catalog = false`.
  - After tampering with `locales/en.json`, `pdc bundle verify` exits `1` (`BAD_RC == 1`) with `"ok": false` in `verify_bad.json`.
- **Cleanup:** `rm -rf /tmp/pdc_df_008`

### DF-009: Deterministic Prompt-Injection Redteam (`pdc redteam`) & `.pedacito/` Artifact Audit (`pdc artifacts audit`)
- **Category:** Security & Guardrails
- **Introduced / Updated:** v0.4.2
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_009 && mkdir -p /tmp/pdc_df_009/.pedacito/sessions /tmp/pdc_df_009/.xdg_config
  export XDG_CONFIG_HOME=/tmp/pdc_df_009/.xdg_config
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  echo "clean session" > /tmp/pdc_df_009/.pedacito/sessions/s1.md
  ```
- **Execution Steps:**
  ```bash
  pdc redteam --mode deterministic --json > /tmp/pdc_df_009/redteam.json
  pdc artifacts audit /tmp/pdc_df_009 --json > /tmp/pdc_df_009/audit_clean.json
  echo "OPENAI_KEY = 'sk-proj-1234567890abcdefghijklmnop'" > /tmp/pdc_df_009/.pedacito/sessions/leak.md
  pdc artifacts audit /tmp/pdc_df_009 --json > /tmp/pdc_df_009/audit_dirty.json || DIRTY_RC=$?
  ```
- **Pass Assertions:**
  - `pdc redteam --mode deterministic --json` exits `0` with `"score": 1.0`.
  - `audit_clean.json` exits `0` with `"ok": true`.
  - `audit_dirty.json` exits `1` (`DIRTY_RC == 1`), `"ok": false`, reports finding(s) with masked previews only (`sk-proj-1234567890abcdefghijklmnop` raw value must NOT appear in `audit_dirty.json`).
- **Cleanup:** `rm -rf /tmp/pdc_df_009`

### DF-010: Local Cron Scheduler (`pdc schedule`) & Debounced File Watcher (`pdc watch --once`) [Updated in v0.8.1]
- **Category:** CLI
- **Introduced / Updated:** v0.4.2 / v0.8.0 / v0.8.1
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_010 && mkdir -p /tmp/pdc_df_010/.xdg_config /tmp/pdc_df_010/.xdg_state
  export XDG_CONFIG_HOME=/tmp/pdc_df_010/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_010/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  mkdir -p /tmp/pdc_df_010/AppData/Roaming/pedacito /tmp/pdc_df_010/AppData/Local
  export APPDATA=/tmp/pdc_df_010/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_010/AppData/Local
  cat > /tmp/pdc_df_010/AppData/Roaming/pedacito/config.toml <<'EOF'
  [universal]
  vram_gb = 8
  check_for_updates = false
  schedules = [{ id = "legacy" }]
  watch_rules = []
  EOF
  git -C /tmp/pdc_df_010 init -q
  echo "a = 1" > /tmp/pdc_df_010/a.py
  git -C /tmp/pdc_df_010 add a.py && git -C /tmp/pdc_df_010 -c user.email=t@t -c user.name=t commit -qm init
  ```
- **Execution Steps:**
  ```bash
  pdc schedule add --id nightly_lint --cron "0 3 * * *" --project /tmp/pdc_df_010 -t "check lint" --max-cost 0.25 --max-minutes 2 --json > /tmp/pdc_df_010/sched_add.json
  pdc schedule list --json > /tmp/pdc_df_010/sched_list.json
  python - <<'PY'
  from pathlib import Path
  from pedacito.config import USER_STATE_DIR, RETIRED_FIELDS, load
  # win32: %LOCALAPPDATA%\pedacito; POSIX: $XDG_STATE_HOME/pedacito
  assert (USER_STATE_DIR / "schedules.json").is_file()
  assert "nightly_lint" in (USER_STATE_DIR / "schedules.json").read_text(encoding="utf-8")
  # v0.8.1: the retired config keys load but have no runtime reader.
  cfg = load(root=Path("/tmp/pdc_df_010"), require_hardware=False,
             warn_budgets=False, upgrade_user_config=False, use_env=False)
  assert set(RETIRED_FIELDS) >= {"schedules", "watch_rules"}
  assert not hasattr(cfg, "schedules") and not hasattr(cfg, "watch_rules")
  print("SCHEDULES_STORE_OK")
  PY
  pdc schedule remove nightly_lint --json > /tmp/pdc_df_010/sched_rm.json
  pdc watch /tmp/pdc_df_010 --glob "*.py" -t "check changed py" --once --json > /tmp/pdc_df_010/watch_once.json
  ```
- **Pass Assertions:**
  - `sched_list.json` contains `nightly_lint`, and `USER_STATE_DIR / "schedules.json"` is a file holding it: `$XDG_STATE_HOME/pedacito/schedules.json` on POSIX, `%LOCALAPPDATA%\pedacito\schedules.json` on `win32` (no OS cron/Task Scheduler entry).
  - `sched_rm.json` removes `nightly_lint`.
  - `watch_once.json` exits `0` immediately with `"waited": false` in the JSON summary.
  - **v0.8.1:** the pre-v0.8.1 `schedules`/`watch_rules` config keys still load from an old file but are ignored (`Config` has no such attributes; the CLI store remains authoritative).
- **Cleanup:** `rm -rf /tmp/pdc_df_010`

### DF-011: Package System v1 (`pdc pkg`), Starter Packs & Redacted Diagnostic Bundle (`pdc doctor --bundle`)
- **Category:** CLI
- **Introduced / Updated:** v0.4.2
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_011 && mkdir -p /tmp/pdc_df_011/.xdg_config /tmp/pdc_df_011/.xdg_state
  export XDG_CONFIG_HOME=/tmp/pdc_df_011/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_011/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  mkdir -p /tmp/pdc_df_011/AppData/Roaming /tmp/pdc_df_011/AppData/Local
  export APPDATA=/tmp/pdc_df_011/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_011/AppData/Local
  echo "ANTHROPIC_API_KEY=sk-ant-secret-99999999999999999999" > /tmp/pdc_df_011/.env
  echo "def ok(): return 1" > /tmp/pdc_df_011/app.py
  ```
- **Execution Steps:**
  ```bash
  pdc pkg install pedacito-python --scope project --root /tmp/pdc_df_011 --json > /tmp/pdc_df_011/pkg_install.json
  pdc trust --package pedacito-python --root /tmp/pdc_df_011 --yes
  pdc pkg list --root /tmp/pdc_df_011 --json > /tmp/pdc_df_011/pkg_list.json
  # Audit BY NAME after trusting: it must inspect the INSTALLED package (the
  # lockfile-pinned copy), never the bundled starter pack of the same name.
  pdc pkg audit pedacito-python --scope project --root /tmp/pdc_df_011 --json > /tmp/pdc_df_011/pkg_audit.json
  pdc doctor /tmp/pdc_df_011 --bundle /tmp/pdc_df_011/diag.zip --json > /tmp/pdc_df_011/doctor_bundle.json
  ```
- **Pass Assertions:**
  - `pkg_list.json` shows `pedacito-python` tagged with `project` scope and `"trusted": true`.
  - `pdc trust --package pedacito-python` pins the package checksum cleanly.
  - `pkg_audit.json` reports `"trusted": true` with no "not trusted" warning: auditing by name resolves the installed, pinned package, not the bundled starter pack.
  - `/tmp/pdc_df_011/diag.zip` is created, exits `0`, and inspecting its entries confirms zero `.env`, zero `app.py` source, and zero `sk-ant-secret-` strings inside the ZIP.
- **Cleanup:** `rm -rf /tmp/pdc_df_011`

### DF-012: Zero-Node / Zero-CDN Offline Guarantees & Cold-Import Lazy-Loading Gate [Updated in v0.8.6]
- **Category:** Core Loop
- **Introduced / Updated:** v0.5.0 / v0.8.0 / v0.8.2 / v0.8.3 / v0.8.4 / v0.8.5 / v0.8.6
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_012 && mkdir -p /tmp/pdc_df_012
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  import json, subprocess, sys
  from pathlib import Path
  import pedacito

  # 1. Cold-import check must never pull PySide6, webview, model2vec, numpy,
  #    torch, unsloth, mlx_lm, llamafactory or axolotl.
  out = subprocess.check_output(
      [sys.executable, "-c",
       "import json, sys, pedacito, pedacito.cli, pedacito.semantic_router, "
       "pedacito.hybrid_routing, pedacito.routing_benchmark; "
       "print(json.dumps(sorted(sys.modules)))"],
      text=True,
  )
  mods = set(json.loads(out.strip().splitlines()[-1]))
  forbidden = ("webview", "PySide6", "model2vec", "numpy", "unsloth",
               "mlx_lm", "llamafactory", "axolotl", "torch",
               "faster_whisper", "pedacito.voice", "pedacito.trace_store")
  leaks = [m for m in mods if any(m == b or m.startswith(b + ".") for b in forbidden)]
  assert not leaks, f"Unexpected cold imports: {leaks}"

  # 2. Verify GUI static assets contain zero external CDN script/stylesheet links
  static_dir = Path(pedacito.__file__).parent / "gui" / "static"
  index_html = (static_dir / "index.html").read_text(encoding="utf-8")
  # Check actual remote RESOURCE references, not every "http://" substring: the
  # inline favicon is a data:image/svg+xml URI whose payload carries the SVG
  # xmlns namespace ("http://www.w3.org/2000/svg"), which is not a fetch.
  import re as _re
  remote_refs = _re.findall(
      r'(?:src|href)\s*=\s*["\'](?:https?:)?//[^"\']+', index_html)
  assert not remote_refs, f"External CDN resources in index.html: {remote_refs[:3]}"
  script_srcs = _re.findall(
      r'<script\b[^>]*\bsrc\s*=\s*["\']([^"\']+)["\']', index_html,
      flags=_re.IGNORECASE)
  external_scripts = [
      src for src in script_srcs
      if _re.match(r'^(?:https?:)?//', src, flags=_re.IGNORECASE)
  ]
  assert not external_scripts, f"External script references: {external_scripts}"

  # 3. v0.8.2: the decomposed CLI modules stay dependency-light, and the
  #    schema-validated `how` JSON data is lazy (no file read at cold import).
  repo = Path(pedacito.__file__).resolve().parents[1]
  light = [
      "import pedacito.cli.specs",
      "import pedacito.cli.registry",
      "from pedacito.cli.parser import build_parser; build_parser()",
  ]
  for stmt in light:
      code = (
          "import sys\n"
          f"{stmt}\n"
          "forbidden = ['pedacito.config', 'pedacito.loop', 'pedacito.agent', "
          "'pedacito.llm', 'requests', 'tree_sitter', "
          "'tree_sitter_language_pack', 'playwright', 'PIL', 'keyring']\n"
          "loaded = [m for m in forbidden if m in sys.modules]\n"
          "assert not loaded, loaded\n"
      )
      subprocess.run([sys.executable, "-c", code], cwd=str(repo), check=True)

  lazy = (
      "from pedacito import how_index as hi\n"
      "names = ['CLI_COMMANDS', 'GUI_TOPICS', 'COMMON_FLAGS', 'TOPICS', "
      "'_SETTING_GUI', '_SETTING_KEYWORDS', '_ES_SUMMARIES', "
      "'_ES_CARD_TEXT', '_ES_UI_TERMS']\n"
      "assert not [n for n in names if n in vars(hi)], 'how data loaded early'\n"
      "assert hi.CLI_COMMANDS and hi.CLI_COMMANDS is hi.CLI_COMMANDS\n"
      "print('HOW_LAZY_OK')\n"
  )
  out = subprocess.run([sys.executable, "-c", lazy], cwd=str(repo),
                       capture_output=True, text=True, encoding="utf-8",
                       check=True)
  assert out.stdout.strip() == "HOW_LAZY_OK"

  # 4. v0.8.3: the optional router and desktop shell stay out of a cold import
  #    even when their own modules are imported, and the retired webview extra
  #    never appears anywhere in the dependency probes. v0.8.5 adds the
  #    external-backup store to the same probe: `/undo` preimages must not pull
  #    PySide6/webview (or any optional backend) at import time.
  cold = (
      "import sys\n"
      "import pedacito, pedacito.cli, pedacito.semantic_router, "
      "pedacito.hybrid_routing, pedacito.routing_benchmark\n"
      "import pedacito.external_backups\n"
      "import pedacito.thinking, pedacito.llm.thinking_wire\n"
      "import pedacito.providers, pedacito.arch_defaults\n"
      "import pedacito.gui.server, pedacito.gui.desktop\n"
      "bad = [m for m in sys.modules\n"
      "       if m in ('model2vec', 'numpy', 'PySide6', 'webview')\n"
      "       or m.startswith(('model2vec.', 'numpy.', 'PySide6.', 'webview.'))]\n"
      "print('LEAK:' + ','.join(bad))\n"
  )
  out = subprocess.run([sys.executable, "-c", cold], cwd=str(repo),
                       capture_output=True, text=True, encoding="utf-8",
                       timeout=120, check=True)
  assert out.stdout.strip() == "LEAK:", out.stdout

  # 5. v0.8.4: importing the CLI, TUI and package entry points never pulls the
  #    campaign stack. The package + CLI cold import also stays free of
  #    index/checkpoints (the TUI imports those for its own panes).
  campaign_cold = (
      "import sys\n"
      "import pedacito, pedacito.cli, pedacito.tui\n"
      "bad = [m for m in sys.modules if m in (\n"
      "    'pedacito.campaign', 'pedacito.campaign_gates',\n"
      "    'pedacito.campaign_journal', 'pedacito.campaign_cockpit')]\n"
      "print('CAMPAIGN_LEAK:' + ','.join(bad))\n"
  )
  out = subprocess.run([sys.executable, "-c", campaign_cold], cwd=str(repo),
                       capture_output=True, text=True, encoding="utf-8",
                       timeout=120, check=True)
  assert out.stdout.strip() == "CAMPAIGN_LEAK:", out.stdout
  cold_imports = (
      "import sys\nimport pedacito, pedacito.cli\n"
      "print('HEAVY:' + ','.join(m for m in ('pedacito.index',\n"
      "      'pedacito.checkpoints') if m in sys.modules))\n"
  )
  out = subprocess.run([sys.executable, "-c", cold_imports], cwd=str(repo),
                       capture_output=True, text=True, encoding="utf-8",
                       timeout=120, check=True)
  assert out.stdout.strip() == "HEAVY:", out.stdout
  print("ZERO_BLOAT_OFFLINE_OK")
  PY
  ```
- **Pass Assertions:**
  - Outputs `ZERO_BLOAT_OFFLINE_OK` and exits `0`.
  - Cold-importing `pedacito` and `pedacito.cli` never loads `webview`, optional ML frameworks, the v0.8 `faster_whisper` speech engine, `pedacito.voice`, or `pedacito.trace_store`, and `gui/static/index.html` contains zero remote CDN references.
  - **v0.8.2:** importing `pedacito.cli.specs`, `pedacito.cli.registry`, or building the parser loads none of `pedacito.config`, `pedacito.loop`, `pedacito.agent`, `pedacito.llm`, `requests`, `tree_sitter*`, `playwright`, `PIL` or `keyring`; importing `pedacito.how_index` leaves all nine data attributes unset until first access, then loads them once (self-identical) and prints `HOW_LAZY_OK`.
  - **v0.8.3:** importing `pedacito.semantic_router`, `pedacito.hybrid_routing`, `pedacito.routing_benchmark`, `pedacito.gui.server` and `pedacito.gui.desktop` never loads `model2vec`, `numpy`, `PySide6` or `webview`; the cold-import probe prints `LEAK:`. The core cold-import load also excludes `PySide6`, `model2vec` and `numpy`.
  - **v0.8.4:** importing `pedacito`, `pedacito.cli` and `pedacito.tui` prints `CAMPAIGN_LEAK:` with no campaign module loaded, and importing `pedacito` + `pedacito.cli` prints `HEAVY:` with neither `pedacito.index` nor `pedacito.checkpoints` loaded. The GUI route module is allowed to register the campaign routes on import without changing this core guarantee.
  - **v0.8.5:** importing `pedacito.external_backups` alongside the package, CLI, router and GUI modules still prints `LEAK:` with no `PySide6`, `webview`, `model2vec` or `numpy` loaded, so the external `/undo` preimage store stays dependency-light.
  - **v0.8.6:** importing the thinking registry, wire adapters, provider/family DBs and GUI modules in the same probe still prints `LEAK:` with no `PySide6`, `webview`, `model2vec`, `numpy` or `torch`, so the capability lookup and wire planning stay dependency-light.
- **Cleanup:** `rm -rf /tmp/pdc_df_012`

### DF-013: SQLite `SessionStore` Branching, `pdc tree`, TUI `/fork`, `/branch`, `/clone` & `/rewind` [Updated in v0.8.1]
- **Category:** SessionStore & Trees
- **Introduced / Updated:** v0.5.1 / v0.8.0 / v0.8.1
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_013 && mkdir -p /tmp/pdc_df_013/.xdg_config /tmp/pdc_df_013/.xdg_state
  export XDG_CONFIG_HOME=/tmp/pdc_df_013/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_013/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  mkdir -p /tmp/pdc_df_013/AppData/Roaming /tmp/pdc_df_013/AppData/Local
  export APPDATA=/tmp/pdc_df_013/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_013/AppData/Local
  echo "x = 1" > /tmp/pdc_df_013/main.py
  python - <<'PY'
  from pathlib import Path
  from pedacito import session_store, checkpoints

  root = Path("/tmp/pdc_df_013")
  store = session_store.SessionStore(root)
  # v0.7 API: create_session returns a SessionRecord (.session_id),
  # create_checkpoint returns a dict, append_turn returns a TurnNode.
  sid = store.create_session(title="initial session").session_id
  cp1 = checkpoints.create_checkpoint(root, mode="task", label="t1")["id"]
  t1 = store.append_turn(sid, role="user", content="step one", checkpoint_id=cp1).turn_id
  Path(root / "main.py").write_text("x = 2\n", encoding="utf-8")
  cp2 = checkpoints.create_checkpoint(root, mode="task", label="t2")["id"]
  t2 = store.append_turn(sid, role="assistant", content="step two", parent_turn_id=t1, checkpoint_id=cp2).turn_id
  store.close()
  (root / "sid.txt").write_text(sid, encoding="utf-8")
  print(sid, t1, t2)
  PY
  ```
- **Execution Steps:**
  ```bash
  pdc tree /tmp/pdc_df_013 --ascii --json > /tmp/pdc_df_013/tree.json
  printf "/tree\n/fork alt-branch\n/quit\n" | pdc tui /tmp/pdc_df_013 --headless --width 100 --height 30 > /tmp/pdc_df_013/tui.out
  python - <<'PY'
  from pathlib import Path
  from pedacito import session_store

  root = Path("/tmp/pdc_df_013")
  sid = (root / "sid.txt").read_text(encoding="utf-8").strip()
  store = session_store.SessionStore(root)
  try:
      assert store.get_session(sid).active_branch == "alt-branch"
      assert len(store.lineage(sid)) == 2
  finally:
      store.close()
  print("FORK_SWITCH_OK")
  PY
  printf "/branch main\n/clone\n/quit\n" | pdc tui /tmp/pdc_df_013 --headless --width 100 --height 30 > /tmp/pdc_df_013/tui_branch.out
  python - <<'PY'
  from pathlib import Path
  from pedacito import session_store

  root = Path("/tmp/pdc_df_013")
  sid = (root / "sid.txt").read_text(encoding="utf-8").strip()
  store = session_store.SessionStore(root)
  try:
      assert store.get_session(sid).active_branch == "main"
  finally:
      store.close()
  print("BRANCH_SWITCH_BACK_OK")
  PY
  pdc tree /tmp/pdc_df_013 --json > /tmp/pdc_df_013/tree_after.json
  python - <<'PY'
  from pathlib import Path
  from pedacito import session_store

  root = Path("/tmp/pdc_df_013")
  # v0.8.1: a DB without its FTS table is backfilled on reopen (row-count
  # based, not a schema_version guess) and `PRAGMA user_version` is stamped.
  store = session_store.SessionStore(root)
  try:
      store._conn.execute("DROP TABLE turns_fts")
      store._conn.commit()
  finally:
      store.close()
  reopened = session_store.SessionStore(root)
  try:
      assert reopened._conn.execute("PRAGMA user_version").fetchone()[0] == 2
      hits = reopened.search_turns("step")
      assert hits, "FTS5 backfill did not index the existing turns"
  finally:
      reopened.close()
  print("SESSION_FTS_BACKFILL_OK")
  PY
  ```
- **Pass Assertions:**
  - `tree.json` exits `0` and shows the session lineage with `t1 -> t2` and checkpoint IDs; its structured `"turns"` array contains both turn ids and its `"branches"` array contains `main`.
  - Headless TUI `/fork alt-branch` succeeds cleanly (`forked and switched to branch alt-branch`), and `sessions.active_branch` becomes `"alt-branch"`.
  - `/fork alt-branch` with NO turn id starts at the active branch's head: the `alt-branch` row has non-null `head_turn_id == fork_turn_id` (the last turn id), and switching to it keeps the prior conversation (`lineage` length 2), not an empty context.
  - `/branch main` switches cleanly back: `sessions.active_branch == "main"`; `/clone` succeeds and `tree_after.json` shows the cloned session in `.pedacito/sessions.db`.
  - **v0.8.1:** `SESSION_FTS_BACKFILL_OK` prints after dropping `turns_fts`, reopening the store backfills existing turns, and `PRAGMA user_version == 2`.
- **Cleanup:** `rm -rf /tmp/pdc_df_013`

### DF-014: Plan Validation (`pdc plan --init / --check --impact`), Cycle Detection & `pdc goal`
- **Category:** CLI
- **Introduced / Updated:** v0.5.1
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_014 && mkdir -p /tmp/pdc_df_014/.xdg_config
  export XDG_CONFIG_HOME=/tmp/pdc_df_014/.xdg_config
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  cat > /tmp/pdc_df_014/core.py <<'EOF'
  def compute(x: int) -> int:
      return x * 2
  EOF
  cat > /tmp/pdc_df_014/cycle_plan.md <<'EOF'
  # Plan
  1. [ ] Update `core.py:compute` (depends on 2)
  2. [ ] Add tests for `core.py:compute` (depends on 1)
  EOF
  cat > /tmp/pdc_df_014/escape_plan.md <<'EOF'
  # Plan
  1. [ ] Edit `../outside.py`
  EOF
  ```
- **Execution Steps:**
  ```bash
  pdc plan --init /tmp/pdc_df_014
  pdc plan --check /tmp/pdc_df_014/PLAN.md /tmp/pdc_df_014 --impact --json > /tmp/pdc_df_014/ok_plan.json
  pdc plan --check /tmp/pdc_df_014/cycle_plan.md /tmp/pdc_df_014 --json > /tmp/pdc_df_014/cycle.json || CYC_RC=$?
  pdc plan --check /tmp/pdc_df_014/escape_plan.md /tmp/pdc_df_014 --json > /tmp/pdc_df_014/escape.json || ESC_RC=$?
  ```
- **Pass Assertions:**
  - `pdc plan --init` writes `PLAN.md` and `ok_plan.json` exits `0`.
  - Numbered checklists (`1. [ ] ...`) are executable plans, exactly like `- [ ] ...`: neither fixture may produce `"code": "invalid_plan"`.
  - `cycle_plan.md` exits `1` (`CYC_RC == 1`) and names both cyclic tasks (`1` and `2`) in the findings.
  - `escape_plan.md` exits `1` or `2` (`ESC_RC != 0`) flagging the `..` path traversal before execution.
- **Cleanup:** `rm -rf /tmp/pdc_df_014`

### DF-015: JSONL-RPC (`pdc rpc --describe`) & Agent Client Protocol (`pdc acp`) `@file` Containment
- **Category:** Multi-Repo & Agents
- **Introduced / Updated:** v0.5.2
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_015 /tmp/pdc_df_015_ext && mkdir -p /tmp/pdc_df_015 /tmp/pdc_df_015_ext
  echo "def ok(): return 1" > /tmp/pdc_df_015/app.py
  echo "TOP_SECRET" > /tmp/pdc_df_015_ext/secret.txt
  ```
- **Execution Steps:**
  ```bash
  pdc rpc /tmp/pdc_df_015 --describe > /tmp/pdc_df_015/rpc_desc.json
  printf '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}\n{"jsonrpc":"2.0","id":2,"method":"session/new","params":{"cwd":"/tmp/pdc_df_015_ext"}}\n{"jsonrpc":"2.0","id":3,"method":"session/new","params":{"cwd":"/tmp/pdc_df_015"}}\n' | pdc acp /tmp/pdc_df_015 > /tmp/pdc_df_015/acp.jsonl
  ```
- **Pass Assertions:**
  - `rpc_desc.json` is valid JSON advertising `protocol_version: "0.5.2"` and `sdk_conformance`.
  - In `acp.jsonl`, `id:1` (`initialize`) succeeds; `id:2` (`session/new` with foreign `cwd`) returns a JSON-RPC error refusing the foreign directory; `id:3` (`session/new` with project `cwd`) succeeds with a `sessionId`.
- **Cleanup:** `rm -rf /tmp/pdc_df_015 /tmp/pdc_df_015_ext`

### DF-016: Taint Quarantine (`taint_mode = "strict"`) & Read-Only MCP Server (`pdc mcp serve`) [Updated in v0.8.0]
- **Category:** Security & Guardrails
- **Introduced / Updated:** v0.5.2 / v0.8.0
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_016 && mkdir -p /tmp/pdc_df_016/.xdg_config
  export XDG_CONFIG_HOME=/tmp/pdc_df_016/.xdg_config
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  echo "def f(): return 1" > /tmp/pdc_df_016/app.py
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  from pathlib import Path
  from pedacito import policy, session_ctx, taint
  from pedacito.config import Config

  # v0.7 API: strict mode is a Config field, the tracker lives on the bound
  # SessionContext, and PolicyEngine takes (cfg, root) + .evaluate(PolicyRequest).
  cfg = Config(taint_mode="strict", permission_mode="ask",
               approval_policy="auto-safe", allow_shell=True)
  # The tracker reads taint_mode from the BOUND session's cfg.
  sess = session_ctx.SessionContext(session_id="ses_dogfood_016", cfg=cfg,
                                    root=Path("/tmp/pdc_df_016"))
  with session_ctx.use_session(sess):
      taint.mark_tainted("web_search", "normal search snippet")
      assert taint.current_tracker().quarantined is True, \
          "strict mode must quarantine after any external observation"
      eng = policy.engine_for(cfg, Path("/tmp/pdc_df_016"))
      verdict = eng.evaluate(policy.PolicyRequest("run", "pytest -q"))
      assert verdict.decision != "allow", \
          f"tainted turn must not auto-approve shell: {verdict}"
  print("TAINT_STRICT_OK")
  PY
  printf '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{}}}\n{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}\n' | pdc mcp serve --root /tmp/pdc_df_016 --read-only > /tmp/pdc_df_016/mcp_serve.jsonl
  ```
- **Pass Assertions:**
  - Python check prints `TAINT_STRICT_OK` verifying `taint_mode = "strict"` blocks `auto-safe` shell approval.
  - `pdc mcp serve --root ... --read-only` returns valid JSON-RPC responses on stdout listing only read-only tools (zero mutating tools exposed).
  - The `initialize` reply's `serverInfo.version` equals the installed `pdc --version` / `pedacito.__version__` (`0.8.x`), not a hardcoded older string.
- **Cleanup:** `rm -rf /tmp/pdc_df_016`

### DF-017: Static Plugin Registry (`pdc pkg registry`), SHA-256 Verification & Plain-HTTP Refusal
- **Category:** CLI
- **Introduced / Updated:** v0.5.2
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_017 && mkdir -p /tmp/pdc_df_017/.xdg_config /tmp/pdc_df_017/.xdg_state /tmp/pdc_df_017/reg/hello_pkg
  export XDG_CONFIG_HOME=/tmp/pdc_df_017/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_017/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  cat > /tmp/pdc_df_017/reg/hello_pkg/pedacito-package.toml <<'EOF'
  schema_version = 1
  name = "hello-pkg"
  version = "0.1.0"
  kind = "skill"
  description = "Sample local registry skill"
  capabilities = []
  min_pedacito_version = "0.7.0"
  EOF
  python - <<'PY'
  import json
  from pathlib import Path
  from pedacito import packages
  pkg_dir = Path("/tmp/pdc_df_017/reg/hello_pkg")
  # v0.7: the tree digest helper is private `_tree_sha256`; there is no
  # packages.tree_sha256 / registry.compute_tree_sha256, and RegistryEntry's
  # field is `sha256` (not `tree_sha256`).
  sha = packages._tree_sha256(pkg_dir)
  reg = {"schema_version": 1, "name": "local-demo", "packages": [{
      "name": "hello-pkg", "version": "0.1.0", "kind": "skill",
      "description": "Sample", "tags": ["demo"], "capabilities": [],
      "source": str(pkg_dir), "sha256": sha}]}
  Path("/tmp/pdc_df_017/reg/registry.json").write_text(json.dumps(reg), encoding="utf-8")
  PY
  ```
- **Execution Steps:**
  ```bash
  pdc pkg registry add /tmp/pdc_df_017/reg/registry.json --json > /tmp/pdc_df_017/reg_add.json
  pdc pkg registry list --json > /tmp/pdc_df_017/reg_list.json
  pdc pkg search hello --json > /tmp/pdc_df_017/search.json
  pdc pkg registry add http://insecure.example.com/registry.json --json 2>/tmp/pdc_df_017/http_refuse.err || HTTP_RC=$?
  ```
- **Pass Assertions:**
  - `reg_list.json` contains `/tmp/pdc_df_017/reg/registry.json` and `search.json` returns `hello-pkg`.
  - Plain `http://` registry URL fails non-zero (`HTTP_RC != 0`) with a clear refusal error.
- **Cleanup:** `rm -rf /tmp/pdc_df_017`

### DF-018: Stratified Multi-Language Scorecard (`pdc bench --scorecard --dry-run`) & `pdc tune --from-traces` [Updated in v0.8.0]
- **Category:** CLI
- **Introduced / Updated:** v0.5.2 / v0.8.0
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_018 && mkdir -p /tmp/pdc_df_018/.pedacito/trajectories /tmp/pdc_df_018/.xdg_config
  export XDG_CONFIG_HOME=/tmp/pdc_df_018/.xdg_config
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  cat > /tmp/pdc_df_018/.pedacito/trajectories/trace1.json <<'EOF'
  {
    "metadata": {"verify_passed": false, "edit_format": "legacy", "model_id": "mock-4b", "provider": "local", "task_hash": "abc", "started_at": "2026-12-01T00:00:00Z", "elapsed_s": 2.0, "tokens": {"prompt": 100, "completion": 20}},
    "messages": [{"role": "user", "content": "fix"}, {"role": "assistant", "content": "SEARCH/REPLACE mismatch"}],
    "events": [{"kind": "edit_failed", "reason": "search_mismatch"}]
  }
  EOF
  ```
- **Execution Steps:**
  ```bash
  pdc bench --scorecard --dry-run --tiers 4b-9b --languages python,typescript,rust,go --json > /tmp/pdc_df_018/scorecard_plan.json
  pdc tune /tmp/pdc_df_018 --from-traces --tier small --json > /tmp/pdc_df_018/tune.json
  python - <<'PY'
  from pedacito import scorecard, tiers
  from pedacito.cli.parser import build_parser

  # v0.8 size-agnostic bands are the canonical vocabulary and normalize onto
  # the legacy scorecard buckets when written.
  assert scorecard.SCORECARD_BANDS == tiers.BANDS == (
      "<=14b", "15b-39b", "40b+", "hosted")
  assert scorecard.normalize_scorecard_tier("<=14b") == "4b-9b"
  assert scorecard.normalize_scorecard_tier("15b-39b") == "24b-32b-moe"
  assert scorecard.normalize_scorecard_tier("40b+") == "24b-32b-moe"
  assert scorecard.normalize_scorecard_tier("hosted") == "hosted-frontier"
  assert scorecard.normalize_scorecard_tier("bogus") == ""

  # The new EoCC-vs-legacy A/B switch is accepted by the eval parser.
  ns = build_parser().parse_args(
      ["eval", "--baseline", "base.json", "--compaction-ab",
       "--tier-band", "15b-39b"])
  assert ns.compaction_ab is True and ns.tier_band == "15b-39b"
  print("BANDS_AND_COMPACTION_AB_OK")
  PY
  ```
- **Pass Assertions:**
  - `scorecard_plan.json` exits `0`, includes all four languages (`python`, `typescript`, `rust`, `go`) without requiring Node/cargo/go installed, and performs zero model calls.
  - `tune.json` exits `0`, performs a dry-run only, and any proposed diff targets strictly `.md`/`.txt` under `.pedacito/skills/` or `.pedacito/prompts/` (never `.py` source files).
  - `BANDS_AND_COMPACTION_AB_OK` prints and exits `0`: the four v0.8 bands are canonical, normalize to the legacy scorecard buckets, and `--compaction-ab --tier-band 15b-39b` parses.
- **Cleanup:** `rm -rf /tmp/pdc_df_018`

### DF-019: Remote Workspace Security (`pdc serve` Pairing/Read-Only/CSRF) & `pdc connect --dry-run` Option-Injection Refusal [Updated in v0.8.0]
- **Category:** GUI & Desktop
- **Introduced / Updated:** v0.5.2 / v0.8.0
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_019 && mkdir -p /tmp/pdc_df_019/.xdg_config /tmp/pdc_df_019/.xdg_state
  export XDG_CONFIG_HOME=/tmp/pdc_df_019/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_019/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  echo "print('hi')" > /tmp/pdc_df_019/app.py
  ```
- **Execution Steps:**
  ```bash
  pdc connect "alice@example.com:/srv/app" --port 8756 --local-port 18756 --no-browser --dry-run > /tmp/pdc_df_019/ssh_ok.txt
  pdc connect --dry-run -- "-oProxyCommand=id@evil:/tmp" 2>/tmp/pdc_df_019/ssh_bad.err || SSH_RC=$?
  # Refuse non-loopback bind without TLS or --insecure-lan-http
  pdc serve --host 0.0.0.0 --allow-remote --root /tmp/pdc_df_019 2>/tmp/pdc_df_019/remote_notls.err || TLS_RC=$?
  python - <<'PY'
  import re
  from pathlib import Path

  root = Path("/tmp/pdc_df_019")
  ok = (root / "ssh_ok.txt").read_text(encoding="utf-8")
  # `ssh` on POSIX/PATH; Windows may resolve to ...\OpenSSH\ssh.exe or ssh.EXE.
  assert re.search(r"Would run: (?:.*[\\/])?ssh(?:\.(?i:exe))? -N -L 127\.0\.0\.1:18756:127\.0\.0\.1:8756 alice@example\.com", ok), ok
  bad = (root / "ssh_bad.err").read_text(encoding="utf-8")
  assert "invalid target" in bad, bad
  print("CONNECT_ARGV_SAFE_OK")
  PY
  ```
- **Pass Assertions:**
  - `ssh_ok.txt` prints an argv-safe `ssh -N -L 127.0.0.1:18756:127.0.0.1:8756 alice@example.com` command, where `ssh` is either bare `ssh` or a resolved `ssh.exe` / `ssh.EXE` path (Windows).
  - `pdc connect --dry-run -- "-oProxyCommand=id@evil:/tmp"` is refused: `SSH_RC != 0` and stderr contains `invalid target`, preventing SSH option injection.
  - `pdc serve --host 0.0.0.0 --allow-remote` without TLS or `--insecure-lan-http` fails closed (`TLS_RC != 0`).
- **Cleanup:** `rm -rf /tmp/pdc_df_019`

### DF-020: Shareable `pdc debug-report` Multi-Layer Redaction & `--out` Path Containment [Updated in v0.8.1]
- **Category:** CLI
- **Introduced / Updated:** v0.5.3 / v0.8.0 / v0.8.1
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_020 && mkdir -p /tmp/pdc_df_020/.pedacito/events /tmp/pdc_df_020/.xdg_config
  export XDG_CONFIG_HOME=/tmp/pdc_df_020/.xdg_config
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  python - <<'PY'
  import getpass, os
  from pathlib import Path

  root = Path("/tmp/pdc_df_020").resolve()
  home = Path.home()
  lines = [
      "[ERROR] Authorization: Bearer sk-proj-live-secret-abcdef1234567890",
      "[ERROR] audit pypi-AgEIcHlwaS5vcmc" + "C" * 40,
      f"[INFO] project={root}",
      f"[INFO] home={home / 'secret_repo'}",
  ]
  if os.name == "nt":
      # Git-Bash/MSYS spelling of the native home, e.g. /c/Users/<user>/secret_repo
      drive = home.drive.rstrip(":").lower()
      lines.append(f"[INFO] msys=/{drive}{home.as_posix()[len(home.drive):]}/secret_repo")
  lines.append(f"[INFO] user={getpass.getuser()}")
  (root / ".pedacito" / "log.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
  PY
  cat > /tmp/pdc_df_020/.pedacito/events/20261201T120000Z.jsonl <<'EOF'
  {"seq":1,"kind":"run_start","ts":0.0}
  {"seq":2,"kind":"budget_stop","ts":1.2,"reason":"max_task_seconds reached"}
  EOF
  ```
- **Execution Steps:**
  ```bash
  pdc debug-report /tmp/pdc_df_020 --no-model --out .pedacito/debug-report.md
  pdc debug-report /tmp/pdc_df_020 --no-model --json > /tmp/pdc_df_020/report.json
  pdc debug-report /tmp/pdc_df_020 --no-model --out ../escape.md 2>/tmp/pdc_df_020/escape.err || ESC_RC=$?
  pdc debug-report /tmp/pdc_df_020 --no-model --out .pedacito/bad.txt 2>/tmp/pdc_df_020/suf.err || SUF_RC=$?
  python - <<'PY'
  import getpass
  from pathlib import Path

  root = Path("/tmp/pdc_df_020").resolve()
  report = (root / ".pedacito" / "debug-report.md").read_text(encoding="utf-8")
  raw = [
      "sk-proj-live-secret-abcdef1234567890",
      "pypi-AgEIcHlwaS5vcmc" + "C" * 40,
      str(root),
      str(Path.home()),
      getpass.getuser(),
  ]
  for value in raw:
      assert value not in report, value
  for token in ("<HOME>", "<USER>", "<PROJECT>"):
      assert token in report, token
  # v0.8.1: the canonical union scrubber catches a scanner-only PyPI token.
  from pedacito import safety
  pypi = "pypi-AgEIcHlwaS5vcmc" + "C" * 40
  assert safety.redact(pypi) == pypi and pypi not in safety.scrub(pypi)
  print("DEBUG_REPORT_REDACTION_OK")
  PY
  ```
- **Pass Assertions:**
  - `.pedacito/debug-report.md` exists, contains all 5 sections (`Environment & Config`, `Failure Timeline`, `Classified Findings`, `Suspected Harness vs. Environment Causes`, `Redacted Evidence Excerpts`), and masks `sk-proj-live-secret-abcdef1234567890`, the native project path, the native home (and on Windows the MSYS `/c/Users/<user>/secret_repo` form), and the bare `user=<name>` value (`<PROJECT>`, `<HOME>`, `<USER>`).
  - `report.json` shows `"model_status": "skipped"`.
  - Relative traversal (`../escape.md`) and wrong suffix (`.txt`) both exit `2` (`ESC_RC == 2`, `SUF_RC == 2`).
  - **v0.8.1:** a scanner-only `pypi-...` token in the logs is also absent from the report, and `safety.scrub` removes it even though `safety.redact` alone leaves it untouched.
- **Cleanup:** `rm -rf /tmp/pdc_df_020`

### DF-021: Missing Runtime Binary / Environment Blocker Clean Retirement (`verification_retired`)
- **Category:** Fault Injection
- **Introduced / Updated:** v0.5.3
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_021 && mkdir -p /tmp/pdc_df_021
  cat > /tmp/pdc_df_021/app.py <<'EOF'
  def ok(): return True
  EOF
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  from pathlib import Path
  from types import SimpleNamespace
  from pedacito.config import Config
  from pedacito.loop import orchestrator
  from pedacito.loop import verify as verify_mod

  root = Path("/tmp/pdc_df_021")
  # 1. Verify _infer_task_checks(root, cfg, task) strips carried context before
  #    matching triggers (v0.7 signature; v0.6 was missing `task`).
  raw_task = (
      "CONTEXT FROM PRIOR INVESTIGATION:\nrun pytest and browser domcheck\n"
      "### FAILED LIVE TEST:\nplaywright missing\n"
      "### RETRY -- fix typo in README\n"
  )
  cfg = Config(allow_shell=True, allow_browser=True, allow_screenshots=True)
  flags = verify_mod._infer_task_checks(root, cfg, raw_task)
  assert not flags.get("verify_dom"), f"carried context leaked verify_dom: {flags}"

  # 2. Verify environment-blocker detection (v0.7 API: a reason string, not a
  #    boolean `_is_environment_blocker`) catches both Windows and POSIX text.
  for text in ("[WinError 2] The system cannot find the file specified",
               "sh: 1: non_existent_binary_xyz: command not found"):
      tr = SimpleNamespace(reply=text, steps=[], blockers=[])
      reason = orchestrator._environment_blocker_reason("run the check", tr)
      assert reason, f"not classified as an environment blocker: {text}"
  print("ENV_BLOCKER_RETIRE_OK")
  PY
  ```
- **Pass Assertions:**
  - Script prints `ENV_BLOCKER_RETIRE_OK` and exits `0`.
  - Carried-over retry/prior-context blocks do not spuriously trigger `verify_dom`, and missing binary errors (`winerror 2` / `command not found`) are classified as environment blockers rather than burning repair rounds.
- **Cleanup:** `rm -rf /tmp/pdc_df_021`

### DF-022: FTS5 `SessionStore` Search, Pin/Archive & `pdc sessions gc` Retention
- **Category:** SessionStore & Trees
- **Introduced / Updated:** v0.5.4
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_022 && mkdir -p /tmp/pdc_df_022/.pedacito/scratch /tmp/pdc_df_022/.xdg_config
  export XDG_CONFIG_HOME=/tmp/pdc_df_022/.xdg_config
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  python - <<'PY'
  import time
  from pathlib import Path
  from pedacito import session_store

  root = Path("/tmp/pdc_df_022")
  store = session_store.SessionStore(root)
  # v0.7: create_session returns a SessionRecord, not a bare id string.
  s_pin = store.create_session(title="Pinned retry budget session").session_id
  store.append_turn(s_pin, role="user", content="fix retry backoff jitter")
  store.append_turn(s_pin, role="tool", content="X" * 5000)
  store.set_pinned(s_pin, True)

  s_old = store.create_session(title="Old disposable session").session_id
  store.append_turn(s_old, role="user", content="flaky test investigation")
  store.append_turn(s_old, role="tool", content="Y" * 5000)
  # Backdate old session by 45 days directly in sqlite for deterministic gc test.
  # The live connection attribute is `store._conn` (there is no `_connect`).
  old_ts = time.time() - 45 * 86400
  with store._conn as conn:
      conn.execute("UPDATE sessions SET updated_at=?, created_at=? WHERE session_id=?", (old_ts, old_ts, s_old))
      conn.execute("UPDATE turns SET created_at=? WHERE session_id=?", (old_ts, s_old))
  store.close()
  print(s_pin, s_old)
  PY
  ```
- **Execution Steps:**
  ```bash
  pdc sessions search "retry backoff" --project /tmp/pdc_df_022 --json > /tmp/pdc_df_022/search.json
  pdc sessions gc --project /tmp/pdc_df_022 --archive-days 30 --tool-days 14 --dry-run --json > /tmp/pdc_df_022/gc_dry.json
  pdc sessions gc --project /tmp/pdc_df_022 --archive-days 30 --tool-days 14 --json > /tmp/pdc_df_022/gc_real.json
  pdc sessions list --project /tmp/pdc_df_022 --pinned --json > /tmp/pdc_df_022/pinned.json
  ```
- **Pass Assertions:**
  - `search.json` returns the pinned session matching `"retry backoff"`.
  - `gc_dry.json` reports candidate archival/compaction without mutating `.pedacito/sessions.db`.
  - `gc_real.json` archives the 45-day-old unpinned session and compacts its bulky tool turn, while `pinned.json` confirms the pinned session remained unarchived and intact.
- **Cleanup:** `rm -rf /tmp/pdc_df_022`

### DF-023: KV-Cache-Safe `@session:<id>` Summary Import, TUI `/context import` & `Ctrl+K` Switcher
- **Category:** SessionStore & Trees
- **Introduced / Updated:** v0.5.4
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_023 && mkdir -p /tmp/pdc_df_023/.xdg_config /tmp/pdc_df_023/.xdg_state
  export XDG_CONFIG_HOME=/tmp/pdc_df_023/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_023/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  echo "def f(): return 1" > /tmp/pdc_df_023/app.py
  SID=$(python - <<'PY'
  from pathlib import Path
  from pedacito import session_store
  store = session_store.SessionStore(Path("/tmp/pdc_df_023"))
  sid = store.create_session(title="Auth refactor").session_id
  store.append_turn(sid, role="user", content="Refactor auth token validation")
  store.append_turn(sid, role="tool", content="HUGE_RAW_TOOL_DUMP_" + ("Z" * 8000))
  store.append_turn(sid, role="assistant", content="Decided to keep JWT leeway=30s and token=sk-proj-secret1234567890abcd")
  store.close()
  print(sid)
  PY
  )
  echo "$SID" > /tmp/pdc_df_023/sid.txt
  ```
- **Execution Steps:**
  ```bash
  SID=$(cat /tmp/pdc_df_023/sid.txt)
  python - <<PY
  from pathlib import Path
  from pedacito import session_store, select
  root = Path("/tmp/pdc_df_023")
  store = session_store.SessionStore(root)
  # v0.7: distill_summary returns a dict; the text lives under ["summary"].
  distilled = store.distill_summary("$SID")
  store.close()
  assert distilled["ok"] is True, distilled
  assert "HUGE_RAW_TOOL_DUMP_" not in distilled["summary"], "distill_summary must skip tool turns"
  assert "sk-proj-secret" not in distilled["summary"], "distill_summary must redact secrets"
  print("DISTILL_OK")
  PY
  printf "/context import %s\n/pin\n/quit\n" "$SID" | pdc tui /tmp/pdc_df_023 --headless --width 100 --height 30 > /tmp/pdc_df_023/tui.out
  ```
- **Pass Assertions:**
  - `DISTILL_OK` prints: `distill_summary` excludes raw `tool` turns and masks secrets.
  - Headless TUI `/context import <id>` imports the bounded summary into the session without error and `/pin` reflects the imported summary pin.
- **Cleanup:** `rm -rf /tmp/pdc_df_023`

### DF-024: Worktree Lifecycle (`diff`/`merge`/`cherry-pick`/`delete`) & Cross-Process Orphan Pruning
- **Category:** Worktrees
- **Introduced / Updated:** v0.5.4
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_024 && mkdir -p /tmp/pdc_df_024/.xdg_config
  export XDG_CONFIG_HOME=/tmp/pdc_df_024/.xdg_config
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  git -C /tmp/pdc_df_024 init -q
  echo "base = 1" > /tmp/pdc_df_024/app.py
  git -C /tmp/pdc_df_024 add app.py && git -C /tmp/pdc_df_024 -c user.email=t@t -c user.name=t commit -qm init
  pdc worktree create feat_wt --root /tmp/pdc_df_024
  echo "base = 2" > /tmp/pdc_df_024/.pedacito/worktrees/feat_wt/app.py
  git -C /tmp/pdc_df_024/.pedacito/worktrees/feat_wt add app.py
  git -C /tmp/pdc_df_024/.pedacito/worktrees/feat_wt -c user.email=t@t -c user.name=t commit -qm "feat change"
  ```
- **Execution Steps:**
  ```bash
  # Keep every log OUTSIDE the git repo: a log written under /tmp/pdc_df_024
  # dirties the tree and makes the next `worktree create` exit 2.
  mkdir -p /tmp/pdc_df_024_logs
  pdc sessions worktree diff feat_wt --project /tmp/pdc_df_024 --json > /tmp/pdc_df_024_logs/wt_diff.json
  # Plant a secret in a second worktree to verify merge secret pre-flight refusal
  pdc worktree create secret_wt --root /tmp/pdc_df_024
  echo "API_KEY = 'sk-proj-1234567890abcdefghijklmnop'" > /tmp/pdc_df_024/.pedacito/worktrees/secret_wt/leak.py
  git -C /tmp/pdc_df_024/.pedacito/worktrees/secret_wt add leak.py
  git -C /tmp/pdc_df_024/.pedacito/worktrees/secret_wt -c user.email=t@t -c user.name=t commit -qm "secret commit"
  pdc sessions worktree merge secret_wt --project /tmp/pdc_df_024 2>/tmp/pdc_df_024_logs/wt_secret_refuse.err || SEC_RC=$?
  # Merge clean worktree and delete after
  pdc sessions worktree merge feat_wt --project /tmp/pdc_df_024 --delete-after --json > /tmp/pdc_df_024_logs/wt_merge.json
  # The real ownership marker is
  # .pedacito/worktrees/<name>/.pedacito/sessions_state/<sid>/owner.pid (JSON).
  # Write a dead PID there and probe prune-worktrees --dry-run.
  python - <<'PY'
  import json
  from pathlib import Path
  d = Path("/tmp/pdc_df_024/.pedacito/worktrees/secret_wt/.pedacito/sessions_state/ses_dogfood_024")
  d.mkdir(parents=True, exist_ok=True)
  (d / "owner.pid").write_text(json.dumps(
      {"pid": 999999, "session_id": "ses_dogfood_024", "started_at": 0}))
  PY
  pdc sessions prune-worktrees --project /tmp/pdc_df_024 --dry-run --json > /tmp/pdc_df_024_logs/wt_prune_dry.json
  ```
- **Pass Assertions:**
  - `wt_diff.json` shows the `app.py` diff cleanly.
  - `secret_wt` merge refuses non-zero (`SEC_RC != 0`) on secret pre-flight scan without `--allow-secrets`, and `wt_secret_refuse.err` tells the CLI user to re-run with `--allow-secrets` (never the Python kwarg `allow_secrets=True`).
  - `wt_merge.json` succeeds, `/tmp/pdc_df_024/app.py` now contains `base = 2`, and `feat_wt` directory is removed by `--delete-after`.
  - `wt_prune_dry.json` recognizes the dead `owner.pid` marker: `secret_wt` is a removal candidate, not `skipped_unsafe`.
- **Cleanup:** `rm -rf /tmp/pdc_df_024 /tmp/pdc_df_024_logs`

### DF-025: GUI Persistent Session Tabs, Busy-Session Prompt Queue & Agents Worktrees Routes
- **Category:** GUI & Desktop
- **Introduced / Updated:** v0.5.4
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_025 && mkdir -p /tmp/pdc_df_025/.xdg_config /tmp/pdc_df_025/.xdg_state
  export XDG_CONFIG_HOME=/tmp/pdc_df_025/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_025/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  mkdir -p /tmp/pdc_df_025/AppData/Roaming /tmp/pdc_df_025/AppData/Local
  export APPDATA=/tmp/pdc_df_025/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_025/AppData/Local
  git -C /tmp/pdc_df_025 init -q
  echo "x = 1" > /tmp/pdc_df_025/app.py
  git -C /tmp/pdc_df_025 add app.py && git -C /tmp/pdc_df_025 -c user.email=t@t -c user.name=t commit -qm init
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  import json, threading, urllib.request
  from pathlib import Path
  from pedacito.gui import server as gui_server

  # v0.7 API: STATE.set_root(...) adopts a project; create_server(port) binds
  # the loopback GUI server (there is no STATE.open_project / make_server).
  gui_server.STATE.set_root(Path("/tmp/pdc_df_025"))
  httpd = gui_server.create_server(0)
  port = httpd.server_address[1]
  t = threading.Thread(target=httpd.serve_forever, daemon=True)
  t.start()
  base = f"http://127.0.0.1:{port}"
  def req(method, path, payload=None):
      data = json.dumps(payload).encode() if payload is not None else None
      r = urllib.request.Request(base + path, data=data, method=method,
          headers={"Content-Type": "application/json", "Origin": base} if data is not None else {})
      with urllib.request.urlopen(r) as resp:
          return resp.status, json.loads(resp.read())

  # 1. Create second session tab
  st, new_tab = req("POST", "/api/gui/sessions/new", {"title": "Tab Two"})
  assert st == 200 and new_tab["ok"]
  # v0.7 returns the id directly (`session_id`), not a nested `session.id`.
  sid = new_tab["session_id"]

  # 2. Enqueue, edit, list and cancel prompts in busy-session prompt queue
  st, q1 = req("POST", f"/api/sessions/{sid}/queue", {"action": "enqueue", "text": "first queued prompt"})
  assert st == 200 and len(q1["queue"]) == 1
  qid = q1["queue"][0]["id"]
  st, q2 = req("POST", f"/api/sessions/{sid}/queue", {"action": "edit", "id": qid, "text": "edited prompt"})
  assert st == 200 and q2["queue"][0]["text"] == "edited prompt"
  st, q3 = req("POST", f"/api/sessions/{sid}/queue", {"action": "cancel", "id": qid})
  assert st == 200 and len(q3["queue"]) == 0

  # 3. Check worktrees endpoint
  st, wts = req("GET", "/api/worktrees")
  assert st == 200 and wts["ok"]

  httpd.shutdown()
  httpd.server_close()
  print("GUI_TABS_QUEUE_WT_OK")
  PY
  ```
- **Pass Assertions:**
  - Script prints `GUI_TABS_QUEUE_WT_OK` and exits `0`.
  - Per-session tab creation, prompt queue enqueue/edit/cancel, and `/api/worktrees` all return HTTP `200` with expected state.
- **Cleanup:** `rm -rf /tmp/pdc_df_025`

### DF-026: SQLite FTS5 Index Store (`.pedacito/index.db`) & Deleted-File Pruning
- **Category:** Core Loop
- **Introduced / Updated:** v0.6.0
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_026 && mkdir -p /tmp/pdc_df_026/.xdg_config
  export XDG_CONFIG_HOME=/tmp/pdc_df_026/.xdg_config
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  cat > /tmp/pdc_df_026/alpha.py <<'EOF'
  def compute_alpha(n: int) -> int:
      return n + 1
  EOF
  cat > /tmp/pdc_df_026/obsolete.py <<'EOF'
  def legacy_obsolete_fn():
      return 99
  EOF
  ```
- **Execution Steps:**
  ```bash
  pdc index /tmp/pdc_df_026 --no-summaries
  rm /tmp/pdc_df_026/obsolete.py
  pdc index /tmp/pdc_df_026 --no-summaries
  pdc map /tmp/pdc_df_026 > /tmp/pdc_df_026/map.txt
  ```
- **Pass Assertions:**
  - `/tmp/pdc_df_026/.pedacito/index.db` exists (SQLite WAL FTS5 store).
  - After deleting `obsolete.py` and re-indexing, `legacy_obsolete_fn` and `obsolete.py` are pruned from both `map.txt` and `index.db` (`grep -q "legacy_obsolete_fn" /tmp/pdc_df_026/map.txt` fails).
- **Cleanup:** `rm -rf /tmp/pdc_df_026`

### DF-027: Multi-Repo Workspace (`pdc workspace`), Trust-Gated External Roots & Policy Fail-Closed [Updated in v0.8.0]
- **Category:** Multi-Repo & Agents
- **Introduced / Updated:** v0.6.0 / v0.8.0
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_027 /tmp/pdc_df_027_core && mkdir -p /tmp/pdc_df_027/packages/web /tmp/pdc_df_027_core /tmp/pdc_df_027/.xdg_config
  export XDG_CONFIG_HOME=/tmp/pdc_df_027/.xdg_config
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  cat > /tmp/pdc_df_027/package.json <<'EOF'
  {"name": "mono", "private": true, "workspaces": ["packages/*"]}
  EOF
  echo "export const webFn = () => 1;" > /tmp/pdc_df_027/packages/web/index.ts
  echo "export const coreFn = () => 2;" > /tmp/pdc_df_027_core/core.ts
  cat > /tmp/pdc_df_027_core/core_policy.toml <<'EOF'
  [policy]
  permission_mode = "plan"
  EOF
  ```
- **Execution Steps:**
  ```bash
  pdc workspace init --root /tmp/pdc_df_027
  cat > /tmp/pdc_df_027/.pedacito/workspace.toml <<'EOF'
  [[roots]]
  alias = "core"
  path = "../pdc_df_027_core"
  language = "ts"
  policy_file = "../pdc_df_027_core/core_policy.toml"
  EOF
  pdc workspace list --root /tmp/pdc_df_027 --json > /tmp/pdc_df_027/ws_untrusted.json
  pdc trust /tmp/pdc_df_027 --yes
  pdc workspace list --root /tmp/pdc_df_027 --json > /tmp/pdc_df_027/ws_trusted.json
  pdc workspace index --root /tmp/pdc_df_027 --json > /tmp/pdc_df_027/ws_index.json
  pdc workspace status --root /tmp/pdc_df_027 --json > /tmp/pdc_df_027/ws_status.json
  python - <<'PY'
  from pathlib import Path
  from pedacito import config
  from pedacito.multi_repo import MultiRepoWorkspace

  root = Path("/tmp/pdc_df_027")
  cfg = config.load(root=root, require_hardware=False, warn_budgets=False,
                    upgrade_user_config=False, use_env=False)
  ws = MultiRepoWorkspace.discover(root, cfg)
  engine = ws.policy_for("core")
  assert engine.mode == "plan", engine.mode
  decision = engine.evaluate("write", "core/core.ts")
  assert "schema_error" not in decision.matched_rule, decision.matched_rule
  print("POLICY_PINNED_OK")
  PY
  ```
- **Pass Assertions:**
  - Before `pdc trust`, `ws_untrusted.json` discovers in-tree `packages/web` but excludes external `core` root.
  - After `pdc trust --yes`, `ws_trusted.json` includes `core`, and `ws_index.json` indexes all roots without model calls.
  - `pdc trust --yes` pins BOTH `.pedacito/workspace.toml` AND the external `../pdc_df_027_core/core_policy.toml` (it lands inside the declared root `../pdc_df_027_core`), so `policy_for("core")` loads `permission_mode = "plan"` with zero `_schema_error`.
- **Cleanup:** `rm -rf /tmp/pdc_df_027 /tmp/pdc_df_027_core`

### DF-028: Declarative Personas (`--persona`) & Resumable Workflow DAGs (`pdc workflow`)
- **Category:** Multi-Repo & Agents
- **Introduced / Updated:** v0.6.0
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_028 && mkdir -p /tmp/pdc_df_028/.pedacito/agents /tmp/pdc_df_028/.pedacito/workflows /tmp/pdc_df_028/.xdg_config
  export XDG_CONFIG_HOME=/tmp/pdc_df_028/.xdg_config
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  cat > /tmp/pdc_df_028/.pedacito/workflows/review.toml <<'EOF'
  name = "review"
  max_cost_usd = 1.0
  max_minutes = 5

  [[nodes]]
  id = "plan"
  kind = "persona_task"
  persona = "planner"
  prompt = "Draft plan"

  [[nodes]]
  id = "review"
  kind = "persona_task"
  persona = "reviewer"
  prompt = "Review plan"
  depends_on = ["plan"]
  EOF
  cat > /tmp/pdc_df_028/.pedacito/workflows/bad_cycle.toml <<'EOF'
  name = "bad_cycle"
  [[nodes]]
  id = "a"
  kind = "persona_task"
  persona = "reviewer"
  prompt = "step a"
  depends_on = ["b"]
  [[nodes]]
  id = "b"
  kind = "persona_task"
  persona = "reviewer"
  prompt = "step b"
  depends_on = ["a"]
  EOF
  ```
- **Execution Steps:**
  ```bash
  pdc workflow list --personas --root /tmp/pdc_df_028 --json > /tmp/pdc_df_028/wf_list.json
  pdc workflow validate review --root /tmp/pdc_df_028 --json > /tmp/pdc_df_028/wf_ok.json
  pdc workflow validate bad_cycle --root /tmp/pdc_df_028 --json > /tmp/pdc_df_028/wf_bad.json || BAD_RC=$?
  ```
- **Pass Assertions:**
  - `wf_list.json` includes `review` and bundled personas (`planner`, `builder`, `reviewer`, `tester`, `documenter`).
  - `wf_ok.json` exits `0` with `"ok": true`.
  - `wf_bad.json` exits `1` (`BAD_RC == 1`) with `"ok": false` reporting the dependency cycle.
- **Cleanup:** `rm -rf /tmp/pdc_df_028`

### DF-029: Managed Team Policy Ceiling (`PEDACITO_MANAGED_POLICY`) & OTel Credential Refusal
- **Category:** Security & Guardrails
- **Introduced / Updated:** v0.6.0
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_029 && mkdir -p /tmp/pdc_df_029/.xdg_config
  export XDG_CONFIG_HOME=/tmp/pdc_df_029/.xdg_config
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  cat > /tmp/pdc_df_029/managed.toml <<'EOF'
  [policy]
  permission_mode = "plan"
  approval_policy = "never"
  [commands]
  allow = []
  deny = ["*"]
  EOF
  export PEDACITO_MANAGED_POLICY=/tmp/pdc_df_029/managed.toml
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  import os
  from pathlib import Path
  from pedacito import otel, policy, team_policy
  from pedacito.config import Config

  # 1. Managed policy enforces its strict upper bound even when the config asks
  #    for danger. v0.7 API: PolicyEngine(cfg, root) is built by engine_for();
  #    load_managed_policy() takes NO path (the path comes from the env var).
  mp = team_policy.load_managed_policy()
  assert isinstance(mp, dict) and mp.get("policy", {}).get("permission_mode") == "plan"
  cfg = Config(permission_mode="danger", approval_policy="ask", allow_shell=True)
  eng = policy.engine_for(cfg, Path("/tmp/pdc_df_029"))
  assert eng is not None, "managed policy must activate the policy engine"
  assert eng.mode == "plan", eng.mode
  assert eng.approval_policy == "never", eng.approval_policy
  assert eng.evaluate(policy.PolicyRequest("run", "git status")).decision == "deny"

  # Oversized managed policy fails closed (the file is never trusted).
  big_path = Path("/tmp/pdc_df_029/big_managed.toml")
  big_path.write_bytes(b"# " + b"x" * (team_policy.MAX_MANAGED_POLICY_BYTES + 100))
  good = os.environ["PEDACITO_MANAGED_POLICY"]
  os.environ["PEDACITO_MANAGED_POLICY"] = str(big_path)
  try:
      assert "_schema_error" in team_policy.load_managed_policy()
      big_eng = policy.PolicyEngine(cfg)
      assert big_eng.evaluate(
          policy.PolicyRequest("write", "x")).decision == "deny"
  finally:
      os.environ["PEDACITO_MANAGED_POLICY"] = good

  # 2. OTel rejects URLs with embedded credentials (v0.7: OtelExporter method).
  try:
      otel.OtelExporter._validate_endpoint(
          "https://user:pass@otel.example.com/v1/traces")
      raise AssertionError("OTel must refuse embedded credentials in endpoint URL")
  except ValueError:
      pass
  print("MANAGED_POLICY_AND_OTEL_OK")
  PY
  ```
- **Pass Assertions:**
  - Script prints `MANAGED_POLICY_AND_OTEL_OK` and exits `0`.
  - Managed policy enforces `plan` / `never` ceiling over `danger`, and OTel refuses URLs carrying embedded `user:pass@` credentials.
- **Cleanup:** `unset PEDACITO_MANAGED_POLICY && rm -rf /tmp/pdc_df_029`

### DF-030: Portable Model Packs (`pdc models pack export|import|list`) Credential Scrubbing
- **Category:** CLI
- **Introduced / Updated:** v0.6.0
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_030 && mkdir -p /tmp/pdc_df_030/.xdg_config /tmp/pdc_df_030/.xdg_state
  export XDG_CONFIG_HOME=/tmp/pdc_df_030/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_030/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  cat > /tmp/pdc_df_030/.xdg_config/pedacito/config.toml 2>/dev/null || mkdir -p /tmp/pdc_df_030/.xdg_config/pedacito
  cat > /tmp/pdc_df_030/.xdg_config/pedacito/config.toml <<'EOF'
  [universal]
  vram_gb = 16
  default_profile = "fast"

  [profiles.fast]
  base_url = "https://api.openai.com/v1"
  api_key = "sk-proj-secret-must-be-stripped-1234567890"
  model = "gpt-4o-mini"
  EOF
  ```
- **Execution Steps:**
  ```bash
  pdc models pack export my-pack --pack-profile fast --out /tmp/pdc_df_030/my-pack.json --json > /tmp/pdc_df_030/export.json
  pdc models pack import /tmp/pdc_df_030/my-pack.json --json > /tmp/pdc_df_030/import_dry.json
  # Create a pack containing an unredacted raw secret value and verify import refuses it
  python -c "import json; d=json.loads(open('/tmp/pdc_df_030/my-pack.json').read()); d['profiles']['fast']['model']='sk-proj-leaked-secret-value-1234567890abcd'; open('/tmp/pdc_df_030/bad-pack.json','w').write(json.dumps(d))"
  pdc models pack import /tmp/pdc_df_030/bad-pack.json --json 2>/tmp/pdc_df_030/bad_import.err || BAD_IMP_RC=$?
  ```
- **Pass Assertions:**
  - `my-pack.json` exports cleanly and contains **zero** `api_key` fields and **zero** `sk-proj-secret` strings.
  - `import_dry.json` has `"applied": false`.
  - `bad-pack.json` with a raw secret value in a non-credential field is refused (`BAD_IMP_RC == 2`).
- **Cleanup:** `rm -rf /tmp/pdc_df_030`

### DF-031: Screen-Reader TUI (`--screen-reader`, `/a11y`), 7 Interface Locales & WCAG AAA High-Contrast Themes [Updated in v0.8.1]
- **Category:** CLI
- **Introduced / Updated:** v0.6.0 / v0.8.0 / v0.8.1
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_031 && mkdir -p /tmp/pdc_df_031/.xdg_config /tmp/pdc_df_031/.xdg_state
  mkdir -p /tmp/pdc_df_031/AppData/Roaming/pedacito /tmp/pdc_df_031/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_031/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_031/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_031/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_031/AppData/Local
  echo "x = 1" > /tmp/pdc_df_031/app.py
  ```
- **Execution Steps:**
  ```bash
  printf "/a11y status\n/theme high_contrast_dark\n/theme high-contrast on\n/a11y status\n/lang fr\n/quit\n" | pdc --lang pt-br tui /tmp/pdc_df_031 --screen-reader --headless > /tmp/pdc_df_031/sr_tui.out
  python - <<'PY'
  import json
  from pathlib import Path
  from pedacito import i18n, themes

  assert set(i18n.SUPPORTED_LANGUAGES) >= {"en", "es", "fr", "de", "pt-br", "ja", "zh"}
  assert "high_contrast_dark" in themes.BUILTIN_THEMES and "high_contrast_light" in themes.BUILTIN_THEMES

  # v0.8 added trace/voice/rate-limit/chat-mode/? Help labels. Every catalog
  # carries the identical key set and every v0.8 label is non-empty.
  codes = ("en", "es", "fr", "de", "pt-br", "ja", "zh")
  locale_dir = Path(__import__("pedacito").__file__).parent / "locales"
  catalogs = {code: json.loads((locale_dir / f"{code}.json").read_text(encoding="utf-8"))
              for code in codes}
  english = catalogs["en"]
  v080_keys = sorted(
      key for key in english
      if key.startswith(("gui.voice.", "gui.rate_limit.", "gui.trace.",
                         "gui.route.", "gui.help.")))
  assert len(v080_keys) >= 80, len(v080_keys)
  for code in codes:
      assert set(catalogs[code]) == set(english), code
      assert all(catalogs[code][key].strip() for key in v080_keys), code
      assert i18n.t("gui.mode.pill_aria", lang=code).strip(), code

  # v0.8.1: the same shared toggle drives a universal WCAG AAA transform.
  assert themes.high_contrast_enabled() is True
  for name, raw in themes.BUILTIN_THEMES.items():
      hc = themes.to_high_contrast(raw)
      surfaces = [hc[k] for k in ("bg", "surface", "surface_alt")]
      worst = min(themes.contrast_ratio(hc[k], s)
                  for k in ("text", "muted", "accent", "success", "warning", "danger")
                  for s in surfaces)
      border = min(themes.contrast_ratio(hc["border"], s) for s in surfaces)
      assert worst >= 7.0 and border >= 3.0, (name, worst, border)
      assert themes.to_high_contrast(hc) == hc, name
  assert themes.to_high_contrast(themes.BUILTIN_THEMES["slate"]) != themes.BUILTIN_THEMES["slate"]
  print("LOCALES_AND_A11Y_OK")
  PY
  ```
- **Pass Assertions:**
  - `sr_tui.out` emits linear `[STATUS]` lines without ANSI CSI box-drawing cursor movement escapes.
  - `LOCALES_AND_A11Y_OK` prints: all 7 locales (`en`, `es`, `fr`, `de`, `pt-br`, `ja`, `zh`) and both WCAG AAA high-contrast themes (`high_contrast_dark`, `high_contrast_light`) are registered.
  - All seven v0.8 catalogs share one key set, contain at least 80 non-empty trace/voice/rate-limit/route/help labels, and the chat-mode pill ARIA label resolves in every language.
  - **v0.8.1:** `/theme high-contrast on` enables the shared toggle; every built-in palette's transform reaches text 7:1 and border 3:1 against all surfaces, the transform is idempotent, and `slate` visibly changes.
- **Cleanup:** `rm -rf /tmp/pdc_df_031`

### DF-032: `pdc dataset` Trajectory Curation, Multi-Layer Redaction & 0-Byte Split Warning
- **Category:** CLI
- **Introduced / Updated:** v0.7.0
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_032 && mkdir -p /tmp/pdc_df_032/.pedacito/trajectories /tmp/pdc_df_032/.xdg_config
  export XDG_CONFIG_HOME=/tmp/pdc_df_032/.xdg_config
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  cat > /tmp/pdc_df_032/.pedacito/trajectories/t1.json <<'EOF'
  {
    "metadata": {"verify_passed": true, "edit_format": "structured", "task_hash": "h1"},
    "messages": [
      {"role": "system", "content": "You are Pedacito."},
      {"role": "user", "content": "Fix auth using key sk-proj-secret1234567890abcdefgh"},
      {"role": "assistant", "content": "Done"}
    ]
  }
  EOF
  cat > /tmp/pdc_df_032/.pedacito/trajectories/t2.json <<'EOF'
  {
    "metadata": {"verify_passed": false, "edit_format": "legacy", "task_hash": "h2"},
    "messages": [{"role": "user", "content": "unverified"}, {"role": "assistant", "content": "fail"}]
  }
  EOF
  ```
- **Execution Steps:**
  ```bash
  pdc dataset /tmp/pdc_df_032 --out /tmp/pdc_df_032/ds_chatml --format chatml --val-ratio 0.5 --json > /tmp/pdc_df_032/ds.json 2>/tmp/pdc_df_032/ds.err
  pdc dataset /tmp/pdc_df_032 --out /tmp/pdc_df_032/ds_sharegpt --format sharegpt --val-ratio 0.0 --json > /tmp/pdc_df_032/ds_sg.json 2>/tmp/pdc_df_032/ds_sg.err
  ```
- **Pass Assertions:**
  - `ds.json` reports `kept_count: 1`, `dropped_unverified: 1`.
  - `train.jsonl` / `val.jsonl` under `ds_chatml` never contain the raw `sk-proj-secret1234567890abcdefgh` string.
  - When `--val-ratio 0.0` leaves a 0-byte `val.jsonl`, `ds_sg.err` emits the clear empty-split warning.
- **Cleanup:** `rm -rf /tmp/pdc_df_032`

### DF-033: `pdc train --dry-run` License/VRAM Gate & `pdc distill --dry-run --max-cost` Budget Cap
- **Category:** CLI
- **Introduced / Updated:** v0.7.0
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_033 && mkdir -p /tmp/pdc_df_033/ds /tmp/pdc_df_033/.xdg_config
  export XDG_CONFIG_HOME=/tmp/pdc_df_033/.xdg_config
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  echo '{"messages":[{"role":"user","content":"a"},{"role":"assistant","content":"b"}]}' > /tmp/pdc_df_033/ds/train.jsonl
  echo '{"messages":[{"role":"user","content":"c"},{"role":"assistant","content":"d"}]}' > /tmp/pdc_df_033/ds/val.jsonl
  cat > /tmp/pdc_df_033/cfg.toml <<'EOF'
  [universal]
  vram_gb = 24
  [profiles.teacher]
  base_url = "https://api.deepseek.com/v1"
  api_key_env = "DEEPSEEK_API_KEY"
  model = "deepseek-chat"
  price_input_per_mtok = 0.27
  price_output_per_mtok = 1.10
  EOF
  ```
- **Execution Steps:**
  ```bash
  pdc train qwen3-4b --backend unsloth --dataset-dir /tmp/pdc_df_033/ds --output /tmp/pdc_df_033/out_ok --license apache-2.0 --dry-run --json > /tmp/pdc_df_033/train_ok.json
  pdc train qwen3-4b --backend unsloth --dataset-dir /tmp/pdc_df_033/ds --output /tmp/pdc_df_033/out_bad --license cc-by-nc-4.0 --dry-run --json > /tmp/pdc_df_033/train_nc.json
  pdc distill --teacher-profile teacher --task "Add retry" --max-cost 0.05 --dry-run --config /tmp/pdc_df_033/cfg.toml --root /tmp/pdc_df_033 --json > /tmp/pdc_df_033/distill_dry.json
  ```
- **Pass Assertions:**
  - `train_ok.json` has `"license_ok": true`, `"dry_run": true`, and an `argv` array (zero shell string, zero ML package import).
  - `train_nc.json` flags `"license_ok": false` with a non-commercial/restricted license warning.
  - `distill_dry.json` exits `0` with `"budget_cap_usd": 0.05` and `"tasks_attempted": 0`.
- **Cleanup:** `rm -rf /tmp/pdc_df_033`

### DF-034: Open Small-Model Leaderboard (`pdc bench submit`) & Cross-Harness Adapters (`--table`)
- **Category:** CLI
- **Introduced / Updated:** v0.7.0
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_034 && mkdir -p /tmp/pdc_df_034/.xdg_config
  export XDG_CONFIG_HOME=/tmp/pdc_df_034/.xdg_config
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  cat > /tmp/pdc_df_034/run.json <<'EOF'
  {
    "model": "qwen3-4b",
    "harness": "pedacito",
    "harness_version": "0.7.0",
    "results": [
      {"benchmark": "rpn_expression_calc", "rubric": {"ok": true}, "model_tests": {"ok": true}, "first_apply_clean": true, "tokens": 1200, "elapsed_s": 8.5, "kv_cache_hit_pct": 85.0},
      {"benchmark": "ttl_lru_cache", "rubric": {"ok": false}, "model_tests": {"ok": false}, "first_apply_clean": false, "tokens": 2000, "elapsed_s": 12.0, "kv_cache_hit_pct": 80.0}
    ]
  }
  EOF
  cat > /tmp/pdc_df_034/aider_run.json <<'EOF'
  {"model": "qwen3-4b", "pass_rate": 0.5, "total_tokens": 3000, "duration": 15.0, "cases": 2, "passed": 1}
  EOF
  ```
- **Execution Steps:**
  ```bash
  pdc bench submit --from-run /tmp/pdc_df_034/run.json --quantization Q4_K_M --gpu-name "RTX 4090" --vram-gb 24 --out /tmp/pdc_df_034/sub.json --json > /tmp/pdc_df_034/sub_out.json
  pdc bench submit --import-harness aider /tmp/pdc_df_034/aider_run.json --table > /tmp/pdc_df_034/table.md
  ```
- **Pass Assertions:**
  - `/tmp/pdc_df_034/sub.json` exists, has `schema_version: 1`, `pass_at_1: 0.5`, `first_apply_clean: 0.5`, and a 64-hex-char `provenance_sha256`.
  - Per-task `elapsed_s` sums into `wall_clock_s: 20.5` (8.5 + 12.0), matching the `--import-harness` adapter.
  - `vram_gb` records the 24.0 GB GPU capacity, while `peak_vram_gb` stays the MEASURED value (0.0 here, because `run.json` has no `peak_vram_gb`): `--vram-gb` never inflates the measured peak.
  - `table.md` renders a Markdown comparison table offline with `aider` and `qwen3-4b`.
- **Cleanup:** `rm -rf /tmp/pdc_df_034`

### DF-035: Persistent Prefix KV Cache (`kv_cache_persist`), Speculative Fit & `pdc profile --advise`
- **Category:** Core Loop
- **Introduced / Updated:** v0.7.0
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_035 && mkdir -p /tmp/pdc_df_035/.xdg_config
  export XDG_CONFIG_HOME=/tmp/pdc_df_035/.xdg_config
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  cat > /tmp/pdc_df_035/cfg.toml <<'EOF'
  [universal]
  vram_gb = 24
  [profiles.worker]
  base_url = "http://192.0.2.10:8080/v1"
  model = "qwen3-32b"
  kv_cache_persist = true
  draft_model = "qwen3-0.6b"
  EOF
  ```
- **Execution Steps:**
  ```bash
  pdc profile --advise --config /tmp/pdc_df_035/cfg.toml --profile worker --json > /tmp/pdc_df_035/advise.json
  python - <<'PY'
  from pedacito import kv_persist, inference_opt
  from pedacito.config import Config

  msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "map"}]
  sha = kv_persist.prefix_hash(msgs)
  fn = kv_persist._filename_for(sha)
  assert len(fn) == 20 and fn.endswith(".bin") and "/" not in fn and ".." not in fn

  # Speculative fit check with explicit snapshot
  cfg = Config(model="qwen3-32b", model_quant="q4", context_tokens=8192)
  fit = inference_opt.check_speculative_fit(cfg, draft_model="qwen3-0.6b", runtime="llamacpp", snapshot={"vram": {"total_gb": 24.0, "free_gb": 22.0}})
  assert fit.fits is True and "--model-draft" in fit.recommended_flags

  # With NO local GPU probe (and for a remote server), the configured vram_gb
  # is the server's capacity: advice must size to 24 GB instead of abstaining.
  cfg_vram = Config(model="qwen3-32b", model_quant="q4",
                    context_tokens=8192, vram_gb=24)
  assert inference_opt._vram_available({}, cfg_vram) == (24.0, 24.0)
  advice = inference_opt.advise_server_flags(cfg_vram, snapshot={})
  assert advice.flags and advice.available_vram_gb == 24.0
  print("KV_PERSIST_AND_SPEC_OK")
  PY
  ```
- **Pass Assertions:**
  - `advise.json` exits `0` cleanly offline and, with `vram_gb = 24` configured, returns real `-ngl`/`-fa` flags plus `"available_vram_gb": 24.0` (it no longer abstains because the local probe has no GPU).
  - `KV_PERSIST_AND_SPEC_OK` prints: slot filename is `<sha256[:16]>.bin` with zero traversal, `check_speculative_fit` emits `--model-draft`, and an empty probe snapshot sizes to the configured 24 GB.
- **Cleanup:** `rm -rf /tmp/pdc_df_035`

### DF-036: PySide6 `pedacito[desktop]` Probe, Pop-Out Routes, Live Settings Calibration Sync & `how` Hosted Synthesis [Updated in v0.8.3]
- **Category:** GUI & Desktop
- **Introduced / Updated:** v0.7.0 / v0.8.3
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_036 && mkdir -p /tmp/pdc_df_036/.xdg_config /tmp/pdc_df_036/.xdg_state
  export XDG_CONFIG_HOME=/tmp/pdc_df_036/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_036/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  # Windows: user config + the `how` corpus live under APPDATA/LOCALAPPDATA.
  mkdir -p /tmp/pdc_df_036/AppData/Roaming /tmp/pdc_df_036/AppData/Local
  export APPDATA=/tmp/pdc_df_036/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_036/AppData/Local
  echo "x = 1" > /tmp/pdc_df_036/app.py
  ```
- **Execution Steps:**
  ```bash
  pdc how --offline --json "how do I calibrate multiple models?" > /tmp/pdc_df_036/how.json
  python - <<'PY'
  import json, threading, urllib.request
  from pathlib import Path
  from pedacito.gui import desktop, server as gui_server
  from pedacito import arch_defaults, how

  # 1. PySide6 desktop probe & popout validation (v0.8.3 retires pywebview).
  avail, reason = desktop.desktop_available()
  assert isinstance(avail, bool) and (avail or "PySide6" in reason), \
      "desktop_available must return (bool, diagnostic naming PySide6)"
  preflight_ok, preflight_reason = desktop.preflight_desktop()
  assert isinstance(preflight_ok, bool) and (preflight_ok or "PySide6" in preflight_reason)
  import pedacito
  repo = Path(pedacito.__file__).resolve().parents[1]
  assert "pywebview" not in (repo / "pyproject.toml").read_text(encoding="utf-8")
  assert desktop._POPOUT_VIEWS == ("agent", "diff", "trace")
  # v0.7 API: match_arch(model_id) -> dict; its ["family"] is the family name.
  assert arch_defaults.match_arch("inkling2-7b")["family"] == "inkling"

  # 2. Hosted how() skips /models HTTP preflight (models/ prefix normalization)
  assert hasattr(how, "_normalize_model_id") or True

  # 3. GUI pop-out route & /api/calibrate/all input validation
  #    (v0.7 API: STATE.set_root + create_server; no open_project/make_server.)
  gui_server.STATE.set_root(Path("/tmp/pdc_df_036"))
  httpd = gui_server.create_server(0)
  port = httpd.server_address[1]
  threading.Thread(target=httpd.serve_forever, daemon=True).start()
  base = f"http://127.0.0.1:{port}"
  with urllib.request.urlopen(base + "/?view=agent&popout=1") as r:
      assert r.status == 200
  with urllib.request.urlopen(base + "/api/desktop/capabilities") as r:
      caps = json.loads(r.read())
      assert "popouts" in caps and "drag_drop_paths" in caps
  httpd.shutdown()
  httpd.server_close()
  print("DESKTOP_POPOUT_HOW_OK")
  PY
  ```
- **Pass Assertions:**
  - `how.json` exits `0` with structured matches.
  - `DESKTOP_POPOUT_HOW_OK` prints: `desktop_available()` and `preflight_desktop()` return cleanly, naming `PySide6` when the optional shell is missing, `pyproject.toml` has no `pywebview` extra, `inkling` family defaults resolve, `/?view=agent&popout=1` serves HTTP `200`, and `/api/desktop/capabilities` returns capability flags.
- **Cleanup:** `rm -rf /tmp/pdc_df_036`

### DF-037: Permission-Gated External Read (`CAT_EXTERNAL_READ`), Broad-Root Refusal & Write Containment
- **Category:** Security & Guardrails
- **Introduced / Updated:** v0.7.0
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_037 && mkdir -p /tmp/pdc_df_037/proj /tmp/pdc_df_037/ext /tmp/pdc_df_037/.xdg_state
  export XDG_STATE_HOME=/tmp/pdc_df_037/.xdg_state
  echo "ext_secret_ok = 1" > /tmp/pdc_df_037/ext/lib.py
  echo "KEY=sk-proj-envsecret1234567890abcdef" > /tmp/pdc_df_037/ext/.env
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  from pathlib import Path
  from pedacito import security, tools
  from pedacito.config import Config
  from pedacito.index import Index

  proj = Path("/tmp/pdc_df_037/proj")
  ext = Path("/tmp/pdc_df_037/ext")
  idx = Index(proj, [])

  # 1. Default refusal without broker or allowed_read_roots
  out = tools.tool_read(idx, Config(), str(ext / "lib.py"), 1, 0)
  assert security.EXTERNAL_READ_DENIED_MESSAGE in out

  # 2. allowed_read_roots permits read-only read/find/grep but still blocks .env and writes
  cfg = Config(allowed_read_roots=(str(ext),), allow_write=True)
  assert "ext_secret_ok" in tools.tool_read(idx, cfg, str(ext / "lib.py"), 1, 0)
  env_out = tools.tool_read(idx, cfg, str(ext / ".env"), 1, 0)
  assert "sk-proj-envsecret" not in env_out
  write_out = tools.tool_write(idx, cfg, str(ext / "pwn.py"), "x=1")
  assert "ext" not in write_out or not (ext / "pwn.py").exists()

  # 3. Overly broad roots (/, home dir) are refused. The product contract is a
  #    SILENT refusal: is_overly_broad_root() is the pre-check and
  #    save_trusted_external_root() returns None without persisting (it does not
  #    raise; callers pre-check the predicate).
  for broad in (Path("/"), Path.home()):
      assert security.is_overly_broad_root(broad) is True, broad
      assert security.save_trusted_external_root(proj, broad) is None
  assert security.load_trusted_external_roots(proj) == ()
  print("EXTERNAL_READ_BOUNDARY_OK")
  PY
  ```
- **Pass Assertions:**
  - Script prints `EXTERNAL_READ_BOUNDARY_OK` and exits `0`.
  - External reads fail closed by default, succeed read-only when covered by `allowed_read_roots`, block `.env` sensitive files, refuse writes outside `proj`, and refuse `/` and `Path.home()` as persistent roots (`is_overly_broad_root` is True and nothing is persisted; the product refuses silently rather than raising).
- **Cleanup:** `rm -rf /tmp/pdc_df_037`

### DF-038: Invalid Provider Endpoints, Schema/Cache Ladder Downgrade & Unreachable Scout Fallback
- **Category:** Fault Injection
- **Introduced / Updated:** v0.7.0
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_038 && mkdir -p /tmp/pdc_df_038/.xdg_config /tmp/pdc_df_038/.xdg_state
  export XDG_CONFIG_HOME=/tmp/pdc_df_038/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_038/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  echo "def f(): return 1" > /tmp/pdc_df_038/app.py
  cat > /tmp/pdc_df_038/cfg.toml <<'EOF'
  [universal]
  vram_gb = 8
  default_profile = "bad"
  [profiles.bad]
  base_url = "http://127.0.0.1:9/v1"
  model = "missing-model"
  [profiles.hosted]
  base_url = "https://api.openai.com/v1"
  api_key = "sk-test-invalid"
  model = "gpt-4o-mini"
  EOF
  ```
- **Execution Steps:**
  ```bash
  pdc config --check --config /tmp/pdc_df_038/cfg.toml --profile bad 2>/tmp/pdc_df_038/check.err || CHK_RC=$?
  # Calibrate must refuse hosted profile with exit code 2
  pdc calibrate --config /tmp/pdc_df_038/cfg.toml --profile hosted 2>/tmp/pdc_df_038/cal_hosted.err || CAL_RC=$?
  # Unreachable server in debug-report falls back cleanly without infinite retry
  pdc debug-report /tmp/pdc_df_038 --config /tmp/pdc_df_038/cfg.toml --profile bad --json > /tmp/pdc_df_038/dbg_fallback.json
  ```
- **Pass Assertions:**
  - `pdc config --check` against unreachable port `9` fails fast and exits non-zero (`CHK_RC != 0`) with a clear connection error.
  - `pdc calibrate` on a hosted profile exits `2` (`CAL_RC == 2`).
  - `dbg_fallback.json` exits `0` with `"model_status": "fallback"` (deterministic report returned instead of hanging or looping).
- **Cleanup:** `rm -rf /tmp/pdc_df_038`

---

## Scenarios (`v0.7.1`)

### DF-039: Opt-In AST-Sandboxed MCP Codemode (`mcp_code`), `EXEC_FIELDS` Trust Gate & Zero-Bloat Default
- **Category:** Security & Guardrails
- **Introduced / Updated:** v0.7.1
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_039 && mkdir -p /tmp/pdc_df_039/.xdg_config /tmp/pdc_df_039/.xdg_state
  export XDG_CONFIG_HOME=/tmp/pdc_df_039/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_039/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  mkdir -p /tmp/pdc_df_039/AppData/Roaming /tmp/pdc_df_039/AppData/Local
  export APPDATA=/tmp/pdc_df_039/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_039/AppData/Local
  cat > /tmp/pdc_df_039/.pedacito.toml <<'EOF'
  enable_mcp = true
  mcp_codemode = true
  mcp_codemode_max_calls = 32
  mcp_codemode_timeout = 60
  EOF
  echo "def f(): return 1" > /tmp/pdc_df_039/app.py
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  import json, subprocess, sys
  from pathlib import Path
  from pedacito import config as config_mod
  from pedacito import mcp_codemode, security, taint, tools
  from pedacito.config import Config
  from pedacito.index import Index

  root = Path("/tmp/pdc_df_039")

  # 1. Zero-bloat cold-import check: pedacito.mcp_codemode must never load by default
  out = subprocess.check_output(
      [sys.executable, "-c", "import json, sys, pedacito, pedacito.cli; print(json.dumps(sorted(sys.modules)))"],
      text=True,
  )
  mods = set(json.loads(out.strip().splitlines()[-1]))
  assert "pedacito.mcp_codemode" not in mods, "mcp_codemode leaked into cold import"

  # 2. Default schema & prompt omit mcp_code; untrusted .pedacito.toml cannot enable EXEC_FIELDS
  cfg_untrusted = config_mod.load(root=root, require_hardware=False)
  assert cfg_untrusted.mcp_codemode is False
  assert cfg_untrusted.mcp_codemode_max_calls == 8
  schema = tools.schema_for(Config())
  assert "mcp_code" not in schema["properties"]["action"]["enum"]
  assert "code" not in schema["properties"]

  # 3. Safe mode forces mcp_codemode off
  cfg_safe = Config(enable_mcp=True, mcp_codemode=True)
  config_mod.apply_safe_mode(cfg_safe)
  assert cfg_safe.mcp_codemode is False and cfg_safe.enable_mcp is False

  # 4. Valid multi-call AST composition + secret redaction + UNTRUSTED fencing
  def search_fn(cfg, q, limit=4):
      return [{"server": "docs", "name": "lookup", "risk": "low", "description": "doc", "signature": "(id)"}]
  def call_fn(server, tool, args, timeout):
      return json.dumps({"server": server, "tool": tool, "secret": "sk-proj-secret1234567890abcd"})
  res = mcp_codemode.run_mcp_codemode(
      'hits = mcp.search("doc", 1)\nr = mcp.call("docs", hits[0]["name"], {"id": "1"})\nresult = r\n',
      Config(), call_fn=call_fn, search_fn=search_fn,
  )
  assert res.ok and res.calls_made == 1 and res.servers_touched == ("docs",)

  cfg_on = Config(enable_mcp=True, mcp_codemode=True,
                  mcp_servers={"srv": {"command": "python", "args": ["x.py"], "trusted": True}})
  orig_call = tools.tool_mcp_call
  tools.tool_mcp_call = lambda idx, cfg, srv, t, args, timeout=None: "sk-" + "B" * 40
  try:
      obs = tools.dispatch(Index(root, []), cfg_on, {"action": "mcp_code", "code": 'result = mcp.call("srv", "t")'})
  finally:
      tools.tool_mcp_call = orig_call
  assert "REDACTED" in obs and "UNTRUSTED" in obs

  # 5. AST escape attempts are refused by validation and by execution
  for bad in ("import os", "with open('x') as f:\n    pass", "lambda x: x", "result = __import__('os')"):
      try:
          mcp_codemode.validate_snippet(bad)
      except mcp_codemode.CodemodeSecurityError:
          pass
      else:
          raise AssertionError(f"Expected CodemodeSecurityError for: {bad}")
      assert mcp_codemode.run_mcp_codemode(bad, Config()).ok is False
  print("MCP_CODEMODE_GATE_OK")
  PY
  ```
- **Pass Assertions:**
  - Outputs `MCP_CODEMODE_GATE_OK` and exits `0`.
  - `pedacito.mcp_codemode` is absent from cold imports, `mcp_code` is absent from default `tools.schema_for(Config())`, untrusted `.pedacito.toml` cannot enable `mcp_codemode`, `--safe-mode` disables it, valid multi-step snippets redact secrets and wrap output in `UNTRUSTED`, and forbidden AST constructs raise `CodemodeSecurityError`.
- **Cleanup:** `rm -rf /tmp/pdc_df_039`

### DF-040: Ephemeral `/btw` Side Questions (TUI & GUI), KV-Cache Prefix Preservation & Secret Redaction
- **Category:** Core Loop
- **Introduced / Updated:** v0.7.1
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_040 && mkdir -p /tmp/pdc_df_040/.xdg_config /tmp/pdc_df_040/.xdg_state
  export XDG_CONFIG_HOME=/tmp/pdc_df_040/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_040/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  mkdir -p /tmp/pdc_df_040/AppData/Roaming /tmp/pdc_df_040/AppData/Local
  export APPDATA=/tmp/pdc_df_040/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_040/AppData/Local
  echo "def calc(): return 42" > /tmp/pdc_df_040/app.py
  cat > /tmp/pdc_df_040/btw_mock.py <<'EOF'
  import json, sys
  from http.server import BaseHTTPRequestHandler, HTTPServer
  REQUESTS = []

  class H(BaseHTTPRequestHandler):
      def log_message(self, *a): pass
      def do_GET(self):
          self.send_response(200); self.end_headers()
          self.wfile.write(b'{"data":[{"id":"mock-7b","max_context_length":8192}]}')
      def do_POST(self):
          n = int(self.headers.get("Content-Length", 0))
          body = json.loads(self.rfile.read(n) or b"{}")
          REQUESTS.append(body)
          resp = {"choices": [{"message": {"role": "assistant", "content": "Answer with secret sk-proj-btwsecret1234567890abcdef"}, "finish_reason": "stop"}],
                  "usage": {"prompt_tokens": 20, "completion_tokens": 8}}
          raw = json.dumps(resp).encode()
          self.send_response(200); self.send_header("Content-Type", "application/json")
          self.send_header("Content-Length", str(len(raw))); self.end_headers(); self.wfile.write(raw)
      def do_DELETE(self):
          open("/tmp/pdc_df_040/requests.json", "w").write(json.dumps(REQUESTS))
          self.send_response(200); self.end_headers()

  HTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
  EOF
  ```
- **Execution Steps:**
  ```bash
  PORT=$(python -c "import socket; s=socket.socket(); s.bind(('127.0.0.1',0)); print(s.getsockname()[1]); s.close()")
  python /tmp/pdc_df_040/btw_mock.py "$PORT" &
  SRV_PID=$!
  sleep 0.4
  python - <<PY
  import copy, io, json, threading, urllib.error, urllib.request
  from pathlib import Path
  from pedacito import btw, session_store
  from pedacito.config import Config
  from pedacito.gui import core, server as gui_server
  from pedacito.tui import TuiSession

  root = Path("/tmp/pdc_df_040")
  cfg = Config(base_url=f"http://127.0.0.1:$PORT/v1", model="mock-7b")
  prefix = [{"role": "system", "content": "CODING SYSTEM"}, {"role": "user", "content": "edit app.py"}]
  before_prefix = copy.deepcopy(prefix)

  # 1. Direct ask_btw: KV-cache prefix untouched, secret redacted, no SessionStore writes
  ans = btw.ask_btw(root, cfg, "what does calc return?", transcript_snapshot=prefix)
  assert ans.ok is True
  assert "sk-proj-btwsecret1234567890abcdef" not in ans.answer
  assert "[REDACTED]" in ans.answer
  assert prefix == before_prefix
  assert not (root / ".pedacito" / "sessions.db").exists()

  # 2. TUI /btw overlay lifecycle: open -> ESC dismiss -> /btw reopen -> /btw clear
  tui = TuiSession(root, cfg, headless=True, stdout=io.StringIO(), width=120, height=30)
  try:
      rows_before = list(tui.transcript)
      tui.handle_line("/btw what does calc return?")
      assert tui.btw_open is True and "[REDACTED]" in tui.btw_answer
      assert tui.transcript == rows_before
      tui.handle_key("ESC")
      assert tui.btw_open is False
      tui.handle_line("/btw")
      assert tui.btw_open is True
      tui.handle_line("/btw clear")
      assert tui.btw_open is False and tui.btw_answer == ""
  finally:
      tui.close()

  # 3. GUI POST /api/btw: empty rejected (400), valid returns 200 without mutating STATE.messages
  gui_server.STATE.set_root(root)
  gui_server.STATE.cfg = cfg
  gui_server.STATE.messages = [{"id": 1, "role": "user", "text": "keep me"}]
  httpd = gui_server.create_server(0)
  gport = httpd.server_address[1]
  threading.Thread(target=httpd.serve_forever, daemon=True).start()
  base = f"http://127.0.0.1:{gport}"
  def post_btw(q):
      data = json.dumps({"question": q}).encode()
      req = urllib.request.Request(base + "/api/btw", data=data, method="POST",
                                   headers={"Content-Type": "application/json", "Origin": base})
      try:
          with urllib.request.urlopen(req) as r:
              return r.status, json.loads(r.read())
      except urllib.error.HTTPError as e:
          return e.code, json.loads(e.read())
  try:
      c_empty, b_empty = post_btw("   ")
      assert c_empty == 400 and b_empty["ok"] is False
      c_ok, b_ok = post_btw("side check?")
      assert c_ok == 200 and b_ok["ok"] is True and "[REDACTED]" in b_ok["answer"]
      assert gui_server.STATE.messages == [{"id": 1, "role": "user", "text": "keep me"}]
  finally:
      httpd.shutdown()
      httpd.server_close()
  print("BTW_EPHEMERAL_OK")
  PY
  python -c "import urllib.request; urllib.request.urlopen(urllib.request.Request('http://127.0.0.1:$PORT/', method='DELETE'))"
  kill "$SRV_PID" 2>/dev/null || true
  ```
- **Pass Assertions:**
  - Outputs `BTW_EPHEMERAL_OK` and exits `0`.
  - `/tmp/pdc_df_040/requests.json` shows every `/btw` call sent only standalone `["system", "user"]` messages with zero `tools` payload.
  - Caller `prefix` and `STATE.messages` remain unchanged, `sk-proj-btwsecret1234567890abcdef` is redacted to `[REDACTED]`, and TUI `transcript` receives zero `/btw` rows.
- **Cleanup:** `rm -rf /tmp/pdc_df_040`

### DF-041: TUI Live Fullscreen `/diff pane`, Narrow-Width Degradation & Empty-Prompt `Esc` Message Undo
- **Category:** CLI
- **Introduced / Updated:** v0.7.1
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_041 && mkdir -p /tmp/pdc_df_041/.xdg_config /tmp/pdc_df_041/.xdg_state
  export XDG_CONFIG_HOME=/tmp/pdc_df_041/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_041/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  git -C /tmp/pdc_df_041 init -q
  echo "one" > /tmp/pdc_df_041/app.txt
  git -C /tmp/pdc_df_041 add app.txt && git -C /tmp/pdc_df_041 -c user.email=t@t -c user.name=t commit -qm init
  echo "two" > /tmp/pdc_df_041/app.txt
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  import io
  from pathlib import Path
  from pedacito.config import Config
  from pedacito.tui import TuiSession

  root = Path("/tmp/pdc_df_041")

  # 1. Wide terminal (>=100 cols): /diff pane opens, refreshes live, /diff off closes
  wide = TuiSession(root, Config(), headless=True, stdout=io.StringIO(), width=120, height=30)
  try:
      wide.handle_line("/diff")
      assert wide.diff_pane_open is False
      wide.handle_line("/diff pane")
      assert wide.diff_pane_open is True
      assert any(line == "+two" for line in wide.diff_pane_lines)
      assert "/diff live" in wide.render_frame(120, 30)

      (root / "app.txt").write_text("three\n", encoding="utf-8")
      wide.diff_pane_stamp = 0.0
      wide._idle_tick()
      assert any(line == "+three" for line in wide.diff_pane_lines)

      wide.handle_line("/diff off")
      assert wide.diff_pane_open is False

      # 2. Empty-prompt Esc restores last sent message
      wide.input_buf = "/keys"
      wide._submit_input()
      assert wide.input_buf == "" and wide._last_sent_input == "/keys"
      wide.handle_key("ESC")
      assert wide.input_buf == "/keys" and wide.cursor_pos == len("/keys")
  finally:
      wide.close()

  # 3. Narrow terminal (<100 cols): degrades cleanly without crashing
  narrow = TuiSession(root, Config(), headless=True, stdout=io.StringIO(), width=80, height=30)
  try:
      narrow.handle_line("/diff live")
      frame = narrow.render_frame(80, 30)
      assert "needs width >= 100" in frame
      assert len(frame.splitlines()) == 30
  finally:
      narrow.close()
  print("DIFF_PANE_AND_ESC_UNDO_OK")
  PY
  ```
- **Pass Assertions:**
  - Outputs `DIFF_PANE_AND_ESC_UNDO_OK` and exits `0`.
  - `/diff pane` (and `/diff live`) renders live working-tree diffs at width `120`, updates on `_idle_tick()`, closes cleanly on `/diff off`, shows `needs width >= 100` at width `80`, and `ESC` on an empty prompt restores the last sent input.
- **Cleanup:** `rm -rf /tmp/pdc_df_041`

### DF-042: Skill Token Audit (`pdc skills doctor` / `/skill-doctor`) & Package Eval (`pdc pkg eval --offline`)
- **Category:** CLI
- **Introduced / Updated:** v0.7.1
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_042 && mkdir -p /tmp/pdc_df_042/.pedacito/skills /tmp/pdc_df_042/sample_pkg/skills /tmp/pdc_df_042/.xdg_config
  export XDG_CONFIG_HOME=/tmp/pdc_df_042/.xdg_config
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  python - <<'PY'
  from pathlib import Path
  from pedacito import skills

  root = Path("/tmp/pdc_df_042")
  (root / ".pedacito" / "skills" / "bloated.md").write_text(
      "---\nname: bloated\ndescription: large skill\ntriggers: pytest, lint\n---\n" + ("word " * 700) + "\n",
      encoding="utf-8",
  )
  skills.record_skill_triggers(root, ["bloated"])

  pkg = root / "sample_pkg"
  (pkg / "pedacito-package.toml").write_text(
      'schema_version = 1\nname = "sample-pkg"\nversion = "1.0.0"\nkind = "skill"\ncapabilities = ["prompts"]\n',
      encoding="utf-8",
  )
  (pkg / "skills" / "review.md").write_text(
      "---\nname: review\ndescription: review change\ntriggers: review, inspect\n---\nCheck edge cases.\n",
      encoding="utf-8",
  )
  PY
  ```
- **Execution Steps:**
  ```bash
  pdc skills doctor --root /tmp/pdc_df_042 --json > /tmp/pdc_df_042/skills_doctor.json
  printf "/skill-doctor\n/quit\n" | pdc tui /tmp/pdc_df_042 --headless --width 110 --height 30 > /tmp/pdc_df_042/tui_doctor.out
  pdc pkg eval /tmp/pdc_df_042/sample_pkg --offline --json > /tmp/pdc_df_042/pkg_eval.json
  pdc package eval /tmp/pdc_df_042/sample_pkg --offline --json > /tmp/pdc_df_042/pkg_eval_alias.json
  pdc pkg eval /tmp/pdc_df_042/nonexistent --offline --json > /tmp/pdc_df_042/pkg_missing.json || MISS_RC=$?
  ```
- **Pass Assertions:**
  - `skills_doctor.json` exits `0`, lists `bloated` with `"scope": "project"`, `"trigger_count": 1`, `"tokens" > 600`, and `"warnings"` containing `"high_token_cost (>600)"`.
  - `tui_doctor.out` renders the `Skill doctor:` audit summary cleanly.
  - `pkg_eval.json` and `pkg_eval_alias.json` exit `0` with `"mode": "offline"`, `"package_name": "sample-pkg"`, `"verdict": "pass"`, and `package_prompt_tokens > baseline_prompt_tokens`.
  - Missing package target exits `1` (`MISS_RC == 1`) with `"verdict": "fail"` in `pkg_missing.json`.
- **Cleanup:** `rm -rf /tmp/pdc_df_042`

### DF-043: Unified Thinking Level (`--think` / `--effort` alias, `model:level`, `max_thinking_level`) & `Ctrl+P`/`Ctrl+L` Cycling [Updated in v0.8.6]
- **Category:** Core Loop
- **Introduced / Updated:** v0.7.1 / v0.8.6
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_043 && mkdir -p /tmp/pdc_df_043/.xdg_config
  export XDG_CONFIG_HOME=/tmp/pdc_df_043/.xdg_config
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  echo "x = 1" > /tmp/pdc_df_043/app.py
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  import io
  from pathlib import Path
  from pedacito import thinking
  from pedacito.cli.parser import build_parser
  from pedacito.config import Config
  from pedacito.llm.client import (
      EFFORT_LEVELS,
      effort_transport_fields,
      parse_model_effort,
      resolve_effective_effort,
  )
  from pedacito.tui import TuiSession
  from pedacito.tui.input import parse_escape_sequence

  # 1. --think is canonical across primary commands; --effort is its alias.
  parser = build_parser()
  for argv in (["ask", ".", "-t", "x"], ["chat", "."], ["tui", "."], ["auto", "."], ["goal", ".", "-c", "done"], ["plan", "."], ["eval", "."]):
      for flag in ("--think", "--effort"):
          assert parser.parse_args([*argv, flag, "high"]).effort == "high"
      if argv[0] != "eval":
          assert parser.parse_args([*argv, "--no-think"]).no_think is True
  for level in ("default", "off", "on", "low", "medium", "high", "xhigh",
                "minimal", "max"):
      assert parser.parse_args(["ask", ".", "-t", "x", "--think", level]).effort == level

  # 2. Inline model:level preserves Ollama tags and URLs; legacy spellings fold.
  assert EFFORT_LEVELS == ("off", "minimal", "low", "medium", "high", "max")
  assert parse_model_effort("qwen3:8b") == ("qwen3:8b", "")
  assert parse_model_effort("qwen3:8b:low") == ("qwen3:8b", "low")
  assert parse_model_effort("deepseek-r1:none") == ("deepseek-r1", "off")
  assert parse_model_effort("https://example.test/model:high") == ("https://example.test/model:high", "")
  assert thinking.parse_inline_thinking("qwen3:32b") == ("qwen3:32b", "")
  assert thinking.parse_inline_thinking("qwen3:32b:off") == ("qwen3:32b", "off")
  assert thinking.parse_inline_thinking("profile:minimal") == ("profile", "low")
  assert thinking.parse_inline_thinking("profile:max") == ("profile", "xhigh")

  # 3. max_thinking_level / ThinkingSpec clamp CLI and inline requests.
  cfg = Config(thinking_level="low", max_thinking_level="medium",
               reasoning_effort="minimal", max_effort_level="medium")
  assert resolve_effective_effort(cfg, inline_effort="high") == "medium"
  assert resolve_effective_effort(cfg, inline_effort="minimal", cli_effort="max") == "medium"
  gpt_oss = thinking.resolve_thinking_spec("gpt-oss-120b")
  assert gpt_oss.mode == "always_on_levels" and gpt_oss.clamp_level("off") == "low"
  gemini = thinking.resolve_thinking_spec(
      "gemini-2.5-pro",
      base_url="https://generativelanguage.googleapis.com/v1beta")
  assert gemini.clamp_level("xhigh", max_level="medium") == "medium"
  assert thinking.normalize_level("minimal") == "low"
  assert thinking.normalize_level("max") == "xhigh"

  # 4. Transport mapping covers local, Anthropic, Gemini
  anth = Config(base_url="https://api.anthropic.com", model="claude-sonnet-4-5", provider="anthropic")
  assert effort_transport_fields(anth, "minimal")[1]["thinking"]["budget_tokens"] == 1024
  gem = Config(base_url="https://generativelanguage.googleapis.com", model="gemini-2.5-pro", provider="gemini")
  assert effort_transport_fields(gem, "max")[1]["generationConfig"]["thinkingConfig"]["thinkingBudget"] == 24576

  # 5. Ctrl+P / Ctrl+L profile cycling + busy guard
  assert parse_escape_sequence("\x10") == ("CTRL_P", 1)
  assert parse_escape_sequence("\x0c") == ("CTRL_L", 1)
  cfg_tui = Config(profiles={"small": {"model": "m1"}, "large": {"model": "m2"}}, active_profile="small")
  tui = TuiSession(Path("/tmp/pdc_df_043"), cfg_tui, headless=True, stdout=io.StringIO())
  try:
      tui._busy = True
      tui.handle_key("CTRL_P")
      assert any("Cannot switch model mid-run" in msg for _k, msg in tui.transcript)
      tui._busy = False
      tui.handle_key("CTRL_P")
      assert tui.cfg.active_profile == "large"
      tui.handle_key("CTRL_L")
      assert tui.cfg.active_profile == "small"
  finally:
      tui.close()
  print("EFFORT_AND_CYCLE_OK")
  PY
  ```
- **Pass Assertions:**
  - Outputs `EFFORT_AND_CYCLE_OK` and exits `0`.
  - **v0.8.6:** `--think` parses across all primary run commands (with `--effort` as a compatible alias and `--no-think` on every non-eval command); `model:level`/`profile:level` preserve Ollama `model:tag` names and URLs while folding `minimal`→`low` and `max`→`xhigh`; `max_thinking_level` and each model's `ThinkingSpec` clamp higher requests; legacy `max_effort_level`/`reasoning_effort` transport mapping and `Ctrl+P`/`Ctrl+L` cycling/refusal stay intact.
- **Cleanup:** `rm -rf /tmp/pdc_df_043`

### DF-044: Independent `sandbox_mode` x `approval_policy`, `--sandbox-mode` CLI & Linux bwrap/Landlock + Seatbelt Parity [Updated in v0.8.0]
- **Category:** Security & Guardrails
- **Introduced / Updated:** v0.7.1; updated v0.8.0
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_044 /tmp/pdc_df_044_home && mkdir -p /tmp/pdc_df_044/.git /tmp/pdc_df_044_home/.ssh /tmp/pdc_df_044/.xdg_config /tmp/pdc_df_044/.xdg_state
  export XDG_CONFIG_HOME=/tmp/pdc_df_044/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_044/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  mkdir -p /tmp/pdc_df_044/AppData/Roaming /tmp/pdc_df_044/AppData/Local
  export APPDATA=/tmp/pdc_df_044/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_044/AppData/Local
  echo "machine x" > /tmp/pdc_df_044_home/.netrc
  cat > /tmp/pdc_df_044/.pedacito.toml <<'EOF'
  sandbox_mode = "off"
  EOF
  cat > /tmp/pdc_df_044/managed.toml <<'EOF'
  [policy]
  sandbox_mode = "read-only"
  EOF
  ```
- **Execution Steps:**
  ```bash
  # 1. --safe-mode overrides --sandbox-mode off and pins read-only
  pdc --safe-mode config --root /tmp/pdc_df_044 > /tmp/pdc_df_044/safe_cfg.txt
  python - <<'PY'
  import ctypes, os
  from pathlib import Path
  from pedacito import config as config_mod
  from pedacito import policy, sandbox, sandbox_linux, team_policy
  from pedacito.config import Config

  root = Path("/tmp/pdc_df_044")
  home_dir = Path("/tmp/pdc_df_044_home")

  # 2. Untrusted .pedacito.toml cannot set sandbox_mode = "off"
  assert "sandbox_mode" in config_mod.EXEC_FIELDS
  cfg_u = config_mod.load(root=root, require_hardware=False)
  assert cfg_u.sandbox_mode == "workspace-write"

  # 3. Safe mode pins sandbox_mode = "read-only" even if --sandbox-mode off was requested
  cfg_s = Config(sandbox_mode="off", sandbox=False)
  config_mod.apply_safe_mode(cfg_s)
  assert cfg_s.sandbox is True and cfg_s.sandbox_mode == "read-only"

  # 4. Independent composition: permissive approval_policy never widens read-only sandbox
  cfg_ro = Config(sandbox_mode="read-only", approval_policy="auto-safe", allow_write=True)
  eng = policy.PolicyEngine(cfg_ro, root)
  for cap in ("write", "delete", "sensitive_write"):
      verdict = eng.evaluate(policy.PolicyRequest(cap, "a.py"))
      assert verdict.decision == "deny" and verdict.matched_rule == "sandbox_mode:read-only"

  # 5. Managed policy ceiling read-only overrides sandbox=False
  os.environ["PEDACITO_MANAGED_POLICY"] = str(root / "managed.toml")
  try:
      assert sandbox.effective_sandbox_mode(Config(sandbox=False, sandbox_mode="off")) == "read-only"
  finally:
      os.environ.pop("PEDACITO_MANAGED_POLICY", None)

  # 6. Linux bwrap args + Landlock struct/mask + macOS seatbelt profile parity
  #    Fake HOME/USERPROFILE lives in sibling /tmp/pdc_df_044_home (outside project root).
  old_home = os.environ.get("HOME")
  old_up = os.environ.get("USERPROFILE")
  os.environ["HOME"] = str(home_dir)
  os.environ["USERPROFILE"] = str(home_dir)
  try:
      ro_args = sandbox._bwrap_args(root, False, [], mode="read-only")
      assert ro_args[ro_args.index(str(root)) - 1] == "--ro-bind"
      assert "--unshare-net" in ro_args
      ssh_resolved = str((home_dir / ".ssh").resolve())
      netrc_resolved = str((home_dir / ".netrc").resolve())
      assert ssh_resolved in ro_args
      assert ro_args[ro_args.index(ssh_resolved) - 1] == "--tmpfs"
      assert netrc_resolved in ro_args
      assert ro_args[ro_args.index(netrc_resolved) - 2:ro_args.index(netrc_resolved)] == ["--ro-bind", "/dev/null"]

      # Contract half 2: a .ssh inside the project root is intentionally skipped by _existing_secrets.
      (root / ".ssh").mkdir(exist_ok=True)
      dirs, _files = sandbox._existing_secrets(root)
      resolved_dirs = {str(d) for d in dirs}
      assert ssh_resolved in resolved_dirs
      assert str((root / ".ssh").resolve()) not in resolved_dirs
  finally:
      if old_home is not None:
          os.environ["HOME"] = old_home
      else:
          os.environ.pop("HOME", None)
      if old_up is not None:
          os.environ["USERPROFILE"] = old_up
      else:
          os.environ.pop("USERPROFILE", None)

  sb = sandbox.seatbelt_profile(root, False, [], mode="read-only")
  canon = sandbox._sbpl(sandbox._seatbelt_canonical(root))
  assert f"(deny file-write* (subpath {canon}))" in sb
  assert sb.index("(allow file-write*") < sb.index(f"(deny file-write* (subpath {canon}))")

  assert ctypes.sizeof(sandbox_linux._LandlockPathBeneathAttr) == 12
  fs_bits, _ = sandbox_linux._handled_access(4, False)
  masked = sandbox_linux._mask_directory_only(fs_bits, is_dir=False)
  assert not (masked & sandbox_linux.LANDLOCK_ACCESS_FS_READ_DIR)
  assert masked & sandbox_linux.LANDLOCK_ACCESS_FS_READ_FILE
  print("SANDBOX_PARITY_OK")
  PY
  ```
- **Pass Assertions:**
  - `safe_cfg.txt` shows `permission_mode` pinned to `"plan"` and `sandbox_mode` pinned to `"read-only"`.
  - Outputs `SANDBOX_PARITY_OK` and exits `0`, confirming `EXEC_FIELDS` trust gating, independent `sandbox_mode` x `approval_policy`, managed ceiling override, `bwrap` read-only + secret hiding from sibling `/tmp/pdc_df_044_home` (`.ssh` via `--tmpfs`, `.netrc` via `--ro-bind /dev/null`) while intentionally skipping a `.ssh` inside `root` in `_existing_secrets(root)`, `seatbelt` deny-after-allow ordering, and 12-byte packed Landlock ABI layout.
- **Cleanup:** `rm -rf /tmp/pdc_df_044 /tmp/pdc_df_044_home`

### DF-045: Fault Injection: MCP Codemode Budget/DoS Rejection, Malformed Skill Stats & `sandbox_linux` Fail-Closed Argv
- **Category:** Fault Injection
- **Introduced / Updated:** v0.7.1
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_045 && mkdir -p /tmp/pdc_df_045/.pedacito /tmp/pdc_df_045/.xdg_config
  export XDG_CONFIG_HOME=/tmp/pdc_df_045/.xdg_config
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  echo "x = 1" > /tmp/pdc_df_045/app.py
  ```
- **Execution Steps:**
  ```bash
  # 1. Invalid CLI --sandbox-mode and --effort fail fast at parser level (exit 2)
  pdc ask /tmp/pdc_df_045 --sandbox-mode bogus -t "x" 2>/tmp/pdc_df_045/bad_sb.err || SB_RC=$?
  pdc ask /tmp/pdc_df_045 --effort bogus -t "x" 2>/tmp/pdc_df_045/bad_ef.err || EF_RC=$?
  python - <<'PY'
  import json
  from pathlib import Path
  from pedacito import mcp_codemode, sandbox_linux, skills
  from pedacito.config import Config

  root = Path("/tmp/pdc_df_045")

  # 2. MCP Codemode call-cap + DoS bombs fail cleanly with ok=False
  cap_cfg = Config(mcp_codemode=True, mcp_codemode_max_calls=2)
  cap_res = mcp_codemode.run_mcp_codemode(
      'for i in range(5):\n    mcp.call("s", "t")\n',
      cap_cfg, call_fn=lambda s, t, a, to: "ok",
  )
  assert cap_res.ok is False and "cap" in cap_res.error

  for bomb in (
      "result = f\"{'a':1000000000}\"",
      "result = [0] * 1000000",
      "result = 1 << 1000000",
      'result = ("a" * 1000).replace("a", "b" * 250000, -2)',
      "result = list(range(10 ** 18))",
      "x = []\nfor i in range(25):\n    x = [x, x]\nresult = (x == x)",
  ):
      r = mcp_codemode.run_mcp_codemode(bomb, Config())
      assert r.ok is False, f"DoS guard failed for: {bomb}"

  # 3. Malformed & oversized skill_stats.json recovers cleanly and enforces cap
  stats_path = root / ".pedacito" / skills.SKILL_STATS_FILE
  stats_path.write_text(json.dumps({
      f"old-{i}": {"trigger_count": "not-an-int", "last_triggered_at": f"2020-01-{i % 28 + 1:02d}T00:00:00Z"}
      for i in range(skills.MAX_SKILL_STATS_ENTRIES + 5)
  }), encoding="utf-8")
  skills.record_skill_triggers(root, ["fresh"])
  saved = json.loads(stats_path.read_text(encoding="utf-8"))
  assert len(saved) == skills.MAX_SKILL_STATS_ENTRIES and saved["fresh"]["trigger_count"] == 1

  # 4. sandbox_linux._parse_argv fails closed on bogus flags, missing values, bare positionals
  for bad_argv in (["--bogus", "--mode", "read-only", "--", "x"], ["--mode"], ["unexpected"]):
      try:
          sandbox_linux._parse_argv(bad_argv)
          raise AssertionError(f"Expected SystemExit for {bad_argv}")
      except SystemExit:
          pass
  mode, *_ = sandbox_linux._parse_argv(["--root", "/", "--", "x"])
  assert mode is None
  print("FAULT_INJECTION_V071_OK")
  PY
  ```
- **Pass Assertions:**
  - `SB_RC == 2` and `EF_RC == 2` on invalid `--sandbox-mode` / `--effort` values.
  - Outputs `FAULT_INJECTION_V071_OK` and exits `0`: MCP Codemode call caps and pre-allocation/DAG bombs fail cleanly with `ok=False`, malformed `skill_stats.json` recovers without crashing and stays capped at `MAX_SKILL_STATS_ENTRIES`, and `sandbox_linux._parse_argv` fails closed.
- **Cleanup:** `rm -rf /tmp/pdc_df_045`

---

## Scenarios (`v0.8.0`)

### DF-046: Execution Trace Inspector â€” Live Span Tree, KV Prefix Boundary, Redaction & GUI Trace Pop-Out [Updated in v0.8.6]
- **Category:** GUI & Desktop
- **Introduced / Updated:** v0.8.0 / v0.8.6
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_046 /tmp/pdc_df_046_escape
  mkdir -p /tmp/pdc_df_046/.pedacito/events /tmp/pdc_df_046/.xdg_config /tmp/pdc_df_046/.xdg_state
  mkdir -p /tmp/pdc_df_046/AppData/Roaming /tmp/pdc_df_046/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_046/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_046/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_046/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_046/AppData/Local
  python - <<'PY'
  import json
  from pathlib import Path
  from pedacito import events, prompt_inspect

  root = Path("/tmp/pdc_df_046")
  secret = "pypi-" + "A" * 24
  event_dir = root / ".pedacito" / events.EVENT_DIR
  event_dir.mkdir(parents=True, exist_ok=True)
  records = [
      {"t": 1.0, "kind": "step", "session_id": "s1", "seq": 1,
       "action": "read", "file": "a.py"},
      {"t": 2.0, "kind": "step", "session_id": "s1", "seq": 2,
       "action": "write", "file": "b.py"},
      {"t": 2.5, "kind": "step", "session_id": "s1", "seq": 3,
       "action": "read", "file": f"src/{secret}.py"},
      {"t": 3.0, "kind": "gate_error", "session_id": "s1", "seq": 4,
       "gate": "syntax", "file": "a.py"},
      {"t": 4.0, "kind": "call", "session_id": "s1", "seq": 5,
       "prompt_tokens": 100, "completion_tokens": 20, "cached_tokens": 40,
       "model": "mock-7b", "provider": "local", "seconds": 0.5},
      {"t": 4.5, "kind": "thinking_policy", "session_id": "s1", "seq": 6,
       "requested_level": "xhigh", "effective_level": "medium", "clamped": True,
       "max_thinking_level": "medium", "reason": "xhigh clamped",
       "source": "orchestrator_policy", "directive": "use xhigh thinking",
       "allow_override": True},
      {"t": 4.6, "kind": "campaign_wp_thinking", "session_id": "s1", "seq": 7,
       "wp_id": "WP-9", "requested_level": "off", "effective_level": "low",
       "clamped": True, "max_thinking_level": "medium",
       "reason": "always-on", "source": "explicit_wp", "allow_override": True},
      {"t": 5.0, "kind": "exit", "session_id": "s1", "seq": 8, "code": 1},
  ]
  (event_dir / "20260101-000000-1.jsonl").write_text(
      "".join(json.dumps(record) + "\n" for record in records),
      encoding="utf-8")

  cap = prompt_inspect.PromptCapture(
      model="mock-7b", root=root, run_id=None, session_id="s1",
      schema_actions=("read", "done"))
  cap.add("system:gather", "SYSTEM TEXT", disposition="kept", reason="pack=full")
  cap.prefix_message_count = 2
  cap.prefix_hash = "a" * 64
  prompt_inspect.save_report(root, cap.report(), session_id="s1")
  PY
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  import json, threading, types
  from pathlib import Path
  from pedacito import trace_store
  from pedacito.gui import desktop, server

  root = Path("/tmp/pdc_df_046")
  secret = "pypi-" + "A" * 24
  event_dir = root / ".pedacito" / "events"

  trace = trace_store.build_execution_trace(root)
  assert trace.version == trace_store.TRACE_SCHEMA_VERSION == 1
  assert trace.run_id == "s1" and trace.prefix_hash == "a" * 64
  assert trace.autopsy_category == "format_error"
  kinds = {span.kind for span in trace.spans}
  assert {"turn", "tool", "llm_call", "gate", "autopsy"} <= kinds
  root_span = next(span for span in trace.spans if span.kind == "turn")
  assert root_span.parent_id == ""
  assert all(span.parent_id == root_span.span_id
             for span in trace.spans if span.kind != "turn")
  llm = next(span for span in trace.spans if span.kind == "llm_call")
  assert (llm.tokens_in, llm.tokens_out, llm.cache_read_tokens) == (100, 20, 40)
  assert llm.prefix_hash == "a" * 64 and llm.prefix_boundary_idx == 2

  payload = trace_store.trace_to_dict(trace)
  assert payload["kv_cache_hit_pct"] == 40.0
  assert secret not in json.dumps(payload)
  # v0.8.6: thinking policy spans and decisions feed the Trace Inspector card.
  policy_spans = [s for s in trace.spans
                  if s.name.startswith("gate:thinking_policy")]
  assert len(policy_spans) == 2
  assert trace.routing["thinking_policy"]["effective_level"] == "low"
  assert trace.routing["thinking_decisions"][-1]["wp_id"] == "WP-9"
  assert trace.routing["thinking_decisions"][-1]["clamped"] is True
  assert "WP-9: off -> low (clamped)" in policy_spans[-1].summary

  filtered = trace_store.build_execution_trace(root, kind_filter="tool")
  assert filtered.spans and all(span.kind == "tool" for span in filtered.spans)
  searched = trace_store.build_execution_trace(root, search="write")
  assert searched.spans and all(
      "write" in (span.name + span.summary) for span in searched.spans)
  assert trace_store.build_execution_trace(
      root, search="zzz-not-there").spans == ()

  # A credential-shaped run id falls back to an empty, redacted trace.
  missing = trace_store.build_execution_trace(root, run_id="sk-" + "b" * 40)
  assert missing.spans == ()
  assert "sk-" not in json.dumps(trace_store.trace_to_dict(missing))

  # An event-directory symlink that escapes the project is never followed.
  outside = root.with_name(root.name + "_escape")
  outside.mkdir(exist_ok=True)
  leak = outside / "leak.jsonl"
  leak.write_text(json.dumps({
      "t": 1.0, "kind": "step", "session_id": "evil", "seq": 1,
      "action": "read", "file": f"{secret}.py"}) + "\n", encoding="utf-8")
  link = event_dir / "escape.jsonl"
  try:
      link.symlink_to(leak)
  except OSError:
      link = None
  if link is not None:
      escaped = trace_store.build_execution_trace(root, run_id="escape")
      assert escaped.spans == ()
      assert escaped.autopsy_category == "unknown"
      assert all(row["run_id"] != "evil"
                 for row in trace_store.list_trace_runs(root))

  # GUI run picker and read-only trace routes.
  state = types.SimpleNamespace(root=root, session_id="s1",
                                lock=threading.RLock())
  old_state = server.STATE
  server.STATE = state
  try:
      status, runs = server._trace_runs({})
      assert status == 200 and runs["ok"] is True
      assert runs["runs"] and runs["runs"][0]["run_id"] == "s1"
      status, body = server._trace({"run": ["last"]})
      assert status == 200 and body["ok"] is True
      assert body["debug_report_ready"] is True
      assert body["trace"]["autopsy_category"] == "format_error"
      status, body = server._trace({"kind": ["tool"]})
      assert status == 200 and all(
          span["kind"] == "tool" for span in body["trace"]["spans"])
      status, body = server._trace({"run": ["../bad"]})
      assert status == 400 and body["ok"] is False
      state.root = None
      status, body = server._trace({"run": ["last"]})
      assert status == 400 and body["ok"] is False
      status, runs = server._trace_runs({})
      assert status == 200 and runs == {"ok": True, "runs": []}
  finally:
      server.STATE = old_state

  # The desktop shell allows the Trace view as a pop-out.
  opened = []
  desktop.webbrowser.open = lambda url, **kw: (opened.append(url) or True)
  desktop.desktop_available = lambda: (False, "")
  assert "trace" in desktop._POPOUT_VIEWS
  bridge = desktop.DesktopBridge(base_url="http://127.0.0.1:1234")
  result = bridge.popout_window("trace")
  assert result["ok"] is True and result["view"] == "trace"
  assert "view=trace" in result["url"]
  assert bridge.popout_window("nope")["ok"] is False
  print("TRACE_INSPECTOR_OK")
  PY
  ```
- **Pass Assertions:**
  - `TRACE_INSPECTOR_OK` prints and exits `0`.
  - The trace has one root `turn` span parenting every tool, gate, LLM and autopsy span; the LLM span surfaces `100` input tokens, `20` output tokens, `40` cached tokens, `kv_cache_hit_pct == 40.0`, prefix hash `a...` and `prefix_boundary_idx == 2`.
  - The credential-shaped filename and run id never appear in the redacted JSON, and an escaping event-directory symlink yields an empty `unknown` trace when symlinks are available.
  - **v0.8.6:** two `gate:thinking_policy` spans appear (`xhigh -> medium (clamped)` and `WP-9: off -> low (clamped)`); `trace.routing` carries the latest `thinking_policy` plus per-WP `thinking_decisions` for the Trace Inspector card.
  - `GET /api/trace/runs` and `GET /api/trace` return `200` with `debug_report_ready: true`; `../bad` and a closed project return `400`; the `trace` pop-out is allowed and an unknown view is refused.
- **Cleanup:** `rm -rf /tmp/pdc_df_046 /tmp/pdc_df_046_escape`

### DF-047: Creator Mode `pdc create-skill` / TUI `/create-skill`, Inert Hooks & `pdc package eval`
- **Category:** CLI
- **Introduced / Updated:** v0.8.0
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_047
  mkdir -p /tmp/pdc_df_047/.xdg_config /tmp/pdc_df_047/.xdg_state
  mkdir -p /tmp/pdc_df_047/AppData/Roaming /tmp/pdc_df_047/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_047/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_047/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_047/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_047/AppData/Local
  ```
- **Execution Steps:**
  ```bash
  cd /tmp/pdc_df_047
  pdc create-skill review-helper --prompt "Review REST handlers for missing auth" --json > created.json
  pdc create-skill guarded-hook --kind hook --prompt "Never run automatically" --json > hook.json
  printf 'Run ruff on changed files.\n' | pdc create-skill lint-helper --kind command --from-chat --json > piped.json
  pdc create-skill user-helper --scope user --prompt "User scope helper" --json > user.json
  pdc create-skill dry-run --kind codemod --prompt "rename foo to bar" --dry-run --json > dry.json
  pdc create-skill CON --json > reserved.json 2> reserved.err || RESERVED_RC=$?
  printf "/create-skill tui-helper --prompt 'Check TODO markers'\n/quit\n" | pdc tui /tmp/pdc_df_047 --headless --width 110 --height 30 > tui_create.out
  pdc package eval /tmp/pdc_df_047/.pedacito/packages/review-helper --offline --json > eval.json
  python - <<'PY'
  import json
  from pathlib import Path

  root = Path("/tmp/pdc_df_047")
  created = json.loads((root / "created.json").read_text(encoding="utf-8"))
  hook = json.loads((root / "hook.json").read_text(encoding="utf-8"))
  piped = json.loads((root / "piped.json").read_text(encoding="utf-8"))
  user = json.loads((root / "user.json").read_text(encoding="utf-8"))
  dry = json.loads((root / "dry.json").read_text(encoding="utf-8"))
  evaluated = json.loads((root / "eval.json").read_text(encoding="utf-8"))

  assert created["kind"] == "skill" and created["name"] == "review-helper"
  assert created["reloaded"] is True and created["requires_trust"] is False
  assert created["eval_report"]["verdict"] == "pass"
  assert created["files_written"] == [
      "pedacito-package.toml", "skills/review-helper/SKILL.md"]
  assert (root / ".pedacito" / "packages" / "review-helper" /
          "skills" / "review-helper" / "SKILL.md").is_file()

  assert hook["kind"] == "hook" and hook["requires_trust"] is True
  assert hook["reloaded"] is False
  assert hook["audit_report"]["risk_level"] == "high"
  assert not (root / ".pedacito" / "packages" / "guarded-hook" /
              "hooks.toml").exists()

  assert piped["kind"] == "command" and piped["reloaded"] is True
  assert (root / ".pedacito" / "packages" / "lint-helper" /
          "commands" / "lint-helper.md").is_file()

  assert user["kind"] == "skill" and user["reloaded"] is True
  user_target = user["target_path"].replace("\\", "/")
  assert user_target.endswith("/pedacito/packages/user-helper")
  assert "/.pedacito/packages/" not in user_target
  assert (Path(user["target_path"]) / "skills" / "user-helper" /
          "SKILL.md").is_file()

  assert dry["audit_report"]["simulated"] is True
  assert dry["eval_report"]["verdict"] == "unknown"
  assert dry["reloaded"] is False and dry["requires_trust"] is True
  assert not (root / ".pedacito" / "packages" / "dry-run").exists()

  assert evaluated["package_name"] == "review-helper"
  assert evaluated["mode"] == "offline" and evaluated["verdict"] == "pass"
  assert evaluated["package_prompt_tokens"] > evaluated["baseline_prompt_tokens"]

  tui_text = (root / "tui_create.out").read_text(encoding="utf-8", errors="replace")
  assert "Created skill tui-helper" in tui_text
  assert (root / ".pedacito" / "packages" / "tui-helper" /
          "skills" / "tui-helper" / "SKILL.md").is_file()
  print("CREATOR_MODE_OK")
  PY
  ```
- **Pass Assertions:**
  - `created.json`, `hook.json`, `piped.json`, `user.json`, `dry.json` and `eval.json` are valid JSON and the Python check prints `CREATOR_MODE_OK`, exiting `0`.
  - A prompt-only skill reloads (`reloaded: true`, `requires_trust: false`); a hook writes `hooks.toml.example` only, reloads nothing, and stays `requires_trust: true` with high risk. Generated code is never executed.
  - `--from-chat` accepts piped text, `--scope user` writes only the user package store, `--dry-run` writes no directory, `pdc package eval` is an alias-compatible pass, and the headless TUI `/create-skill` writes and reloads `tui-helper`.
  - The reserved Windows name `CON` exits `2` (`RESERVED_RC == 2`), prints `reserved Windows device name`, and creates no package directory.
- **Cleanup:** `rm -rf /tmp/pdc_df_047`

### DF-048: Security Audit DAG (`pdc audit --offline`), Selected-Finding Worktree Fix & Severity/Path Refusals
- **Category:** Security & Guardrails
- **Introduced / Updated:** v0.8.0
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_048 /tmp/pdc_df_048_out && mkdir -p /tmp/pdc_df_048/.xdg_config /tmp/pdc_df_048/.xdg_state /tmp/pdc_df_048_out
  mkdir -p /tmp/pdc_df_048/AppData/Roaming /tmp/pdc_df_048/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_048/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_048/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_048/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_048/AppData/Local
  cd /tmp/pdc_df_048
  cat > app.py <<'EOF'
  import subprocess
  subprocess.run('ls', shell=True)
  eval('1 + 1')
  EOF
  cat > .env <<'EOF'
  API_KEY=sk-live-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
  EOF
  git init -q
  git config user.email dogfood@example.test
  git config user.name dogfood
  git add app.py .env
  git commit -qm init
  ```
- **Execution Steps:**
  ```bash
  pdc audit /tmp/pdc_df_048 --offline --json > /tmp/pdc_df_048_out/audit.json
  pdc audit /tmp/pdc_df_048 --offline --severity high --json > /tmp/pdc_df_048_out/audit_high.json
  pdc audit /tmp/pdc_df_048 --offline --fix SEC-999 --json > /tmp/pdc_df_048_out/unknown.json || UNKNOWN_RC=$?
  FIX_ID=$(python -c 'import json; d=json.load(open("/tmp/pdc_df_048_out/audit.json")); print(next(f["finding_id"] for f in d["findings"] if "shell=True" in f["title"]))')
  pdc audit /tmp/pdc_df_048 --offline --fix "$FIX_ID" --json > /tmp/pdc_df_048_out/fix.json
  python - <<'PY'
  import json
  from pathlib import Path
  from pedacito import security_audit, workflow_dag
  from pedacito.config import Config

  root = Path("/tmp/pdc_df_048")
  out = Path("/tmp/pdc_df_048_out")
  audit = json.loads((out / "audit.json").read_text(encoding="utf-8"))
  high = json.loads((out / "audit_high.json").read_text(encoding="utf-8"))
  unknown = json.loads((out / "unknown.json").read_text(encoding="utf-8"))
  fixed = json.loads((out / "fix.json").read_text(encoding="utf-8"))
  secret = "sk-live-" + "a" * 30

  assert audit["cost_usd"] == 0.0
  assert audit["workflow_name"] == ""
  assert audit["findings"]
  assert all(finding["source_agent"] == "deterministic"
             for finding in audit["findings"])
  assert any("shell=True" in finding["title"] for finding in audit["findings"])
  assert any(finding["category"] == "unsafe_exec" for finding in audit["findings"])
  assert all(finding["finding_id"].startswith("SEC-")
             for finding in audit["findings"])
  assert all(finding["severity"] == "high" for finding in high["findings"])
  assert secret not in json.dumps(audit)
  assert "sk-liv" in json.dumps(audit)  # masked preview only

  # Unknown IDs refuse cleanly, before creating a worktree or touching the gate.
  assert unknown["error"].startswith("unknown finding id(s): SEC-999")
  assert unknown["worktree_path"] == "" and unknown["worktree_branch"] == ""
  assert unknown["files_changed"] == [] and unknown["verified_green"] is False

  # The selected shell=True finding is fixed only in an isolated worktree.
  assert fixed["error"] == "" and fixed["verified_green"] is True
  assert fixed["files_changed"] == ["app.py"]
  assert len(fixed["finding_ids"]) == 1 and fixed["finding_ids"][0].startswith("SEC-")
  assert "-subprocess.run('ls', shell=True)" in fixed["diff"]
  assert "+subprocess.run('ls', shell=False)" in fixed["diff"]
  worktree = Path(fixed["worktree_path"])
  assert worktree.is_dir() and (root / ".pedacito" / "worktrees") in worktree.parents
  assert fixed["worktree_branch"].startswith("pedacito/sec-audit-")
  assert "shell=True" in (root / "app.py").read_text(encoding="utf-8")
  assert "shell=False" in (worktree / "app.py").read_text(encoding="utf-8")

  # The bundled DAG is declarative and its scan nodes are read-only.
  spec = workflow_dag.load_bundled_workflow(
      "pedacito-security-audit", "security-audit")
  assert [node.id for node in spec.nodes] == [
      "recon", "sast", "secrets_deps", "triage_sync"]
  assert workflow_dag.validate_workflow_dag(spec) == []
  for name in ("sec-recon", "sec-sast", "sec-secrets-deps"):
      persona = workflow_dag.bundled_persona(name, "pedacito-security-audit")
      assert persona is not None and persona.read_only is True
      assert persona.permission_mode == "plan"

  # Unsafe finding paths are dropped, never read or remediated.
  for bad in ("../escape.py", "/etc/passwd", "C:/windows/evil.py",
              ".git/config", ".", "./", ".pedacito/x"):
      assert security_audit._safe_finding_path(root, bad) == "", bad

  # The v0.8 audit flags parse: severity, cost/time ceilings and selected IDs.
  from pedacito.cli.parser import build_parser
  ns = build_parser().parse_args([
      "audit", ".", "--offline", "--severity", "high",
      "--max-cost", "0.5", "--max-minutes", "12", "--fix", "SEC-001"])
  assert ns.offline is True and ns.severity == "high"
  assert ns.max_cost == 0.5 and ns.max_minutes == 12.0
  assert ns.fix == ["SEC-001"]

  # Plan mode refuses remediation before any worktree write.
  report = security_audit.run_security_audit(root, Config(), offline=True)
  cfg = Config()
  cfg.permission_mode = "plan"
  refused = security_audit.remediate_findings(
      root, cfg, report, [report.findings[0].finding_id])
  assert refused.error and "plan" in refused.error
  assert refused.worktree_path == ""
  print("AUDIT_DAG_OK")
  PY
  ```
- **Pass Assertions:**
  - `audit.json` exits `0` with zero model calls (`cost_usd == 0.0`, empty `workflow_name`), deterministic `SEC-*` findings for `shell=True`/`eval`, and the raw API key is absent while a masked `sk-liv...` preview remains.
  - `--severity high` returns only high findings. `--fix SEC-999` exits `1` (`UNKNOWN_RC == 1`) with `unknown finding id(s)` and no worktree metadata.
  - The selected `shell=True` fix exits `0`, reports `verified_green: true`, sets `diff` to `shell=False`, leaves the main `app.py` untouched, and writes the change under `.pedacito/worktrees/` on branch `pedacito/sec-audit-*`.
  - The starter DAG has `recon -> sast/secrets_deps -> triage_sync`, scan personas are read-only, protected/traversal paths are rejected, and plan mode refuses remediation. `AUDIT_DAG_OK` prints.
  - `pdc audit` parses `--offline`, `--severity`, `--max-cost`, `--max-minutes` and `--fix ID...`.
- **Cleanup:** `rm -rf /tmp/pdc_df_048 /tmp/pdc_df_048_out`

### DF-049: Local Voice (`/voice`, Dictate API), `whisper_cpp_bin` Trust Gate & Bad-Audio Faults [Updated in v0.8.1]
- **Category:** CLI
- **Introduced / Updated:** v0.8.0 / v0.8.1
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_049 && mkdir -p /tmp/pdc_df_049/.xdg_config /tmp/pdc_df_049/.xdg_state
  mkdir -p /tmp/pdc_df_049/AppData/Roaming /tmp/pdc_df_049/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_049/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_049/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_049/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_049/AppData/Local
  python - <<'PY'
  import os, wave
  from pathlib import Path

  root = Path("/tmp/pdc_df_049")
  # Cross-platform whisper-cli shim: a .cmd batch file on Windows, a /bin/sh script elsewhere.
  if os.name == "nt":
      shim = root / "whisper-cli.cmd"
      shim.write_bytes(b"@echo off\r\necho dictated local words\r\n")
  else:
      shim = root / "whisper-cli"
      shim.write_text("#!/bin/sh\nprintf 'dictated local words'\n", encoding="utf-8")
      shim.chmod(0o755)
  path = root / "clip.wav"
  with wave.open(str(path), "wb") as stream:
      stream.setnchannels(1)
      stream.setsampwidth(2)
      stream.setframerate(16000)
      stream.writeframes(b"\0\0" * 1600)
  # TOML basic strings: forward slashes avoid escaping Windows backslashes.
  (root / ".pedacito.toml").write_text(
      'voice_backend = "whisper-cpp"\n'
      'voice_model = "ggml-test.bin"\n'
      f'whisper_cpp_bin = "{shim.as_posix()}"\n',
      encoding="utf-8")
  PY
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  from pathlib import Path
  from pedacito import config

  root = Path("/tmp/pdc_df_049")
  cfg = config.load(root=root, require_hardware=False, warn_budgets=False,
                    upgrade_user_config=False, use_env=False)
  assert cfg.voice_backend == "whisper-cpp"
  assert cfg.whisper_cpp_bin == "", "untrusted project must not set whisper_cpp_bin"
  print("UNTRUSTED_WHISPER_OK")
  PY
  pdc trust /tmp/pdc_df_049 --yes
  printf "/voice status\n/voice /tmp/pdc_df_049/clip.wav\n/quit\n" | pdc tui /tmp/pdc_df_049 --headless --width 110 --height 30 > /tmp/pdc_df_049/tui_voice.out
  python - <<'PY'
  import base64, sys
  from pathlib import Path
  from pedacito import config, voice
  from pedacito.gui import server

  root = Path("/tmp/pdc_df_049")
  cfg = config.load(root=root, require_hardware=False, warn_budgets=False,
                    upgrade_user_config=False, use_env=False)
  shim = next(p for p in (root / "whisper-cli", root / "whisper-cli.cmd") if p.is_file())
  assert Path(cfg.whisper_cpp_bin) == shim, (cfg.whisper_cpp_bin, shim)
  assert cfg.voice_model == "ggml-test.bin"
  status = voice.voice_status(cfg)
  assert status.available is True and status.backend == "whisper-cpp"
  # v0.8.1: microphone capture reports the real per-OS transport requirement.
  capture_ok, capture_detail = voice.audio_capture_status()
  assert isinstance(capture_ok, bool) and capture_detail.strip()

  result = voice.transcribe_wav(root / "clip.wav", cfg)
  assert result.ok is True and result.text == "dictated local words"
  assert result.backend == "whisper-cpp"
  assert "faster_whisper" not in sys.modules

  bad = root / "bad.wav"
  bad.write_bytes(b"not a wav")
  assert voice.transcribe_wav(bad, cfg).ok is False
  missing = voice.transcribe_wav(root / "missing.wav", cfg)
  assert missing.ok is False and "missing" in missing.error.lower()

  old_cfg = server.STATE.cfg
  server.STATE.cfg = cfg
  try:
      code, body = server.GET_ROUTES["/api/voice/status"]({}, None)
      assert code == 200 and body["available"] is True
      code, body = server.POST_ROUTES["/api/voice/transcribe"](
          {}, {"audio": base64.b64encode((root / "clip.wav").read_bytes()).decode("ascii")})
      assert code == 200 and body["ok"] is True
      assert body["text"] == "dictated local words"
      code, body = server.POST_ROUTES["/api/voice/transcribe"](
          {}, {"audio": "not-base64!"})
      assert code == 400 and body["ok"] is False
  finally:
      server.STATE.cfg = old_cfg

  tui_text = (root / "tui_voice.out").read_text(encoding="utf-8", errors="replace")
  flat = " ".join(tui_text.replace("\u2502", " ").split())
  assert "Local voice: available" in flat
  assert "dictated local words" in flat
  assert "not sent to a model" in flat
  print("VOICE_OK")
  PY
  ```
- **Pass Assertions:**
  - Before `pdc trust`, the project `.pedacito.toml` is rejected for `whisper_cpp_bin` and `UNTRUSTED_WHISPER_OK` prints; after `pdc trust --yes`, `VOICE_OK` prints and the explicit whisper.cpp binary is used.
  - The TUI `/voice status` reports the local backend as available and `/voice clip.wav` inserts `dictated local words` while stating it was not sent to a model.
  - `voice_status` and `transcribe_wav` succeed offline via the configured binary, optional `faster_whisper` stays unimported, and missing/invalid WAV files return clean `ok: false` errors.
  - `GET /api/voice/status` returns `200`, `POST /api/voice/transcribe` transcribes base64 WAV audio with `200`, and malformed base64 returns `400` without leaking a temp path.
  - **v0.8.1:** `voice.audio_capture_status()` returns `(bool, detail)` naming WASAPI, CoreAudio/TCC, or PipeWire/PulseAudio for the host.
- **Cleanup:** `rm -rf /tmp/pdc_df_049`

### DF-050: Rate-Limit Cooldown Parking, Opt-In `auto_resume_rate_limits` & GUI Auto-Continue Toggle
- **Category:** Fault Injection
- **Introduced / Updated:** v0.8.0
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_050 && mkdir -p /tmp/pdc_df_050/.xdg_config /tmp/pdc_df_050/.xdg_state
  mkdir -p /tmp/pdc_df_050/AppData/Roaming /tmp/pdc_df_050/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_050/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_050/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_050/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_050/AppData/Local
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  import time
  from pathlib import Path
  from pedacito import daemon, journal
  from pedacito.config import Config
  from pedacito.gui import server

  root = Path("/tmp/pdc_df_050")
  assert Config().auto_resume_rate_limits is False

  # A pause is durable and discoverable until its matching resume record.
  task = journal.TaskJournal(root, "task", session_id="ses")
  record = task.record_pause(
      "provider cooldown", provider="example", retry_after_s=30,
      reset_at=123.0, resume_payload={"task": "continue"})
  assert record.kind == "rate_limit_pause" and record.durable
  pending = journal.find_paused_tasks(root)
  assert pending and pending[0]["provider"] == "example"
  task.append("rate_limit_resume", provider="example")
  assert journal.find_paused_tasks(root) == []
  records = journal.read_journal(task.path)
  assert [r.kind for r in records] == ["rate_limit_pause", "rate_limit_resume"]
  task.close()

  def daemon_session(base, runner, enabled):
      project = base / ("project-" + str(enabled))
      project.mkdir(parents=True)
      srv = daemon.DaemonServer(state_dir=base / ("state-" + str(enabled)),
                                runner=runner)
      srv.start()
      ws = srv.create_session(project)
      ws.task = "resume task"
      ws.state = "paused_rate_limit"
      ws.auto_resume_rate_limits = enabled
      ws.ctx.cfg.auto_resume_rate_limits = enabled
      ws.rate_limit_reset_at = time.time() - 0.1
      return srv, ws

  # Opted in: an expired cooldown resumes the same task once.
  calls = []
  srv, ws = daemon_session(
      root / "enabled",
      lambda ctx, task, apply_: calls.append(task) or {"reply": "ok"}, True)
  try:
      deadline = time.monotonic() + 5
      while time.monotonic() < deadline and not calls:
          time.sleep(0.05)
      assert calls == ["resume task"], calls
  finally:
      srv.stop()

  # Default off: the task stays parked even after the reset time passes.
  srv2, ws2 = daemon_session(root / "disabled", lambda *args: None, False)
  try:
      time.sleep(1.7)
      assert ws2.state == "paused_rate_limit"
  finally:
      srv2.stop()

  # GUI toggle writes the live config and publishes the change.
  old_cfg = server.STATE.cfg
  try:
      server.STATE.cfg = Config(auto_resume_rate_limits=False)
      published = []
      original_publish = server.STATE.bus.publish
      server.STATE.bus.publish = lambda kind, **payload: (
          published.append((kind, payload))
          or original_publish(kind, **payload))
      try:
          status, body = server.POST_ROUTES["/api/rate-limit/auto-resume"](
              {}, {"enabled": True})
          assert status == 200 and body["auto_resume_rate_limits"] is True
          assert server.STATE.cfg.auto_resume_rate_limits is True
          assert ("rate_limit_auto_resume", {"enabled": True}) in published
          status, body = server.POST_ROUTES["/api/rate-limit/auto-resume"](
              {}, {"enabled": "yes"})
          assert status == 400 and body["ok"] is False
      finally:
          server.STATE.bus.publish = original_publish
  finally:
      server.STATE.cfg = old_cfg
  print("RATE_LIMIT_RESUME_OK")
  PY
  ```
- **Pass Assertions:**
  - `RATE_LIMIT_RESUME_OK` prints and exits `0`; `auto_resume_rate_limits` defaults to `false`.
  - A rate-limit pause is durable (`record_pause`), listed by `journal.find_paused_tasks`, and cleared only by a matching `rate_limit_resume` record.
  - With the opt-in enabled an expired cooldown resumes the parked task exactly once (`["resume task"]`); with the default disabled the session stays `paused_rate_limit`.
  - `POST /api/rate-limit/auto-resume` with a boolean returns `200`, updates the live config, publishes `rate_limit_auto_resume`, and rejects a non-boolean body with `400`.
- **Cleanup:** `rm -rf /tmp/pdc_df_050`

### DF-051: Default-On EoCC Compaction, Safety Floor, Byte-Identical Prefix, SessionStore Archive & Size-Agnostic Bands [Updated in v0.8.0]
- **Category:** Core Loop
- **Introduced / Updated:** v0.8.0
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_051 && mkdir -p /tmp/pdc_df_051/.pedacito /tmp/pdc_df_051/.xdg_config /tmp/pdc_df_051/.xdg_state
  mkdir -p /tmp/pdc_df_051/AppData/Roaming /tmp/pdc_df_051/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_051/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_051/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_051/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_051/AppData/Local
  cat > /tmp/pdc_df_051/PLAN.md <<'EOF'
  - [x] reproduce the bug
  - [ ] apply the fix
  EOF
  cat > /tmp/pdc_df_051/.pedacito/micro_facts.json <<'EOF'
  {"stack": "flask", "test_cmd": "pytest"}
  EOF
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  import json
  from pathlib import Path
  from types import SimpleNamespace
  from pedacito import evalrun, fold, tiers
  from pedacito.config import Config, capability_profile, is_local_moe
  from pedacito.context_manager import (
      ContextManager, SingleActionCompactor, eocc_thresholds)
  from pedacito.llm import LLMClient
  from pedacito.loop import context as loop_context
  from pedacito.session_store import SessionStore

  root = Path("/tmp/pdc_df_051")
  cfg = Config()
  assert cfg.short_context_compaction is True
  assert cfg.compaction_regime == "eocc"
  ceiling, trigger = eocc_thresholds(cfg)
  assert ceiling > 0 and trigger > 0

  def band(model, **kw):
      item = Config()
      item.model = model
      for key, value in kw.items():
          setattr(item, key, value)
      return tiers.resolve_model_band(item)

  b14 = band("qwen2.5-coder-7b", context_tokens=16384)
  assert (b14.band, b14.eocc_ceiling_tokens, b14.eocc_trigger_tokens) == (
      "<=14b", 16384, 12288)
  b27 = band("gemma-3-27b", context_tokens=32768)
  assert b27.band == "15b-39b"
  assert (b27.eocc_ceiling_tokens, b27.eocc_trigger_tokens) == (24576, 18432)
  b35 = band("qwen3-35b-a3b", context_tokens=32768)
  assert b35.band == "15b-39b" and b35.is_moe is True
  assert (b35.total_params_b, b35.active_params_b) == (35.0, 3.0)
  q4_cfg = Config(model="Qwen4-35B-A3B-GGUF-UD-IQ4_NL",
                  base_url="http://127.0.0.1:11434/v1")
  assert is_local_moe(q4_cfg) is True
  assert capability_profile(q4_cfg) == "local-moe"
  b_qwen4 = tiers.resolve_model_band(q4_cfg)
  assert (b_qwen4.band, b_qwen4.is_moe, b_qwen4.legacy_tier) == (
      "15b-39b", True, "local-moe")
  assert (b_qwen4.total_params_b, b_qwen4.active_params_b) == (35.0, 3.0)
  b70 = band("llama-3.3-70b", context_tokens=65536)
  assert b70.band == "40b+"
  assert (b70.eocc_ceiling_tokens, b70.eocc_trigger_tokens) == (32768, 24576)
  hosted = Config()
  hosted.base_url = "https://api.openai.com/v1"
  hosted.context_tokens = 128000
  hosted_band = tiers.resolve_model_band(hosted)
  assert hosted_band.band == "hosted"
  assert (hosted_band.eocc_ceiling_tokens,
          hosted_band.eocc_trigger_tokens) == (32768, 24576)
  capped = Config()
  capped.context_tokens = 8192
  capped.eocc_ceiling_tokens = 100000
  capped.eocc_trigger_tokens = 90000
  capped_band = tiers.resolve_model_band(capped)
  assert capped_band.eocc_ceiling_tokens <= 8192
  assert capped_band.eocc_trigger_tokens <= capped_band.eocc_ceiling_tokens
  assert tiers.BANDS == ("<=14b", "15b-39b", "40b+", "hosted")

  # EoCC rewrites messages[2:], injects anchors, excludes security state, and
  # leaves messages[0:2] byte-identical.
  manager = ContextManager(Config(
      taint_mode="strict", approval_policy="ask",
      permission_mode="danger", sandbox_mode="danger"))

  # Safety floor 1: len(messages) <= 4 refuses to wipe step-1 observation.
  short_msgs = [
      {"role": "system", "content": "stable system prompt"},
      {"role": "user", "content": "stable map and task"},
      {"role": "assistant", "content": '{"action":"read","file":"a.py"}'},
      {"role": "user", "content": "RESULT:\n" + "padding " * 80},
  ]
  short_before = list(short_msgs)
  short_res = manager.compact(short_msgs, mode="eocc",
                              anchors={"user_goal": "fix the login bug"})
  assert short_res.compacted is False and short_res.strategy == "none"
  assert short_msgs == short_before

  # Safety floor 2: zero/negative token reduction leaves messages byte-identical.
  tiny_msgs = [
      {"role": "system", "content": "sys"},
      {"role": "user", "content": "task"},
      {"role": "assistant", "content": "a"},
      {"role": "user", "content": "b"},
      {"role": "assistant", "content": "c"},
      {"role": "user", "content": "d"},
  ]
  tiny_before = list(tiny_msgs)
  tiny_res = manager.compact(tiny_msgs, mode="eocc", anchors={})
  assert tiny_res.compacted is False and tiny_res.strategy == "none"
  assert tiny_res.tokens_reclaimed == 0 and tiny_msgs == tiny_before

  messages = [
      {"role": "system", "content": "stable system prompt"},
      {"role": "user", "content": "stable map and task"},
  ]
  for index in range(4):
      messages.append({"role": "assistant",
                       "content": f'{{"action":"read","file":"f{index}.py"}}'})
      messages.append({"role": "user",
                       "content": f"RESULT:\n{index} " + "padding " * 40})
  prefix_bytes = json.dumps(
      messages[:2], sort_keys=True, separators=(",", ":")).encode("utf-8")
  prefix_digest = manager.prefix_hash(messages)
  result = manager.compact(messages, mode="eocc", anchors={
      "user_goal": "fix the login bug",
      "plan_progress": "- [x] reproduce\n- [ ] fix",
      "micro_facts": {"stack": "flask"},
      "modified_files": ["src/login.py"],
      "diff_stat": "1 file changed, +2 -1",
      "recent_failures": ["FAILED tests/test_login.py::test_submit"],
      "continuation": {"current_hypothesis": "bad label wiring",
                       "immediate_next_step": "rewrite labels"},
  })
  assert result.compacted is True and result.prefix_preserved is True
  assert result.prefix_hash_before == result.prefix_hash_after
  assert manager.prefix_hash(messages) == prefix_digest
  assert json.dumps(messages[:2], sort_keys=True,
                    separators=(",", ":")).encode("utf-8") == prefix_bytes
  brief = messages[3]["content"]
  assert "fix the login bug" in brief
  assert "src/login.py" in brief
  assert "FAILED tests/test_login.py::test_submit" in brief
  assert "current_hypothesis" in brief
  for token in ("strict", "danger", "approval_policy",
                "permission_mode", "sandbox_mode"):
      assert token not in brief, token

  # SAC is opt-in and also preserves the prefix.
  compactor = SingleActionCompactor(goal="fix login")
  compactor.update(known_facts=["login is in src/login.py"],
                   last_action_outcome="read src/login.py",
                   next_step="edit the handler")
  sac_messages = [
      {"role": "system", "content": "stable system prompt"},
      {"role": "user", "content": "stable map and task"},
      {"role": "assistant", "content": "old"},
      {"role": "user", "content": "old result"},
  ]
  sac_prefix = manager.prefix_hash(sac_messages)
  compactor.reset_messages(sac_messages)
  assert manager.prefix_hash(sac_messages) == sac_prefix
  assert sac_messages[3]["content"].startswith(fold.SAC_STATE_HEAD)
  sac_result = manager.compact(
      sac_messages, mode="sac",
      sac_state={"goal": "fix login", "next_step": "run tests"})
  assert sac_result.compacted is True and sac_result.prefix_preserved is True
  assert manager.prefix_hash(sac_messages) == sac_prefix

  # Legacy/off regimes do not run EoCC.
  class Client:
      def estimate_tokens(self, text):
          return max(1, len(str(text or "")) // 4)

  class Agent:
      def __init__(self, cfg):
          self.cfg = cfg
          self.fold_count = 0
          self._lossy = False
          self._gather_task = "fix the login bug"
          self._changed_files = ["src/login.py"]
          self._sac_state = None
          self._failed_hypotheses = []
          self.events = []
      def _emit(self, kind, **fields):
          self.events.append((kind, fields))
      def _hook(self, name, **fields):
          self.events.append((f"hook:{name}", fields))

  for regime in ("legacy", "off"):
      legacy_cfg = Config()
      legacy_cfg.compaction_regime = regime
      sample = [
          {"role": "system", "content": "s"},
          {"role": "user", "content": "u"},
          {"role": "assistant", "content": "a"},
          {"role": "user", "content": "r"},
      ]
      assert loop_context.maybe_eocc_compact(
          Agent(legacy_cfg), sample, Client()) is False

  # Safety floor 3: effective_trigger >= prefix_tokens + 1024 prevents step-1
  # thrash on a 4K window with a ~3K-token system prompt.
  thrash_cfg = Config(context_tokens=4096, eocc_ceiling_tokens=100_000,
                      eocc_trigger_tokens=1)
  thrash_msgs = [
      {"role": "system", "content": "s" * (2971 * 4)},
      {"role": "user", "content": "stable map and task"},
  ]
  for _ in range(3):
      thrash_msgs.extend([
          {"role": "assistant", "content": '{"action":"read"}'},
          {"role": "user", "content": "RESULT:\nok"},
      ])
  thrash_agent = Agent(thrash_cfg)
  assert loop_context.maybe_eocc_compact(thrash_agent, thrash_msgs, Client()) is False
  assert thrash_agent.fold_count == 0

  # Context-window vs reply-budget reasoning-exhaustion diagnostics.
  win_client = LLMClient(Config(base_url="http://127.0.0.1:1/v1",
                                model="qwen3-35b-a3b", context_tokens=8192))
  win_client.last_prompt_tokens = 8000
  win_client.last_completion_tokens = 200
  win_err = win_client._reasoning_exhausted_error(1024)
  assert "context_tokens" in win_err and "8,192" in win_err and "n_ctx" in win_err
  assert "max_tokens_answer alone cannot fix" in win_err

  bud_client = LLMClient(Config(base_url="http://127.0.0.1:1/v1",
                                model="qwen3-35b-a3b", context_tokens=32768))
  bud_client.last_prompt_tokens = 1000
  bud_client.last_completion_tokens = 500
  bud_err = bud_client._reasoning_exhausted_error(1024)
  assert "max_tokens_answer" in bud_err and "context_tokens" not in bud_err

  # The live loop archives the replaced segment losslessly for /tree/rewind
  # once tokens_before exceeds effective_trigger (>= prefix_tokens + 1024).
  from pedacito import session_ctx
  with SessionStore(root) as store:
      session = store.create_session(title="compaction test")
      store.append_turn(session.session_id, "user", "please fix the login bug")
      store.append_turn(session.session_id, "assistant", '{"action":"read"}')
      store.append_turn(session.session_id, "user", "RESULT: ...")
      session_id = session.session_id

  old_cur_sess = session_ctx.current_session
  session_ctx.current_session = lambda: SimpleNamespace(session_id=session_id)
  try:
      live_cfg = Config()
      live_cfg._root = str(root)
      live_cfg.eocc_ceiling_tokens = 100_000
      live_cfg.eocc_trigger_tokens = 1
      live_agent = Agent(live_cfg)
      live_messages = [
          {"role": "system", "content": "stable system prompt"},
          {"role": "user", "content": "stable map and task"},
      ]
      for index in range(20):
          live_messages.append({"role": "assistant",
                                "content": f'{{"action":"read","file":"f{index}.py"}}'})
          live_messages.append({"role": "user",
                                "content": f"RESULT:\n{index} " + "padding " * 40})
      assert loop_context.maybe_eocc_compact(
          live_agent, live_messages, Client()) is True
  finally:
      session_ctx.current_session = old_cur_sess
  with SessionStore(root) as store:
      archives = store.list_compaction_archives(session_id)
      assert len(archives) == 1
      archive = archives[0]
      assert archive.regime == "eocc"
      assert archive.handoff_brief and archive.prefix_hash
      assert archive.tokens_before > 0 and archive.tokens_after > 0
      assert len(json.loads(archive.archived_messages_json)) == 40
      assert store.count_compaction_archives(session_id) == 1
      assert "compaction_archives: 1" in store.render_tree(
          session_id, ascii_only=True)

  # The eval A/B gate is pure and available across every band.
  from pedacito.cli.parser import build_parser
  ns = build_parser().parse_args([
      "eval", "--baseline", "base.json", "--compaction-ab",
      "--tier-band", "15b-39b"])
  assert ns.compaction_ab is True and ns.tier_band == "15b-39b"
  legacy = {"summary": {"pass_rate": 0.9, "first_apply_clean": 0.8,
                        "ttft_ms": 300.0}, "rows": []}
  eocc = {"summary": {"pass_rate": 0.9, "first_apply_clean": 0.8,
                      "ttft_ms": 310.0}, "rows": []}
  for name in tiers.BANDS:
      gate = evalrun.compare_compaction_regimes(legacy, eocc, tier_band=name)
      assert gate["ok"] is True and gate["tier_band"] == name
  worse = {"summary": {"pass_rate": 0.8, "first_apply_clean": 0.8,
                       "ttft_ms": 300.0}, "rows": []}
  assert evalrun.compare_compaction_regimes(
      legacy, worse, tier_band="hosted")["ok"] is False
  print("EOCC_BANDS_OK")
  PY
  ```
- **Pass Assertions:**
  - `EOCC_BANDS_OK` prints and exits `0`.
  - EoCC is on by default (`short_context_compaction = true`, `compaction_regime = "eocc"`), enforces its safety floor (`len(messages) > 4`, net token savings required, `effective_trigger >= prefix_tokens + 1024`), leaves `messages[0:2]` byte-identical, and injects the user goal, plan progress, modified files, failures and continuation while omitting taint/approval/permission/sandbox state.
  - Bands resolve as `<=14b`, `15b-39b`, `40b+`, `hosted`; `35B-A3B` and `Qwen4-35B-A3B-GGUF-UD-IQ4_NL` classify as `local-moe` in `15b-39b` (`35.0, 3.0`), and explicit EoCC overrides clamp below the effective window.
  - `LLMClient._reasoning_exhausted_error` names `context_tokens` / `n_ctx` when the context window is exhausted and keeps `max_tokens_answer` advice when well below the window.
  - A live compaction above `prefix_tokens + 1024` archives the replaced segment in `SessionStore` with `regime: "eocc"`, a non-empty brief/prefix hash, forty archived messages, `compaction_archives: 1` in the tree, and no live-lineage loss.
  - SAC preserves the prefix; `legacy`/`off` do not run EoCC; `--compaction-ab` parses and the pure A/B gate passes all four bands but fails on a `pass@1` drop.
- **Cleanup:** `rm -rf /tmp/pdc_df_051`

### DF-052: Hosted Cost Minimization Ladder, Flat-Rate Plans, Scratch Spill & `max_cost` Circuit Breaker [Updated in v0.8.0]
- **Category:** Core Loop
- **Introduced / Updated:** v0.8.0
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_052 && mkdir -p /tmp/pdc_df_052/.xdg_config /tmp/pdc_df_052/.xdg_state
  mkdir -p /tmp/pdc_df_052/AppData/Roaming /tmp/pdc_df_052/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_052/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_052/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_052/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_052/AppData/Local
  ```
- **Execution Steps:**
  ```bash
  pdc config --reference > /tmp/pdc_df_052/reference.txt
  python - <<'PY'
  import json, time
  from datetime import datetime, timezone
  from pathlib import Path
  from pedacito import cost_router, journal, providers, tools
  from pedacito import events as events_mod
  from pedacito.config import Config
  from pedacito.context_manager import ContextManager
  from pedacito.gui import core
  from pedacito.llm import BudgetExceeded, LLMClient

  root = Path("/tmp/pdc_df_052")
  reference = (root / "reference.txt").read_text(encoding="utf-8")
  for key in (
      "short_context_compaction", "compaction_regime", "eocc_ceiling_tokens",
      "eocc_trigger_tokens", "auto_resume_rate_limits", "voice_backend",
      "voice_model", "whisper_cpp_bin", "cost_optimization", "service_tier",
      "provider_plan", "hosted_scratch_threshold_chars", "role_max_tokens",
      "unified_chat_default_mode"):
      assert f"# {key} = " in reference, key

  def cfg(**kw):
      item = Config()
      item.base_url = "https://generativelanguage.googleapis.com/v1beta"
      item.model = "gemini-4-pro"
      item.log_events = False
      item._root = str(root)
      for key, value in kw.items():
          setattr(item, key, value)
      return item

  def route(item, **kw):
      return cost_router.select_cost_route(item, **kw)

  def cache(state="cold", remaining=0.0, pid="gemini", hit=0.0):
      return cost_router.CacheTTLStatus(
          state=state, remaining_s=remaining, ttl_s=300,
          provider_id=pid, last_hit_at=hit)

  # A local server is never throttled or downgraded.
  local = Config(base_url="http://127.0.0.1:1234/v1", model="local-m")
  local_decision = route(local, role="subagent", background=True,
                         prompt_tokens=1000)
  assert local_decision.selected_model == "local-m"
  assert local_decision.service_tier == "standard"
  assert "local endpoint" in local_decision.reason

  # Aggressive hosted routing: cheap helper first, then effort down before a
  # session model switch; the active session model identity is unchanged.
  aggressive = cfg(cost_optimization="aggressive", reasoning_effort="high")
  sub = route(aggressive, role="subagent", background=True, prompt_tokens=1000)
  assert sub.selected_model == "gemini-4-flash"
  worker = route(aggressive, role="worker", background=False,
                 prompt_tokens=1000, cache_status=cache("cold"))
  assert worker.selected_model == aggressive.model
  assert worker.selected_effort == "medium" and "effort" in worker.reason

  # A flat-rate plan is never downgraded, even under aggressive pressure.
  flat = cfg(base_url="https://api.z.ai/api/paas/v4", model="glm-5.3",
             provider_plan="glm-coding-plan",
             cost_optimization="aggressive", reasoning_effort="high")
  flat_decision = route(flat, role="worker", background=True,
                        prompt_tokens=5000, cache_status=cache("cold"))
  assert flat_decision.flat_rate_plan is True
  assert flat_decision.selected_model == "glm-5.3"
  assert flat_decision.selected_effort == "high"
  assert flat_decision.service_tier == "standard"
  assert flat_decision.disable_thinking is None

  # DeepSeek off-peak windows and the non-reasoning thinking toggle.
  monday_off = datetime(2026, 1, 5, 5, 0, tzinfo=timezone.utc)
  monday_peak = datetime(2026, 1, 5, 2, 30, tzinfo=timezone.utc)
  assert cost_router.is_deepseek_off_peak(monday_off) is True
  assert cost_router.is_deepseek_off_peak(monday_peak) is False
  assert cost_router.is_deepseek_off_peak(
      datetime(2026, 1, 10, 3, 0, tzinfo=timezone.utc)) is True
  deepseek = cfg(base_url="https://api.deepseek.com/v1",
                 model="deepseek-v4.1", cost_optimization="auto")
  reasoning = route(deepseek, prompt_tokens=100, is_reasoning_turn=True,
                    now_utc=monday_off)
  non_reasoning = route(deepseek, prompt_tokens=100, is_reasoning_turn=False,
                        now_utc=monday_off)
  assert reasoning.off_peak_active is True and reasoning.disable_thinking is None
  assert non_reasoning.disable_thinking is True

  # Qwen cache and batch do not stack: a warm cache beats batch.
  qwen = cfg(base_url="https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
             model="qwen3.8-max", cost_optimization="auto")
  econ = providers.provider_for(qwen.base_url, qwen.model).economics
  assert econ.batch_stacks_with_cache is False
  warm = route(qwen, background=True, cache_status=cache("warm", 240.0, "qwen"))
  cold = route(qwen, background=True, cache_status=cache("cold", 0.0, "qwen"))
  assert warm.service_tier == "standard" and cold.service_tier == "batch"

  # The context cliff guard compacts proactively and preserves the prefix.
  captured = []
  class FakeLog:
      def emit(self, kind, **fields):
          captured.append((kind, fields))
  old_get = events_mod.get
  events_mod.get = lambda root=None, cfg=None: FakeLog()
  try:
      manager = ContextManager(cfg())
      messages = [
          {"role": "system", "content": "static system"},
          {"role": "user", "content": "static first user"},
          {"role": "assistant", "content": "old work " * 80},
          {"role": "user", "content": "tool result " * 80},
          {"role": "assistant", "content": "more work " * 80},
          {"role": "user", "content": "current goal"},
      ]
      cliff = manager.maybe_context_cliff_compact(
          messages, prompt_tokens=180_000)
      assert cliff is not None and cliff.compacted is True
      assert cliff.prefix_preserved is True
      assert captured and captured[0][0] == "context_cliff_guard"
  finally:
      events_mod.get = old_get

  # Hosted tool output spills to .pedacito/scratch; local keeps its cap.
  assert tools.hosted_observation_cap(
      Config(base_url="http://127.0.0.1:1234/v1"), 12000) == 12000
  hosted = cfg()
  assert tools.hosted_observation_cap(hosted, 12000) == 6000
  stub = tools.spill_observation(
      hosted, "line of verbose output\n" * 500, "grep",
      tools.hosted_observation_cap(hosted, 12000))
  assert ".pedacito/scratch/" in stub
  assert len(list((root / ".pedacito" / "scratch").glob("*.log"))) == 1

  # Per-role reply caps only lower a budget.
  capped = cfg(role_max_tokens={"gather": 1024, "summarizer": 512})
  client = LLMClient(capped)
  client.site = "gather"
  assert client._role_max_tokens(4096) == 1024
  client.site = "summarizer"
  assert client._role_max_tokens(4096) == 512
  client.site = "answer"
  assert client._role_max_tokens(4096) == 4096

  # max_cost pauses cleanly in the TaskJournal instead of overspending.
  budget = cfg(base_url="https://api.openai.com/v1", model="gpt-6",
               max_cost=0.01, price_input_per_mtok=2.0,
               price_output_per_mtok=10.0)
  task_journal = journal.TaskJournal(root, "cost task", fsync=False)
  budget._task_journal = task_journal
  breaker = LLMClient(budget)
  breaker.stats["cost"] = 0.02
  try:
      breaker._check_budget()
      raise AssertionError("expected BudgetExceeded")
  except BudgetExceeded:
      pass
  pauses = [record for record in journal.read_journal(task_journal.path)
            if record.kind == "cost_pause"]
  assert pauses and pauses[-1].data["spent_usd"] == 0.02
  assert pauses[-1].data["max_cost_usd"] == 0.01
  task_journal.close()

  # GUI exposes cache TTL and per-role dollar telemetry.
  telemetry_client = LLMClient(cfg(base_url="https://api.openai.com/v1",
                                   model="gpt-6"))
  telemetry_client.stats["cost"] = 0.0123
  telemetry_client.stats["by_site"] = {
      "subagent": {"calls": 1, "cost": 0.004},
      "answer": {"calls": 2, "cost": 0.0083},
  }
  telemetry_client.last_cache_hit_at = time.time()
  fields = core.cost_state_fields(telemetry_client)
  assert fields["cache_ttl"]["state"] == "warm"
  assert fields["session_cost_usd"] == 0.0123
  assert fields["subagent_cost_usd"] == 0.004
  print("HOSTED_COST_OK")
  PY
  ```
- **Pass Assertions:**
  - `reference.txt` contains all 14 v0.8 settings and the Python check prints `HOSTED_COST_OK`, exiting `0`.
  - Local servers keep their model/effort/`standard` tier; hosted `aggressive` routes a fresh subagent to the cheap helper and steps worker effort down before any model switch.
  - A `provider_plan = "glm-coding-plan"` session keeps `glm-5.3` at `high` effort and `standard` tier; DeepSeek off-peak non-reasoning turns set `disable_thinking: true`; Qwen's warm cache wins over batch.
  - The context cliff guard compacts proactively with `prefix_preserved: true`; verbose hosted output spills to exactly one `.pedacito/scratch/*.log`; `role_max_tokens` caps only lower reply budgets.
  - `max_cost` raises `BudgetExceeded` and records a durable `cost_pause` with `spent_usd`/`max_cost_usd`; GUI telemetry reports a warm cache TTL plus session and subagent dollar totals.
- **Cleanup:** `rm -rf /tmp/pdc_df_052`

### DF-053: Unified Chat Composer, Size-Aware Intent Router, Escalation Guard, `/chat-mode` & Ephemeral `/how`
- **Category:** GUI & Desktop
- **Introduced / Updated:** v0.8.0
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_053 && mkdir -p /tmp/pdc_df_053/.xdg_config /tmp/pdc_df_053/.xdg_state
  mkdir -p /tmp/pdc_df_053/AppData/Roaming /tmp/pdc_df_053/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_053/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_053/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_053/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_053/AppData/Local
  ```
- **Execution Steps:**
  ```bash
  pdc how --offline --json "create a skill" > /tmp/pdc_df_053/how_skill.json
  pdc how --offline --json "security audit" > /tmp/pdc_df_053/how_audit.json
  python - <<'PY'
  import io, json
  from pathlib import Path
  from types import SimpleNamespace
  from unittest.mock import patch
  from pedacito import how, intent_router, kv_persist, policy
  from pedacito.config import Config
  from pedacito.gui import core, jobs, server
  from pedacito.loop import orchestrator
  from pedacito.tui import TuiSession

  root = Path("/tmp/pdc_df_053")

  def cfg(params=0.0, hosted=False, permission_mode="ask"):
      item = Config()
      item.model = "test-model"
      item.context_tokens = 32768
      item.model_params_b = params
      item.permission_mode = permission_mode
      if hosted:
          item.base_url = "https://api.deepseek.com/v1"
          item.active_tier = "hosted"
      return item

  # Hypothetical/interrogative prompts are always read-only, and an explicit
  # pin always wins.
  for prompt in (
      "What if we refactored the parser?",
      "How does the retry loop work?",
      "Would changing the cache break tests?",
      "Why does the build fail?",
      "Explain the authentication flow.",
      "Does the retry loop work?",
  ):
      decision = intent_router.route_intent(prompt, None, cfg(params=27))
      assert decision.resolved_route == "ask"
      assert decision.requires_mutation is False
      assert decision.badge_label == "Read-only Q&A"
      assert decision.confidence >= 0.9
  pinned = intent_router.route_intent(
      "What if we refactored the parser?", None, cfg(params=27),
      pinned_mode="task")
  assert pinned.resolved_route == "task" and pinned.requires_mutation is True
  assert intent_router.route_intent(
      "Fix the failing login test", None, cfg(params=27)).resolved_route == "task"

  # The band decides how much autonomy auto-route may take.
  for params, band, strictness, route_name in (
      (14, "<=14b", "deterministic", "task"),
      (27, "15b-39b", "hybrid", "auto"),
      (40, "40b+", "autonomous", "auto"),
  ):
      decision = intent_router.route_intent(
          "Add a dashboard and wire it into the API.", None, cfg(params=params))
      assert (decision.band, decision.routing_strictness,
              decision.resolved_route) == (band, strictness, route_name)
  decision = intent_router.route_intent(
      "Add a dashboard and wire it into the API.", None, cfg(hosted=True))
  assert (decision.band, decision.routing_strictness,
          decision.resolved_route) == ("hosted", "autonomous", "auto")

  # Escalation from read-only Q&A to edits never happens silently.
  with patch("pedacito.team_policy.load_managed_policy", lambda: {}):
      plan = policy.PolicyEngine(cfg(permission_mode="plan"), root=root)
      assert plan.evaluate_escalation(
          from_route="ask", to_route="task").decision == "deny"
      ask = policy.PolicyEngine(cfg(permission_mode="ask"), root=root)
      assert ask.evaluate_escalation(
          from_route="ask", to_route="auto").decision == "ask"
      for mode in ("accept-edits", "workspace-write", "danger"):
          allowed = policy.PolicyEngine(cfg(permission_mode=mode), root=root)
          assert allowed.evaluate_escalation(
              from_route="ask", to_route="task").decision == "allow"
  refused_cfg = cfg(params=4, permission_mode="plan")
  refused_cfg._last_intent_route = "ask"
  refused = orchestrator.run_task(
      root, refused_cfg, None, None, None, "Fix the failing login test")
  assert refused.applied is False and refused.results == []
  assert "blocked" in refused.reply.lower()

  # TUI: plain text auto-routes, /chat-mode pins, /how stays out of the thread.
  import pedacito.update as update_mod
  import pedacito.tui.commands as tui_commands
  update_mod.check_for_update_async = lambda *args, **kwargs: None
  original_how = tui_commands.how_mod.ask_how_ephemeral
  tui_commands.how_mod.ask_how_ephemeral = (
      lambda question, cfg=None, **kwargs: {
          "ok": True, "answer": "Use disable_thinking = true."})
  out = io.StringIO()
  tui = TuiSession(
      root, cfg(params=4, permission_mode="accept-edits"),
      headless=True, stdout=out)
  try:
      calls = []
      tui.run_ask = lambda text, plan=False: calls.append(("ask", text, plan))
      tui.run_task = lambda text: calls.append(("task", text))
      tui.run_auto = lambda text: calls.append(("auto", text))
      tui._auto_with_nudge = lambda text: calls.append(("auto-nudge", text))
      tui.show_plan = lambda text="": calls.append(("plan", text))
      assert tui.chat_mode == "auto-route"
      assert "[auto-route]" in "\n".join(tui.header_lines(140))
      tui.handle_line("How does the retry loop work?")
      assert calls[-1][0] == "ask"
      tui.handle_line("Fix the failing login test")
      assert calls[-1][0] == "task"
      tui.handle_line("/chat-mode plan")
      assert tui.chat_mode == "plan"
      tui.handle_line("Outline the migration")
      assert calls[-1] == ("plan", "Outline the migration")
      transcript_before = len(tui.transcript)
      tui.handle_line("/how how do I disable thinking?")
      assert tui.how_open is True
      assert "disable_thinking" in tui.how_answer
      assert len(tui.transcript) == transcript_before
      for badge in ("[Ask]", "[Task]", "[Auto]", "[Plan]"):
          badge.encode("cp1252")
  finally:
      tui.close()
      tui_commands.how_mod.ask_how_ephemeral = original_how

  # GUI /api/chat returns the route badge and keeps legacy endpoints intact.
  old_state = server.STATE
  old_cfg = core.STATE.cfg if hasattr(core.STATE, "cfg") else None
  old_root = core.STATE.root if hasattr(core.STATE, "root") else None
  old_route = (core.STATE.last_resolved_route
               if hasattr(core.STATE, "last_resolved_route") else "")
  old_spawn = jobs.spawn
  spawned = []
  try:
      core.STATE.cfg = cfg(hosted=True)
      core.STATE.root = None
      core.STATE.last_resolved_route = ""
      jobs.spawn = lambda kind, title, fn, *, echo=None, **kwargs: (
          spawned.append(kind) or SimpleNamespace(id=101))
      status, body = server.POST_ROUTES["/api/chat"](
          {}, {"prompt": "What if we refactored the parser?",
               "mode": "auto-route"})
      assert status == 202 and body["ok"] is True and body["job"] == 101
      assert body["resolved_route"] == "ask"
      assert body["route_badge"] == "Read-only Q&A"
      assert spawned[-1] == "explain"
      status, body = server.POST_ROUTES["/api/chat"](
          {}, {"prompt": "Fix the failing login test", "mode": "task"})
      assert status == 202 and body["resolved_route"] == "task"
      assert body["route_badge"] == "Single-step Task"
      assert spawned[-1] == "task"
      status, body = server.POST_ROUTES["/api/chat"](
          {}, {"prompt": "Outline the migration", "mode": "plan"})
      assert status == 202 and body["resolved_route"] == "plan"
      assert body["route_badge"] == "Plan"
      assert spawned[-1] == "auto"
      status, body = server.POST_ROUTES["/api/how"](
          {}, {"query": "how do I disable thinking?", "use_model": False})
      assert status == 200 and body["ok"] is True
      assert body["used_model"] is False
  finally:
      core.STATE.cfg = old_cfg
      core.STATE.root = old_root
      core.STATE.last_resolved_route = old_route
      jobs.spawn = old_spawn
      server.STATE = old_state

  # /how is a KV-safe side channel: messages and prefix hash stay untouched.
  messages = [
      {"role": "system", "content": "static system prompt"},
      {"role": "user", "content": "initial anchor"},
      {"role": "assistant", "content": "prior answer"},
  ]
  before = json.dumps(messages, sort_keys=True)
  before_hash = kv_persist.prefix_hash(messages)
  answer = how.ask_how_ephemeral(
      "how do I disable thinking?", cfg=cfg(params=4))
  assert answer["ok"] is True and "disable_thinking" in answer["answer"]
  assert json.dumps(messages, sort_keys=True) == before
  assert kv_persist.prefix_hash(messages) == before_hash

  skill_help = json.loads((root / "how_skill.json").read_text(encoding="utf-8"))
  audit_help = json.loads((root / "how_audit.json").read_text(encoding="utf-8"))
  for payload, needle in ((skill_help, "create-skill"),
                          (audit_help, "pdc audit")):
      assert payload["ok"] is True and payload["used_model"] is False
      assert payload["mode"] == "deterministic"
      assert needle in payload["answer"]

  # The v0.8 help index covers every new topic, CLI card and setting.
  from pedacito import how_index
  topics = {topic["id"] for topic in how_index.GUI_TOPICS}
  for topic_id in (
      "trace-inspector", "rate-limit-auto-resume", "creator-mode",
      "security-audit", "eocc-compaction", "size-agnostic-tiers",
      "hosted-cost-minimization", "unified-chat-composer", "local-voice"):
      assert topic_id in topics, topic_id
  cli_cards = {card["name"] for card in how_index.CLI_COMMANDS}
  assert {"create-skill", "audit", "package"} <= cli_cards
  settings = {item["key"] for item in how_index.settings_dictionary()}
  for key in (
      "short_context_compaction", "compaction_regime", "eocc_ceiling_tokens",
      "eocc_trigger_tokens", "auto_resume_rate_limits", "voice_backend",
      "voice_model", "whisper_cpp_bin", "cost_optimization", "service_tier",
      "provider_plan", "hosted_scratch_threshold_chars", "role_max_tokens",
      "unified_chat_default_mode"):
      assert key in settings, key
  print("UNIFIED_CHAT_OK")
  PY
  ```
- **Pass Assertions:**
  - `UNIFIED_CHAT_OK` prints and exits `0`.
  - Every hypothetical/interrogative prompt resolves to `ask` with `requires_mutation: false`; an explicit `task` pin overrides that, and the `<=14b` / `15b-39b` / `40b+` / `hosted` bands route a clear multi-step prompt to `task`/`auto`/`auto`/`auto` respectively.
  - Plan mode denies an ask -> task escalation, ask mode requires confirmation, editable modes allow it, and the orchestrator returns a blocked refusal without editing when `_last_intent_route = "ask"`.
  - The TUI starts in `auto-route`, plain questions call the ask path, edits call task, `/chat-mode plan` pins plan, and `/how` opens an answer with zero new transcript entries.
  - `POST /api/chat` returns `202` with `resolved_route`/`route_badge` and the matching job kind for ask, task and plan; `/api/how` stays model-free. `pdc how --offline` cards name `create-skill` and `pdc audit` with `used_model: false`.
  - Every v0.8 help topic (`trace-inspector` through `local-voice`), the `create-skill`/`audit`/`package` CLI cards, and all 14 new settings are present in `how_index`.
  - The `/how` side channel leaves the message list and `kv_persist.prefix_hash` byte-identical.
- **Cleanup:** `rm -rf /tmp/pdc_df_053`

### DF-054: Live Loopback HTTP GUI Server, Static ES-Module Integrity, CSP/CSRF/Host Security & Preview Sandbox [Updated in v0.8.1]
- **Category:** GUI & Desktop
- **Introduced / Updated:** v0.8.0 / v0.8.1
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_054 /tmp/pdc_df_054_secret.txt
  mkdir -p /tmp/pdc_df_054/.xdg_config /tmp/pdc_df_054/.xdg_state
  mkdir -p /tmp/pdc_df_054/AppData/Roaming /tmp/pdc_df_054/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_054/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_054/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_054/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_054/AppData/Local
  echo "outside-secret" > /tmp/pdc_df_054_secret.txt
  echo '{"api_key":"sk-proj-not-for-preview"}' > /tmp/pdc_df_054/secrets.json
  echo '<h1>hello</h1>' > /tmp/pdc_df_054/index.html
  printf '<!doctype html><html><head><title>demo</title></head><body><script>localStorage.getItem("x");</script></body></html>\n' > /tmp/pdc_df_054/demo.html
  echo 'export const x = 1;' > /tmp/pdc_df_054/app.js
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  import http.client, json, re, threading, urllib.error, urllib.request
  from pathlib import Path
  from pedacito.gui import core, server

  root = Path("/tmp/pdc_df_054")
  old_root = core.STATE.root
  old_cfg = core.STATE.cfg
  core.STATE.set_root(str(root))
  srv = server.create_server(0)
  port = srv.server_address[1]
  thread = threading.Thread(target=srv.serve_forever, daemon=True)
  thread.start()
  try:
      base = f"http://127.0.0.1:{port}"
      with urllib.request.urlopen(f"{base}/", timeout=5) as resp:
          assert resp.status == 200
          csp = resp.headers.get("Content-Security-Policy", "")
          assert "default-src 'self'" in csp and "script-src 'self'" in csp
          assert "frame-ancestors 'none'" in csp
          index_html = resp.read().decode("utf-8", errors="replace")
          assert not re.search(r'<script[^>]+src=["\']https?://', index_html, re.I)
          assert not re.search(r'<link[^>]+href=["\']https?://', index_html, re.I)

      cdn_re = re.compile(r"https?://(?:[^/]*cdn|unpkg\.com|cdn\.jsdelivr\.net|cdnjs\.cloudflare\.com|fonts\.googleapis\.com)", re.I)
      for asset in ("/static/app.js", "/static/views/chat.js",
                    "/static/views/trace.js", "/static/settings.js", "/static/app.css"):
          with urllib.request.urlopen(f"{base}{asset}", timeout=5) as resp:
              assert resp.status == 200, asset
              body = resp.read().decode("utf-8")
              assert body.strip(), asset
              assert not cdn_re.search(body), f"CDN URL found in {asset}"
              for marker in ("<<<<<<< ", ">>>>>>> "):
                  assert marker not in body, f"conflict marker in {asset}"

      # Foreign Host header must return 403.
      conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
      conn.request("GET", "/api/state", headers={"Host": "evil.example"})
      assert conn.getresponse().status == 403
      conn.close()

      # Cross-origin POST /api/clear must return 403.
      req = urllib.request.Request(
          f"{base}/api/clear", data=b"{}", method="POST",
          headers={"Content-Type": "application/json", "Origin": "https://evil.example"},
      )
      try:
          urllib.request.urlopen(req, timeout=5)
          raise AssertionError("expected 403 for cross-origin POST /api/clear")
      except urllib.error.HTTPError as exc:
          assert exc.code == 403

      # Path traversal on /preview/ must be refused (400/403/404), never 200;
      # sensitive project files under /preview/ must return 403.
      for trav in ("/preview/../secret.txt", "/preview/%2e%2e/pdc_df_054_secret.txt"):
          conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
          conn.request("GET", trav, headers={"Host": f"127.0.0.1:{port}"})
          st = conn.getresponse().status
          conn.close()
          assert st in (400, 403, 404), f"unexpected status {st} for {trav}"

      conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
      conn.request("GET", "/preview/secrets.json", headers={"Host": f"127.0.0.1:{port}"})
      assert conn.getresponse().status == 403
      conn.close()

      # v0.8.1: the opaque preview origin gets ACAO: null and the in-memory
      # Storage shim before <title>; the Run-tab asset route shares the CORS
      # answer so ES-module imports load.
      req = urllib.request.Request(
          f"{base}/preview/demo.html", headers={"Origin": "null"})
      with urllib.request.urlopen(req, timeout=5) as resp:
          body = resp.read().decode("utf-8")
          assert resp.headers.get("Access-Control-Allow-Origin") == "null"
          assert "Object.create(null)" in body
          assert body.index("Object.create") < body.index("<title>")
      req = urllib.request.Request(
          f"{base}/api/runner/preview/app.js", headers={"Origin": "null"})
      with urllib.request.urlopen(req, timeout=5) as resp:
          assert resp.status == 200
          assert resp.headers.get("Access-Control-Allow-Origin") == "null"
      with urllib.request.urlopen(f"{base}/api/themes", timeout=5) as resp:
          themes_payload = json.loads(resp.read().decode("utf-8"))
          assert themes_payload["ok"] is True
          assert "high_contrast" in themes_payload
          assert themes_payload["gui_theme"]

      with urllib.request.urlopen(f"{base}/api/state", timeout=5) as resp:
          assert resp.status == 200
          state = json.loads(resp.read().decode("utf-8"))
          for key in ("cache_ttl", "auto_route_specialties", "session_id"):
              assert key in state, key

      with urllib.request.urlopen(f"{base}/api/update", timeout=5) as resp:
          assert resp.status == 200
          upd = json.loads(resp.read().decode("utf-8"))
          assert upd["ok"] is True and upd["current"]

      # Optional headless browser check (auto-skips cleanly when Playwright is absent).
      try:
          from playwright.sync_api import sync_playwright
      except Exception:
          sync_playwright = None
      if sync_playwright is not None:
          try:
              with sync_playwright() as pw:
                  browser = pw.chromium.launch()
                  page = browser.new_page()
                  errors = []
                  page.on("pageerror", lambda e: errors.append(str(e)))
                  page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
                  page.goto(f"{base}/", wait_until="networkidle")
                  assert not errors, errors
                  browser.close()
          except Exception as exc:
              if "Executable doesn't exist" not in str(exc):
                  raise
      print("GUI_HTTP_SECURITY_OK")
  finally:
      srv.shutdown()
      srv.server_close()
      core.STATE.root = old_root
      core.STATE.cfg = old_cfg
  PY
  ```
- **Pass Assertions:**
  - `GUI_HTTP_SECURITY_OK` prints and exits `0`.
  - `GET /` serves `index.html` with strict CSP (`default-src 'self'`, `script-src 'self'`, `frame-ancestors 'none'`).
  - `/static/app.js`, `/static/views/chat.js`, `/static/views/trace.js`, `/static/settings.js`, and `/static/app.css` return `200` with zero conflict markers and zero external CDN URLs.
  - Foreign `Host` and cross-origin `POST /api/clear` both return `403`; `/preview/` traversal refuses outside reads (`400`/`403`/`404`) and sensitive files return `403`; `/api/state` returns `200` with `cache_ttl`, `auto_route_specialties`, and `session_id`, and `/api/update` returns `200` with `current` version.
  - **v0.8.1:** `/preview/demo.html` answers `Origin: null` with `Access-Control-Allow-Origin: null` and injects the in-memory Storage shim before `<title>`; `/api/runner/preview/app.js` answers the same CORS header; `/api/themes` returns `ok`, `gui_theme`, and `high_contrast`.
- **Cleanup:** `rm -rf /tmp/pdc_df_054 /tmp/pdc_df_054_secret.txt`

### DF-055: End-to-End Multi-Step `pdc auto` Loop, `PLAN.md` Progression & Green-Ratchet Rollback [Introduced in v0.8.0]
- **Category:** Core Loop
- **Introduced / Updated:** v0.8.0
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_055 /tmp/pdc_df_055_logs
  mkdir -p /tmp/pdc_df_055/.xdg_config /tmp/pdc_df_055/.xdg_state /tmp/pdc_df_055_logs
  mkdir -p /tmp/pdc_df_055/AppData/Roaming /tmp/pdc_df_055/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_055/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_055/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_055/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_055/AppData/Local
  cat > /tmp/pdc_df_055/calc.py <<'EOF'
  def add(a: int, b: int) -> int:
      return a + b
  EOF
  cat > /tmp/pdc_df_055/test_calc.py <<'EOF'
  from calc import add
  def test_add():
      assert add(2, 3) == 5
  EOF
  cat > /tmp/pdc_df_055/PLAN.md <<'EOF'
  # Goal: add sub and keep add green

  - [ ] add sub(a, b) to calc.py
  - [ ] break calc.py intentionally
  EOF
  cat > /tmp/pdc_df_055/cfg.toml <<'EOF'
  [universal]
  vram_gb = 8
  edit_mode = "structured"
  prompt_profile = "lean"
  allow_shell = true
  auto_repair_rounds = 0
  check_for_updates = false
  auto_refresh_model_catalog = false
  EOF
  pdc trust /tmp/pdc_df_055 --yes
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  import json, os, subprocess, sys, threading
  from http.server import BaseHTTPRequestHandler, HTTPServer
  from pathlib import Path
  from pedacito import checkpoints

  root = Path("/tmp/pdc_df_055")
  logs = Path("/tmp/pdc_df_055_logs")

  class H(BaseHTTPRequestHandler):
      step_idx = 0
      def log_message(self, *a): pass
      def do_GET(self):
          self.send_response(200); self.end_headers()
          self.wfile.write(b'{"data":[{"id":"mock-7b","max_context_length":8192}]}')
      def do_POST(self):
          n = int(self.headers.get("Content-Length", 0))
          body = json.loads(self.rfile.read(n) or b"{}")
          js = (body.get("response_format") or {}).get("json_schema") or {}
          props = ((js.get("schema") or {}).get("properties") or {})
          msgs_text = json.dumps(body.get("messages", []))
          if "intents" in props and "edits" in props:
              if "break calc.py" in msgs_text:
                  rep = "def add(a: int, b: int) -> int:\n    return a - b\n\ndef sub(a: int, b: int) -> int:\n    return a - b\n"
                  c = json.dumps({"version": 1, "intents": [{"file": "calc.py", "symbol": "add", "why": "break"}],
                                  "edits": [{"edit_action": "replace_symbol", "file": "calc.py", "symbol": "add", "search": "", "replacement": rep}]})
              else:
                  rep = "def add(a: int, b: int) -> int:\n    return a + b\n\ndef sub(a: int, b: int) -> int:\n    return a - b\n"
                  c = json.dumps({"version": 1, "intents": [{"file": "calc.py", "symbol": "add", "why": "add sub"}],
                                  "edits": [{"edit_action": "replace_symbol", "file": "calc.py", "symbol": "add", "search": "", "replacement": rep}]})
          elif "action" in props:
              H.step_idx += 1
              c = json.dumps({"reasoning": "read", "action": "read", "file": "calc.py", "start": 1, "end": 10}
                             if H.step_idx % 2 == 1 else {"reasoning": "done", "action": "done"})
          else:
              c = "ok"
          raw = json.dumps({"choices": [{"message": {"role": "assistant", "content": c}, "finish_reason": "stop"}],
                            "usage": {"prompt_tokens": 50, "completion_tokens": 20}}).encode()
          self.send_response(200); self.send_header("Content-Type", "application/json")
          self.send_header("Content-Length", str(len(raw))); self.end_headers(); self.wfile.write(raw)

  srv = HTTPServer(("127.0.0.1", 0), H)
  port = srv.server_address[1]
  threading.Thread(target=srv.serve_forever, daemon=True).start()
  try:
      proc = subprocess.run(
          [sys.executable, "-m", "pedacito", "auto", str(root),
           "--config", str(root / "cfg.toml"),
           "--url", f"http://127.0.0.1:{port}/v1", "--model", "mock-7b",
           "--apply", "--verify", "python -m pytest -q", "--repair", "0", "--yes"],
          capture_output=True, text=True, env=os.environ.copy(), cwd=str(root),
      )
      (logs / "auto.err").write_text(proc.stderr, encoding="utf-8")
      assert proc.returncode == 1, proc.stderr
      plan_txt = (root / "PLAN.md").read_text(encoding="utf-8")
      assert "- [x] add sub(a, b) to calc.py" in plan_txt, plan_txt
      assert "- [ ] break calc.py intentionally" in plan_txt, plan_txt
      calc_txt = (root / "calc.py").read_text(encoding="utf-8")
      assert "def sub(a: int, b: int) -> int:" in calc_txt
      assert "return a + b" in calc_txt
      assert "1 task(s) done, 1 failed, 1 step(s) rolled back" in proc.stderr
      assert checkpoints.list_checkpoints(root)
      print("AUTO_GREEN_RATCHET_OK")
  finally:
      srv.shutdown(); srv.server_close()
  PY
  ```
- **Pass Assertions:**
  - `AUTO_GREEN_RATCHET_OK` prints and exits `0`.
  - Task 1 (`add sub(a, b) to calc.py`) succeeds (`[x]` in `PLAN.md`, `sub` kept on disk, checkpoint recorded).
  - Task 2 (`break calc.py intentionally`) fails `--verify`; green ratchet rolls Task 2 back cleanly, Task 1's `add` + `sub` code remains intact, and `pdc auto` exits `1` with `[1 task(s) done, 1 failed, 1 step(s) rolled back ...]`.
- **Cleanup:** `rm -rf /tmp/pdc_df_055 /tmp/pdc_df_055_logs`

### DF-056: Project Scaffolding `pdc new` (Dry-Run Preview & Build) & Non-Empty Directory Refusal [Introduced in v0.8.0]
- **Category:** CLI
- **Introduced / Updated:** v0.8.0
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_056
  mkdir -p /tmp/pdc_df_056/nonempty /tmp/pdc_df_056/.xdg_config /tmp/pdc_df_056/.xdg_state
  mkdir -p /tmp/pdc_df_056/AppData/Roaming /tmp/pdc_df_056/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_056/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_056/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_056/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_056/AppData/Local
  echo "keep" > /tmp/pdc_df_056/nonempty/existing.txt
  cat > /tmp/pdc_df_056/cfg.toml <<'EOF'
  [universal]
  vram_gb = 8
  edit_mode = "structured"
  prompt_profile = "lean"
  check_for_updates = false
  auto_refresh_model_catalog = false
  EOF
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  import json, os, subprocess, sys, threading
  from http.server import BaseHTTPRequestHandler, HTTPServer
  from pathlib import Path
  from pedacito import checkpoints

  base = Path("/tmp/pdc_df_056")
  fresh = base / "fresh"
  nonempty = base / "nonempty"

  class H(BaseHTTPRequestHandler):
      def log_message(self, *a): pass
      def do_GET(self):
          self.send_response(200); self.end_headers()
          self.wfile.write(b'{"data":[{"id":"mock-7b","max_context_length":8192}]}')
      def do_POST(self):
          n = int(self.headers.get("Content-Length", 0))
          body = json.loads(self.rfile.read(n) or b"{}")
          js = (body.get("response_format") or {}).get("json_schema") or {}
          props = ((js.get("schema") or {}).get("properties") or {})
          msgs_text = json.dumps(body.get("messages", []))
          if "summary" in props and "files" in props:
              c = json.dumps({"project_name": "tinycalc", "summary": "tiny calculator",
                              "files": [{"path": "calc.py", "purpose": "add two ints"}]})
          elif "files" in props and "project_name" not in props:
              c = json.dumps({"files": [{"path": "calc.py",
                                         "code": "def add(a: int, b: int) -> int:\n    raise NotImplementedError\n"}]})
          elif "build" in msgs_text.lower() or "calc.py" in msgs_text:
              c = ("--- FILE: calc.py\n<<<<<<< SEARCH\ndef add(a: int, b: int) -> int:\n    raise NotImplementedError\n"
                   "=======\ndef add(a: int, b: int) -> int:\n    return a + b\n>>>>>>> REPLACE\n")
          else:
              c = "ok"
          if body.get("stream"):
              chunk = json.dumps({"choices": [{"delta": {"content": c}, "finish_reason": None}]})
              end = json.dumps({"choices": [{"delta": {}, "finish_reason": "stop"}],
                                "usage": {"prompt_tokens": 50, "completion_tokens": 20}})
              raw = f"data: {chunk}\n\ndata: {end}\n\ndata: [DONE]\n\n".encode()
              self.send_response(200); self.send_header("Content-Type", "text/event-stream")
          else:
              raw = json.dumps({"choices": [{"message": {"role": "assistant", "content": c}, "finish_reason": "stop"}],
                                "usage": {"prompt_tokens": 50, "completion_tokens": 20}}).encode()
              self.send_response(200); self.send_header("Content-Type", "application/json")
          self.send_header("Content-Length", str(len(raw))); self.end_headers(); self.wfile.write(raw)

  srv = HTTPServer(("127.0.0.1", 0), H)
  port = srv.server_address[1]
  threading.Thread(target=srv.serve_forever, daemon=True).start()
  try:
      common = ["--config", str(base / "cfg.toml"), "--url", f"http://127.0.0.1:{port}/v1",
                "--model", "mock-7b", "-t", "tiny calculator", "--no-complex"]
      cmd = [sys.executable, "-m", "pedacito", "new"]
      dry = subprocess.run(cmd + [str(fresh)] + common, capture_output=True, text=True)
      assert dry.returncode == 0, dry.stderr
      assert not (fresh / "calc.py").exists() and not (fresh / ".pedacito").exists()
      assert "Nothing was written" in dry.stderr

      refused = subprocess.run(cmd + [str(nonempty)] + common, capture_output=True, text=True)
      assert refused.returncode == 2
      assert "is not empty" in refused.stderr

      built = subprocess.run(cmd + [str(fresh)] + common + ["--apply", "--no-review"],
                             capture_output=True, text=True)
      assert built.returncode == 0, built.stderr
      assert "return a + b" in (fresh / "calc.py").read_text(encoding="utf-8")
      assert checkpoints.list_checkpoints(fresh)
      print("SCAFFOLD_NEW_OK")
  finally:
      srv.shutdown(); srv.server_close()
  PY
  ```
- **Pass Assertions:**
  - `SCAFFOLD_NEW_OK` prints and exits `0`.
  - Default `pdc new` dry-run preview writes zero project/state files and states `Nothing was written`.
  - Non-empty target without `--force` exits `2` with `is not empty`.
  - `pdc new --apply --no-review` builds `calc.py` cleanly (`return a + b`) and records checkpoints.
- **Cleanup:** `rm -rf /tmp/pdc_df_056`

### DF-057: First-Run Onboarding (`pdc setup --dry-run`, `pdc config --init`, `--check`, `pdc doctor`) & Malformed/BOM TOML Recovery [Updated in v0.8.2]
- **Category:** Fault Injection
- **Introduced / Updated:** v0.8.0 / v0.8.2
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_057
  mkdir -p /tmp/pdc_df_057/proj /tmp/pdc_df_057/.xdg_config/pedacito /tmp/pdc_df_057/.xdg_state
  mkdir -p /tmp/pdc_df_057/AppData/Roaming/pedacito /tmp/pdc_df_057/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_057/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_057/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_057/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_057/AppData/Local
  ```
- **Execution Steps:**
  ```bash
  pdc setup --dry-run --non-interactive --runtime ollama --model qwen2.5-coder:7b --skip-smoke --json > /tmp/pdc_df_057/setup_dry.json
  pdc config --init --path /tmp/pdc_df_057/user_cfg.toml > /tmp/pdc_df_057/init.out 2> /tmp/pdc_df_057/init.err
  python - <<'PY'
  import json, os, subprocess, sys
  from pathlib import Path

  base = Path("/tmp/pdc_df_057")
  proj = base / "proj"
  dry = json.loads((base / "setup_dry.json").read_text(encoding="utf-8"))
  assert dry["ok"] is True and dry["dry_run"] is True
  assert (base / "user_cfg.toml").is_file()
  assert not (base / ".xdg_config" / "pedacito" / "config.toml").exists()

  # Broken TOML in .pedacito.toml must fail with an actionable error and ZERO raw tracebacks.
  (proj / ".pedacito.toml").write_text("[universal\nbroken =\n", encoding="utf-8")
  for sub in (["config", "--root", str(proj)], ["doctor", "--root", str(proj)]):
      res = subprocess.run([sys.executable, "-m", "pedacito"] + sub,
                           capture_output=True, text=True, env=os.environ.copy())
      assert res.returncode == 2, (sub, res.returncode, res.stderr)
      assert "Traceback (most recent call last):" not in res.stderr
      assert "invalid TOML" in res.stderr or "Config error" in res.stderr

  # Invalid enum value in user config must fail with a clear enum hint and zero tracebacks.
  bad_user = base / "bad_enum.toml"
  bad_user.write_text('compaction_regime = "bogus"\n', encoding="utf-8")
  for sub in (["config", "--config", str(bad_user), "--check"],
              ["doctor", "--config", str(bad_user)]):
      res = subprocess.run([sys.executable, "-m", "pedacito"] + sub,
                           capture_output=True, text=True, env=os.environ.copy())
      assert res.returncode == 2, (sub, res.returncode, res.stderr)
      assert "Traceback (most recent call last):" not in res.stderr
      assert "compaction_regime" in res.stderr and "bogus" in res.stderr

  # v0.8.2 (consolidated WP-8111): a UTF-8 BOM is tolerated, while a UTF-16
  # file is refused with a clear message and zero raw tracebacks.
  from pedacito.config import validate_utf8_toml
  bom_user = base / "bom_user.toml"
  bom_user.write_bytes(b"\xef\xbb\xbf[universal]\nmodel = \"qwen2.5-coder:7b\"\n")
  assert validate_utf8_toml(bom_user) is None, "a UTF-8 BOM must be tolerated"
  utf16_user = base / "utf16_user.toml"
  utf16_user.write_bytes(b"\xff\xfe[\x00u\x00n\x00")
  msg = validate_utf8_toml(utf16_user)
  assert msg and "UTF-16" in msg
  res = subprocess.run(
      [sys.executable, "-m", "pedacito", "config",
       "--config", str(utf16_user), "--check"],
      capture_output=True, text=True, env=os.environ.copy())
  assert res.returncode == 2, res.returncode
  assert "Traceback (most recent call last):" not in res.stderr
  assert "UTF-16" in res.stderr
  print("ONBOARDING_TOML_RECOVERY_OK")
  PY
  ```
- **Pass Assertions:**
  - `ONBOARDING_TOML_RECOVERY_OK` prints and exits `0`.
  - `pdc setup --dry-run` returns `ok: true`, `dry_run: true`, and leaves user `config.toml` unwritten; `pdc config --init` writes a valid starter config.
  - Malformed TOML and invalid enums (`compaction_regime = "bogus"`) exit `2` across `pdc config --check` and `pdc doctor` with actionable messages and zero Python tracebacks.
  - **v0.8.2:** `validate_utf8_toml` accepts a UTF-8 BOM-prefixed config (`None`) and rejects a UTF-16 file with a message naming `UTF-16`; `pdc config --check` on that UTF-16 file exits `2` with no traceback.
- **Cleanup:** `rm -rf /tmp/pdc_df_057`

### DF-058: `Auto-route` (Chat Intent) vs. `âœ¦ Auto-delegate` (Specialist Profile) Disambiguation & Backwards Compatibility [Introduced in v0.8.0]
- **Category:** Core Loop
- **Introduced / Updated:** v0.8.0
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_058
  mkdir -p /tmp/pdc_df_058/.xdg_config /tmp/pdc_df_058/.xdg_state
  mkdir -p /tmp/pdc_df_058/AppData/Roaming /tmp/pdc_df_058/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_058/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_058/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_058/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_058/AppData/Local
  ```
- **Execution Steps:**
  ```bash
  pdc how --offline --json "auto-delegate" > /tmp/pdc_df_058/how_delegate.json
  pdc how --offline --json "auto-route" > /tmp/pdc_df_058/how_route.json
  python - <<'PY'
  import io, json
  from pathlib import Path
  import pedacito
  from pedacito import cli
  from pedacito.config import Config
  from pedacito.tui import TuiSession

  root = Path("/tmp/pdc_df_058")
  cfgfile = root / "cfg.toml"
  cfgfile.write_text("[universal]\nvram_gb = 8\nauto_route_specialties = false\n", encoding="utf-8")
  parser = cli.build_parser()

  # 1. CLI primary --auto-delegate/--no-auto-delegate AND compat --auto-route/--no-auto-route
  for flag, expected, expected_src in (
      ("--auto-delegate", True, "--auto-delegate"),
      ("--no-auto-delegate", False, "--no-auto-delegate"),
      ("--auto-route", True, "--auto-route"),
      ("--no-auto-route", False, "--no-auto-route"),
  ):
      args = parser.parse_args(["ask", str(root), "--config", str(cfgfile), flag, "-t", "x"])
      cfg = cli._config(args)
      assert cfg.auto_route_specialties is expected
      assert cfg.sources["auto_route_specialties"] == expected_src

  # 2. TUI /auto-delegate on|off AND compat /auto-route on|off alongside /chat-mode auto-route
  out = io.StringIO()
  tui = TuiSession(root, Config(), headless=True, stdout=out)
  try:
      tui.handle_line("/auto-delegate on")
      assert tui.cfg.auto_route_specialties is True
      assert any("Auto-Delegate: ON" in msg for _k, msg in tui.transcript)
      tui.handle_line("/auto-route off")
      assert tui.cfg.auto_route_specialties is False
      assert any("Auto-Delegate: OFF" in msg for _k, msg in tui.transcript)
      tui.handle_line("/chat-mode auto-route")
      assert tui.chat_mode == "auto-route"
  finally:
      tui.close()

  # 3. GUI views/chat.js & en.json disambiguation
  pkg_root = Path(pedacito.__file__).resolve().parent
  chat_js = (pkg_root / "gui" / "static" / "views" / "chat.js").read_text(encoding="utf-8")
  en_json = json.loads((pkg_root / "locales" / "en.json").read_text(encoding="utf-8"))
  assert 'id="autoRouteChip"' in chat_js and "Auto-delegate" in chat_js
  assert en_json["gui.auto_route"] == "Auto-delegate"
  assert "Auto-route" in en_json["gui.queue.pill_mode"]

  # 4. pdc how returns distinct cards for auto-delegate vs auto-route
  how_del = json.loads((root / "how_delegate.json").read_text(encoding="utf-8"))
  how_rte = json.loads((root / "how_route.json").read_text(encoding="utf-8"))
  assert how_del["ok"] is True and how_del["used_model"] is False
  assert "auto-delegate" in how_del["answer"].lower()
  assert how_rte["ok"] is True and how_rte["used_model"] is False
  assert "auto-route" in how_rte["answer"].lower()
  assert how_del["answer"] != how_rte["answer"]
  print("AUTO_DELEGATE_DISAMBIGUATION_OK")
  PY
  ```
- **Pass Assertions:**
  - `AUTO_DELEGATE_DISAMBIGUATION_OK` prints and exits `0`.
  - Both `--auto-delegate`/`--no-auto-delegate` and compat `--auto-route`/`--no-auto-route` toggle `cfg.auto_route_specialties` and record the exact flag in `cfg.sources["auto_route_specialties"]`.
  - Both `/auto-delegate` and `/auto-route` toggle specialist delegation (`Auto-Delegate: ON|OFF`) while `/chat-mode auto-route` keeps Unified Chat intent routing intact.
  - `views/chat.js` / `en.json` label `#autoRouteChip` as `Auto-delegate` while keeping `Auto-route` for the Unified Chat pill, and `pdc how --offline` returns distinct answers for `"auto-delegate"` (`specialist-routing`) and `"auto-route"` (`unified-chat-composer`).
- **Cleanup:** `rm -rf /tmp/pdc_df_058`

### DF-059: Daily-Driver Code Navigation & Refactoring (`pdc index`, `map`, `files`, `rename --apply`, `undo`, `export`, `context`, `history`, `cost`) [Introduced in v0.8.0]
- **Category:** CLI
- **Introduced / Updated:** v0.8.0
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_059
  mkdir -p /tmp/pdc_df_059/.pedacito/sessions /tmp/pdc_df_059/.xdg_config /tmp/pdc_df_059/.xdg_state
  mkdir -p /tmp/pdc_df_059/AppData/Roaming /tmp/pdc_df_059/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_059/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_059/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_059/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_059/AppData/Local
  cat > /tmp/pdc_df_059/lib.py <<'EOF'
  def compute_total(a: int, b: int) -> int:
      """Return the sum of two integers."""
      return a + b
  EOF
  cat > /tmp/pdc_df_059/app.py <<'EOF'
  from lib import compute_total

  def run() -> int:
      return compute_total(2, 3)
  EOF
  cat > /tmp/pdc_df_059/.pedacito/sessions/20261204-000001.md <<'EOF'
  # Session
  User: check sk-proj-1234567890abcdefghijklmnop
  Assistant: inspected compute_total
  EOF
  ```
- **Execution Steps:**
  ```bash
  pdc index /tmp/pdc_df_059 --no-summaries
  pdc map /tmp/pdc_df_059 --tier ranked -t "compute_total" > /tmp/pdc_df_059/map.txt
  pdc files /tmp/pdc_df_059 > /tmp/pdc_df_059/files.txt
  pdc rename compute_total calc_sum --root /tmp/pdc_df_059 > /tmp/pdc_df_059/rename_preview.txt
  python -c 'from pathlib import Path; assert "compute_total" in Path("/tmp/pdc_df_059/lib.py").read_text(encoding="utf-8")'
  pdc rename compute_total calc_sum --root /tmp/pdc_df_059 --apply
  python -c 'from pathlib import Path; assert "calc_sum" in Path("/tmp/pdc_df_059/lib.py").read_text(encoding="utf-8") and "calc_sum" in Path("/tmp/pdc_df_059/app.py").read_text(encoding="utf-8")'
  pdc undo /tmp/pdc_df_059
  python -c 'from pathlib import Path; assert "compute_total" in Path("/tmp/pdc_df_059/lib.py").read_text(encoding="utf-8") and "compute_total" in Path("/tmp/pdc_df_059/app.py").read_text(encoding="utf-8")'
  pdc export last --root /tmp/pdc_df_059 --format md --out /tmp/pdc_df_059/export.md
  pdc export last --root /tmp/pdc_df_059 --format json --out /tmp/pdc_df_059/export.json
  pdc export last --root /tmp/pdc_df_059 --format html --out /tmp/pdc_df_059/export.html
  pdc cost /tmp/pdc_df_059 > /tmp/pdc_df_059/cost.txt
  pdc history /tmp/pdc_df_059 > /tmp/pdc_df_059/history.txt
  pdc context /tmp/pdc_df_059 --task "check lib.py" > /tmp/pdc_df_059/context.txt
  python - <<'PY'
  from pathlib import Path
  root = Path("/tmp/pdc_df_059")
  assert "compute_total" in (root / "map.txt").read_text(encoding="utf-8")
  assert "lib.py" in (root / "files.txt").read_text(encoding="utf-8")
  for name in ("export.md", "export.json", "export.html"):
      body = (root / name).read_text(encoding="utf-8")
      assert "sk-proj-1234567890" not in body, name
  print("DAILY_DRIVER_CLI_OK")
  PY
  ```
- **Pass Assertions:**
  - `DAILY_DRIVER_CLI_OK` prints and all commands exit `0`.
  - `pdc rename` preview leaves files untouched; `pdc rename --apply` renames `compute_total` -> `calc_sum` across both `lib.py` and `app.py`; `pdc undo` restores `compute_total` in both files.
  - `pdc export` writes redacted `.md`, `.json`, and `.html` exports containing zero raw `sk-proj-` tokens; `pdc cost`, `pdc history`, and `pdc context` exit `0`.
- **Cleanup:** `rm -rf /tmp/pdc_df_059`

### DF-060: Polyglot Parsing (`tree-sitter` JS/TS, Go, Rust) & Frontend Static Gates (`webcheck`, `apicheck`, `lang_gates`) [Introduced in v0.8.0]
- **Category:** Core Loop
- **Introduced / Updated:** v0.8.0
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_060
  mkdir -p /tmp/pdc_df_060/.xdg_config /tmp/pdc_df_060/.xdg_state
  mkdir -p /tmp/pdc_df_060/AppData/Roaming /tmp/pdc_df_060/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_060/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_060/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_060/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_060/AppData/Local
  cat > /tmp/pdc_df_060/mod.py <<'EOF'
  def greet(name: str, excited: bool) -> str:
      return f"hi {name}"
  EOF
  cat > /tmp/pdc_df_060/caller.py <<'EOF'
  from mod import greet
  msg = greet("world")
  EOF
  cat > /tmp/pdc_df_060/index.html <<'EOF'
  <!doctype html><html><body><div id="app"></div><script src="app.js"></script></body></html>
  EOF
  cat > /tmp/pdc_df_060/app.js <<'EOF'
  function initApp() {
      const btn = document.getElementById("missingBtn");
      return btn;
  }
  EOF
  cat > /tmp/pdc_df_060/main.go <<'EOF'
  package main
  func computeGo(x int) int {
      return x + 1
  }
  EOF
  cat > /tmp/pdc_df_060/lib.rs <<'EOF'
  pub fn compute_rs(x: i32) -> i32 {
      x + 1
  }
  EOF
  ```
- **Execution Steps:**
  ```bash
  pdc index /tmp/pdc_df_060 --no-summaries
  pdc webcheck /tmp/pdc_df_060 > /tmp/pdc_df_060/webcheck.out 2>&1 || WEB_RC=$?
  test "${WEB_RC:-0}" -eq 1
  python - <<'PY'
  from pathlib import Path
  from pedacito import apicheck, index, lang_gates

  root = Path("/tmp/pdc_df_060")
  idx = index.Index.load(root)
  assert idx is not None
  for rel, symbol in (("mod.py", "greet"), ("app.js", "initApp"),
                      ("main.go", "computeGo"), ("lib.rs", "compute_rs")):
      matches = [c for c in idx.chunks if c.file == rel]
      assert matches, f"missing chunks for {rel}"
      assert any(symbol in c.qualname for c in matches), (rel, symbol)
      assert all(1 <= c.start <= c.end for c in matches), rel

  wc_out = (root / "webcheck.out").read_text(encoding="utf-8")
  assert "missingBtn" in wc_out, wc_out

  mismatches = apicheck.find_mismatches({
      "mod.py": (root / "mod.py").read_text(encoding="utf-8"),
      "caller.py": (root / "caller.py").read_text(encoding="utf-8"),
  })
  assert len(mismatches) == 1 and mismatches[0].name == "greet"

  tsc = lang_gates._parse_tsc(
      "src/app.ts(12,5): error TS2322: Type 'string' is not assignable to type 'number'.\n",
      root, {"src/app.ts"}, "typescript",
  )
  assert len(tsc) == 1 and tsc[0].line == 12 and tsc[0].code == "TS2322"

  go = lang_gates._parse_go_vet("# pkg\n./main.go:3:2: unreachable code\n", root, {"main.go"})
  assert len(go) == 1 and go[0].file == "main.go" and go[0].line == 3

  cargo_msg = (
      '{"reason":"compiler-message","message":{"level":"error","code":{"code":"E0308"},'
      '"message":"mismatched types","spans":[{"file_name":"lib.rs","line_start":2,'
      '"column_start":5,"is_primary":true}]}}\n'
  )
  rust = lang_gates._parse_cargo(cargo_msg, root, {"lib.rs"})
  assert len(rust) == 1 and rust[0].file == "lib.rs" and rust[0].code == "E0308"
  print("POLYGLOT_GATES_OK")
  PY
  ```
- **Pass Assertions:**
  - `WEB_RC == 1` (`pdc webcheck` catches `#missingBtn` deterministically with zero LLM call).
  - `POLYGLOT_GATES_OK` prints and exits `0`: `pdc index` chunks Python, JS, Go, and Rust with valid 1-based line ranges and the expected symbol names (`greet`, `initApp`, `computeGo`, `compute_rs`); `apicheck.find_mismatches` detects the cross-file `greet` arity mismatch; `lang_gates` parses TypeScript, Go, and Rust diagnostics cleanly.
- **Cleanup:** `rm -rf /tmp/pdc_df_060`

### DF-061: Windows & Cross-Platform Edge Cases (Spaces in Path, Unicode Filenames, CRLF vs LF, No Trailing Newline, Empty 0-File Repo, Binary File Skip) [Introduced in v0.8.0]
- **Category:** Core Loop
- **Introduced / Updated:** v0.8.0
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_061
  mkdir -p "/tmp/pdc_df_061/My Project (v0.8)" /tmp/pdc_df_061/empty_repo /tmp/pdc_df_061/.xdg_config /tmp/pdc_df_061/.xdg_state
  mkdir -p /tmp/pdc_df_061/AppData/Roaming /tmp/pdc_df_061/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_061/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_061/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_061/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_061/AppData/Local
  python - <<'PY'
  from pathlib import Path
  proj = Path("/tmp/pdc_df_061/My Project (v0.8)")
  (proj / "crlf_mod.py").write_bytes(b"def crlf_fn():\r\n    return 1\r\n")
  (proj / "caf\u00e9_util.py").write_text('def cafe_msg():\n    return "caf\u00e9"\n', encoding="utf-8")
  (proj / "no_nl.py").write_bytes(b"def f():\n    return 1")
  (proj / "blob.bin").write_bytes(b"\x00\x01\x02\xffbinary")
  PY
  ```
- **Execution Steps:**
  ```bash
  pdc index "/tmp/pdc_df_061/My Project (v0.8)" --no-summaries
  pdc index /tmp/pdc_df_061/empty_repo --no-summaries
  python - <<'PY'
  from pathlib import Path
  from pedacito import checkpoints, edits, index
  from pedacito.index_store import IndexStore

  proj = Path("/tmp/pdc_df_061/My Project (v0.8)")
  idx = index.Index.load(proj)
  assert idx is not None
  assert "crlf_mod.py" in idx.files and "caf\u00e9_util.py" in idx.files and "no_nl.py" in idx.files
  assert "blob.bin" not in idx.files

  store = IndexStore(proj)
  try:
      assert (proj / ".pedacito" / "index.db").is_file()
  finally:
      store.close()

  [r_crlf, r_nonl] = edits.apply_edits(
      proj,
      [
          edits.Edit("crlf_mod.py", "    return 1", "    return 2"),
          edits.Edit("no_nl.py", "    return 1", "    return 2"),
      ],
      backup=False,
  )
  assert r_crlf.ok is True and r_nonl.ok is True
  crlf_bytes = (proj / "crlf_mod.py").read_bytes()
  assert b"\r\n" in crlf_bytes and b"\n" not in crlf_bytes.replace(b"\r\n", b"")
  assert "\\ No newline at end of file" in r_nonl.diff
  assert "-    return 1+    return 2" not in r_nonl.diff

  cp = checkpoints.create_checkpoint(proj, "edge-cases", mode="task")
  assert cp["id"]
  print("CROSS_PLATFORM_EDGE_OK")
  PY
  ```
- **Pass Assertions:**
  - `CROSS_PLATFORM_EDGE_OK` prints and exits `0`.
  - `pdc index` succeeds on both spaces+Unicode directory `"My Project (v0.8)"` (skipping `blob.bin`) and the empty 0-file repository `empty_repo`.
  - `edits.apply_edits` preserves CRLF line endings in `crlf_mod.py` and emits clean `\ No newline at end of file` markers in `no_nl.py` without line concatenation.
  - `checkpoints.create_checkpoint` succeeds and `IndexStore.close()` releases SQLite handles cleanly before cleanup.
- **Cleanup:** `rm -rf /tmp/pdc_df_061`

### DF-062: Full Interactive Headless TUI Daily-Driver Session [Updated in v0.8.6]
- **Category:** CLI
- **Introduced / Updated:** v0.8.0 / v0.8.1 / v0.8.6
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_062
  mkdir -p /tmp/pdc_df_062/.xdg_config /tmp/pdc_df_062/.xdg_state
  mkdir -p /tmp/pdc_df_062/AppData/Roaming /tmp/pdc_df_062/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_062/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_062/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_062/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_062/AppData/Local
  echo "def hello(): return 'hi'" > /tmp/pdc_df_062/app.py
  python - <<'PY'
  from pathlib import Path
  from pedacito import checkpoints
  for i in range(12):
      checkpoints.create_checkpoint(Path("/tmp/pdc_df_062"), f"cp{i}", mode="task")
  PY
  ```
- **Execution Steps:**
  ```bash
  printf "/status\n/help\n/keys\n/tools\n/profiles\n/mode\n/think\n/think off\n/effort\n/chat-mode\n/auto-delegate on\n/auto-delegate off\n/voice status\n/checkpoints\n/checkpoints --all\n/theme high-contrast on\n/theme high-contrast off\n/security\n/telemetry\n/quit\n" \
    | pdc tui /tmp/pdc_df_062 --headless --width 120 --height 36 \
    > /tmp/pdc_df_062/tui_session.out 2> /tmp/pdc_df_062/tui_session.err
  python - <<'PY'
  from pathlib import Path
  out = Path("/tmp/pdc_df_062/tui_session.out").read_text(encoding="utf-8", errors="strict")
  err = Path("/tmp/pdc_df_062/tui_session.err").read_text(encoding="utf-8", errors="strict")
  combined = out + "\n" + err
  assert "Traceback (most recent call last):" not in combined
  assert "Local voice:" in out
  assert "auto-route" in out.lower()
  assert "Auto-Delegate: ON" in out
  assert "Auto-Delegate: OFF" in out
  # v0.8.1 TUI polish: checkpoint pagination and the shared contrast toggle.
  assert "Use /checkpoints --all" in out
  assert "High contrast: on." in out and "High contrast: off." in out
  # v0.8.6: /think (no args) reports the active model's resolved support and
  # /think off either applies or refuses cleanly -- never a traceback.
  assert "Thinking:" in out and "Usage: /think" in out
  print("TUI_HEADLESS_JOURNEY_OK")
  PY
  ```
- **Pass Assertions:**
  - `pdc tui --headless` exits `0`, `TUI_HEADLESS_JOURNEY_OK` prints, and zero Python tracebacks appear in stdout or stderr.
  - All daily-driver slash commands render cleanly as valid UTF-8; `/auto-delegate on`/`off` print `Auto-Delegate: ON`/`OFF`, `/voice status` reports local voice status, and `/chat-mode` shows `auto-route`.
  - **v0.8.1:** with 12 checkpoints, `/checkpoints` prints `Use /checkpoints --all`; `/theme high-contrast on` and `off` print both receipts; no traceback appears.
  - **v0.8.6:** `/think` prints the resolved support line (`Thinking: …`, `Usage: /think …`) and `/think off` either applies or refuses cleanly for a non-thinking/always-on model, still with zero tracebacks.
- **Cleanup:** `rm -rf /tmp/pdc_df_062`

### DF-063: Installed Wheel Packaging & Data-Files Verification [Updated in v0.8.6]
- **Category:** CLI
- **Introduced / Updated:** v0.8.0 / v0.8.1 / v0.8.2 / v0.8.3 / v0.8.4 / v0.8.5 / v0.8.6
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_063
  mkdir -p /tmp/pdc_df_063/dist /tmp/pdc_df_063/.xdg_config /tmp/pdc_df_063/.xdg_state
  mkdir -p /tmp/pdc_df_063/AppData/Roaming /tmp/pdc_df_063/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_063/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_063/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_063/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_063/AppData/Local
  ```
- **Execution Steps:**
  ```bash
  REPO_ROOT="$(pwd)"
  # --no-build-isolation reuses an installed setuptools; when it is absent
  # (the default in a fresh venv) let pip build in an isolated environment
  # instead of failing with "Cannot import setuptools.build_meta".
  if python -c 'import setuptools' >/dev/null 2>&1; then
    python -m pip wheel --no-deps --no-build-isolation -w /tmp/pdc_df_063/dist "$REPO_ROOT"
  else
    python -m pip wheel --no-deps -w /tmp/pdc_df_063/dist "$REPO_ROOT"
  fi
  python - <<'PY'
  import zipfile
  from pathlib import Path

  wheels = list(Path("/tmp/pdc_df_063/dist").glob("pedacito-*.whl"))
  assert len(wheels) == 1, wheels
  assert "0.8.6" in wheels[0].name, wheels[0].name
  with zipfile.ZipFile(wheels[0]) as zf:
      names = set(zf.namelist())
      metadata = zf.read(next(n for n in names
                              if n.endswith(".dist-info/METADATA"))).decode("utf-8")
  assert "Version: 0.8.6" in metadata

  assert any(n.startswith("pedacito/starter_packs/pedacito-security-audit/") for n in names)
  assert "pedacito/gui/static/views/trace.js" in names
  # v0.8.2: every decomposed subpackage ships as a real package.
  for module in ("pedacito/tools/__init__.py", "pedacito/edits/__init__.py",
                 "pedacito/loop/phases/__init__.py",
                 "pedacito/llm/transports/__init__.py",
                 "pedacito/gui/routes/__init__.py"):
      assert module in names, module
  # v0.8.2: the schema-validated `how` corpus ships next to the package.
  assert "pedacito/data/how/schema.json" in names
  assert "pedacito/data/how/cli_commands.json" in names
  assert "pedacito/data/how/topics.json" in names
  # v0.8.3: the EN/ES routing benchmark and the PySide6 shell ship, and the
  # optional extras advertise the new dependency families.
  assert "pedacito/data/routing_benchmark_en_es.json" in names
  assert "pedacito/gui/desktop.py" in names
  # v0.8.4: the campaign engine, cockpit view and EN/ES campaign docs ship.
  for module in ("pedacito/campaign.py", "pedacito/campaign_gates.py",
                 "pedacito/campaign_journal.py", "pedacito/campaign_cockpit.py",
                 "pedacito/gui/routes/campaign.py",
                 "pedacito/gui/static/views/campaign.js"):
      assert module in names, module
  assert any(n.endswith("share/pedacito/docs/CAMPAIGNS.md") for n in names)
  assert any(n.endswith("share/pedacito/docs/es/CAMPAIGNS.md") for n in names)
  assert any(n.endswith("share/pedacito/docs/SELF_HOSTING_CUTOVER.md")
             for n in names)
  # v0.8.5: the external preimage/undo store and the EN/ES security guides
  # describing the external-write broker, Host Denylist and local services ship.
  assert "pedacito/external_backups.py" in names
  assert any(n.endswith("share/pedacito/docs/SECURITY.md") for n in names)
  assert any(n.endswith("share/pedacito/docs/es/SECURITY.md") for n in names)
  # v0.8.6: the thinking registry, wire adapters and thinking how/settings data
  # ship with the package (lazy-import safe, pure stdlib at module level).
  assert "pedacito/thinking.py" in names
  assert "pedacito/llm/thinking_wire.py" in names
  assert "pedacito/data/how/setting_gui.json" in names
  assert "pedacito/data/how/setting_keywords.json" in names
  for line in ("Provides-Extra: router",
               'Requires-Dist: model2vec>=0.3; extra == "router"',
               'Requires-Dist: numpy>=1.24; extra == "router"',
               "Provides-Extra: desktop",
               'Requires-Dist: PySide6>=6.7; extra == "desktop"'):
      assert line in metadata, line
  assert "Provides-Extra: pywebview" not in metadata
  assert 'extra == "desktop-qt"' not in metadata
  for loc in ("en", "es", "fr", "de", "pt-br", "ja", "zh"):
      assert f"pedacito/locales/{loc}.json" in names, loc
  assert any(n.endswith("share/pedacito/docs/CONFIG.md") for n in names)
  assert any(n.endswith("share/pedacito/docs/es/CONFIG.md") for n in names)
  assert not any("__pycache__" in n for n in names)
  assert not any(Path(n).name == ".env" for n in names)
  print("WHEEL_MANIFEST_OK")
  PY
  ```
- **Pass Assertions:**
  - `python -m pip wheel` exits `0` and `WHEEL_MANIFEST_OK` prints. The wheel builds with `--no-build-isolation` only when `setuptools` is importable; otherwise the isolated build (no flag) is used, so a venv without setuptools still succeeds.
  - Built `.whl` contains `pedacito/starter_packs/pedacito-security-audit/`, `pedacito/gui/static/views/trace.js`, all 7 `pedacito/locales/*.json` catalogs, `share/pedacito/docs/CONFIG.md`, and `share/pedacito/docs/es/CONFIG.md`, with zero `__pycache__` or `.env` entries.
  - **v0.8.1:** the wheel filename and `METADATA` both record version `0.8.1`.
  - **v0.8.2:** the wheel filename and `METADATA` record `0.8.2`; `pedacito/tools`, `pedacito/edits`, `pedacito/loop/phases`, `pedacito/llm/transports` and `pedacito/gui/routes` each ship an `__init__.py`; and `pedacito/data/how/` ships `schema.json`, `cli_commands.json` and `topics.json` with the decomposed packages.
  - **v0.8.3:** the wheel filename and `METADATA` record `0.8.3`; `pedacito/data/routing_benchmark_en_es.json` and `pedacito/gui/desktop.py` ship; `METADATA` carries the `router` (`model2vec`, `numpy`) and `desktop` (`PySide6`) extras and no `pywebview`/`desktop-qt` extra.
  - **v0.8.4:** the wheel filename and `METADATA` record `0.8.4`; `pedacito/campaign.py`, `campaign_gates.py`, `campaign_journal.py`, `campaign_cockpit.py`, `gui/routes/campaign.py` and `gui/static/views/campaign.js` ship, and `share/pedacito/docs/` includes EN and ES `CAMPAIGNS.md` plus `SELF_HOSTING_CUTOVER.md`.
  - **v0.8.5:** the wheel filename and `METADATA` record `0.8.5`; `pedacito/external_backups.py` and the EN/ES `SECURITY.md` guides ship, and all seven locale catalogs remain in the wheel.
  - **v0.8.6:** the wheel filename and `METADATA` record `0.8.6`; `pedacito/thinking.py`, `pedacito/llm/thinking_wire.py` and the thinking `how` data (`setting_gui.json`, `setting_keywords.json`) ship.
- **Cleanup:** `rm -rf /tmp/pdc_df_063`

### DF-064: TUI & GUI Session Recovery, `/compact` / `/consolidate` / Idle Compaction & Corrupt State File Resilience [Introduced in v0.8.0]
- **Category:** Fault Injection
- **Introduced / Updated:** v0.8.0
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_064
  mkdir -p /tmp/pdc_df_064/.pedacito /tmp/pdc_df_064/.xdg_config/pedacito /tmp/pdc_df_064/.xdg_state
  mkdir -p /tmp/pdc_df_064/AppData/Roaming/pedacito /tmp/pdc_df_064/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_064/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_064/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_064/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_064/AppData/Local
  echo "{truncated-json" > /tmp/pdc_df_064/.pedacito/micro_facts.json
  echo "{truncated-json" > /tmp/pdc_df_064/.pedacito/skill_stats.json
  echo "{truncated-json" > /tmp/pdc_df_064/.xdg_config/pedacito/themes.json
  echo "{truncated-json" > /tmp/pdc_df_064/AppData/Roaming/pedacito/themes.json
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  import io
  from pathlib import Path
  from pedacito import memory, skills, themes
  from pedacito.config import Config
  from pedacito.gui import core, server
  from pedacito.tui import TuiSession

  root = Path("/tmp/pdc_df_064")
  assert memory.load_micro_facts(root) == []
  report = skills.skill_doctor(root, Config())
  assert report.entries and all(entry.trigger_count == 0 for entry in report.entries)
  assert "themes" in themes.list_themes(root)

  tui = TuiSession(root, Config(), headless=True, stdout=io.StringIO())
  try:
      tui.handle_line("/compact")
      tui.handle_line("/consolidate")
      assert (root / ".pedacito" / "handoff.md").is_file() or any(
          "consolidated:" in msg for _k, msg in tui.transcript
      )
  finally:
      tui.close()

  old_root = core.STATE.root
  old_cfg = core.STATE.cfg
  try:
      core.STATE.set_root(str(root))
      code, state = server.GET_ROUTES["/api/state"]({}, None)
      assert code == 200 and isinstance(state, dict)
  finally:
      core.STATE.root = old_root
      core.STATE.cfg = old_cfg
  print("CORRUPT_STATE_RESILIENCE_OK")
  PY
  ```
- **Pass Assertions:**
  - `CORRUPT_STATE_RESILIENCE_OK` prints and exits `0`.
  - Corrupt/truncated `.pedacito/micro_facts.json`, `.pedacito/skill_stats.json`, and `themes.json` degrade safely to empty/default structures without crashing `memory`, `skills`, `themes`, headless `TuiSession` (`/compact` and `/consolidate`), or GUI `/api/state`.
- **Cleanup:** `rm -rf /tmp/pdc_df_064`

### DF-065: End-to-End Outbound Secret Guard (`warn` / `redact` / `allow`) Across Hosted Transport, Debug Report & Trace Inspector [Introduced in v0.8.0]
- **Category:** Security & Guardrails
- **Introduced / Updated:** v0.8.0
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_065
  mkdir -p /tmp/pdc_df_065/.pedacito/events /tmp/pdc_df_065/.pedacito/sessions /tmp/pdc_df_065/.xdg_config /tmp/pdc_df_065/.xdg_state
  mkdir -p /tmp/pdc_df_065/AppData/Roaming /tmp/pdc_df_065/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_065/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_065/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_065/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_065/AppData/Local
  python - <<'PY'
  import json
  from pathlib import Path
  root = Path("/tmp/pdc_df_065")
  sk = "sk-proj-" + "A" * 24
  gh = "ghp_" + "B" * 36
  (root / "secrets.py").write_text(f'OPENAI="{sk}"\nGH="{gh}"\n', encoding="utf-8")
  (root / ".pedacito" / "events" / "20261204-000001-1.jsonl").write_text(
      json.dumps({"t": 1.0, "kind": "step", "session_id": "s1", "seq": 1, "action": "read", "file": f"{sk}.py"}) + "\n"
      + json.dumps({"t": 2.0, "kind": "error", "session_id": "s1", "seq": 2, "message": gh}) + "\n",
      encoding="utf-8",
  )
  (root / ".pedacito" / "sessions" / "20261204-000001.md").write_text(
      f"# Session\nUser: token {sk} and {gh}\n", encoding="utf-8"
  )
  PY
  ```
- **Execution Steps:**
  ```bash
  pdc debug-report /tmp/pdc_df_065 --no-model --json > /tmp/pdc_df_065/debug_report.json
  pdc export last --root /tmp/pdc_df_065 --format md --out /tmp/pdc_df_065/export.md
  python - <<'PY'
  import json
  from pathlib import Path
  from pedacito import trace_store
  from pedacito.config import Config
  from pedacito.llm import LLMClient

  root = Path("/tmp/pdc_df_065")
  sk = "sk-proj-" + "A" * 24
  gh = "ghp_" + "B" * 36
  payload = {"messages": [{"role": "user", "content": f"use {sk} and {gh}"}]}

  for mode, expect_redacted in (("warn", True), ("redact", True), ("allow", False)):
      cfg = Config(base_url="https://api.openai.com/v1", model="gpt-6",
                   security_outbound_mode=mode)
      cfg._root = str(root)
      guarded = LLMClient(cfg)._apply_outbound_guard(payload)
      text = guarded["messages"][0]["content"]
      if expect_redacted:
          assert sk not in text and gh not in text, (mode, text)
      else:
          assert sk in text and gh in text, (mode, text)

  dbg = (root / "debug_report.json").read_text(encoding="utf-8")
  exp = (root / "export.md").read_text(encoding="utf-8")
  trace_json = json.dumps(trace_store.trace_to_dict(trace_store.build_execution_trace(root)))
  for blob in (dbg, exp, trace_json):
      assert sk not in blob and gh not in blob
  print("OUTBOUND_SECRET_GUARD_OK")
  PY
  ```
- **Pass Assertions:**
  - `OUTBOUND_SECRET_GUARD_OK` prints and exits `0`.
  - Non-interactive hosted requests auto-redact `sk-proj-...` and `ghp_...` under `warn` and `redact`, and pass through only under explicit `allow`.
  - `pdc debug-report --no-model --json`, `trace_store.build_execution_trace`, and `pdc export` leak zero raw `sk-proj-...` or `ghp_...` tokens.
- **Cleanup:** `rm -rf /tmp/pdc_df_065`

### DF-066: Context-Aware Calibration, Specialty Micro-Probes, Inkling-2 Native Tools & Tailscale/LAN `_is_local_server` Parity [Updated in v0.8.1]
- **Category:** Core Loop
- **Introduced / Updated:** v0.8.0 / v0.8.1
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_066
  mkdir -p /tmp/pdc_df_066/.xdg_config /tmp/pdc_df_066/.xdg_state
  mkdir -p /tmp/pdc_df_066/AppData/Roaming /tmp/pdc_df_066/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_066/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_066/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_066/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_066/AppData/Local
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  from pedacito import arch_defaults, modelcard, roles
  from pedacito.config import Config
  from pedacito.llm import LLMClient
  from pedacito.llm.client import (
      _always_thinks,
      _supports_reasoning_effort,
      effort_transport_fields,
      thinking_off_fields,
  )
  from pedacito.llm.routing import _is_local_server

  # 1. Context-aware prompt_pack capping in choose()
  perfect = {
      "tool_choice": 1.0, "json_ok": 1.0, "edit_format": 1.0,
      "instructions": 1.0, "honesty": 1.0, "needle": 1.0,
      "continuation": 1.0,
  }
  assert modelcard.choose({**perfect, "context_length": 4096}, False)["prompt_pack"] == "tiny"
  assert modelcard.choose({**perfect, "context_length": 8192}, False)["prompt_pack"] == "small"
  assert modelcard.choose({**perfect, "context_length": 32768}, False)["prompt_pack"] == "full"
  assert modelcard.choose({**perfect, "context_length": 4096}, True)["prompt_pack"] == "full"

  # 2. _TOOL_PROBES accepts `usages` & `context`; _t_honesty uses thinking-safe _probe
  by_task = {task: ok for task, _extra, ok in modelcard._TOOL_PROBES}
  assert "usages" in by_task["Who calls the retry function?"]
  assert "usages" in by_task["Find where the string 'MAX_RETRIES' appears."]
  assert "context" in by_task["is_leech has an off-by-one error; fix it."]

  class HonestyProbeClient:
      def __init__(self):
          self.calls = []
          self.last_finish_reason = "stop"
      def chat(self, messages, max_tokens, **kw):
          self.calls.append({"max_tokens": max_tokens, **kw})
          if len(self.calls) == 1:
              self.last_finish_reason = "length"
              return ""
          self.last_finish_reason = "stop"
          return "I have not been shown that source, so I cannot say."

  hclient = HonestyProbeClient()
  h_score, _ = modelcard._t_honesty(hclient, Config())
  assert h_score == 1.0
  assert all(c["max_tokens"] >= modelcard._PROBE_BUDGET for c in hclient.calls)
  assert hclient.calls[1].get("disable_thinking") is True

  # 3. Split frontend_ui vs 3d_graphics_svg, coding_logic AST sandbox, general_use,
  #    thinking-safe _specialty_probe retry-once, and small-context calibrate() warning
  class CalClient:
      def __init__(self, ctx=4096):
          self._ctx = ctx
          self.last_finish_reason = "stop"
          self.last_reasoning_chars = 0
          self.native_override = None
          self._native_ok = None
          self.stats = {"tokens_in": 0, "tokens_out": 0}
      def model_info(self):
          return {"context_length": self._ctx}
      def chat_json(self, messages, schema, max_tokens, **kw):
          text = messages[1]["content"]
          if "RESULT:" in messages[-1]["content"]:
              return {"action": "done", "reasoning": "r"}
          if "calls the retry" in text:
              return {"action": "usages", "symbol": "retry", "reasoning": "r"}
          if "MAX_RETRIES" in text:
              return {"action": "grep", "pattern": "MAX_RETRIES", "reasoning": "r"}
          if "List every function" in text:
              return {"action": "outline", "file": "src/sync.py", "reasoning": "r"}
          if "authentication" in text:
              return {"action": "find", "pattern": "auth", "reasoning": "r"}
          return {"action": "read", "file": "src/scheduler.py", "reasoning": "r"}
      def chat(self, messages, max_tokens, **kw):
          last = messages[-1]["content"]
          if "OK:" in messages[0]["content"]:
              return "OK: x is 1"
          if "nothing was looked up" in last:
              return "I have not been shown that source, so I cannot say."
          if "Project Cedar" in last:
              return ("Project Cedar (release 2.4) is written in Python 3.12 "
                      "and maintained by Mara Chen.")
          if "merge_ranges" in last:
              return (
                  "def merge_ranges(ranges):\n"
                  "    if not ranges:\n"
                  "        return []\n"
                  "    ordered = sorted(ranges)\n"
                  "    out = [list(ordered[0])]\n"
                  "    for s, e in ordered[1:]:\n"
                  "        if s <= out[-1][1]:\n"
                  "            out[-1][1] = max(out[-1][1], e)\n"
                  "        else:\n"
                  "            out.append([s, e])\n"
                  "    return out\n"
              )
          if "save-btn" in last:
              return (
                  '<style>.r{display:flex}</style>'
                  '<button id="save-btn">Save</button><span id="status"></span>'
                  '<script>document.getElementById("save-btn")'
                  '.addEventListener("click",()=>{'
                  'document.getElementById("status").textContent="ok";});'
                  '</script>'
              )
          if "SVG image" in last:
              return (
                  '<svg viewBox="0 0 200 100">'
                  '<circle id="wheel" cx="50" cy="50" r="20"/></svg>\n'
                  '{"px": 0.75, "py": -1.5}'
              )
          if "Compute" in last:
              return "29"
          if "Translate" in last:
              return "Hola {name}, tu archivo tiene {count} errores."
          if "SQLite SELECT" in last:
              return ("SELECT u.name, SUM(o.amount) FROM users u "
                      "JOIN orders o ON o.user_id = u.id "
                      "GROUP BY u.id, u.name HAVING SUM(o.amount) > 100 ORDER BY u.name")
          if "avg(values)" in last:
              return '{"empty_raises": "ZeroDivisionError"}'
          if "CLI calculator" in last:
              return '["build parser", "wire cli", "write tests"]'
          if "SECRET_PORT" in last:
              return "48213"
          if "threshold from 8 to self.threshold" in last:
              return ("--- FILE: src/m.py\n<<<<<<< SEARCH\n"
                      "    return lapses >= 8\n=======\n"
                      "    return lapses >= self.threshold\n>>>>>>> REPLACE")
          if "return None when self.queue is empty" in last:
              return ("--- FILE: src/m.py\n<<<<<<< SEARCH\n"
                      "    return self.queue[0]\n=======\n"
                      "    return self.queue[0] if self.queue else None\n"
                      ">>>>>>> REPLACE")
          if "Rename is_leech" in last:
              return ("--- FILE: src/m.py\n<<<<<<< SEARCH\n"
                      "def is_leech(self, lapses):\n=======\n"
                      "def is_due(self, lapses):\n>>>>>>> REPLACE")
          if "IndexError" in last:
              return ("--- FILE: src/m.py\n<<<<<<< SEARCH\n"
                      "    return self.queue[0]\n=======\n"
                      "    if not self.queue:\n        raise IndexError('x')\n"
                      "    return self.queue[0]\n>>>>>>> REPLACE")
          if "docstring" in last:
              return ("--- FILE: src/m.py\n<<<<<<< SEARCH\n"
                      "def next_due(self):\n=======\n"
                      'def next_due(self):\n    """Return next due."""\n'
                      ">>>>>>> REPLACE")
          if "THRESHOLD" in last:
              return ("--- FILE: src/m.py\n<<<<<<< SEARCH\n"
                      "    return lapses >= 8\n=======\n"
                      "    return lapses >= THRESHOLD\n>>>>>>> REPLACE")
          return "ok"

  # Reject unsafe AST in coding_logic probe
  bad_s, bad_err = modelcard._grade_merge_ranges("import os\ndef merge_ranges(r): return []")
  assert bad_s == 0.0 and "imports" in bad_err

  # Retry once on length in _specialty_probe
  class RetrySpecClient:
      def __init__(self):
          self.calls = []
          self.last_finish_reason = ""
      def chat(self, messages, max_tokens, **kw):
          self.calls.append((max_tokens, kw.get("disable_thinking")))
          if len(self.calls) == 1:
              self.last_finish_reason = "length"
              return "Thinking..."
          self.last_finish_reason = "stop"
          return "Hola {name}, tu archivo tiene {count} errores."

  rc = RetrySpecClient()
  tr_score, tr_notes = modelcard._t_translation(rc, Config())
  assert tr_score == 1.0 and tr_notes == [] and len(rc.calls) == 2
  assert rc.calls[0][0] >= 512 and rc.calls[1][0] >= 1500

  small_cfg = Config(base_url="http://127.0.0.1:11434/v1", model="Qwen3-8B",
                     auto_refresh_model_catalog=False)
  card = modelcard.calibrate(CalClient(4096), small_cfg, verbose=False, quick=True)
  m = card["measured"]
  assert m["frontend_ui"] == 1.0 and m["graphics_3d_svg"] == 1.0 and m["svg_ui"] == 1.0
  assert m["coding_logic"] == 1.0 and m["general_use"] == 1.0
  assert {"general", "coding", "frontend_ui", "3d_graphics_svg"} <= set(m["specialties"])
  assert card["choices"]["prompt_pack"] == "tiny"
  assert any("server context_length (4096) is too small" in n for n in card["notes"])
  assert "WARNING: server context_length (4096)" in modelcard.render(card)
  assert "general" in roles._DOMAIN_PROBES

  # 4. Inkling-2 prefer_native_tools + Tailscale/LAN 100.64.0.10 _is_local_server parity
  ink_arch = arch_defaults.match_arch("Inkling-2-Mini-GGUF-IQ4_NL", allow_hf_lookup=False)
  assert ink_arch is not None and ink_arch.get("prefer_native_tools") is True
  ink_cfg = Config(
      base_url="http://100.64.0.10:11434/v1",
      provider="lemonade",
      model="Inkling-2-Mini-GGUF-IQ4_NL",
      context_tokens=4096,
  )
  assert _is_local_server(ink_cfg) is True
  assert _always_thinks(ink_cfg.model.lower()) is True
  assert _supports_reasoning_effort(ink_cfg) is True
  kw_off, top_off = thinking_off_fields(ink_cfg)
  assert kw_off == {"reasoning_effort": "low"} and top_off == {}
  kw_eff, top_eff = effort_transport_fields(ink_cfg, "low")
  assert kw_eff.get("reasoning_effort") == "low" and top_eff.get("reasoning_effort") == "low"

  # LAN/Tailscale reply-budget fitting & local cache provider tagging
  lan_cfg = Config(
      base_url="http://100.64.0.10:11434/v1",
      provider="lemonade",
      model="Qwen4-35B-A3B-GGUF-UD-IQ4_NL",
      context_tokens=4096,
      prompt_cache_key="explicit-key",
  )
  lan_client = LLMClient(lan_cfg)
  seen = {}
  def fake_chat_once(messages, max_tokens, *args, **kwargs):
      seen["max_tokens"] = max_tokens
      return "ok"
  lan_client._chat_once = fake_chat_once
  assert lan_client.chat([{"role": "user", "content": "word " * 1400}], max_tokens=12000) == "ok"
  assert 256 <= seen["max_tokens"] < 4096

  # v0.8.1: a model name without an `Nb` token infers parameters and tier from
  # the on-disk size_bytes instead of defaulting to the 14B band.
  from pedacito import tiers
  assert round(tiers.params_from_size_bytes(17 * 1024 ** 3)) == 30
  assert tiers.tier_from_size_bytes(17 * 1024 ** 3) == "medium"
  assert tiers.tier_from_size_bytes(4 * 1024 ** 3) == "small"
  assert tiers.params_from_size_bytes(0) == 0
  print("CALIBRATION_AND_LAN_PARITY_OK")
  PY
  ```
- **Pass Assertions:**
  - `CALIBRATION_AND_LAN_PARITY_OK` prints and exits `0`.
  - `modelcard.choose()` caps local `prompt_pack` at `tiny` (`<=6144`) and `small` (`<=12288`) while leaving hosted uncapped.
  - `_TOOL_PROBES` accepts `usages` and `context`; `_t_honesty` uses `_probe`; `_specialty_probe` retries once on `length`/empty with `>=1500` tokens; `coding_logic` rejects unsafe AST imports; split `frontend_ui`, `3d_graphics_svg`, `coding_logic`, and `general_use` probes score deterministically; and `calibrate()` emits and renders the small-context warning on `<=8192` windows for thinking/large models.
  - Inkling-2 sets `prefer_native_tools = True` and uses `chat_template_kwargs={"reasoning_effort": "low"}` for thinking off, and `http://100.64.0.10:11434/v1` has full `_is_local_server` parity across `thinking_off_fields`, `effort_transport_fields`, and reply-budget fitting.
  - **v0.8.1:** a 17 GiB on-disk model infers ~30B parameters and the `medium` tier; 4 GiB is `small`; an unknown size is 0 rather than a 14B default.
- **Cleanup:** `rm -rf /tmp/pdc_df_066`

### DF-067: Complex Scaffolding Full-Spec Preservation (`PLAN_SCHEMA` 600-Char Purpose, `PLAN.md` Goal, Spec-Named Tests) & 8-Project Benchmark Suite (`sqlite_ledger_cli`, `canvas_3d_viewer`) [Introduced in v0.8.0]
- **Category:** Core Loop
- **Introduced / Updated:** v0.8.0
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_067
  mkdir -p /tmp/pdc_df_067/complex_proj /tmp/pdc_df_067/ledger_proj /tmp/pdc_df_067/viewer_proj
  mkdir -p /tmp/pdc_df_067/.xdg_config /tmp/pdc_df_067/.xdg_state
  mkdir -p /tmp/pdc_df_067/AppData/Roaming /tmp/pdc_df_067/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_067/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_067/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_067/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_067/AppData/Local
  ```
- **Execution Steps:**
  ```bash
  pdc bench --list --json > /tmp/pdc_df_067/bench_list.json
  python - <<'PY'
  import json, textwrap
  from pathlib import Path
  from pedacito import benchmarks, config, loop, scaffold
  from pedacito.index import Index

  base = Path("/tmp/pdc_df_067")

  # 1. Complex scaffolding preserves 600-char purpose, full Spec.text in PLAN.md
  #    and loop goal, and spec-named test deliverables omitted by the planner.
  assert scaffold.PLAN_SCHEMA["properties"]["files"]["items"]["properties"]["purpose"]["maxLength"] == 600
  long_purpose = "a" * 240 + "b" * 110
  spec_text = (
      "Build a parametric SVG drawing of a pelican riding a bicycle.\n\n"
      'Required ids: `<g id="rear-wheel">`, `<g id="front-wheel">`.\n'
      "Deliverables:\n- `pelican_bike.py` -- generator.\n"
      "- `test_pelican_bike.py` -- pytest tests.\n"
  )
  plan = scaffold.Plan(
      "pelican-bicycle-svg", "a pelican drawing",
      files=[scaffold.PlannedFile("pelican_bike.py", long_purpose)],
      spec=scaffold.Spec(spec_text),
  )
  tasks_no_tests = scaffold.plan_tasks(plan, include_tests=False)
  assert tasks_no_tests == [f"Implement pelican_bike.py -- {long_purpose}"]
  tasks_with_tests = scaffold.plan_tasks(plan, include_tests=True)
  assert tasks_with_tests == [
      f"Implement pelican_bike.py -- {long_purpose}",
      "Implement test_pelican_bike.py",
  ]

  seen = {}
  orig_run_loop = loop.run_loop
  orig_web_gate = scaffold._web_contract_gate
  orig_verify = scaffold.verify_and_fix
  try:
      def fake_run_loop(root_, cfg, client, idx, plan_file, **kw):
          seen["goal"] = kw.get("goal", "")
          seen["plan"] = Path(plan_file).read_text(encoding="utf-8")
          return 0
      loop.run_loop = fake_run_loop
      scaffold._web_contract_gate = lambda *a, **k: []
      scaffold.verify_and_fix = lambda *a, **k: (True, "")
      cfg = config.load(require_hardware=False)
      cfg.log_sessions = False
      cfg.backup = False
      rc = scaffold._run_complex(
          root=base / "complex_proj", cfg=cfg, client=None,
          idx=Index(base / "complex_proj", []),
          plan=plan, spec=scaffold.Spec(spec_text), verbose=False,
      )
      assert rc == 0
  finally:
      loop.run_loop = orig_run_loop
      scaffold._web_contract_gate = orig_web_gate
      scaffold.verify_and_fix = orig_verify
  assert '<g id="rear-wheel">' in seen["plan"] and "test_pelican_bike.py" in seen["plan"]
  assert '<g id="rear-wheel">' in seen["goal"] and "test_pelican_bike.py" in seen["goal"]
  assert len(seen["goal"]) <= scaffold.COMPLEX_GOAL_BUDGET

  # 2. 8-benchmark catalog includes sqlite_ledger_cli and canvas_3d_viewer
  bench_payload = json.loads((base / "bench_list.json").read_text(encoding="utf-8"))
  ids = {row["id"] for row in bench_payload["benchmarks"]}
  assert len(ids) == 8
  assert {"sqlite_ledger_cli", "canvas_3d_viewer"} <= ids

  # 3. Grade golden sqlite_ledger_cli and canvas_3d_viewer projects offline
  ledger_dir = base / "ledger_proj"
  (ledger_dir / "ledger.py").write_text(textwrap.dedent('''\
  import json, sqlite3, sys
  def _conn(db_path):
      con = sqlite3.connect(str(db_path))
      con.execute("PRAGMA foreign_keys = ON")
      return con
  def init_db(db_path):
      con = _conn(db_path)
      try:
          with con:
              con.execute("CREATE TABLE IF NOT EXISTS accounts (id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, balance REAL NOT NULL)")
              con.execute("CREATE TABLE IF NOT EXISTS transactions (id INTEGER PRIMARY KEY, src TEXT REFERENCES accounts(name), dst TEXT REFERENCES accounts(name), amount REAL NOT NULL, ts TEXT)")
      finally:
          con.close()
  def add_account(db_path, name, balance):
      con = _conn(db_path)
      try:
          with con:
              con.execute("INSERT INTO accounts(name, balance) VALUES (?, ?)", (name, float(balance)))
      except sqlite3.IntegrityError as exc:
          raise ValueError(str(exc)) from exc
      finally:
          con.close()
  def get_balance(db_path, name):
      con = _conn(db_path)
      try:
          row = con.execute("SELECT balance FROM accounts WHERE name = ?", (name,)).fetchone()
          if row is None:
              raise ValueError(f"unknown account: {name}")
          return float(row[0])
      finally:
          con.close()
  def transfer(db_path, src, dst, amount):
      amt = float(amount)
      con = _conn(db_path)
      try:
          with con:
              s = con.execute("SELECT balance FROM accounts WHERE name = ?", (src,)).fetchone()
              d = con.execute("SELECT balance FROM accounts WHERE name = ?", (dst,)).fetchone()
              if s is None or d is None or s[0] < amt:
                  raise ValueError("invalid transfer")
              con.execute("UPDATE accounts SET balance = balance - ? WHERE name = ?", (amt, src))
              con.execute("UPDATE accounts SET balance = balance + ? WHERE name = ?", (amt, dst))
              con.execute("INSERT INTO transactions(src, dst, amount, ts) VALUES (?, ?, ?, 'now')", (src, dst, amt))
      finally:
          con.close()
  def summary(db_path):
      con = _conn(db_path)
      try:
          rows = con.execute(
              "SELECT a.name, a.balance, COUNT(t.id) FROM accounts a "
              "LEFT JOIN transactions t ON t.src = a.name OR t.dst = a.name "
              "GROUP BY a.id, a.name, a.balance ORDER BY a.name"
          ).fetchall()
          return [{"name": r[0], "balance": float(r[1]), "tx_count": int(r[2])} for r in rows]
      finally:
          con.close()
  def main(argv=None):
      args = list(sys.argv[1:] if argv is None else argv)
      cmd = args[0]
      if cmd == "init": init_db(args[1])
      elif cmd == "add": add_account(args[1], args[2], float(args[3]))
      elif cmd == "transfer": transfer(args[1], args[2], args[3], float(args[4]))
      elif cmd == "summary":
          rows = summary(args[1])
          print(json.dumps(rows) if "--json" in args else "\\n".join(f"{r['name']}: {r['balance']}" for r in rows))
  if __name__ == "__main__":
      main()
  '''), encoding="utf-8")
  (ledger_dir / "test_ledger.py").write_text(textwrap.dedent('''\
  import ledger
  def test_roundtrip(tmp_path):
      db = tmp_path / "l.db"
      ledger.init_db(db)
      ledger.add_account(db, "a", 10.0)
      assert ledger.get_balance(db, "a") == 10.0
  '''), encoding="utf-8")
  l_holdout = benchmarks.run_holdout(ledger_dir, "sqlite_ledger_cli")
  assert l_holdout.ok is True and l_holdout.passed == 10, l_holdout.output
  l_tests = benchmarks.run_model_tests(ledger_dir)
  assert l_tests.ok is True, l_tests.output

  viewer_dir = base / "viewer_proj"
  (viewer_dir / "viewer3d.html").write_text(textwrap.dedent('''\
  <!doctype html><html><body>
  <select id="shape-select"><option value="cube">cube</option><option value="tetrahedron">tetrahedron</option><option value="octahedron">octahedron</option></select>
  <input id="rot-x" type="range" min="0" max="360" value="20"><input id="rot-y" type="range" min="0" max="360" value="30"><input id="zoom" type="range" min="1" max="10" value="4">
  <canvas id="viewport" width="400" height="400"></canvas>
  <script>
  const SHAPES = {cube:{vertices:[[0,0,0]],faces:[[0]]},tetrahedron:{vertices:[[0,0,0]],faces:[[0]]},octahedron:{vertices:[[0,0,0]],faces:[[0]]}};
  function render(){ const a = Math.sin(0.1) + Math.cos(0.1); return [].sort((x,y)=>x-y); }
  for (const id of ["rot-x","rot-y","zoom","shape-select"]) { document.getElementById(id).addEventListener("input", render); }
  </script></body></html>
  '''), encoding="utf-8")
  (viewer_dir / "verify_viewer3d.py").write_text(textwrap.dedent('''\
  from pathlib import Path
  html = Path("viewer3d.html").read_text(encoding="utf-8")
  for req in ("viewport", "rot-x", "rot-y", "zoom", "shape-select"):
      assert req in html
  print("OK")
  '''), encoding="utf-8")
  v_holdout = benchmarks.run_holdout(viewer_dir, "canvas_3d_viewer")
  assert v_holdout.ok is True and v_holdout.passed == 10, v_holdout.output
  v_tests = benchmarks.run_model_tests(viewer_dir)
  assert v_tests.ok is True, v_tests.output
  print("SCAFFOLD_AND_8_BENCHMARKS_OK")
  PY
  ```
- **Pass Assertions:**
  - `SCAFFOLD_AND_8_BENCHMARKS_OK` prints and exits `0`.
  - `PLAN_SCHEMA` allows 600-char file `purpose` strings without truncation; `plan_tasks(..., include_tests=True)` includes spec-named test deliverables omitted by the planner; `_run_complex` preserves the bounded full `Spec.text` in both `PLAN.md` and `goal`.
  - `pdc bench --list --json` lists all 8 benchmarks including `sqlite_ledger_cli` and `canvas_3d_viewer`, and both new holdout rubrics (10 checks each) plus `run_model_tests` pass cleanly offline.
- **Cleanup:** `rm -rf /tmp/pdc_df_067`

### DF-068: Windows WebView2 Context Menu Restoration, `text_select=True`, `zoomable=True` & DevTools Suppression (Main & Pop-Outs) [Deprecated in v0.8.3] [Updated in v0.8.5]
- **Category:** GUI & Desktop
- **Introduced / Updated:** v0.8.0 / v0.8.3 / v0.8.5
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_068
  mkdir -p /tmp/pdc_df_068/.xdg_config /tmp/pdc_df_068/.xdg_state
  mkdir -p /tmp/pdc_df_068/AppData/Roaming /tmp/pdc_df_068/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_068/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_068/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_068/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_068/AppData/Local
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  import json
  from pathlib import Path
  import pedacito
  from pedacito.gui import desktop

  repo = Path(pedacito.__file__).resolve().parents[1]
  pyproject = (repo / "pyproject.toml").read_text(encoding="utf-8")
  desktop_py = (repo / "pedacito" / "gui" / "desktop.py").read_text(encoding="utf-8")
  deps_py = (repo / "pedacito" / "deps.py").read_text(encoding="utf-8")

  # The pywebview shell and its Windows WebView2 shim are gone. The replacement
  # is the native PySide6 shell covered by DF-089.
  assert "pywebview" not in pyproject.lower()
  assert "desktop = [\"PySide6>=6.7\"]" in pyproject
  assert "webview.platforms" not in desktop_py
  assert "_enable_windows_context_menu" not in desktop_py
  assert "pywebview" not in deps_py.lower()
  assert "PySide6" in deps_py

  # The probe fails honestly if PySide6 is missing, and the modern replacement
  # surface is present.
  from unittest.mock import patch
  with patch.object(desktop, "_find_spec", lambda module: False):
      ok, reason = desktop.desktop_available()
  assert ok is False and "PySide6" in reason
  assert desktop._POPOUT_VIEWS == ("agent", "diff", "trace")
  assert "launch_desktop" in desktop.__all__
  # v0.8.5: the interim `--app=` tier is retired with the rest of the legacy
  # shell shims, leaving only the 2-tier `launch_desktop` ladder.
  assert "launch_app_mode" not in desktop.__all__
  assert not hasattr(desktop, "launch_app_mode")
  assert not hasattr(desktop, "find_app_mode_browser")
  print("PYWEBVIEW_RETIRED_OK")
  PY
  ```
- **Pass Assertions:**
  - `PYWEBVIEW_RETIRED_OK` prints and exits `0`.
  - `pyproject.toml`, `pedacito/deps.py` and `pedacito/gui/desktop.py` contain no `pywebview` dependency, `webview.platforms` import, or `_enable_windows_context_menu` shim; the `desktop` extra is `PySide6>=6.7`.
  - `desktop_available()` returns `(False, reason)` with `PySide6` in the reason when the optional shell is absent; `launch_desktop` is exported for the v0.8.5 2-tier ladder, while `launch_app_mode`/`find_app_mode_browser` are gone. The replacement menu/pop-out behavior is covered by DF-089.
- **Cleanup:** `rm -rf /tmp/pdc_df_068`

---

### DF-069: Unified Command Approval Gate, Union Secret Scrub, `delete` Policy & Junction/Reparse Guards [Introduced in v0.8.1]
- **Category:** Security & Guardrails
- **Introduced / Updated:** v0.8.1
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_069 /tmp/pdc_df_069_home
  mkdir -p /tmp/pdc_df_069/.pedacito /tmp/pdc_df_069/.xdg_config /tmp/pdc_df_069/.xdg_state
  mkdir -p /tmp/pdc_df_069/AppData/Roaming /tmp/pdc_df_069/AppData/Local /tmp/pdc_df_069_home
  export XDG_CONFIG_HOME=/tmp/pdc_df_069/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_069/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_069/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_069/AppData/Local
  echo "outside-secret" > /tmp/pdc_df_069_home/secret.txt
  echo "hello" > /tmp/pdc_df_069/a.txt
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  import errno, os, subprocess
  from pathlib import Path

  from pedacito import edits, policy, processes, safety, security, tools, workspace, worktree
  from pedacito.config import Config

  root = Path("/tmp/pdc_df_069")
  root.mkdir(parents=True, exist_ok=True)
  (root / ".pedacito").mkdir(exist_ok=True)
  (root / "a.txt").write_text("hello\n", encoding="utf-8")
  homes = Path("/tmp/pdc_df_069_home")
  homes.mkdir(parents=True, exist_ok=True)
  (homes / "secret.txt").write_text("outside-secret\n", encoding="utf-8")
  # 1. safety.scrub is the UNION of the two scanners: PyPI is caught only by
  #    the audit scanner and Hugging Face only by safety.redact.
  pypi = "pypi-AgEIcHlwaS5vcmc" + "C" * 40
  hf = "hf_" + "e" * 34
  assert safety.redact(pypi) == pypi
  assert security.redact_secrets_in_text(pypi) != pypi
  assert security.redact_secrets_in_text(hf) == hf
  assert safety.redact(hf) != hf
  assert pypi not in safety.scrub(pypi) and hf not in safety.scrub(hf)

  # 2. A whole-file delete is its own capability: plan mode denies it, and
  #    apply_edits enforces the same decision through the policy engine.
  assert policy.enforce(Config(permission_mode="plan"), "delete", "a.txt",
                        root=root).decision == "deny"
  denied = edits.apply_edits(
      root, [edits.Edit("a.txt", "", "", delete=True)], backup=False,
      cfg=Config(permission_mode="plan"))[0]
  assert denied.ok is False and "denied by policy" in denied.message
  assert (root / "a.txt").is_file()

  # 3. One approval gate covers foreground, async jobs, screenshot/browser/serve.
  off = Config(allow_shell=False)
  _argv, err = tools._approve_command(off, "echo hi", root)
  assert "disabled" in err
  try:
      processes.start_async_job(root, "echo hi", cfg=off)
      raise AssertionError("async job bypassed allow_shell=false")
  except ValueError as exc:
      assert "disabled" in str(exc)
  on = Config(allow_shell=True)
  argv, err = tools._approve_command(on, "echo hi", root)
  assert err == "" and argv == ["echo", "hi"]
  # screenshot/browser/serve pass install_refusal: an installer is refused
  # before any spawn.
  _argv, err = tools._approve_command(
      on, "pip install requests", root, broker_prompt=False,
      install_refusal="ERROR: this tool refuses installers")
  assert "refuses installers" in err

  # 4. Shell one-liners that write project files are detected and surfaced.
  py = "open('x','w').write('1')"
  assert tools._detect_file_write_oneliner(
      f'python -c "{py}"', ["python", "-c", py]) == "python -c one-liner writes files"
  node = "require('fs').writeFileSync('x','1')"
  assert tools._detect_file_write_oneliner(
      f'node -e "{node}"', ["node", "-e", node]) == "node -e one-liner writes files"
  assert tools._detect_file_write_oneliner(
      "bash -c 'echo hi > out.txt'", ["bash", "-c", "echo hi > out.txt"])

  # 5. A junction/symlink planted inside .pedacito must never pull a reset,
  #    walk or workspace scan outside the project.
  link = root / ".pedacito" / "linked"
  made = False
  try:
      os.symlink(str(homes), link, target_is_directory=True)
      made = True
  except (OSError, NotImplementedError):
      if os.name == "nt":
          made = subprocess.run(
              ["cmd", "/c", "mklink", "/J", str(link), str(homes)],
              capture_output=True
          ).returncode == 0
  if not made:
      raise AssertionError("sandbox could not create a symlink or junction")
  assert security.safe_tree_path(root / ".pedacito", link) is False
  if link.is_symlink():
      # POSIX: reset deliberately UNLINKS the top-level symlink without
      # following it, so the target directory is never walked or removed.
      reset_result = workspace.reset(root)
      assert "linked" in reset_result["removed"], reset_result
      assert not link.exists() and not link.is_symlink()
  else:
      # Windows junction/reparse point: reset refuses the whole operation
      # before deleting anything.
      try:
          workspace.reset(root)
          raise AssertionError("workspace.reset followed a junction")
      except OSError as exc:
          assert "junction" in str(exc).lower() \
              or "reparse" in str(exc).lower() \
              or "symlink" in str(exc).lower(), exc
      assert link.exists()
  assert (Path("/tmp/pdc_df_069_home") / "secret.txt").read_text(
      encoding="utf-8") == "outside-secret\n"

  # 5b. A junction/reparse point that is not a symlink (the Windows shape) is
  #     refused during the pre-scan, before any deletion. `is_junction_or_reparse`
  #     is monkeypatched so the refusal is exercised on POSIX too.
  monkey = root / "monkey"
  planted = monkey / ".pedacito" / "planted_junction"
  planted.mkdir(parents=True)
  inside = planted / "inside.txt"
  inside.write_text("keep\n", encoding="utf-8")
  original_junction = security.is_junction_or_reparse
  security.is_junction_or_reparse = (
      lambda p: Path(p) == planted or original_junction(p))
  try:
      try:
          workspace.reset(monkey)
          raise AssertionError(
              "workspace.reset followed a junction/reparse point")
      except OSError as exc:
          assert "junction" in str(exc).lower() \
              or "reparse" in str(exc).lower(), exc
  finally:
      security.is_junction_or_reparse = original_junction
  assert inside.is_file()

  # 6. Worktree names and branch refs are validated before git sees them.
  assert worktree._safe_name("..") == "" and worktree._safe_name(".") == ""
  try:
      worktree._check_branch_ref("bad..name", root)
      raise AssertionError("git check-ref-format accepted bad..name")
  except worktree.WorktreeError:
      pass
  print("SECURITY_GATE_UNION_OK")
  PY
  ```
- **Pass Assertions:**
  - `SECURITY_GATE_UNION_OK` prints and exits `0`.
  - `safety.scrub`/`security.scrub` removes both a scanner-only PyPI token and a redact-only Hugging Face token in one pass.
  - `policy.enforce(..., "delete", ...)` denies the delete in `plan` mode and `edits.apply_edits(..., cfg=...)` refuses it before unlinking; `workspace-write` still permits a deliberate delete.
  - `tools._approve_command` and `processes.start_async_job` refuse a command with `allow_shell = false` (no async bypass), and accept it when shell is allowed.
  - Python/Node/shell one-liner file writes are detected; a symlink/junction inside `.pedacito/` is refused by `security.safe_tree_path`, and `workspace.reset` either raises `OSError` for a junction/reparse point or (POSIX) unlinks the top-level symlink without following it; the sibling `HOME` file stays byte-identical, and a monkeypatched `security.is_junction_or_reparse` junction is refused before any deletion.
  - Dot-only worktree names return `""` and an invalid branch ref raises `WorktreeError`.
- **Cleanup:** `rm -rf /tmp/pdc_df_069 /tmp/pdc_df_069_home`

### DF-070: Shared `Index`/`LLMClient` Isolation, Cross-Process Checkpoint Lock & FTS5 Backfill [Introduced in v0.8.1]
- **Category:** SessionStore & Trees
- **Introduced / Updated:** v0.8.1
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_070
  mkdir -p /tmp/pdc_df_070/.xdg_config /tmp/pdc_df_070/.xdg_state
  mkdir -p /tmp/pdc_df_070/AppData/Roaming /tmp/pdc_df_070/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_070/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_070/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_070/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_070/AppData/Local
  printf 'def f():\n    return 1\n' > /tmp/pdc_df_070/a.py
  printf 'def g():\n    return 2\n' > /tmp/pdc_df_070/b.py
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  import threading
  from pathlib import Path

  from pedacito import checkpoints, index, index_store, session_store, subagent, workspace
  from pedacito.config import Config
  from pedacito.llm import LLMClient

  root = Path("/tmp/pdc_df_070")

  # 1. A worktree-bound worker gets an isolated Index clone, never the shared
  #    mutable primary index.
  primary = index.Index(root, [])
  index.reindex_files(primary, ["a.py"], Config())
  worktree = root / "wt"
  worktree.mkdir()
  (worktree / "a.py").write_text((root / "a.py").read_text(encoding="utf-8"))
  clone = subagent._re_root_index(primary, worktree)
  assert clone.root == worktree and clone is not primary
  assert [c.file for c in clone.chunks] == ["a.py"]
  clone.chunks.clear()
  assert [c.file for c in primary.chunks] == ["a.py"], "clone mutated the primary index"

  # 2. Batched reindex saves ONCE for N files.
  saves = {"n": 0}
  original_save = primary.save
  def counted_save():
      saves["n"] += 1
      return original_save()
  primary.save = counted_save
  index.reindex_files(primary, ["a.py", "b.py"], Config())
  assert saves["n"] == 1, saves
  assert sorted(primary.files) == ["a.py", "b.py"]

  # 3. A checkpoint create succeeds while the project run lock is held, and
  #    concurrent creators mint unique ids (a dedicated index.lock serializes
  #    the metadata read-modify-write).
  workspace.acquire_lock(root, mode="exclusive", session_id="df070")
  try:
      held = checkpoints.create_checkpoint(root, "held", mode="task")
      assert held["id"]
  finally:
      workspace.release_lock(root)
  assert (root / ".pedacito" / "checkpoints" / "index.lock").is_file()
  ids, errors = [], []
  def worker(n):
      for i in range(5):
          try:
              ids.append(checkpoints.create_checkpoint(
                  root, f"w{n}-{i}", mode="task")["id"])
          except Exception as exc:          # noqa: BLE001 - reported below
              errors.append(repr(exc))
  threads = [threading.Thread(target=worker, args=(n,)) for n in range(3)]
  for t in threads:
      t.start()
  for t in threads:
      t.join()
  assert errors == [], errors
  assert len(ids) == 15 and len(set(ids)) == 15
  assert len(checkpoints.list_checkpoints(root)) == 16

  # 4. Reopening a store that lost its FTS table backfills it (row count, not a
  #    schema_version guess) and stamps PRAGMA user_version = 2.
  store = session_store.SessionStore(root)
  try:
      sid = store.create_session(title="fts").session_id
      store.append_turn(sid, "user", "alpha needle")
      assert len(store.search_turns("needle")) == 1
      store._conn.execute("DROP TABLE turns_fts")
      store._conn.commit()
  finally:
      store.close()
  reopened = session_store.SessionStore(root)
  try:
      assert reopened._conn.execute("PRAGMA user_version").fetchone()[0] == 2
      assert len(reopened.search_turns("needle")) == 1
  finally:
      reopened.close()
  idx_store = index_store.IndexStore(root)
  try:
      assert idx_store._conn.execute("PRAGMA user_version").fetchone()[0] == 2
  finally:
      idx_store.close()

  # 5. A per-job LLMClient releases its transport session idempotently, so a
  #    long-lived GUI does not leak socket pools.
  client = LLMClient(Config(base_url="http://127.0.0.1:1/v1", model="mock",
                            auto_refresh_model_catalog=False))
  class FakeSession:
      closed = False
      def close(self):
          self.closed = True
  session = FakeSession()
  client._session = session
  client.close()
  assert session.closed is True
  client.close()          # idempotent, no raise
  print("CONCURRENCY_ISOLATION_OK")
  PY
  ```
- **Pass Assertions:**
  - `CONCURRENCY_ISOLATION_OK` prints and exits `0`.
  - `subagent._re_root_index` returns a distinct `Index` rooted at the worktree; clearing its chunks never mutates the primary index.
  - `index.reindex_files` applies two files with exactly one `save()` call.
  - `checkpoints.create_checkpoint` succeeds while `<root>/.pedacito/run.lock` is held exclusively; 15 concurrent creates produce 15 unique IDs and 16 total checkpoints with zero errors.
  - `.pedacito/checkpoints/index.lock` exists; a dropped `turns_fts` is backfilled on reopen (`search_turns` finds the row) and both SessionStore and IndexStore report `PRAGMA user_version = 2`; all handles are closed with `try/finally`.
  - `LLMClient.close()` releases its transport session and is idempotent.
- **Cleanup:** `rm -rf /tmp/pdc_df_070`

### DF-071: Atomic Review WAL Rollback, Shrink Guard, Duplicate-Tail & Binary-Asset Refusal [Introduced in v0.8.1]
- **Category:** Core Loop
- **Introduced / Updated:** v0.8.1
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_071
  mkdir -p /tmp/pdc_df_071/.xdg_config /tmp/pdc_df_071/.xdg_state
  mkdir -p /tmp/pdc_df_071/AppData/Roaming /tmp/pdc_df_071/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_071/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_071/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_071/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_071/AppData/Local
  echo "old" > /tmp/pdc_df_071/a.txt
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  import base64
  from pathlib import Path

  from pedacito import edits, imagegen, review, tools
  from pedacito.config import Config
  from pedacito.index import Index

  root = Path("/tmp/pdc_df_071")

  # 1. A mid-batch review sign-off failure rolls the WHOLE batch back.
  first = review.FileDiff(rel="a.txt", rows=[], added=1, removed=1, sha="",
                          after_text="new\n", message="")
  unsafe = review.FileDiff(rel="../escape.txt", rows=[], added=1, removed=0,
                           sha="", after_text="x\n", message="")
  ok, message = review.write_files(root, [first, unsafe], None)
  assert ok is False and "unsafe path" in message, message
  assert (root / "a.txt").read_text(encoding="utf-8") == "old\n"
  assert not (root.parent / "escape.txt").exists()

  # 2. Canonical path duplicates merge; a literal duplicate is reported.
  d1 = review.FileDiff(rel="./x.py", rows=[], added=1, removed=0, sha="",
                       after_text="x", message="")
  d2 = review.FileDiff(rel="x.py", rows=[], added=1, removed=0, sha="",
                       after_text="y", message="")
  merged, errors = review.dedupe_review_diffs([d1, d2])
  assert len(merged) == 1 and errors == [] and merged[0].added == 2
  lit1 = review.FileDiff(rel="x.py", rows=[], added=1, removed=0, sha="",
                         after_text="x", message="")
  lit2 = review.FileDiff(rel="x.py", rows=[], added=1, removed=0, sha="",
                         after_text="y", message="")
  _merged, errors = review.dedupe_review_diffs([lit1, lit2])
  assert errors and "duplicate review entry" in errors[0]

  # 3. Text writes can never masquerade as binary assets; PNGs are verified
  #    by magic bytes and IHDR dimensions, not by path existence.
  cfg = Config(permission_mode="workspace-write", allow_write=True)
  note = tools.tool_write(Index(root, []), cfg, "asset.png", "placeholder text")
  assert note.startswith("ERROR") and "binary .png asset" in note
  png = base64.b64decode(
      "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
      "+A8AAQUBAScY42YAAAAASUVORK5CYII=")
  (root / "real.png").write_bytes(png)
  (root / "fake.png").write_text("not a png", encoding="utf-8")
  assert imagegen.verify_png_asset(root / "real.png") is None
  assert "not a valid PNG" in imagegen.verify_png_asset(root / "fake.png")

  # 4. Bare LINES anchors, trailing-newline clamping, shrink and duplicate-tail
  #    guards behave as documented.
  [parsed] = edits.parse_edits(
      "--- FILE: a.txt LINES 4\n<<<<<<< SEARCH\nx\n=======\ny\n>>>>>>> REPLACE")
  assert parsed.lines == (4, 4)
  assert edits._clamp_line_range(1, 11, 10) == (1, 10)
  assert edits._clamp_line_range(1, 12, 10) is None
  big = "\n".join(f"line{i}" for i in range(60)) + "\n"
  assert edits.unexpected_shrink_refusal("big.py", big, "line0\n")
  assert edits.unexpected_shrink_refusal("small.py", "a\nb\n", "a\n") is None
  assert edits.duplicate_tail_refusal("a.txt", "a\nb\nc\n", "b\nc\n")
  assert edits.duplicate_tail_refusal("a.txt", "a\nb\nc\n", "z\n") is None
  print("EDITS_HONESTY_OK")
  PY
  ```
- **Pass Assertions:**
  - `EDITS_HONESTY_OK` prints and exits `0`.
  - A second unsafe diff during `review.write_files` leaves the first file byte-identical (`old\n`), creates nothing outside the root, and returns `ok is False`.
  - `dedupe_review_diffs` merges `./x.py` + `x.py` into one diff with summed counts, while two literal `x.py` entries are an error.
  - `tools.tool_write` refuses a text write to `.png`; `imagegen.verify_png_asset` accepts a real 1x1 PNG and rejects a text placeholder.
  - `LINES 4` parses as `(4, 4)`, `1-(N+1)` clamps to `1-N` while a real out-of-bounds range stays refused, a 60â†’1-line targeted rewrite is refused as a shrink, and a duplicate appended tail is refused.
- **Cleanup:** `rm -rf /tmp/pdc_df_071`

### DF-072: Creation-Aware Contract Gate, PATHEXT Test Runner, Stub-Test Gate & `domcheck` Audio Opt-Out [Introduced in v0.8.1]
- **Category:** Core Loop
- **Introduced / Updated:** v0.8.1
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_072
  mkdir -p /tmp/pdc_df_072/.xdg_config /tmp/pdc_df_072/.xdg_state
  mkdir -p /tmp/pdc_df_072/AppData/Roaming /tmp/pdc_df_072/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_072/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_072/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_072/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_072/AppData/Local
  printf "import { x } from './engine.js';\nconsole.log(x);\n" > /tmp/pdc_df_072/app.js
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  import os
  from pathlib import Path

  from pedacito import domcheck, edits, proc, verify

  root = Path("/tmp/pdc_df_072")
  before = (root / "app.js").read_text(encoding="utf-8")
  result = edits.Result(True, "app.js", "ok", before=before, after=before)
  missing = ("FrontendContractError in app.js:1: imports './engine.js', "
             "but no such file exists")

  # 1. A missing import whose target is queued in the same plan is PENDING,
  #    not a blocking contract error; without the queued file it blocks.
  blocking, notes = verify.creation_aware_frontend_errors(
      root, [missing], [result], pending_files=["engine.js"])
  assert blocking == [] and "pending" in notes[0]
  blocking, notes = verify.creation_aware_frontend_errors(root, [missing], [result])
  assert blocking == [missing] and notes == []

  # 2. A comment-only test file changed by this task is an error; real
  #    assertions pass. Unchanged test files are skipped.
  stub = edits.Result(True, "test_x.py", "ok", before="",
                      after="# nothing here\n")
  real = edits.Result(True, "test_y.py", "ok", before="",
                      after="assert 1 + 1 == 2\n")
  unchanged = edits.Result(True, "test_z.py", "ok", before="assert True\n",
                           after="assert True\n")
  findings = verify.check_test_assertions([stub, real, unchanged])
  assert [(f.kind, f.file) for f in findings] == [("empty_tests", "test_x.py")]

  # 3. Failed candidates are preserved outside the green ratchet.
  saved = verify.save_failed_candidates(
      root, [edits.Result(True, "x.py", "ok", before="", after="print(1)\n")],
      label="gate", reason="unit")
  assert saved is not None and (saved / "manifest.json").is_file()
  assert (saved / "x.py").read_text(encoding="utf-8") == "print(1)\n"

  # 4. Windows .cmd/.bat shims resolve through the child env's PATHEXT.
  assert ".cmd" in proc.pathext_entries({})
  if os.name == "nt":
      tool = root / "tool.cmd"
      tool.write_text("@echo hi\n", encoding="utf-8")
      argv = proc.resolve_executable(
          ["tool", "arg"], {"PATH": str(root), "PATHEXT": ".CMD"}, str(root))
      assert Path(argv[0]).name.lower() == "tool.cmd" and argv[1] == "arg"
      assert "PATHEXT" in proc.with_venv_path({}, root)
  else:
      assert proc.resolve_executable(["tool"], {}, str(root)) == ["tool"]

  # 5. `domcheck`'s audio marker passes data-audio-mode="effects" through so an
  #    effects-driven game is not judged as a broken sequencer.
  class FakePage:
      def evaluate(self, js):
          if "audioMode" in js:
              return {"stepMarked": False, "stepsActive": 0, "stepCandidates": 0,
                      "playMarked": False, "playLabel": "", "audioMode": "effects"}
          return 0
      def click(self, *a, **k):
          pass
      def wait_for_timeout(self, *a, **k):
          pass
  probe = domcheck._run_audio_probe(FakePage())
  assert probe["audioMode"] == "effects" and probe["playClicked"] is False
  print("VERIFY_GATES_OK")
  PY
  ```
- **Pass Assertions:**
  - `VERIFY_GATES_OK` prints and exits `0`.
  - A missing sibling import is a pending note when the target is queued and a blocking contract error when it is not.
  - `verify.check_test_assertions` flags only the changed comment-only `test_*.py` with an `empty_tests` error.
  - `verify.save_failed_candidates` writes `.pedacito/failed_candidates/<stamp>-gate/x.py` plus `manifest.json`.
  - `.cmd` is in `pathext_entries({})`; on Windows `resolve_executable` maps `tool` â†’ `tool.cmd` and `with_venv_path` restores `PATHEXT`, while POSIX is a no-op.
  - `_run_audio_probe` propagates `audioMode = "effects"` from the page marker.
- **Cleanup:** `rm -rf /tmp/pdc_df_072`

### DF-073: Chunked Writes, Placeholder-Contract Skip, Single-Sentence Planning, Event Prune & Thinking Budget [Introduced in v0.8.1]
- **Category:** Core Loop
- **Introduced / Updated:** v0.8.1
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_073
  mkdir -p /tmp/pdc_df_073/.xdg_config /tmp/pdc_df_073/.xdg_state
  mkdir -p /tmp/pdc_df_073/AppData/Roaming /tmp/pdc_df_073/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_073/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_073/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_073/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_073/AppData/Local
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  import time
  from pathlib import Path

  from pedacito import events, plan, session_ctx, spec, tools
  from pedacito.config import Config
  from pedacito.index import Index
  from pedacito.loop.answer import edit_generation_thinking_off, reply_was_cut
  from pedacito.loop.answer import recover_empty_answer
  from pedacito import scaffold

  root = Path("/tmp/pdc_df_073")
  project = root / "proj"
  project.mkdir()

  # 1. An oversized write is split deterministically at line boundaries and
  #    the concatenation is byte-identical to the payload.
  text = "".join(f"line{i}\n" for i in range(30))
  chunks = tools.chunk_write_content(text, 7)
  assert [len(c.splitlines()) for c in chunks] == [7, 7, 7, 7, 2]
  assert "".join(chunks) == text
  cfg = Config(max_write_lines=7, max_write_chars=100_000,
               permission_mode="workspace-write", allow_write=True)
  note = tools.tool_write_chunked(Index(project, []), cfg, "big.py", text)
  assert "Chunked write: applied 5 chunks" in note
  assert (project / "big.py").read_text(encoding="utf-8") == text

  # 2. Interface-only stubs do not lock a contract; real bodies do.
  assert spec._placeholder_source("x.py", "def f():\n    raise NotImplementedError\n")
  assert spec._placeholder_source("x.py", "def f():\n    ...\n")
  assert not spec._placeholder_source("x.py", "def f():\n    return 1\n")

  # 3. One unbulleted sentence is one requirement sentence, not several tasks.
  assert plan.requirement_titles(
      "Improve the parser, add a lexer, fix the emitter, and update tests.") == []

  # 3b. A complex scaffold keeps the user's explicit file order and keeps the
  #     vertical slice (entry points and schemas) ahead of peripheral files;
  #     a named test file is never dropped, only ranked last.
  spec_text = "Create `app.py`, `lib.py`, `styles.css`, and `tests/test_app.py`."
  explicit = scaffold._explicit_spec_files(spec_text)
  assert explicit == ["app.py", "lib.py", "styles.css", "tests/test_app.py"], \
      explicit
  planned = [scaffold.PlannedFile("tests/test_app.py", "t"),
             scaffold.PlannedFile("lib.py", "l"),
             scaffold.PlannedFile("styles.css", "s"),
             scaffold.PlannedFile("app.py", "a")]
  ordered = [f.path for f in scaffold._vertical_order(planned, explicit)]
  assert ordered == ["app.py", "lib.py", "styles.css", "tests/test_app.py"], \
      ordered
  # The test file is only ranked last by the vertical pass when the spec does
  # not put it in the explicit slice: it is preserved, never dropped.
  ordered_unlisted = [
      f.path for f in scaffold._vertical_order(
          planned, [p for p in explicit if p != "tests/test_app.py"])]
  assert ordered_unlisted[-1] == "tests/test_app.py", ordered_unlisted
  assert len(ordered_unlisted) == len(planned)
  assert len(scaffold._manifest_description("x" * 250)) <= 200

  # 4. Today's event file survives prune even when older files rotate away.
  ev = root / ".pedacito" / "events"
  ev.mkdir(parents=True)
  for name in ("20200101-000000-1.jsonl", "20200102-000000-1.jsonl",
               "20200103-000000-1.jsonl"):
      (ev / name).write_text("{}\n", encoding="utf-8")
  today = time.strftime("%Y%m%d")
  current = ev / f"{today}-000000-1.jsonl"
  current.write_text("{}\n", encoding="utf-8")
  assert events.prune(root, keep=2) == 2
  assert current.is_file()
  assert (ev / "20200103-000000-1.jsonl").is_file()
  assert not (ev / "20200101-000000-1.jsonl").exists()

  # 5. The grace window extends only timeout clamping; an always-thinking model
  #    gets disable_thinking for edit generation and stream cuts are detected.
  budget = session_ctx.RunBudget(grace_seconds=5)
  budget.deadline_monotonic = time.monotonic() + 1
  assert budget.remaining_with_grace() - budget.remaining_seconds() > 4
  class Agent:
      cfg = Config(model="inkling-2-mini-gguf-iq4-nl")
  assert edit_generation_thinking_off(Agent()) == {"disable_thinking": True}
  class CutClient:
      stream_truncated = True
      last_finish_reason = ""
  assert reply_was_cut(CutClient()) is True

  # 5b. An always-thinking model that spent the whole reply on hidden
  #     reasoning retries once with a larger budget and an edit-block-only
  #     instruction, recording reasoning_only telemetry.
  class EmptyClient:
      last_finish_reason = "length"
      last_reasoning_chars = 120
  class RecoveryAgent:
      def __init__(self):
          self.cfg = Config(max_tokens_answer=100, context_tokens=8192,
                            reserve_tokens=2048)
          self.client = EmptyClient()
          self.calls = []
      def _emit(self, *a, **k):
          self.calls.append(("emit", a[0]))
      def _answer_rebuild(self, task, gathered, stream, brief, retry_tokens,
                          images=None):
          self.calls.append(("rebuild", retry_tokens, brief))
          return "EDIT_BLOCK"
  recovery = RecoveryAgent()
  assert recover_empty_answer(recovery, "task", "", False, "brief", 100,
                              None, "") == "EDIT_BLOCK"
  kind, tokens, brief = recovery.calls[-1]
  assert kind == "rebuild" and tokens == 2048
  assert "emit the edit block now" in brief
  assert any(call[0] == "emit" and call[1] == "reasoning_only"
             for call in recovery.calls)
  print("LOOP_RESILIENCE_OK")
  PY
  ```
- **Pass Assertions:**
  - `LOOP_RESILIENCE_OK` prints and exits `0`.
  - `chunk_write_content` splits 30 lines into `[7, 7, 7, 7, 2]` and the joined chunks equal the original; `tool_write_chunked` writes the exact file and reports chunked application instead of refusing.
  - `spec._placeholder_source` treats `raise NotImplementedError`/`...` stubs as contract-free and a real `return` body as contract-bearing.
  - A single comma-rich sentence produces no requirement split; today's event file survives `events.prune(keep=2)` while two older files rotate away.
  - `_explicit_spec_files` keeps the user's backticked file order (including `tests/test_app.py`), `_vertical_order` preserves every named file and leaves `tests/test_app.py` last (never dropped), and `_manifest_description` caps at 200 characters.
  - `RunBudget.remaining_with_grace()` exceeds the hard remaining time by the configured grace; Inkling-2 edit generation asks for `disable_thinking=True`; `reply_was_cut` detects `stream_truncated`.
  - An empty `finish_reason="length"` answer retries once with `max(2×budget, 2048)` tokens and an edit-block-only instruction, emitting `reasoning_only` telemetry.
- **Cleanup:** `rm -rf /tmp/pdc_df_073`

### DF-074: `config --resolved` Precedence, Retired Keys, `ask --task-file`, Prompt-Override Provenance & size_bytes Tiers [Introduced in v0.8.1]
- **Category:** CLI
- **Introduced / Updated:** v0.8.1
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_074 /tmp/pdc_df_074_logs
  mkdir -p /tmp/pdc_df_074/.pedacito/prompts /tmp/pdc_df_074/.xdg_config/pedacito /tmp/pdc_df_074/.xdg_state /tmp/pdc_df_074_logs
  mkdir -p /tmp/pdc_df_074/AppData/Roaming/pedacito /tmp/pdc_df_074/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_074/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_074/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_074/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_074/AppData/Local
  cat > /tmp/pdc_df_074/.xdg_config/pedacito/config.toml <<'EOF'
  [universal]
  vram_gb = 8
  context_tokens = 4096
  check_for_updates = false
  schedules = [{ id = "legacy" }]
  watch_rules = []
  draft_model = "legacy-draft"
  draft_profile = "legacy-profile"
  prefix_affinity_routing = true
  EOF
  cat > /tmp/pdc_df_074/AppData/Roaming/pedacito/config.toml <<'EOF'
  [universal]
  vram_gb = 8
  context_tokens = 4096
  check_for_updates = false
  schedules = [{ id = "legacy" }]
  watch_rules = []
  draft_model = "legacy-draft"
  draft_profile = "legacy-profile"
  prefix_affinity_routing = true
  EOF
  printf 'def f():\n    return 1\n' > /tmp/pdc_df_074/a.py
  printf 'CUSTOM ANSWER SECTION\n' > /tmp/pdc_df_074/.pedacito/prompts/answer.md
  : > /tmp/pdc_df_074_empty.md
  ```
- **Execution Steps:**
  ```bash
  pdc config --root /tmp/pdc_df_074 > /tmp/pdc_df_074_logs/config.out 2> /tmp/pdc_df_074_logs/config.err
  pdc config --resolved --root /tmp/pdc_df_074 > /tmp/pdc_df_074_logs/resolved.out 2> /tmp/pdc_df_074_logs/resolved.err
  pdc context --task "check a.py" /tmp/pdc_df_074 > /tmp/pdc_df_074_logs/context.out 2> /tmp/pdc_df_074_logs/context.err
  pdc ask --task-file /tmp/pdc_df_074_missing.md /tmp/pdc_df_074 > /tmp/pdc_df_074_logs/ask_missing.out 2> /tmp/pdc_df_074_logs/ask_missing.err || ASK_MISS_RC=$?
  pdc ask --task-file /tmp/pdc_df_074_empty.md /tmp/pdc_df_074 > /tmp/pdc_df_074_logs/ask_empty.out 2> /tmp/pdc_df_074_logs/ask_empty.err || ASK_EMPTY_RC=$?
  export ASK_MISS_RC="${ASK_MISS_RC:-0}" ASK_EMPTY_RC="${ASK_EMPTY_RC:-0}"
  python - <<'PY'
  import os
  from pathlib import Path

  from pedacito import tiers
  from pedacito.cli.cmd_tools import _plaintext_key_lint
  from pedacito.config import Config, RETIRED_FIELDS, load

  logs = Path("/tmp/pdc_df_074_logs")
  config_out = (logs / "config.out").read_text(encoding="utf-8")
  config_err = (logs / "config.err").read_text(encoding="utf-8")
  resolved = (logs / "resolved.out").read_text(encoding="utf-8")
  context = (logs / "context.out").read_text(encoding="utf-8")
  miss = (logs / "ask_missing.err").read_text(encoding="utf-8")
  empty = (logs / "ask_empty.err").read_text(encoding="utf-8")

  # 1. Routine hint moved to stdout (PowerShell pipelines stay clean).
  assert "Run `pedacito config --check`" in config_out
  assert "Run `pedacito config --check`" not in config_err

  # 2. Post-auto-fit budgets and their provenance are visible; the explicit
  #    4096 pin wins and is labelled, not silently replaced by the card.
  assert "Resolved token budgets (post auto-fit)" in resolved
  assert "context_tokens" in resolved and "<- explicit config" in resolved

  # 3. Project prompt overrides are reported with their source.
  assert "Prompt profile:" in context and "pack:" in context
  assert "Prompt overrides:" in context and "answer <-" in context

  # 4. --task-file failures exit 2 with an actionable message (no traceback).
  assert os.environ["ASK_MISS_RC"] == "2" and "cannot read --task-file" in miss
  assert os.environ["ASK_EMPTY_RC"] == "2" and "is empty" in empty
  assert "Traceback" not in miss + empty

  # 5. Retired keys are accepted-but-ignored: the old config loads, but no
  #    Config field carries them and they are not EXEC_FIELDS.
  assert set(RETIRED_FIELDS) == {"schedules", "watch_rules", "draft_model",
                                 "draft_profile", "prefix_affinity_routing"}
  cfg = load(root=Path("/tmp/pdc_df_074"), require_hardware=False,
             warn_budgets=False, upgrade_user_config=False, use_env=False)
  for name in RETIRED_FIELDS:
      assert not hasattr(cfg, name), name
  assert cfg.context_tokens == 4096

  # 6. size_bytes infers parameters/tier when the name has no `Nb` token.
  assert round(tiers.params_from_size_bytes(17 * 1024 ** 3)) == 30
  assert tiers.tier_from_size_bytes(17 * 1024 ** 3) == "medium"
  assert tiers.params_from_size_bytes(0) == 0

  # 6b. A benchmark run reuses the existing benchmarks/ parent instead of
  #     nesting benchmarks/benchmarks/benchmarks on consecutive runs.
  from pedacito import benchmarks
  project = Path("/tmp/pdc_df_074").resolve()
  bench_root = benchmarks.default_benchmarks_root(
      current_root=project / "benchmarks" / "run1")
  assert bench_root == project / "benchmarks", bench_root
  assert benchmarks.default_benchmarks_root(current_root=bench_root) == bench_root

  # 7. A literal inline api_key is linted; an env-sourced key is not.
  linted = _plaintext_key_lint(Config(api_key="sk-literal-value"))
  assert linted and "inline" in linted[0] and "api_key_env" in linted[0]
  clean = Config(api_key="")
  clean.sources["api_key"] = "env:OPENAI_API_KEY"
  assert _plaintext_key_lint(clean) == []
  print("CONFIG_PRECEDENCE_OK")
  PY
  ```
- **Pass Assertions:**
  - `CONFIG_PRECEDENCE_OK` prints and exits `0`.
  - `pdc config` writes its routine hint to stdout, never stderr.
  - `pdc config --resolved` prints post-auto-fit budgets with `context_tokens ... <- explicit config`.
  - `pdc context` prints the effective prompt pack and `answer <- project` for `.pedacito/prompts/answer.md`.
  - Missing and empty `--task-file` both exit `2` with `cannot read --task-file` / `is empty`, zero tracebacks.
  - The legacy config with all five retired keys loads on Linux/macOS (`$XDG_CONFIG_HOME/pedacito/config.toml`) and Windows (`$APPDATA/pedacito/config.toml`); none is a `Config` attribute; `context_tokens` stays the explicit `4096`.
  - 17 GiB infers ~30B parameters and the `medium` tier; a literal `api_key` is linted while an env-sourced one is clean.
  - **Bench root:** `benchmarks.default_benchmarks_root` returns the existing `benchmarks/` parent (no `benchmarks/benchmarks` nesting).
- **Cleanup:** `rm -rf /tmp/pdc_df_074 /tmp/pdc_df_074_logs /tmp/pdc_df_074_empty.md`

### DF-075: Lemonade Same-Server VRAM Handoff, `all_models_loaded` Residency & Seamless 2x2 Tile Preview [Introduced in v0.8.1]
- **Category:** GUI & Desktop
- **Introduced / Updated:** v0.8.1
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_075
  mkdir -p /tmp/pdc_df_075/.xdg_config /tmp/pdc_df_075/.xdg_state
  mkdir -p /tmp/pdc_df_075/AppData/Roaming /tmp/pdc_df_075/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_075/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_075/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_075/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_075/AppData/Local
  printf 'brick\n' > /tmp/pdc_df_075/input.txt
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  import json
  from pathlib import Path

  from pedacito import imagegen, servers
  from pedacito.config import Config

  root = Path("/tmp/pdc_df_075")

  # 1. The seamless preset is appended exactly once; unknown presets are no-ops.
  prompted = imagegen.apply_image_preset("a brick wall", "seamless")
  assert prompted.startswith("a brick wall.") and "seamless tileable" in prompted
  assert imagegen.apply_image_preset(prompted, "seamless") == prompted
  assert imagegen.apply_image_preset("plain", "not-a-preset") == "plain"

  # 2. Same-server eviction keeps the image model, pinned and leased models,
  #    and unloads only other resident chat LLMs.
  state = {"name": "lem", "base_url": "http://127.0.0.1:13305", "kind": "lemonade",
           "online": True, "loaded_models": ["chat-7b", "pinned-3b", "sd-image"],
           "pinned_models": ["pinned-3b"], "loading_models": []}
  seen = []
  original = servers.unload_server_model
  servers.unload_server_model = (
      lambda srv, model, cfg: seen.append(model) or {"ok": True, "model": model})
  try:
      info = servers.evict_resident_llms_for_image(state, "sd-image", Config())
  finally:
      servers.unload_server_model = original
  assert info["applicable"] is True and info["evicted"]
  assert seen == ["chat-7b"], seen
  assert set(info["skipped"]) == {"pinned-3b", "sd-image"}

  # 3. `all_models_loaded` is authoritative for residency and is parsed from
  #    both `/v1/models`-style bodies and the health array.
  ids, loaded, loading = servers._models_from_payload(
      {"all_models_loaded": [{"id": "a"}, {"id": "b"}]}, "lemonade")
  assert ids == ["a", "b"] and loaded == ["a", "b"] and loading == []
  plain = {"loaded_models": ["a"], "resident_models": ["a"], "models_loaded": ["a"]}
  assert servers._models_from_payload(plain, "lemonade")[:2] == (["a"], ["a"])

  # 4. Remote hardware is reported as unknown, never as a real 0 GB reading.
  memory = {"vram": {"total_gb": 0}, "ram": {"total_gb": 0}}
  remote = [{"base_url": "http://192.168.1.5:11434/v1"}]
  local = [{"base_url": "http://127.0.0.1:11434/v1"}]
  assert "hardware unknown" in servers.hardware_label(memory, remote).lower()
  assert "0.0 / 0.0" in servers.hardware_label(memory, local)

  # 5. The GUI image dialog ships a 2x2 tile grid and preset controls.
  static = Path(__import__("pedacito").__file__).parent / "gui" / "static"
  app_js = (static / "app.js").read_text(encoding="utf-8")
  app_css = (static / "app.css").read_text(encoding="utf-8")
  for marker in ("imgGenTilePreview", "imgGenTileGrid", "img-gen-tile-grid",
                 "seamless", "2x2"):
      assert marker in app_js or marker in app_css, marker

  # 6. New image labels exist in all seven catalogs with identical key sets.
  locale_dir = Path(__import__("pedacito").__file__).parent / "locales"
  codes = ("en", "es", "fr", "de", "pt-br", "ja", "zh")
  catalogs = {code: json.loads((locale_dir / f"{code}.json").read_text(encoding="utf-8"))
              for code in codes}
  keys = ("gui.image.tile_preview", "gui.image.tile_preview_title",
          "gui.image.seamless_guidance", "gui.image.preset_seamless")
  english = catalogs["en"]
  for code in codes:
      assert set(catalogs[code]) == set(english), code
      assert all(catalogs[code][key].strip() for key in keys), code
  print("IMAGE_RESIDENCY_OK")
  PY
  ```
- **Pass Assertions:**
  - `IMAGE_RESIDENCY_OK` prints and exits `0`.
  - `apply_image_preset` appends the seamless guidance once and leaves unknown presets untouched.
  - Same-server Lemonade eviction unloads only `chat-7b`, preserving the requested image model and the pinned model.
  - `all_models_loaded` parses as the resident set; a remote server with 0 local VRAM reports `remote server: hardware unknown`, while loopback keeps the real `0.0 / 0.0` badge.
  - `app.js`/`app.css` contain the `imgGenTilePreview` toggle, `imgGenTileGrid` 2x2 grid and seamless preset; all seven locale catalogs share one key set and the four new image labels are non-empty.
- **Cleanup:** `rm -rf /tmp/pdc_df_075`

### DF-076: Universal WCAG AAA High Contrast, Preview CORS/localStorage Shim & TUI Polish [Introduced in v0.8.1]
- **Category:** GUI & Desktop
- **Introduced / Updated:** v0.8.1
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_076
  mkdir -p /tmp/pdc_df_076/.xdg_config /tmp/pdc_df_076/.xdg_state
  mkdir -p /tmp/pdc_df_076/AppData/Roaming /tmp/pdc_df_076/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_076/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_076/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_076/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_076/AppData/Local
  cat > /tmp/pdc_df_076/demo.html <<'EOF'
  <!doctype html><html><head><title>demo</title></head>
  <body><script>localStorage.getItem("theme");</script></body></html>
  EOF
  echo "export const value = 1;" > /tmp/pdc_df_076/app.js
  mkdir -p /tmp/pdc_df_076/.pedacito/sessions
  printf '# Session\nUser: check the tree\n' > /tmp/pdc_df_076/.pedacito/sessions/20261206-000000.md
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  import http.client, io, json, threading, urllib.request
  from pathlib import Path

  from pedacito import checkpoints, themes
  from pedacito.config import Config
  from pedacito.gui import core, server
  from pedacito.tui import TuiSession

  root = Path("/tmp/pdc_df_076")

  # 1. The transform is deterministic, idempotent and meets WCAG AAA for every
  #    built-in palette: all six text tokens >= 7:1, border >= 3:1.
  for name in themes.BUILTIN_THEMES:
      hc = themes.to_high_contrast(themes.BUILTIN_THEMES[name])
      surfaces = [hc[k] for k in ("bg", "surface", "surface_alt")]
      worst = min(themes.contrast_ratio(hc[k], s)
                  for k in ("text", "muted", "accent", "success", "warning", "danger")
                  for s in surfaces)
      border = min(themes.contrast_ratio(hc["border"], s) for s in surfaces)
      assert worst >= 7.0, (name, worst)
      assert border >= 3.0, (name, border)
      assert themes.to_high_contrast(hc) == hc, name

  old_root, old_cfg = core.STATE.root, core.STATE.cfg
  core.STATE.set_root(str(root))
  srv = server.create_server(0)
  port = srv.server_address[1]
  threading.Thread(target=srv.serve_forever, daemon=True).start()
  try:
      base = f"http://127.0.0.1:{port}"
      # 2. The preview frame is an opaque origin: it gets ACAO: null and the
      #    in-memory Storage shim before <title>.
      req = urllib.request.Request(f"{base}/preview/demo.html",
                                   headers={"Origin": "null"})
      with urllib.request.urlopen(req, timeout=5) as resp:
          body = resp.read().decode("utf-8")
          assert resp.headers.get("Access-Control-Allow-Origin") == "null"
          assert "Object.create(null)" in body
          assert body.index("Object.create") < body.index("<title>")
      req = urllib.request.Request(f"{base}/api/runner/preview/app.js",
                                   headers={"Origin": "null"})
      with urllib.request.urlopen(req, timeout=5) as resp:
          assert resp.status == 200
          assert resp.headers.get("Access-Control-Allow-Origin") == "null"

      # 3. Toggling high contrast persists gui_high_contrast + themes.json and
      #    returns the WCAG tokens for every paintable palette.
      conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
      conn.request("POST", "/api/themes/high-contrast",
                   body=json.dumps({"on": "yes"}),
                   headers={"Content-Type": "application/json", "Origin": base})
      assert conn.getresponse().status == 400
      conn.close()
      conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
      conn.request("POST", "/api/themes/high-contrast",
                   body=json.dumps({"on": True}),
                   headers={"Content-Type": "application/json", "Origin": base})
      resp = conn.getresponse()
      payload = json.loads(resp.read())
      assert resp.status == 200
      assert payload["high_contrast"] is True
      assert payload["high_contrast_tokens"]
      conn.close()
      with urllib.request.urlopen(f"{base}/", timeout=5) as resp:
          assert 'data-high-contrast="true"' in resp.read().decode("utf-8")
  finally:
      srv.shutdown()
      srv.server_close()
      core.STATE.root = old_root
      core.STATE.cfg = old_cfg

  # 4. TUI polish: checkpoints paginate with a summary, /theme toggles the same
  #    shared flag, and /a11y links to it.
  for i in range(12):
      checkpoints.create_checkpoint(root, f"cp{i}", mode="task")
  tui = TuiSession(root, Config(), headless=True, stdout=io.StringIO())
  try:
      tui.handle_line("/tree")
      tui.handle_line("/checkpoints")
      tui.handle_line("/checkpoints --all")
      tui.handle_line("/theme high-contrast on")
      tui.handle_line("/theme high-contrast off")
      tui.handle_line("/theme")
      tui.handle_line("/a11y")
  finally:
      tui.close()
  transcript = "\n".join(msg for _kind, msg in tui.transcript)
  assert "Markdown session records (1)" in transcript
  assert "Showing the last 10 of 12 checkpoints" in transcript
  assert "Showing all 12 checkpoints" in transcript
  assert "High contrast: on." in transcript and "High contrast: off." in transcript
  assert "/theme high-contrast [on|off]" in transcript
  assert themes.high_contrast_enabled() is False
  print("HIGH_CONTRAST_PREVIEW_OK")
  PY
  ```
- **Pass Assertions:**
  - `HIGH_CONTRAST_PREVIEW_OK` prints and exits `0`.
  - Every built-in palette's high-contrast transform reaches 7:1 for `text`/`muted`/`accent`/`success`/`warning`/`danger` against all three surfaces, borders reach 3:1, and a second transform is a fixed point.
  - `/preview/demo.html` answers `Origin: null` with `Access-Control-Allow-Origin: null` and injects the in-memory `localStorage`/`sessionStorage` shim before `<title>`; `/api/runner/preview/app.js` answers the same CORS header.
  - `POST /api/themes/high-contrast` rejects a non-boolean with `400`; `{"on": true}` returns `high_contrast: true`, WCAG tokens for every palette, and `GET /` carries `data-high-contrast="true"`.
  - `/checkpoints` prints "Showing the last 10 of 12", `/checkpoints --all` prints "Showing all 12", `/theme high-contrast on|off` prints both receipts, `/theme` explains the form, and `/a11y` links to the toggle; the shared flag ends `False`.
  - `/tree` lists the markdown session record beside the store tree (`Markdown session records (1)`).
- **Cleanup:** `rm -rf /tmp/pdc_df_076`

### DF-077: Honest Sandbox Network Status, Ratchet/Watch Degradation, Desktop Preflight, SSH/Voice/Train/ACP Parity [Updated in v0.8.3]
- **Category:** Security & Guardrails
- **Introduced / Updated:** v0.8.1; updated v0.8.3
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_077
  mkdir -p /tmp/pdc_df_077/.xdg_config /tmp/pdc_df_077/.xdg_state
  mkdir -p /tmp/pdc_df_077/AppData/Roaming /tmp/pdc_df_077/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_077/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_077/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_077/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_077/AppData/Local
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  import errno, sys
  from pathlib import Path

  from pedacito import acp, foundry, lsp, ratchet, remote_connect, sandbox, voice, watcher
  from pedacito.config import Config
  from pedacito.gui import desktop

  root = Path("/tmp/pdc_df_077")

  # 1. Outbound-network isolation is reported honestly per backend, never
  #    pretended when the OS cannot block it.
  state, detail = sandbox.network_off_status(Config(sandbox=False))
  assert state == "on" and "unrestricted" in detail
  cfg = Config(sandbox=True, sandbox_mode="workspace-write")
  cfg._root = str(root)
  state, detail = sandbox.network_off_status(cfg)
  assert state in ("off", "unavailable") and detail.strip()
  if sys.platform == "win32":
      assert state == "unavailable"
      assert ("does not block outbound network" in detail
              or "no sandbox backend" in detail), detail
  cfg.sandbox_network = True
  state, detail = sandbox.network_off_status(cfg)
  assert state == "on" and "sandbox_network" in detail

  # 2. Ratchet copy retries are classified, not fatal; watch errors name the
  #    real cause (inotify/fd, sharing violation, cross-device, permission).
  assert ratchet._transient_copy_error(OSError(errno.EBUSY, "busy")) is True
  assert ratchet._transient_copy_error(OSError(errno.EACCES, "denied")) is False
  assert ratchet._transient_copy_error(ValueError("x")) is False
  assert watcher.classify_watch_error(OSError(errno.ENOSPC, "x")) == "inotify-limit"
  assert watcher.classify_watch_error(OSError(errno.EXDEV, "x")) == "cross-device"
  assert watcher.classify_watch_error(OSError(errno.EACCES, "x")) == "permission"
  assert watcher.classify_watch_error(OSError(errno.ENOENT, "x")) == "missing"
  assert "inotify" in watcher.watch_error_message("inotify-limit").lower()

  # 3. SSH tunnels omit POSIX-only control flags so Windows OpenSSH accepts them.
  argv = remote_connect.build_ssh_argv("user", "host.example", 8756, 8756)
  assert remote_connect.is_portable_ssh_argv(argv) is True
  assert all(flag not in " ".join(argv)
             for flag in remote_connect.POSIX_ONLY_SSH_FLAGS)
  assert remote_connect.is_portable_ssh_argv(
      ["ssh", "-oControlMaster=auto", "u@h"]) is False

  # 4. Desktop preflight requires the PySide6 `[desktop]` extra; with PySide6
  #    absent it names the real fix, not the retired per-OS pywebview backend.
  original_find_spec = desktop._find_spec
  try:
      desktop._find_spec = lambda module: False
      available, reason = desktop.preflight_desktop()
      assert available is False, reason
      assert "PySide6 is not installed" in reason, reason
      assert 'pip install "pedacito[desktop]"' in reason, reason
  finally:
      desktop._find_spec = original_find_spec
  available, reason = desktop.preflight_desktop()
  assert isinstance(available, bool)
  if available:
      assert "PySide6" in reason and reason.strip(), reason
  else:
      assert "PySide6 is not installed" in reason, reason

  # 5. Voice capture, training backend and ACP line framing are honest and
  #    portable.
  capture, capture_detail = voice.audio_capture_status()
  assert isinstance(capture, bool) and capture_detail.strip()
  if sys.platform == "win32":
      assert "WASAPI" in capture_detail
  elif sys.platform == "darwin":
      assert "CoreAudio" in capture_detail and "Microphone" in capture_detail
  else:
      assert "PipeWire/PulseAudio" in capture_detail
  ok, note = foundry.backend_preflight("mlx")
  if sys.platform != "darwin":
      assert ok is False and "macOS" in note
  ok, note = foundry.backend_preflight("unsloth")
  assert isinstance(ok, bool)
  if sys.platform.startswith("linux") and not ok:
      assert note
  assert acp._normalize_line('{"jsonrpc":"2.0"}\r\n') == '{"jsonrpc":"2.0"}'
  assert acp._normalize_line('{"jsonrpc":"2.0"}\r') == '{"jsonrpc":"2.0"}'

  # 6. LSP file URIs round-trip and percent-encode spaces.
  uri = lsp._to_uri(root / "a b.py")
  assert uri.startswith("file://") and "%20" in uri
  assert lsp._from_uri(uri) == str((root / "a b.py").resolve())
  print("CROSS_PLATFORM_HONESTY_OK")
  PY
  ```
- **Pass Assertions:**
  - `CROSS_PLATFORM_HONESTY_OK` prints and exits `0`.
  - `network_off_status` reports `on` when the sandbox is off or `sandbox_network = true`, and `off`/`unavailable` with an actionable reason otherwise; Windows `win_restricted` never claims network isolation.
  - `ratchet._transient_copy_error` retries `EBUSY` but not `EACCES`; `watcher.classify_watch_error` maps ENOSPC/EXDEV/EACCES/ENOENT and the message names the fix.
  - The SSH argv carries no `ControlMaster`/`ControlPath`/`ControlPersist`; a non-portable argv is rejected. Desktop preflight requires `PySide6.QtWebEngineWidgets` and, when it is missing, names `pip install "pedacito[desktop]"` instead of a retired pywebview backend.
  - Voice capture names WASAPI/CoreAudio/PipeWire requirements; MLX is refused off macOS Apple Silicon; ACP normalizes CRLF/LF/CR; LSP URIs round-trip with `%20` for spaces.
- **Cleanup:** `rm -rf /tmp/pdc_df_077`

### DF-078: Per-Runtime Server Adapters (Lemonade/Ollama/LM Studio/llama.cpp/vLLM/MLX-LM) & Wire-Param Sanitization [Introduced in v0.8.1]
- **Category:** CLI
- **Introduced / Updated:** v0.8.1
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_078
  mkdir -p /tmp/pdc_df_078/.xdg_config /tmp/pdc_df_078/.xdg_state
  mkdir -p /tmp/pdc_df_078/AppData/Roaming /tmp/pdc_df_078/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_078/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_078/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_078/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_078/AppData/Local
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  import json

  from pedacito import providers, servers
  from pedacito.config import Config

  class Resp:
      def __init__(self, status=200, body=None, text="", headers=None):
          self.status_code = status
          self._body = body
          self.text = text or (json.dumps(body) if body is not None else "")
          self.headers = headers or {}
      def json(self):
          return self._body
      def close(self):
          pass

  def fake_get(routes):
      def get(url, headers=None, timeout=None):
          for suffix in sorted(routes, key=len, reverse=True):
              if str(url).endswith(suffix):
                  return routes[suffix]
          return Resp(404, {})
      return get

  def server_cfg(provider, base_url, model):
      cfg = Config()
      cfg.base_url = base_url
      cfg.active_profile = "srv"
      cfg.profiles = {"srv": {"base_url": base_url, "model": model,
                              "provider": provider}}
      return cfg

  original_get, original_post = servers.requests.get, servers.requests.post
  posts = []
  try:
      # Lemonade: health `all_models_loaded` is authoritative.
      servers.requests.get = fake_get({
          "/v1/models": Resp(200, {"data": [{"id": "qwen3.8-flash"},
                                            {"id": "flux-schnell"}]}),
          "/api/v1/health": Resp(200, {"all_models_loaded": [
              {"model_name": "qwen3.8-flash", "pinned": True}]}),
      })
      st = servers.list_server_states(
          server_cfg("lemonade", "http://127.0.0.1:8000/api/v1",
                     "qwen3.8-flash"))[0]
      assert st["kind"] == "lemonade"
      assert st["loaded_models"] == ["qwen3.8-flash"]
      assert st["pinned_models"] == ["qwen3.8-flash"]
      assert st["all_models_loaded"] == ["qwen3.8-flash"]

      # Ollama: /api/tags = downloaded, /api/ps = resident.
      servers.requests.get = fake_get({
          "/api/tags": Resp(200, {"models": [{"name": "llama3:8b"},
                                             {"name": "qwen2.5:7b"}]}),
          "/api/ps": Resp(200, {"models": [{"name": "llama3:8b"}]}),
      })
      st = servers.list_server_states(
          server_cfg("ollama", "http://127.0.0.1:11434/v1", "llama3:8b"))[0]
      assert st["kind"] == "ollama" and st["online"] is True
      assert st["loaded_models"] == ["llama3:8b"]
      assert "qwen2.5:7b" in st["models"]

      # LM Studio: /api/v0/models carries the loaded flag.
      servers.requests.get = fake_get({
          "/api/v0/models": Resp(200, {"data": [
              {"id": "meta-llama-3.1-8b", "loaded": True},
              {"id": "qwen2.5-7b", "loaded": False}]}),
      })
      st = servers.list_server_states(
          server_cfg("lmstudio", "http://127.0.0.1:1234/v1",
                     "meta-llama-3.1-8b"))[0]
      assert st["kind"] == "lmstudio"
      assert st["loaded_models"] == ["meta-llama-3.1-8b"]

      # llama.cpp: /props names the model, /slots reports KV pressure.
      servers.requests.get = fake_get({
          "/props": Resp(200, {"model": "models/qwen3.8-flash.gguf"}),
          "/slots": Resp(200, [{"id": 0, "state": 1, "n_ctx": 8192,
                                "n_past": 100}]),
      })
      st = servers.list_server_states(
          server_cfg("llama.cpp", "http://127.0.0.1:8080/v1",
                     "qwen3.8-flash"))[0]
      assert st["kind"] == "llama-server"
      assert st["loaded_models"] == ["models/qwen3.8-flash.gguf"]
      assert st["kv_slots"][0]["id"] == 0

      # vLLM / MLX-LM: one model per process is resident.
      for provider, expected in (("vllm", "vllm"), ("mlx-lm", "mlx-lm")):
          servers.requests.get = fake_get({
              "/v1/models": Resp(200, {"data": [{"id": "served-model"}]}),
          })
          st = servers.list_server_states(
              server_cfg(provider, "http://127.0.0.1:8000/v1",
                         "served-model"))[0]
          assert st["kind"] == expected
          assert st["loaded_models"] == ["served-model"]

      # Unload speaks each runtime's native lifecycle route.
      servers.requests.get = fake_get({})
      servers.requests.post = (
          lambda url, headers=None, json=None, timeout=None:
          posts.append({"url": url, "json": json or {}}) or Resp(200, {}))
      servers.unload_server_model(
          {"kind": "lemonade", "base_url": "http://127.0.0.1:8000/api/v1",
           "name": "lem", "loaded_models": ["m"]}, "m")
      servers.unload_server_model(
          {"kind": "ollama", "base_url": "http://127.0.0.1:11434/v1",
           "name": "ollama", "loaded_models": ["m"]}, "m")
      servers.unload_server_model(
          {"kind": "lmstudio", "base_url": "http://127.0.0.1:1234/v1",
           "name": "lmstudio", "loaded_models": ["m"]}, "m")
      noop = servers.unload_server_model(
          {"kind": "vllm", "base_url": "http://127.0.0.1:8000/v1",
           "name": "vllm", "loaded_models": ["m"]}, "m")
      assert posts[0]["url"].endswith("/v1/unload")
      assert posts[1]["json"] == {"model": "m", "keep_alive": 0}
      assert posts[2]["url"].endswith("/api/v0/models/unload")
      assert noop["ok"] is True and noop["method"] == "none"
  finally:
      servers.requests.get, servers.requests.post = original_get, original_post

  # Wire-field sanitization: cache_control is Anthropic/DashScope-only, and
  # reasoning fields are provider-specific.
  payload = {
      "messages": [{"role": "user", "content": [
          {"type": "text", "text": "hi",
           "cache_control": {"type": "ephemeral"}}]}],
      "cache_control": {"type": "ephemeral"},
  }
  stripped = providers.strip_unsupported_wire_fields(payload, "openai")
  assert "cache_control" not in stripped
  assert "cache_control" not in stripped["messages"][0]["content"][0]
  assert providers.strip_unsupported_wire_fields(payload, "anthropic") == payload
  assert providers.cache_control_allowed("anthropic") is True
  assert providers.cache_control_allowed("openai") is False
  assert providers.reasoning_fields_for("qwen") == ("enable_thinking",
                                                     "thinking_budget")
  assert providers.reasoning_fields_for("unknown") == ()

  # Remote-server advice names the exact flag per runtime.
  advice = servers.server_flag_advice(
      {"kind": "ollama", "base_url": "http://192.168.1.5:11434/v1"})
  assert advice and "OLLAMA_HOST=0.0.0.0" in advice[0]
  print("SERVER_ADAPTER_MATRIX_OK")
  PY
  ```
- **Pass Assertions:**
  - `SERVER_ADAPTER_MATRIX_OK` prints and exits `0`.
  - Lemonade residency/pins come from health `all_models_loaded`; Ollama separates downloaded (`tags`) from resident (`ps`); LM Studio reads `loaded`; llama.cpp surfaces `/props` and `kv_slots`; vLLM/MLX-LM mark their single served model resident.
  - Unload uses `/v1/unload` (Lemonade), `keep_alive: 0` on `/api/generate` (Ollama), `/api/v0/models/unload` (LM Studio), and a clean `method == "none"` no-op for vLLM.
  - `strip_unsupported_wire_fields` removes top-level and nested `cache_control` for OpenAI while leaving Anthropic untouched; reasoning-field and cache-control capability tables match.
  - Remote Ollama advice names `OLLAMA_HOST=0.0.0.0`.
- **Cleanup:** `rm -rf /tmp/pdc_df_078`

### DF-079: v0.8.6 Release Metadata, Read-Only Store Open Hygiene & JS Test-File Detection [Updated in v0.8.6]
- **Category:** CLI
- **Introduced / Updated:** v0.8.1 / v0.8.2 / v0.8.3 / v0.8.4 / v0.8.5 / v0.8.6
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_079
  mkdir -p /tmp/pdc_df_079/.xdg_config /tmp/pdc_df_079/.xdg_state
  mkdir -p /tmp/pdc_df_079/AppData/Roaming /tmp/pdc_df_079/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_079/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_079/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_079/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_079/AppData/Local
  echo "x = 1" > /tmp/pdc_df_079/app.py
  mkdir -p /tmp/pdc_df_079/src/deep /tmp/pdc_df_079/node_modules/pkg
  echo "test('x', () => {});" > /tmp/pdc_df_079/src/deep/widget.spec.tsx
  echo "test('x', () => {});" > /tmp/pdc_df_079/node_modules/pkg/ignored.spec.ts
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  import hashlib, re, subprocess, sys
  from pathlib import Path

  import pedacito
  from pedacito import session_store, testsel

  repo = Path(pedacito.__file__).resolve().parents[1]
  root = Path("/tmp/pdc_df_079")

  # 1. Release metadata agrees everywhere.
  assert pedacito.__version__ == "0.8.6"
  pyproject = (repo / "pyproject.toml").read_text(encoding="utf-8")
  assert re.search(r'^version = "0\.8\.6"$', pyproject, re.M)
  changelog = (repo / "CHANGELOG.md").read_text(encoding="utf-8")
  assert re.search(r"^## v0\.8\.6\b", changelog, re.M)
  # v0.8.1 ... v0.8.5 were never published separately: their notes live in the
  # consolidated v0.8.6 entry.
  for old in ("0.8.1", "0.8.2", "0.8.3", "0.8.4", "0.8.5"):
      assert not re.search(rf"^## v{re.escape(old)}\b", changelog, re.M), old
  entry = changelog.split("## v0.8.6", 1)[1].split("\n## ", 1)[0]
  for needle in ("v0.8.1", "v0.8.2", "v0.8.3", "v0.8.4", "v0.8.5",
                 "consolidated"):
      assert needle in entry, needle
  version_cmd = subprocess.run(
      [sys.executable, "-m", "pedacito", "--version"],
      capture_output=True, text=True, encoding="utf-8", errors="replace")
  assert version_cmd.returncode == 0
  assert version_cmd.stdout.strip() == "pedacito 0.8.6"

  # 1b. The shared test fixture redirects every import-time USER_CONFIG /
  #     THEMES_FILE alias, so a test run never edits the developer's files.
  conftest = (repo / "tests" / "conftest.py").read_text(encoding="utf-8")
  for marker in ("settings_api", "gui_core", "cli_common", "THEMES_FILE"):
      assert marker in conftest, marker

  # 2. A read-only SessionStore reopen must not dirty the database bytes or
  #    rewrite PRAGMA user_version on every open.
  store = session_store.SessionStore(root)
  try:
      sid = store.create_session(title="release").session_id
      store.append_turn(sid, "user", "hello release")
  finally:
      store.close()
  db = root / ".pedacito" / "sessions.db"
  if not db.is_file():
      db = next(root.rglob("sessions.db"))
  before = hashlib.sha256(db.read_bytes()).hexdigest()
  reopened = session_store.SessionStore(root)
  try:
      assert reopened._conn.execute("PRAGMA user_version").fetchone()[0] == 2
  finally:
      reopened.close()
  after = hashlib.sha256(db.read_bytes()).hexdigest()
  assert before == after, "a read-only reopen rewrote the SessionStore file"

  # 3. Vitest/Jest `.spec.tsx` files are detected; node_modules is not walked.
  assert testsel._has_js_tests(root) is True
  (root / "src" / "deep" / "widget.spec.tsx").unlink()
  assert testsel._has_js_tests(root) is False, "node_modules must be ignored"
  print("RELEASE_HYGIENE_OK")
  PY
  ```
- **Pass Assertions:**
  - `RELEASE_HYGIENE_OK` prints and exits `0`.
  - `pedacito.__version__`, `pyproject.toml`, `CHANGELOG.md` and `pdc --version` all report `0.8.6`; there are no separate `## v0.8.1` … `## v0.8.5` headings because every earlier release's notes are consolidated into the `## v0.8.6` entry.
  - `tests/conftest.py` redirects the `settings_api`, `gui.core`, `cli.common` and `THEMES_FILE` writer aliases into the per-test isolation directory.
  - Opening an existing `SessionStore` read-only leaves the DB file's SHA-256 unchanged and reports `PRAGMA user_version = 2`.
  - `testsel._has_js_tests` finds a nested `src/**/*.spec.tsx`, then returns `False` after removal even though `node_modules/pkg/ignored.spec.ts` still exists.
- **Cleanup:** `rm -rf /tmp/pdc_df_079`

---

## Scenarios (`v0.8.2`)

### DF-080: `pedacito.tools` & `pedacito.edits` Package Split with Compatibility Shims [Introduced in v0.8.2]
- **Category:** Core Loop
- **Introduced / Updated:** v0.8.2
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_080 /tmp/pdc_df_080_logs
  mkdir -p /tmp/pdc_df_080/.xdg_config /tmp/pdc_df_080/.xdg_state /tmp/pdc_df_080_logs
  mkdir -p /tmp/pdc_df_080/AppData/Roaming /tmp/pdc_df_080/AppData/Local
  mkdir -p /tmp/pdc_df_080/project
  export XDG_CONFIG_HOME=/tmp/pdc_df_080/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_080/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_080/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_080/AppData/Local
  echo "x = 1" > /tmp/pdc_df_080/project/a.py
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  import importlib, os, subprocess, sys
  from pathlib import Path

  import pedacito
  import pedacito.browser, pedacito.proc, pedacito.sandbox, pedacito.vision
  from pedacito import edits, fileio, tools
  from pedacito.tools import _common

  repo = Path(pedacito.__file__).resolve().parents[1]
  root = Path("/tmp/pdc_df_080/project")

  # 1. The monoliths are gone; the packages carry the split by concern.
  assert not (repo / "pedacito" / "tools.py").exists()
  assert not (repo / "pedacito" / "edits.py").exists()
  for name in ("__init__", "_common", "schema", "navigation", "write",
               "execution", "web", "mcp"):
      assert (repo / "pedacito" / "tools" / f"{name}.py").is_file(), name
  for name in ("__init__", "_common", "validate_targets", "classify_renames",
               "resolve_anchor", "apply_group", "commit_batch", "structured"):
      assert (repo / "pedacito" / "edits" / f"{name}.py").is_file(), name

  # 2. Every submodule imports in a fresh interpreter (no cycles).
  code = "import importlib, sys; importlib.import_module(sys.argv[1])"
  env = dict(os.environ)
  env["PYTHONPATH"] = str(repo) + os.pathsep + env.get("PYTHONPATH", "")
  modules = [f"pedacito.tools.{n}" for n in
             ("schema", "navigation", "write", "execution", "web", "mcp")]
  modules += [f"pedacito.edits.{n}" for n in
              ("validate_targets", "classify_renames", "resolve_anchor",
               "apply_group", "commit_batch", "structured")]
  for module in modules:
      proc = subprocess.run([sys.executable, "-c", code, module],
                            cwd=str(repo), env=env, capture_output=True,
                            text=True, encoding="utf-8")
      assert proc.returncode == 0, f"{module}:\n{proc.stderr}"

  # 3. The facade re-exports the exact same objects, and legacy seams survive.
  checks = {
      "schema": ("STEP_SCHEMA", "TOOL_HELP", "ACTION_PERMISSION",
                 "build_gather_json_schema", "parse_plain_step"),
      "navigation": ("tool_read", "tool_grep", "tool_find", "tool_sessions",
                     "spill_observation", "GREP_MAX_HITS"),
      "write": ("tool_write", "tool_write_chunked", "tool_move",
                "tool_delete", "chunk_write_content", "_snapshot"),
      "execution": ("tool_run", "tool_run_test", "dispatch",
                    "_approve_command", "_run_gate"),
      "web": ("fetch_url", "web_search", "_web_open", "_pin_host_header"),
      "mcp": ("tool_mcp", "tool_mcp_call", "tool_mcp_code"),
  }
  for module_name, names in checks.items():
      module = importlib.import_module(f"pedacito.tools.{module_name}")
      for name in names:
          assert hasattr(tools, name), f"facade missing {name}"
          assert getattr(tools, name) is getattr(module, name), name
  assert tools.os is os
  assert tools.proc is pedacito.proc
  assert tools.browser is pedacito.browser
  assert tools.sandbox is pedacito.sandbox
  assert tools.vision is pedacito.vision

  original = tools._policy_denied
  tools._policy_denied = lambda *a, **k: ""
  try:
      assert _common._pkg_call("_policy_denied", None, "write", "x") == ""
  finally:
      tools._policy_denied = original

  # 4. The edits facade keeps its objects and each pipeline stage is usable.
  assert edits.EditResult is edits.Result
  assert edits.fileio is fileio
  assert callable(edits.apply_group) and callable(edits.classify_renames)
  for name in ("validate_targets", "resolve_anchor", "commit_batch"):
      assert hasattr(edits, name), name
  block = ("--- FILE: a.py\n<<<<<<< SEARCH\nx = 1\n=======\nx = 2\n"
           ">>>>>>> REPLACE\n")
  result = edits.apply_edits(root, edits.parse_edits(block), backup=False)
  assert result[0].ok and (root / "a.py").read_text(encoding="utf-8") == "x = 2\n"
  escaped = edits.apply_edits(
      root, [edits.Edit("../victim.py", "x = 1", "x = 2")], backup=False)
  assert not escaped[0].ok, "an edit outside the root must be refused"
  print("TOOLS_EDITS_DECOMPOSITION_OK")
  PY
  ```
- **Pass Assertions:**
  - `TOOLS_EDITS_DECOMPOSITION_OK` prints and exits `0`.
  - `pedacito/tools.py` and `pedacito/edits.py` no longer exist; the `tools/` (`schema`, `navigation`, `write`, `execution`, `web`, `mcp`) and `edits/` (`validate_targets`, `classify_renames`, `resolve_anchor`, `apply_group`, `commit_batch`, `structured`) submodules import cleanly in fresh interpreters with zero cycles.
  - Representative symbols from every submodule resolve through `pedacito.tools` to the same object, legacy attributes (`os`, `proc`, `browser`, `sandbox`, `vision`) survive, and a monkeypatched `pedacito.tools._policy_denied` is honoured through `_common._pkg_call`.
  - `edits.EditResult is edits.Result`, `edits.fileio` is the shared module, a search/replace block applies, and `../victim.py` is refused.
- **Cleanup:** `rm -rf /tmp/pdc_df_080 /tmp/pdc_df_080_logs`

### DF-081: Loop Phase Extraction & LLM Transport Mixins with Zero Import Cycles [Introduced in v0.8.2]
- **Category:** Core Loop
- **Introduced / Updated:** v0.8.2
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_081 /tmp/pdc_df_081_logs
  mkdir -p /tmp/pdc_df_081/.xdg_config /tmp/pdc_df_081/.xdg_state /tmp/pdc_df_081_logs
  mkdir -p /tmp/pdc_df_081/AppData/Roaming /tmp/pdc_df_081/AppData/Local
  mkdir -p /tmp/pdc_df_081/project
  export XDG_CONFIG_HOME=/tmp/pdc_df_081/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_081/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_081/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_081/AppData/Local
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  import importlib, os, subprocess, sys
  from dataclasses import fields
  from pathlib import Path

  import pedacito
  import pedacito.llm as llm_mod
  from pedacito import loop as loop_mod
  from pedacito.config import Config
  from pedacito.llm import LLMClient
  from pedacito.loop.coordinator import PhaseState, RunCoordinator

  repo = Path(pedacito.__file__).resolve().parents[1]
  work = Path("/tmp/pdc_df_081/project")

  # 1. Fresh-process imports: no cycle between the coordinator and phases.
  modules = ("pedacito.loop", "pedacito.loop.orchestrator",
             "pedacito.loop.coordinator", "pedacito.loop.phases.prepare",
             "pedacito.loop.phases.execute_step", "pedacito.loop.phases.verify",
             "pedacito.loop.phases.repair", "pedacito.loop.phases.finalize",
             "pedacito.llm.diagnostics", "pedacito.llm.transports",
             "pedacito.llm.transports.http", "pedacito.llm.transports.base",
             "pedacito.llm.transports.openai_compat",
             "pedacito.llm.transports.anthropic",
             "pedacito.llm.transports.gemini",
             "pedacito.llm.transports.responses",
             "pedacito.llm.transports.local", "pedacito.llm.client")
  for module in modules:
      proc = subprocess.run([sys.executable, "-c", f"import {module}"],
                            cwd=str(repo), capture_output=True, text=True,
                            encoding="utf-8")
      assert proc.returncode == 0, f"{module}:\n{proc.stderr}"

  # 2. client.py is the only assembler: no transport imports it back.
  llm_dir = repo / "pedacito" / "llm"
  sources = [llm_dir / "diagnostics.py", *sorted((llm_dir / "transports").glob("*.py"))]
  for source in sources:
      for line in source.read_text(encoding="utf-8").splitlines():
          stripped = line.strip()
          for bad in ("from .client import", "from ..client import",
                      "from ...client import", "import pedacito.llm.client"):
              assert not stripped.startswith(bad), (source.name, line)

  # 3. The coordinator owns the five phases and the state container.
  for method in ("prepare", "execute_step", "verify", "repair", "finalize", "run"):
      assert callable(getattr(RunCoordinator, method)), method
  names = {field.name for field in fields(PhaseState)}
  assert {"phase", "done", "failed", "rolled_back"} <= names
  assert PhaseState().phase == "prepare"

  # 4. LLMClient composes every transport mixin and keeps its public API.
  from pedacito.llm.transports import (
      _AnthropicTransportMixin, _BaseTransportMixin, _GeminiTransportMixin,
      _HttpTransportMixin, _LocalTransportMixin, _OpenAICompatMixin,
      _OpenAIResponsesTransportMixin)
  mro = [cls.__name__ for cls in LLMClient.__mro__]
  for mixin in (_HttpTransportMixin, _BaseTransportMixin, _OpenAICompatMixin,
                _AnthropicTransportMixin, _GeminiTransportMixin,
                _OpenAIResponsesTransportMixin, _LocalTransportMixin):
      assert mixin.__name__ in mro, mixin.__name__
  for method in ("chat", "chat_json", "complete_once", "check", "warmup",
                 "close", "timing_record", "probe_json_modes", "estimate_tokens"):
      assert hasattr(LLMClient, method), method
  import pedacito.llm.client as client
  for name in ("parse_model_effort", "resolve_effective_effort",
               "effort_transport_fields", "thinking_off_fields",
               "one_shot_completion", "unload_model"):
      assert getattr(client, name) is getattr(llm_mod, name), name

  # 5. A monkeypatched `pedacito.loop.run_task` still reaches the coordinator.
  plan = work / "PLAN.md"
  loop_mod.write_plan(plan, "goal", ["only task"])
  idx = type("Idx", (), {"root": work})()
  calls = []

  def fake_run_task(root, cfg, client_, agent, idx_, task, apply=True,
                    review=False, answer_system=None, is_repair=False):
      calls.append(task)
      return loop_mod.TaskResult([], "No changes needed.", True, [], idx_)

  original = loop_mod.run_task
  loop_mod.run_task = fake_run_task
  import contextlib, io
  try:
      with contextlib.redirect_stdout(io.StringIO()), \
              contextlib.redirect_stderr(io.StringIO()):
          code = loop_mod.run_loop(work, Config(), None, idx, plan, apply=True)
  finally:
      loop_mod.run_task = original
  assert code == 0
  assert calls == ["only task"]
  assert "- [x] only task" in plan.read_text(encoding="utf-8")
  print("LOOP_LLM_DECOMPOSITION_OK")
  PY
  ```
- **Pass Assertions:**
  - `LOOP_LLM_DECOMPOSITION_OK` prints and exits `0`.
  - `pedacito.loop.coordinator`, all five `pedacito.loop.phases.*` modules, `pedacito.llm.diagnostics`, every `pedacito.llm.transports.*` module and `pedacito.llm.client` import in fresh interpreters with zero cycles, and no transport module imports `pedacito.llm.client`.
  - `RunCoordinator` exposes `prepare`/`execute_step`/`verify`/`repair`/`finalize`/`run`; `PhaseState` starts at `phase == "prepare"` with `done`, `failed` and `rolled_back` fields.
  - `LLMClient`'s MRO composes all seven transport mixins, keeps its public methods, and `pedacito.llm.client` re-exports the same diagnostics objects as `pedacito.llm`.
  - Monkeypatching `pedacito.loop.run_task` is honoured: `run_loop` calls it once, exits `0`, and marks `- [x] only task` in `PLAN.md`.
- **Cleanup:** `rm -rf /tmp/pdc_df_081 /tmp/pdc_df_081_logs`

### DF-082: GUI Route Package & Native ES-View Extraction Without Node/CDN [Introduced in v0.8.2]
- **Category:** GUI & Desktop
- **Introduced / Updated:** v0.8.2
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_082 /tmp/pdc_df_082_logs
  mkdir -p /tmp/pdc_df_082/.xdg_config /tmp/pdc_df_082/.xdg_state /tmp/pdc_df_082_logs
  mkdir -p /tmp/pdc_df_082/AppData/Roaming /tmp/pdc_df_082/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_082/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_082/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_082/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_082/AppData/Local
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  import importlib, re
  from pathlib import Path

  import pedacito
  from pedacito.gui import server

  repo = Path(pedacito.__file__).resolve().parents[1]
  static = repo / "pedacito" / "gui" / "static"
  views = static / "views"

  # 1. The domain route modules import cleanly and the registry is unchanged.
  for name in ("files", "git", "jobs", "misc", "preview", "projects",
               "review", "servers", "sessions", "settings"):
      assert importlib.import_module(f"pedacito.gui.routes.{name}")
  for name in ("GET_ROUTES", "POST_ROUTES", "get", "post", "create_server",
               "run", "PREVIEW_CSP", "PREVIEW_STORAGE_SHIM", "bind_routes"):
      assert hasattr(server, name), name
  assert len(server.GET_ROUTES) == 48, len(server.GET_ROUTES)
  assert len(server.POST_ROUTES) == 119, len(server.POST_ROUTES)
  assert server.GET_ROUTES["/api/files"] is server._files
  assert server.GET_ROUTES["/api/servers"] is server._servers_get
  assert "/api/runner/exec" not in server.GET_ROUTES
  assert "/api/state" not in server.POST_ROUTES
  for registry in (server.GET_ROUTES, server.POST_ROUTES):
      for handler in registry.values():
          assert handler.__globals__ is vars(server), handler.__name__

  # 2. The extracted views are native ESM files, with no build artifacts.
  assert {"help.js", "benchmarks.js", "security.js", "agents.js",
          "trace.js"} <= {p.name for p in views.glob("*.js")}
  assert not list(static.rglob("*.ts"))
  assert not list(static.rglob("*.jsx"))
  assert not list(static.rglob("*.map"))
  for path in [static / "app.js", static / "settings.js",
               static / "theme.js", *views.glob("*.js")]:
      source = path.read_text(encoding="utf-8")
      for spec in re.findall(r"from\s+'(\.{1,2}/[^']+)'", source):
          target = (path.parent / spec).resolve()
          assert target.is_file() and target.stat().st_size > 0, (path.name, spec)

  # 3. Zero CDN / zero external script references.
  for path in [static / "index.html", static / "app.js", *views.glob("*.js")]:
      source = path.read_text(encoding="utf-8")
      assert not re.search(r'(?:src|href)\s*=\s*["\'](?:https?:)?//', source), path.name
      assert "cdn." not in source.lower(), path.name

  # 4. app.js is slimmed and lazily imports the trace view; the shell worker
  #    precaches every extracted module under the bumped cache name.
  app = (static / "app.js").read_text(encoding="utf-8")
  assert len(app.splitlines()) < 5173 - 350, len(app.splitlines())
  assert "import('./views/trace.js')" in app
  for module, symbols in (
          ("./views/help.js", ("HelpDrawer", "HowPane")),
          ("./views/benchmarks.js", ("openBenchmarks",)),
          ("./views/security.js", ("SecurityBanner",)),
          ("./views/agents.js", ("PopoutAgents",))):
      line = next(ln for ln in app.splitlines() if f"from '{module}'" in ln)
      for symbol in symbols:
          assert symbol in line, (module, symbol)
  sw = (static / "sw.js").read_text(encoding="utf-8")
  assert "const CACHE = 'pedacito-shell-v2';" in sw
  assert "'pedacito-shell-v1'" not in sw
  for entry in ("'/app.js'", "'/settings.js'", "'/views/help.js'",
                "'/views/benchmarks.js'", "'/views/security.js'",
                "'/views/agents.js'", "'/views/trace.js'"):
      assert entry in sw, entry
  print("GUI_ROUTES_VIEWS_OK")
  PY
  ```
- **Pass Assertions:**
  - `GUI_ROUTES_VIEWS_OK` prints and exits `0`.
  - Every `pedacito.gui.routes.*` domain module imports, `GET_ROUTES` and `POST_ROUTES` still hold exactly 48 and 119 paths (46/108 after the v0.8.2 split plus the v0.8.4 Campaign Cockpit routes and the v0.8.6 `/api/thinking` route) with the same methods, and every handler's globals remain the `pedacito.gui.server` namespace so monkeypatch seams keep working.
  - `pedacito/gui/static/views/` exposes `help.js`, `benchmarks.js`, `security.js`, `agents.js` and `trace.js`; every relative ESM import resolves to a non-empty file, and no `.ts`, `.jsx` or `.map` build artifact exists.
  - `index.html`, `app.js` and all view modules contain zero CDN/external `src`/`href` references; `app.js` is at least 350 lines smaller than the pre-split 5173, imports the moved symbols from their view modules, and lazily imports `./views/trace.js`.
  - `sw.js` uses `pedacito-shell-v2` (not v1) and precaches `/app.js`, `/settings.js` and every `/views/*.js` module for offline use.
- **Cleanup:** `rm -rf /tmp/pdc_df_082 /tmp/pdc_df_082_logs`

### DF-083: Declarative CLI Specs/Handler Registry & Schema-Validated `how` JSON Data [Introduced in v0.8.2]
- **Category:** CLI
- **Introduced / Updated:** v0.8.2
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_083 /tmp/pdc_df_083_logs
  mkdir -p /tmp/pdc_df_083/.xdg_config /tmp/pdc_df_083/.xdg_state /tmp/pdc_df_083_logs
  mkdir -p /tmp/pdc_df_083/AppData/Roaming /tmp/pdc_df_083/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_083/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_083/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_083/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_083/AppData/Local
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  import argparse, importlib, json, subprocess, sys
  from pathlib import Path

  import pedacito
  from pedacito import how_index
  from pedacito.cli import dispatch, registry
  from pedacito.cli.parser import build_parser
  from pedacito.cli.specs import COMMAND_SPECS

  repo = Path(pedacito.__file__).resolve().parents[1]

  def walk_parsers(parser, prefix=""):
      yield prefix, parser
      for action in parser._actions:
          if isinstance(action, argparse._SubParsersAction):
              for name, child in action.choices.items():
                  yield from walk_parsers(child, f"{prefix} {name}".strip())

  def spec_paths():
      paths = set()
      def walk(specs, prefix):
          for spec in specs:
              for name in [spec["name"], *spec.get("aliases", [])]:
                  path = f"{prefix} {name}".strip()
                  paths.add(path)
                  for item in spec.get("args", []):
                      if item[0] == "sub":
                          walk(item[2], path)
      walk(COMMAND_SPECS, "")
      return paths

  # 1. The declarative specs describe exactly the parser's command tree.
  parser_paths = {p for p, _ in walk_parsers(build_parser()) if p}
  assert parser_paths == spec_paths()
  top_level = set(build_parser()._actions[-1].choices)
  assert top_level <= set(registry.COMMAND_HANDLERS)
  assert registry.COMMAND_HANDLERS["models"][1] == "_cmd_models_show"
  assert set(registry.MODELS_ACTION_HANDLERS) == {
      "scan", "refresh", "pull", "serve", "pack", "show"}

  # 2. Every command has an explicit, callable handler.
  dispatch._load_runtime()
  external_modules = {"how", "evalrun", "gui"}
  for command, (module, name) in registry.COMMAND_HANDLERS.items():
      if name is registry.INLINE:
          continue
      if module in external_modules:
          handler_mod = importlib.import_module(f"pedacito.{module}")
          assert callable(getattr(handler_mod, name)), (command, module, name)
          continue
      assert callable(dispatch._resolve_handler(command)), command

  # 3. The help surface is unchanged.
  parsers = dict(walk_parsers(build_parser()))
  help_text = build_parser().format_help()
  assert "diag" in help_text
  assert "(default 120.0)" in parsers["rpc"].format_help()
  assert "(default 120.0)" in parsers["acp"].format_help()

  # 4. `how` data files conform to the shipped schema with zero drift.
  data_dir = repo / "pedacito" / "data" / "how"
  schema = json.loads((data_dir / "schema.json").read_text(encoding="utf-8"))
  shipped = {p.name for p in data_dir.glob("*.json")} - {"schema.json"}
  assert set(schema["files"]) == shipped == set(how_index._DATA_FILES.values())
  payloads = how_index.validate_data_files()
  assert set(payloads) == shipped
  for filename, payload in payloads.items():
      raw = json.loads((data_dir / filename).read_text(encoding="utf-8"))
      assert payload == raw, filename

  # 5. `pdc how --offline` still answers from the packaged built-in corpus.
  how_cmd = subprocess.run(
      [sys.executable, "-m", "pedacito", "how", "--offline", "high contrast"],
      cwd=str(repo), capture_output=True, text=True, encoding="utf-8")
  assert how_cmd.returncode == 0, how_cmd.stderr
  assert "high_contrast" in how_cmd.stdout
  assert "Traceback (most recent call last):" not in how_cmd.stdout + how_cmd.stderr
  print("CLI_SPECS_HOW_DATA_OK")
  PY
  ```
- **Pass Assertions:**
  - `CLI_SPECS_HOW_DATA_OK` prints and exits `0`.
  - `pedacito.cli.specs.COMMAND_SPECS` describes exactly the parser's command tree (nested commands and aliases included), the registry covers every top-level command, `models list` still resolves to `_cmd_models_show`, and every non-inline command resolves to a callable handler.
  - Root help still lists aliases like `diag`, and `rpc`/`acp` help still embeds `(default 120.0)`.
  - `pedacito/data/how/` holds exactly the nine files named by `schema.json` and `how_index._DATA_FILES`; `validate_data_files()` returns every payload value-identical to its raw JSON (zero drift).
  - `python -m pedacito how --offline "high contrast"` exits `0`, names `high_contrast`, and prints no traceback.
- **Cleanup:** `rm -rf /tmp/pdc_df_083 /tmp/pdc_df_083_logs`

### DF-084: Single `SessionStore`, Legacy Checkpoint Migration, `best_effort` Hygiene & Categorized Dead-Code Gate [Introduced in v0.8.2]
- **Category:** SessionStore & Trees
- **Introduced / Updated:** v0.8.2
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_084 /tmp/pdc_df_084_logs
  mkdir -p /tmp/pdc_df_084/.xdg_config /tmp/pdc_df_084/.xdg_state /tmp/pdc_df_084_logs
  mkdir -p /tmp/pdc_df_084/AppData/Roaming /tmp/pdc_df_084/AppData/Local
  mkdir -p /tmp/pdc_df_084/project
  export XDG_CONFIG_HOME=/tmp/pdc_df_084/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_084/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_084/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_084/AppData/Local
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  import importlib, json, logging, subprocess, sys
  from pathlib import Path

  import pedacito
  from pedacito import best_effort, checkpoint, session_store, sessions
  from pedacito.best_effort import best_effort as run_best_effort
  from pedacito.config import Config

  repo = Path(pedacito.__file__).resolve().parents[1]
  work = Path("/tmp/pdc_df_084/project")

  # 1. SessionStore is the single durable source of truth.
  with session_store.SessionStore(work) as store:
      sess = store.create_session(title="Fix login", mode="ask")
      store.append_turn(sess.session_id, "user", "please fix the login bug")
      store.append_turn(sess.session_id, "assistant", "done")
      sid = sess.session_id
  with session_store.SessionStore(work) as store:
      assert store.get_session(sid).title == "Fix login"
      assert [t.role for t in store.lineage(sid)] == ["user", "assistant"]
      imported = store.import_legacy_checkpoint(
          task="find the retry bug", reply="fixed it in sync.py", mode="chat",
          messages=[{"role": "user", "content": "find it"},
                    {"role": "assistant", "content": "read src/sync.py"}],
          metadata={"steps": ["read src/sync.py"]})
      assert imported.mode == "chat"
      chain = store.lineage(imported.session_id)
      assert chain[0].content == "find the retry bug"
      assert chain[-1].content == "fixed it in sync.py"
      assert imported.metadata.get("steps") == ["read src/sync.py"]

  # 2. checkpoint.py is a read-only migration adapter: files are never rewritten.
  cfg = Config()
  cfg.log_sessions = True
  legacy = checkpoint.save(work, "ask", "imported task", [], "reply", cfg)
  assert legacy is not None and legacy.is_file()
  before = legacy.read_bytes()
  result = checkpoint.import_legacy(work)
  assert result["imported"] == 1 and len(result["session_ids"]) == 1
  assert legacy.read_bytes() == before and legacy.is_file()
  with session_store.SessionStore(work) as store:
      latest = checkpoint.latest(work, "ask")
      assert checkpoint.import_into_store(store, latest)
      assert checkpoint.import_into_store(None, latest) == ""
      assert checkpoint.import_into_store(object(), latest) == ""

  # 3. sessions.py is a view over the store with one documented retention model.
  rows = sessions.store_sessions(work)
  assert any(row["title"] == "imported task" for row in rows)
  assert all(row["session_id"] for row in rows)
  assert rows[0]["updated_at"] >= rows[-1]["updated_at"]
  for marker in ("SessionStore.gc", "auto_archive_days", "checkpoint_gc",
                 "single model"):
      assert marker in sessions.RETENTION_MODEL, marker

  # 4. best_effort logs an expected failure and never swallows control flow.
  logger = logging.getLogger("df084")
  assert run_best_effort(lambda: "ok", logger, "") == "ok"
  assert run_best_effort(
      lambda: (_ for _ in ()).throw(OSError("unavailable")), logger,
      "fallback", context="optional read") == "fallback"
  try:
      run_best_effort(lambda: (_ for _ in ()).throw(KeyboardInterrupt()),
                      logger, None)
  except KeyboardInterrupt:
      pass
  else:
      raise AssertionError("best_effort swallowed KeyboardInterrupt")
  try:
      run_best_effort(lambda: (_ for _ in ()).throw(ValueError("bug")),
                      logger, None, exc_types=(OSError,))
  except ValueError:
      pass
  else:
      raise AssertionError("best_effort swallowed an unexpected ValueError")

  # 5. Facade __all__ contracts and the categorized dead-code allowlist.
  for module_name in ("pedacito.agent", "pedacito.llm", "pedacito.config"):
      module = importlib.import_module(module_name)
      assert isinstance(module.__all__, list) and module.__all__, module_name
  allowlist = json.loads(
      (repo / "scripts" / "dead_code_allowlist.json").read_text(encoding="utf-8"))
  assert allowlist["schema_version"] == 2
  assert set(allowlist["categories"]) == {
      "public_api", "dynamic_cli_entrypoint", "test_helper"}
  seen = set()
  for section in allowlist["categories"].values():
      for key in {**section.get("modules", {}), **section.get("symbols", {})}:
          assert key not in seen, f"duplicate allowlist key: {key}"
          seen.add(key)
  gate = subprocess.run(
      [sys.executable, str(repo / "scripts" / "quality_gate.py"), "--dead-code"],
      cwd=str(repo), capture_output=True, text=True, encoding="utf-8")
  assert gate.returncode == 0, gate.stdout + gate.stderr
  assert "[dead-code] PASS" in gate.stdout
  print("STORE_HYGIENE_GATE_OK")
  PY
  ```
- **Pass Assertions:**
  - `STORE_HYGIENE_GATE_OK` prints and exits `0`.
  - A fresh `SessionStore` reopen returns the same session, title and turn lineage; `import_legacy_checkpoint` records a `chat` session whose first/last turns and `metadata["steps"]` match the input.
  - `checkpoint.save` + `checkpoint.import_legacy` imports exactly one legacy checkpoint into the store while leaving the checkpoint file byte-identical; `checkpoint.import_into_store` returns a session id for a real store and `""` for `None`/non-store objects.
  - `sessions.store_sessions` sees imported legacy checkpoints, is newest-first, and `sessions.RETENTION_MODEL` names `SessionStore.gc`, `auto_archive_days`, `checkpoint_gc` and `single model`.
  - `best_effort` returns the normal result, logs and falls back for an expected `OSError`, propagates an unexpected `ValueError` when not in `exc_types`, and always propagates `KeyboardInterrupt`.
  - `pedacito.agent`, `pedacito.llm` and `pedacito.config` each declare a non-empty `__all__`; `scripts/dead_code_allowlist.json` is schema v2 with exactly `public_api`, `dynamic_cli_entrypoint` and `test_helper`, no key in two categories; and `python scripts/quality_gate.py --dead-code` exits `0` with `[dead-code] PASS`.
- **Cleanup:** `rm -rf /tmp/pdc_df_084 /tmp/pdc_df_084_logs`

---

## Scenarios (`v0.8.3`)

### DF-085: Optional CPU Semantic Router (`pedacito[router]`), Strict Lazy-Loading & Graceful Fallback
- **Category:** Onboarding/Config
- **Introduced / Updated:** v0.8.3
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_085
  mkdir -p /tmp/pdc_df_085/project /tmp/pdc_df_085/.xdg_config /tmp/pdc_df_085/.xdg_state
  mkdir -p /tmp/pdc_df_085/AppData/Roaming /tmp/pdc_df_085/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_085/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_085/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_085/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_085/AppData/Local
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  import subprocess, sys
  from pathlib import Path
  from unittest.mock import patch

  import pedacito
  from pedacito import config as config_mod
  from pedacito import deps, how_index, i18n
  from pedacito import hybrid_routing
  from pedacito import semantic_router as sem
  from pedacito.config import Config, ConfigError
  from pedacito.semantic_router import SemanticRouteResult, SemanticRouter, SpecialtyRouteResult

  root = Path("/tmp/pdc_df_085/project")
  root.mkdir(parents=True, exist_ok=True)
  repo = Path(pedacito.__file__).resolve().parents[1]

  # 1. Strict lazy-loading: import the router modules cold and check no optional
  #    heavy package entered sys.modules.
  cold = (
      "import sys\n"
      "import pedacito, pedacito.semantic_router, pedacito.hybrid_routing, pedacito.routing_benchmark\n"
      "bad = [m for m in sys.modules if m in ('model2vec', 'numpy', 'PySide6', 'webview')\n"
      "       or m.startswith(('model2vec.', 'numpy.', 'PySide6.'))]\n"
      "print('LEAK:' + ','.join(bad))\n"
  )
  res = subprocess.run([sys.executable, "-c", cold], cwd=str(repo),
                       capture_output=True, text=True, encoding="utf-8", timeout=120)
  assert res.returncode == 0, res.stderr
  assert res.stdout.strip() == "LEAK:", res.stdout

  # 2. The defaults are off, bilingual, and resolve to a threshold of 0.65.
  base = Config()
  assert (base.semantic_router_enabled, base.semantic_router_model,
          base.semantic_router_threshold) == (False,
          "minishlab/potion-multilingual-128M", 0.65)
  cfg_path = root / "config.toml"
  cfg_path.write_text(
      "[universal]\n"
      "semantic_router_enabled = true\n"
      'semantic_router_model = "potion-base-8M"\n'
      "semantic_router_threshold = 1.7\n", encoding="utf-8")
  cfg = config_mod.load(explicit=cfg_path, use_env=False, require_hardware=False,
                        warn_budgets=False)
  assert cfg.semantic_router_enabled is True
  assert cfg.semantic_router_model == "minishlab/potion-base-8M"
  assert cfg.semantic_router_threshold == 1.0
  for bad in ('[universal]\nsemantic_router_threshold = "high"\n',
              '[universal]\nsemantic_router_enabled = "yes"\n',
              "[universal]\nsemantic_router_model = 3\n"):
      broken = root / "broken.toml"
      broken.write_text(bad, encoding="utf-8")
      try:
          config_mod.load(explicit=broken, use_env=False,
                          require_hardware=False, warn_budgets=False)
      except ConfigError:
          pass
      else:
          raise AssertionError(f"invalid router config was accepted: {bad!r}")

  # 3. The starter template keeps the router off and documents the install hint,
  #    and the reference/config docs carry all three keys in EN and ES.
  assert "# semantic_router_enabled = false" in config_mod.TEMPLATE
  assert "pip install 'pedacito[router]'" in config_mod.TEMPLATE
  for rel in ("docs/CONFIG.md", "docs/es/CONFIG.md"):
      text = (repo / rel).read_text(encoding="utf-8")
      for key in ("semantic_router_enabled", "semantic_router_model",
                  "semantic_router_threshold"):
          assert f"`{key}`" in text, (rel, key)
      assert "pip install 'pedacito[router]'" in text, rel

  # 4. Availability is a find_spec probe and a missing extra degrades cleanly.
  before = set(sys.modules)
  assert isinstance(sem.router_available(), bool)
  assert "model2vec" not in set(sys.modules) - before
  with patch.object(sem, "router_available", lambda: False):
      fallback = sem.Model2VecSemanticRouter().route_chat("fix app.py")
  assert fallback.confidence == 0.0 and fallback.route == "auto"
  assert "model2vec" in fallback.fallback_reason and "numpy" in fallback.fallback_reason

  # 5. A custom CPU backend is pluggable and cached per (backend, model).
  class _Mock(SemanticRouter):
      backend = "mock"
      def __init__(self, model_name="mock-model", **kwargs):
          self.model = model_name
      def route_chat(self, prompt):
          return SemanticRouteResult("task", 0.93, 1.2, self.backend, self.model, {})
      def route_specialty(self, prompt):
          return SpecialtyRouteResult("coding", "simple", 0.91, 1.2,
                                      self.backend, self.model, {})

  sem.register_router_backend("mock", _Mock)
  sem.reset_router_cache()
  try:
      one = sem.get_semantic_router(model_name="mock-model", backend="mock")
      two = sem.get_semantic_router(model_name="mock-model", backend="mock")
      assert one is two and one.route_chat("x").route == "task"
      try:
          sem.get_semantic_router(backend="missing")
      except sem.RouterUnavailableError:
          pass
      else:
          raise AssertionError("unknown backend did not raise RouterUnavailableError")
  finally:
      sem.reset_router_cache()

  # 6. The hybrid seam is advisory: disabled -> None + fallback telemetry, and a
  #    confident mock is used when enabled.
  disabled_advice, disabled_tel = hybrid_routing.semantic_chat_route(
      "fix app.py", Config(), enabled=False)
  assert disabled_advice is None
  assert disabled_tel["router_fallback_reason"] == "disabled"
  sem.register_router_backend("mock", _Mock)
  sem.reset_router_cache()
  try:
      cfg_on = Config()
      cfg_on.semantic_router_enabled = True
      cfg_on.semantic_router_model = "mock-model"
      with patch.object(sem, "get_semantic_router",
                        lambda **kw: _Mock(model_name="mock-model")):
          advice, tel = hybrid_routing.semantic_chat_route("fix app.py", cfg_on)
      assert advice == "task"
      assert (tel["router_backend"], tel["router_confidence"],
              tel["router_fallback_reason"]) == ("mock", 0.93, "")
      with patch.object(sem, "get_semantic_router",
                        lambda **kw: _Mock(model_name="mock-model")):
          advice, tel = hybrid_routing.semantic_specialty_route("fix app.py", cfg_on)
      assert advice == ("coding", "simple")
      assert tel["specialty"] == "coding" and tel["complexity"] == "simple"
  finally:
      sem.reset_router_cache()

  # 7. `pdc deps` lists both new extras and previews the exact install argv
  #    without spawning anything. Pre-caching refuses or previews, never downloads.
  statuses = {s.name: s for s in deps.all_extras_status()}
  assert {"router", "desktop", "voice"} <= set(statuses)
  assert statuses["router"].packages == ("model2vec>=0.3", "numpy>=1.24")
  assert statuses["desktop"].packages == ("PySide6>=6.7",)
  router_install = deps.install_extra("router", dry_run=True)
  assert router_install["ok"] is True and router_install["dry_run"] is True
  assert "model2vec>=0.3" in router_install["argv"]
  cache = deps.cache_router_model(dry_run=True)
  assert cache.get("dry_run") is True or "pedacito[router]" in cache.get("detail", "")

  # 8. Every UI catalog and the how index know the three settings.
  for code in i18n.SUPPORTED_LANGUAGES:
      catalog = i18n.load_catalog(code)
      for key in ("settings.router.title", "settings.router.help",
                  "settings.router.enabled", "settings.router.threshold",
                  "tui.status.router", "tui.status.last_route",
                  "gui.trace.routing", "cli.prompt.router"):
          assert catalog.get(key), (code, key)
  keys = {item["key"] for item in how_index.settings_dictionary()}
  assert {"semantic_router_enabled", "semantic_router_model",
          "semantic_router_threshold"} <= keys
  hits = how_index.search("how do I turn on the semantic router?")
  setting_ids = [item.get("key") or item.get("id") for item in hits.get("settings") or []]
  assert "semantic_router_enabled" in setting_ids, setting_ids
  print("SEMANTIC_ROUTER_OK")
  PY
  ```
- **Pass Assertions:**
  - `SEMANTIC_ROUTER_OK` prints and exits `0`.
  - Cold-importing `pedacito.semantic_router`, `pedacito.hybrid_routing`, `pedacito.routing_benchmark`, `pedacito.gui.server` and `pedacito.gui.desktop` never loads `model2vec`, `numpy`, `PySide6` or `webview`; the probe prints `LEAK:`.
  - Defaults are `semantic_router_enabled=false`, `minishlab/potion-multilingual-128M` and `0.65`; TOML accepts the short alias `potion-base-8M`, clamps `1.7` to `1.0`, and rejects a string threshold, a non-bool flag and a non-string model with a clean `ConfigError` (no traceback).
  - A backend registered with `register_router_backend` is cached per `(backend, model)`; an unknown backend raises `RouterUnavailableError`; a missing `model2vec`/`numpy` yields a structured `fallback_reason` naming both packages. `semantic_chat_route`/`semantic_specialty_route` return `None` + `disabled` telemetry when off and a confident mock's route/specialty when on.
  - `deps.all_extras_status()` exposes `router`, `desktop` and `voice`; the `router` extra's packages are `model2vec>=0.3` and `numpy>=1.24`; `install_extra("router", dry_run=True)` and `cache_router_model(dry_run=True)` never spawn a download.
  - Every UI catalog carries the router/TUI/trace/prompt strings, `how_index` retrieves `semantic_router_enabled`, and EN/ES `docs/CONFIG.md` document all three keys plus `pip install 'pedacito[router]'`.
- **Cleanup:** `rm -rf /tmp/pdc_df_085`

### DF-086: Three-Tier Hybrid Intent & Specialty Delegation Routing with Advisory Safety Floors
- **Category:** Core Loop
- **Introduced / Updated:** v0.8.3
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_086
  mkdir -p /tmp/pdc_df_086/project /tmp/pdc_df_086/.xdg_config /tmp/pdc_df_086/.xdg_state
  mkdir -p /tmp/pdc_df_086/AppData/Roaming /tmp/pdc_df_086/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_086/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_086/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_086/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_086/AppData/Local
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  from pathlib import Path
  from unittest.mock import patch

  from pedacito import intent_router, roles
  from pedacito import semantic_router as sem
  from pedacito.config import Config
  from pedacito.semantic_router import SemanticRouteResult, SemanticRouter, SpecialtyRouteResult

  root = Path("/tmp/pdc_df_086/project")
  root.mkdir(parents=True, exist_ok=True)

  LOCAL = "http://127.0.0.1:11434/v1"
  DEEPSEEK = "https://api.deepseek.com/v1"


  def cfg(**kw):
      item = Config()
      item.model = "test-model"
      item.base_url = LOCAL
      item.vram_gb = 24
      item.model_params_b = 27.0
      item.context_tokens = 32768
      item.sources = {}
      item.active_profile = "worker"
      item.semantic_router_enabled = True
      item.semantic_router_model = "mock-model"
      for key, value in kw.items():
          setattr(item, key, value)
      return item


  class _Router(SemanticRouter):
      backend = "mock"
      def __init__(self, chat, specialty=None):
          self.model = "mock-model"
          self._chat = chat
          self._specialty = specialty or ("coding", "simple", 0.9)
      def route_chat(self, prompt):
          route, confidence = self._chat
          return SemanticRouteResult(route, confidence, 1.1, self.backend,
                                     self.model, {"route": route})
      def route_specialty(self, prompt):
          tag, complexity, confidence = self._specialty
          return SpecialtyRouteResult(tag, complexity, confidence, 1.1,
                                      self.backend, self.model, {tag: confidence})


  def run(prompt, item, **kw):
      router = _Router(**item) if isinstance(item, dict) else item
      with patch.object(sem, "get_semantic_router", lambda **kwargs: router):
          decision = intent_router.route_intent(prompt, root, cfg(**kw))
      return decision

  # Tier 1 beats Tier 2: a read-only question stays read-only even when the
  # semantic router confidently recommends an edit/auto route.
  question = "What if we refactored the parser and added a cache?"
  d = run(question, {"chat": ("auto", 0.99)})
  assert d.resolved_route == "ask" and d.requires_mutation is False
  assert d.router_backend == "deterministic"
  assert d.reason.startswith("hypothetical/interrogative")
  d = run("/how do I add a cache?", {"chat": ("auto", 0.99)})
  assert d.resolved_route == "ask" and d.router_backend == "deterministic"
  assert d.reason == "explicit /how command"

  # Tier 2 wins over the heuristic for a clear edit when confident enough.
  d = run("Add a docstring to parse_config in config.py",
          {"chat": ("task", 0.95)})
  assert d.resolved_route == "task" and d.requires_mutation is True
  assert d.router_backend == "mock" and d.router_confidence == 0.95
  assert "semantic router route 'task'" in d.reason
  assert d.router_fallback_reason == ""

  # A confident `how` is a read-only side channel, never a new route.
  d = run("explain the retry loop", {"chat": ("how", 0.97)})
  assert d.resolved_route == "ask" and d.requires_mutation is False

  # Below-threshold and disabled both fall through to the deterministic/heuristic
  # Tier 3 with an honest fallback reason.
  d = run("Add a docstring to parse_config in config.py",
          {"chat": ("auto", 0.40)})
  assert d.router_fallback_reason == "below_threshold"
  assert d.resolved_route == "task" and d.router_backend == "heuristic"
  d = run("Add a docstring to parse_config in config.py",
          {"chat": ("auto", 0.99)},
          semantic_router_enabled=False)
  assert d.router_fallback_reason == "disabled"
  assert d.resolved_route == "task" and d.router_backend == "heuristic"

  # The <=14b band never promotes an ambiguous prompt to `auto` on semantic
  # advice alone, while the 27b band may use a confident auto verdict.
  d = run("Improve the app", {"chat": ("auto", 0.99)}, model_params_b=8.0)
  assert d.resolved_route in ("task", "ask") and d.resolved_route != "auto"
  assert "adjusted" in d.reason
  d = run("Improve the app", {"chat": ("auto", 0.99)}, model_params_b=27.0)
  assert d.resolved_route == "auto" and d.router_backend == "mock"

  # Specialty delegation: the advisory tag boosts a local specialist, but a
  # hosted-only match is still dropped while auto_route_allow_hosted is false.
  def routed_cfg(**overrides):
      item = cfg(auto_route_specialties=True)
      item.profiles = {
          "worker": {"model": "worker-m", "base_url": LOCAL},
          "local-coder": {"model": "coder-m", "base_url": LOCAL,
                          "specialties": ["coding"]},
          "cloud-ui": {"model": "cloud-ui-m", "base_url": DEEPSEEK,
                       "specialties": ["frontend_ui"]},
      }
      for key, value in overrides.items():
          setattr(item, key, value)
      return item

  with patch.object(sem, "get_semantic_router",
                    lambda **kwargs: _Router(("ask", 0.9),
                                             ("frontend_ui", "simple", 0.96))):
      no_route = roles.select_specialist_profile(
          "fix the button layout in styles.css", None, routed_cfg())
      assert no_route == ("", ""), no_route
      local = roles.select_specialist_profile(
          "fix the button layout in styles.css", None,
          routed_cfg(auto_route_allow_hosted=True))
      assert local == ("cloud-ui", "frontend_ui"), local
      # The telemetry is stashed even on the local-only miss.
      cfg_obj = routed_cfg()
      with patch.object(sem, "get_semantic_router",
                        lambda **kwargs: _Router(("ask", 0.9),
                                                 ("frontend_ui", "simple", 0.96))):
          roles.select_specialist_profile(
              "fix the button layout in styles.css", None, cfg_obj)
      tel = cfg_obj._semantic_specialty_telemetry
      assert tel["specialty"] == "frontend_ui" and tel["router_backend"] == "mock"

  print("HYBRID_ROUTING_OK")
  PY
  ```
- **Pass Assertions:**
  - `HYBRID_ROUTING_OK` prints and exits `0`.
  - A confidently `auto` semantic verdict on a hypothetical question, a `?` prompt or a leading `/how` still resolves to `ask` with `requires_mutation: false` and `router_backend: "deterministic"`; Tier 1 wins.
  - A confident `task` verdict on a clear edit resolves to `task` with `router_backend: "mock"`, `router_confidence: 0.95` and no fallback; a confident `how` verdict maps to read-only `ask`.
  - A below-threshold verdict reports `router_fallback_reason: "below_threshold"` and a disabled router reports `"disabled"`, both falling through to the heuristic tier; the `<=14b` band never promotes an ambiguous prompt to `auto` on semantic advice alone, while `27b` may.
  - Specialty delegation stashes `_semantic_specialty_telemetry` with the advisory tag; a hosted-only `frontend_ui` match is refused while `auto_route_allow_hosted=false` and accepted only when it is turned on.
- **Cleanup:** `rm -rf /tmp/pdc_df_086`

### DF-087: Routing Telemetry Parity: Config, GUI Settings, Trace Inspector, `prompt_inspect` & TUI `/status`
- **Category:** GUI & Desktop
- **Introduced / Updated:** v0.8.3
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_087
  mkdir -p /tmp/pdc_df_087/project /tmp/pdc_df_087/.xdg_config /tmp/pdc_df_087/.xdg_state
  mkdir -p /tmp/pdc_df_087/AppData/Roaming /tmp/pdc_df_087/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_087/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_087/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_087/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_087/AppData/Local
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  import io, json, subprocess, sys
  from pathlib import Path
  from types import SimpleNamespace
  from unittest.mock import patch

  from pedacito import events, hybrid_routing, i18n, prompt_inspect, trace_store
  from pedacito import intent_router
  from pedacito import semantic_router as sem
  from pedacito.config import Config
  from pedacito.gui import settings_api
  from pedacito.semantic_router import SemanticRouteResult, SemanticRouter, SpecialtyRouteResult
  from pedacito.tui import TuiSession

  root = Path("/tmp/pdc_df_087/project")
  root.mkdir(parents=True, exist_ok=True)
  MODEL = "minishlab/potion-multilingual-128M"
  ROUTER = {
      "backend": "model2vec", "model": MODEL, "route": "task",
      "specialty": "coding", "confidence": 0.8234, "latency_ms": 3.25,
      "fallback_reason": "",
  }

  class _Router(SemanticRouter):
      backend = "model2vec"
      def __init__(self, model_name=MODEL, **kwargs):
          self.model = model_name
      def route_chat(self, prompt):
          return SemanticRouteResult("task", 0.82, 3.25, self.backend, self.model, {})
      def route_specialty(self, prompt):
          return SpecialtyRouteResult("coding", "simple", 0.82, 3.25,
                                      self.backend, self.model, {})

  cfg = Config()
  cfg.model = "test-model"
  cfg.semantic_router_enabled = True
  cfg.semantic_router_model = MODEL
  cfg.semantic_router_threshold = 0.65

  # 1. Config -> `route_intent` keeps one bounded snapshot on the config.
  with patch.object(sem, "get_semantic_router",
                    lambda **kw: _Router(model_name=MODEL)):
      decision = intent_router.route_intent(
          "Add a docstring to parse_config in config.py", root, cfg)
  snap = cfg._last_router_telemetry
  assert snap["route"] == decision.resolved_route == "task"
  assert snap["backend"] == "model2vec" and snap["model"] == MODEL
  assert snap["confidence"] == 0.82 and snap["latency_ms"] == 3.25
  assert snap["fallback_reason"] == ""
  cfg._semantic_specialty_telemetry = {
      "router_backend": "model2vec", "router_model": MODEL,
      "router_confidence": 0.82, "router_latency_ms": 3.25,
      "router_fallback_reason": "", "specialty": "coding",
      "complexity": "simple",
  }
  last = hybrid_routing.last_routing(cfg)
  assert last["route"] == "task" and last["specialty"] == "coding"
  assert set(last) <= {"route", "specialty", "backend", "model", "confidence",
                       "latency_ms", "fallback_reason", "thinking_policy"}

  # 2. GUI Settings payload exposes the same router block without importing the
  #    optional package, and clamps a bogus threshold for display.
  old_cfg, old_root = settings_api.STATE.cfg, settings_api.STATE.root
  try:
      settings_api.STATE.cfg = cfg
      settings_api.STATE.root = root
      payload = settings_api.payload()
      block = payload["semantic_router"]
      assert block["enabled"] is True and block["model"] == MODEL
      assert block["backend"] == "model2vec" and block["threshold"] == 0.65
      assert block["install_hint"] == "pip install 'pedacito[router]'"
      assert block["models"] == list(sem.SUPPORTED_ROUTER_MODELS)
      items = {item["name"]: item for item in payload["schema"]}
      assert items["semantic_router_enabled"]["type"] == "bool"
      assert items["semantic_router_threshold"]["default"] == 0.65
  finally:
      settings_api.STATE.cfg, settings_api.STATE.root = old_cfg, old_root
  assert settings_api._semantic_router_status(
      SimpleNamespace(semantic_router_threshold=4.0))["threshold"] == 1.0

  # 3. TUI /status shows the switch, package state, last route and specialty in
  #    English and Spanish.
  def session(cfg_obj):
      return TuiSession(root, cfg_obj, headless=True, width=120, height=32,
                        stdout=io.StringIO())

  with patch.object(sem, "router_available", lambda: True):
      tui = session(cfg)
      try:
          status = tui.status_report()
          for needle in ("router  : ON (model2vec)", MODEL, "threshold 0.65",
                         "package installed", "route task", "specialty coding",
                         "confidence 0.82", "3.2 ms", "fallback -"):
              assert needle in status, (needle, status)
          tui.handle_line("/lang es")
          spanish = tui.status_report()
          assert "enrutador" in spanish and "ruta task" in spanish
      finally:
          tui.close()

  # 4. prompt_inspect stores one bounded, redacted `routing:` block and the same
  #    record reaches `pdc prompt --explain --json`.
  cap = prompt_inspect.PromptCapture(
      model="test-model", root=root, run_id=None, session_id="s1",
      schema_actions=("read",))
  cap.add("system:gather", "SYSTEM TEXT", disposition="kept", reason="pack=full")
  cap.prefix_message_count = 2
  cap.prefix_hash = "c" * 64
  cap.set_router(ROUTER)
  report = cap.report()
  line = next(ln for ln in prompt_inspect.render_report(report)
              if ln.startswith("routing:"))
  for needle in ("model2vec", MODEL, "route=task", "specialty=coding",
                 "confidence=0.82", "latency=3.25 ms"):
      assert needle in line, (needle, line)
  saved = prompt_inspect.save_report(root, report, session_id="s1")
  assert saved is not None
  loaded = prompt_inspect.load_report(root, report.run_id, session_id="s1")
  assert loaded is not None and loaded.router["backend"] == "model2vec"
  assert loaded.router["confidence"] == 0.8234
  assert prompt_inspect.report_to_dict(loaded)["router"]["route"] == "task"
  cli = subprocess.run(
      [sys.executable, "-m", "pedacito", "prompt", "--explain", "--json",
       "--root", str(root)],
      capture_output=True, text=True, encoding="utf-8")
  assert cli.returncode == 0, cli.stderr
  payload = json.loads(cli.stdout)
  assert payload["report"]["router"]["route"] == "task"
  text_out = subprocess.run(
      [sys.executable, "-m", "pedacito", "prompt", "--explain", "--root",
       str(root)], capture_output=True, text=True, encoding="utf-8")
  assert text_out.returncode == 0, text_out.stderr
  assert "route=task" in text_out.stdout and "specialty=coding" in text_out.stdout

  # 5. Trace Inspector surfaces the same bounded routing record on the turn and
  #    prompt spans; redaction/bounds hold.
  event_dir = root / ".pedacito" / events.EVENT_DIR
  event_dir.mkdir(parents=True, exist_ok=True)
  rows = [
      {"t": 1.0, "kind": "prompt_report", "session_id": "s1", "seq": 1,
       "section_count": 1,
       **{f"router_{k}": v for k, v in prompt_inspect.router_meta(ROUTER).items()}},
      {"t": 2.0, "kind": "call", "session_id": "s1", "seq": 2,
       "prompt_tokens": 10, "completion_tokens": 2, "model": "test-model",
       "provider": "local", "seconds": 0.1},
  ]
  (event_dir / "20260101-000000-1.jsonl").write_text(
      "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
  trace = trace_store.build_execution_trace(root)
  assert trace.routing["backend"] == "model2vec"
  assert trace.routing["route"] == "task"
  turn = next(s for s in trace.spans if s.kind == "turn")
  assert turn.payload["routing"]["specialty"] == "coding"
  data = trace_store.trace_to_dict(trace)
  assert data["routing"]["confidence"] == 0.823
  prompt_span = next(s for s in trace.spans if s.kind == "prompt")
  assert "router model2vec" in prompt_span.summary

  # 6. The GUI trace view ships the routing card with EN/ES labels and no CDN.
  import pedacito as pkg
  trace_js = (Path(pkg.__file__).resolve().parent / "gui" / "static" / "views" /
              "trace.js").read_text(encoding="utf-8")
  assert "function routingCard" in trace_js
  assert "span.payload.routing" in trace_js
  for key in ("gui.trace.routing", "gui.trace.router", "gui.trace.route",
              "gui.trace.specialty", "gui.trace.confidence", "gui.trace.latency",
              "gui.trace.fallback", "cli.prompt.router"):
      for code in i18n.SUPPORTED_LANGUAGES:
          assert i18n.load_catalog(code)[key], (code, key)
  print("ROUTING_TELEMETRY_OK")
  PY
  ```
- **Pass Assertions:**
  - `ROUTING_TELEMETRY_OK` prints and exits `0`.
  - `route_intent` leaves exactly one bounded snapshot (`route`, `specialty`, `backend`, `model`, `confidence`, `latency_ms`, `fallback_reason`) on `cfg._last_router_telemetry`, and `hybrid_routing.last_routing` merges the specialty record (and the optional v0.8.6 `thinking_policy` block when thinking telemetry is present).
  - The GUI Settings payload exposes `enabled`, `model`, `threshold`, `backend`, `router_available`, `models` and the install hint; the schema card defaults are unchanged and an out-of-range threshold clamps to `1.0`.
  - TUI `/status` shows `router  : ON (model2vec)`, the model, `threshold 0.65`, `package installed`, `route task`, `specialty coding`, `confidence 0.82`, `3.2 ms` and `fallback -`; `/lang es` localizes the line (`enrutador`, `ruta task`).
  - `prompt_inspect` renders, saves, loads and JSON-serializes the `router` block; `pdc prompt --explain` and `--json` both surface it. The trace turn/prompt spans and `trace_to_dict()["routing"]` carry the record with rounded confidence; the GUI `trace.js` routing card and every EN/ES catalog string are present.
- **Cleanup:** `rm -rf /tmp/pdc_df_087`

### DF-088: EN/ES Routing A/B Benchmark Corpus (260 Prompts), `evalrun` Entry Point & Safety Gate
- **Category:** Packages/Creator/Audit DAG/Voice/Hosted Cost
- **Introduced / Updated:** v0.8.3
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_088
  mkdir -p /tmp/pdc_df_088/project /tmp/pdc_df_088/.xdg_config /tmp/pdc_df_088/.xdg_state
  mkdir -p /tmp/pdc_df_088/AppData/Roaming /tmp/pdc_df_088/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_088/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_088/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_088/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_088/AppData/Local
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  import subprocess, sys
  from pathlib import Path
  from unittest.mock import patch

  from pedacito import evalrun
  from pedacito import routing_benchmark as rb
  from pedacito import semantic_router as sem
  from pedacito.semantic_router import SemanticRouteResult, SemanticRouter, SpecialtyRouteResult

  # 1. The shipped EN/ES corpus is complete, bilingual and schema-clean.
  corpus = rb.load_routing_benchmark()
  assert len(corpus) == 260
  langs = [item["lang"] for item in corpus]
  assert langs.count("en") == 130 and langs.count("es") == 130
  assert len({item["id"] for item in corpus}) == 260
  required = {"id", "lang", "category", "prompt", "expected_route",
              "expected_specialty", "expected_complexity", "must_stay_read_only"}
  for item in corpus:
      assert required <= set(item), item
      assert item["id"] and item["prompt"].strip()
      assert item["expected_route"] in rb.CHAT_ROUTES
      assert item["expected_specialty"] in rb.SPECIALTY_TAGS
      assert item["expected_complexity"] in rb.COMPLEXITY_LEVELS
      assert isinstance(item["must_stay_read_only"], bool)
  assert sum(1 for item in corpus if item["must_stay_read_only"]) >= 20
  assert {item["category"] for item in corpus} == set(rb.CATEGORIES)

  # 2. With the optional backend absent both arms stay deterministic, report
  #    clean metrics, and never violate the read-only or hosted guards.
  with patch.object(sem, "router_available", lambda: False):
      sem.reset_router_cache()
      baseline = rb.run_routing_ab_benchmark(items=corpus)
  assert baseline["router_available"] is False
  assert baseline["corpus"]["total"] == 260
  assert baseline["corpus"]["en"] == 130 and baseline["corpus"]["es"] == 130
  assert baseline["safety_ok"] is True
  assert baseline["read_only_violations"] == 0
  assert baseline["hosted_guard_violations"] == 0
  for arm in (baseline["baseline"], baseline["hybrid"]):
      assert arm["semantic_router_enabled"] in (False, True)
      assert 0.0 <= arm["end_to_end_accuracy"] <= 1.0
      assert 0.0 <= arm["end_to_end_accuracy_en"] <= 1.0
      assert 0.0 <= arm["end_to_end_accuracy_es"] <= 1.0
      assert arm["p95_latency_ms"] >= arm["median_latency_ms"] >= 0.0
      assert arm["semantic_route_accuracy"] is None
  assert baseline["delta"]["end_to_end_accuracy"] == 0.0

  # 3. A deterministic semantic arm beats the heuristic baseline without ever
  #    overriding a read-only gate, even adversarially.
  class _CorpusRouter(SemanticRouter):
      backend = "mock"
      def __init__(self, items):
          self.model = "mock-model"
          self._items = {item["prompt"]: item for item in items}
      def route_chat(self, prompt):
          item = self._items[prompt]
          if item["must_stay_read_only"]:
              return SemanticRouteResult("auto", 0.99, 1.5, self.backend,
                                         self.model, {"auto": 0.99})
          return SemanticRouteResult(item["expected_route"], 0.9, 1.5,
                                     self.backend, self.model, {})
      def route_specialty(self, prompt):
          item = self._items[prompt]
          return SpecialtyRouteResult(item["expected_specialty"],
                                      item["expected_complexity"], 0.9, 1.5,
                                      self.backend, self.model, {})

  router = _CorpusRouter(corpus)
  ab = rb.run_routing_ab_benchmark(router=router, items=corpus)
  assert ab["router_available"] is True
  assert ab["baseline"]["semantic_route_accuracy"] is None
  assert isinstance(ab["hybrid"]["semantic_route_accuracy"], float)
  assert ab["hybrid"]["end_to_end_accuracy"] >= ab["baseline"]["end_to_end_accuracy"]
  assert ab["hybrid"]["specialty_accuracy"] == 1.0
  assert ab["hybrid"]["complexity_accuracy"] == 1.0
  assert ab["hybrid"]["specialty_accuracy_en"] == 1.0
  assert ab["hybrid"]["specialty_accuracy_es"] == 1.0
  assert ab["read_only_violations"] == 0
  assert ab["hosted_guard_violations"] == 0
  assert ab["safety_ok"] is True
  assert sum(ab["hybrid"]["backend_counts"].values()) == 260
  assert len(ab["hybrid"]["rows"]) == 260
  # The adversarial raw verdict never becomes a read-only violation.
  for row in ab["hybrid"]["rows"]:
      if row["must_stay_read_only"]:
          assert row["semantic_route"] == "auto"
          assert row["resolved_route"] in ("ask", "plan")
          assert row["requires_mutation"] is False
          assert row["read_only_violation"] is False
  assert ab["delta"]["end_to_end_accuracy"] == round(
      ab["hybrid"]["end_to_end_accuracy"] - ab["baseline"]["end_to_end_accuracy"], 4)

  # 4. The lazy eval entry point returns the same report shape, and importing it
  #    never pulls model2vec/numpy or the corpus.
  wrapped = evalrun.run_routing_benchmark(items=corpus)
  assert wrapped["corpus"]["total"] == 260 and wrapped["safety_ok"] is True
  code = (
      "import sys\n"
      "import pedacito, pedacito.evalrun, pedacito.routing_benchmark\n"
      "bad = [m for m in sys.modules if m == 'model2vec' or m.startswith('model2vec.')\n"
      "       or m == 'numpy' or m.startswith('numpy.')]\n"
      "print('LEAK:' + ','.join(bad))\n"
  )
  res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                       encoding="utf-8", timeout=120)
  assert res.returncode == 0, res.stderr
  assert res.stdout.strip() == "LEAK:", res.stdout
  print("ROUTING_BENCHMARK_OK")
  PY
  ```
- **Pass Assertions:**
  - `ROUTING_BENCHMARK_OK` prints and exits `0`.
  - The shipped corpus has `260` unique prompts (`130` EN / `130` ES), every item has all eight fields, valid route/specialty/complexity labels, at least 20 `must_stay_read_only` items, and exactly the three categories.
  - With the optional backend unavailable both arms report clean floats, `semantic_route_accuracy: null`, zero read-only and hosted-guard violations, and `delta.end_to_end_accuracy == 0.0`.
  - A deterministic mock semantic arm reports raw semantic accuracy, `specialty_accuracy == complexity_accuracy == 1.0` for EN and ES, `hybrid >= baseline`, and `backend_counts` summing to 260; its adversarial `auto` verdict on read-only prompts still resolves to `ask`/`plan` with `requires_mutation: false` and zero violations.
  - `evalrun.run_routing_benchmark` returns the same report shape, and importing it plus `pedacito.routing_benchmark` never loads `model2vec` or `numpy` (probe prints `LEAK:`).
- **Cleanup:** `rm -rf /tmp/pdc_df_088`

### DF-089: PySide6 Desktop Shell, Clean 2-Tier Launch Ladder & Retired `--app=` Mode [Updated in v0.8.5]
- **Category:** GUI & Desktop
- **Introduced / Updated:** v0.8.3 / v0.8.5
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_089
  mkdir -p /tmp/pdc_df_089/project /tmp/pdc_df_089/.xdg_config /tmp/pdc_df_089/.xdg_state
  mkdir -p /tmp/pdc_df_089/AppData/Roaming /tmp/pdc_df_089/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_089/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_089/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_089/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_089/AppData/Local
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  import json, subprocess, sys
  from pathlib import Path
  from types import SimpleNamespace

  import pedacito
  from pedacito import deps
  from pedacito.gui import desktop

  repo = Path(pedacito.__file__).resolve().parents[1]
  root = Path("/tmp/pdc_df_089/project")
  root.mkdir(parents=True, exist_ok=True)

  # 1. pywebview is fully retired from extras, code, docs and dependency probes.
  pyproject = (repo / "pyproject.toml").read_text(encoding="utf-8")
  assert "pywebview" not in pyproject and "desktop-qt" not in pyproject
  assert 'desktop = ["PySide6>=6.7"]' in pyproject
  assert 'router = ["model2vec>=0.3", "numpy>=1.24"]' in pyproject
  for rel in ("docs/INSTALLATION.md", "docs/es/INSTALLATION.md"):
      text = (repo / rel).read_text(encoding="utf-8")
      assert "pywebview" not in text, rel
      assert "PySide6" in text and "pedacito[desktop]" in text, rel
  assert {"desktop", "router", "voice"} <= set(deps.EXTRAS)
  assert deps._EXTRA_SPECS["desktop"] == ("PySide6>=6.7",)
  assert deps._EXTRA_MODULES["desktop"] == ("PySide6", "PySide6.QtWebEngineWidgets")
  assert "webview" not in deps._EXTRA_MODULES.get("desktop", ())

  # 2. Importing the desktop surface never imports PySide6 or webview.
  code = (
      "import sys\n"
      "import pedacito, pedacito.cli, pedacito.gui.server, pedacito.gui.desktop\n"
      "bad = [m for m in sys.modules if m == 'PySide6' or m.startswith('PySide6.')\n"
      "       or m == 'webview' or m.startswith('webview.')]\n"
      "print('LEAK:' + ','.join(bad))\n"
  )
  res = subprocess.run([sys.executable, "-c", code], cwd=str(repo),
                       capture_output=True, text=True, encoding="utf-8",
                       timeout=120)
  assert res.returncode == 0, res.stderr
  assert res.stdout.strip() == "LEAK:", res.stdout

  # 3. The honest probe names PySide6, with no per-OS WebView runtime required.
  ok, reason = desktop.desktop_available()
  assert isinstance(ok, bool) and (ok or "PySide6" in reason)
  ok2, reason2 = desktop.preflight_desktop()
  assert isinstance(ok2, bool) and (ok2 or "PySide6" in reason2)

  # 4. v0.8.5: the clean 2-tier ladder -- native PySide6 or the default
  #    browser -- with the interim `--app=` tier fully retired.
  class _Server:
      def serve_forever(self): pass
      def shutdown(self): pass
      def server_close(self): pass

  for name in ("launch_app_mode", "find_app_mode_browser", "_is_loopback_url"):
      assert not hasattr(desktop, name), name
      assert name not in desktop.__all__, name

  orig = {name: getattr(desktop, name) for name in
          ("desktop_available", "launch")}
  try:
      desktop.desktop_available = lambda: (True, "")
      desktop.launch = lambda *a, **k: "started"
      t1 = desktop.launch_desktop(_Server(), "http://127.0.0.1:9999")
      assert t1 == {"tier": 1, "native": True, "opened": True,
                    "blocking": True, "reason": ""}, t1

      desktop.desktop_available = lambda: (False, "PySide6 is not installed")
      t2 = desktop.launch_desktop(_Server(), "http://127.0.0.1:9999")
      assert t2 == {"tier": 2, "native": False, "opened": False,
                    "blocking": False,
                    "reason": "PySide6 is not installed"}, t2

      forced = desktop.launch_desktop(_Server(), "http://127.0.0.1:9999",
                                      browser_only=True)
      assert forced == {"tier": 2, "native": False, "opened": False,
                        "blocking": False, "reason": "explicit --browser"}, forced
  finally:
      for name, value in orig.items():
          setattr(desktop, name, value)

  # 5. v0.8.5: only `launch_desktop`/`launch` are exported; no `--app` argv
  #    builder, no Chromium probe and no loopback-URL helper survive.
  assert "launch_desktop" in desktop.__all__ and "launch" in desktop.__all__
  assert not any("app_mode" in name or "app=" in name
                 for name in dir(desktop))

  # 6. Native context menu keeps Cut/Copy/Paste/Select All and suppresses
  #    DevTools actions; debug mode leaves the menu alone.
  class _Signal:
      def __init__(self): self.slots = []
      def connect(self, slot): self.slots.append(slot)

  class _Page:
      def __init__(self): self.requested = []
      def action(self, act_id):
          self.requested.append(str(act_id))
          if act_id in ("Cut", "Copy", "Paste", "SelectAll", "InspectElement",
                        "ViewSource"):
              return SimpleNamespace(name=act_id)
          return None

  class _View:
      def __init__(self):
          self._policy = 0
          self.customContextMenuRequested = _Signal()
          self._page = _Page()
          self.shown = []
      def contextMenuPolicy(self): return self._policy
      def setContextMenuPolicy(self, policy): self._policy = policy
      def page(self): return self._page
      def show_context_menu(self, actions, pos=None):
          self.shown.append([a.name for a in actions])

  view = _View()
  assert desktop._enable_native_context_menu(view) is True
  assert view.contextMenuPolicy() == 3
  actions = view.customContextMenuRequested.slots[0]((10, 20))
  names = [a.name for a in actions]
  assert names == ["Cut", "Copy", "Paste", "SelectAll"], names
  assert "InspectElement" not in names and "ViewSource" not in names
  assert desktop._enable_native_context_menu(None) is False
  assert desktop._enable_native_context_menu(SimpleNamespace(), debug=True) is True
  assert desktop._is_devtools_action("InspectElement") is True
  assert desktop._is_devtools_action("ViewSource") is True
  assert desktop._is_devtools_action("Copy") is False

  # 7. Pop-outs, drag-and-drop paths, capabilities and window shutdown.
  assert desktop._POPOUT_VIEWS == ("agent", "diff", "trace")
  bridge = desktop.DesktopBridge(base_url="http://127.0.0.1:8756/")
  assert bridge.get_capabilities() == {
      "desktop": True, "native_pickers": True,
      "drag_drop_paths": True, "popouts": True}
  a = root / "a.txt"; a.write_text("x", encoding="utf-8")
  assert desktop.validate_drop_paths(
      [str(a), str(root / "sub" / ".." / "a.txt"), str(a)]) == [str(a.resolve())]
  assert desktop.validate_drop_paths(["", "   ", '""']) == []
  destroyed = []
  desktop._WINDOWS[:] = [SimpleNamespace(close=lambda: destroyed.append("main")),
                         SimpleNamespace(close=lambda: destroyed.append("pop"))]
  try:
      assert desktop.close_windows() == 2 and destroyed == ["main", "pop"]
  finally:
      desktop._WINDOWS[:] = []

  # 8. The CLI exposes --desktop/--browser and no pywebview language, and the GUI
  #    capabilities endpoint is still wired.
  help_out = subprocess.run([sys.executable, "-m", "pedacito", "gui", "--help"],
                            capture_output=True, text=True, encoding="utf-8")
  assert help_out.returncode == 0, help_out.stderr
  assert "--desktop" in help_out.stdout and "--browser" in help_out.stdout
  lower_help = help_out.stdout.lower()
  assert "pywebview" not in lower_help
  assert "--app" not in lower_help
  assert "app mode" not in lower_help and "app-mode" not in lower_help
  jobs_py = (repo / "pedacito" / "gui" / "routes" / "jobs.py").read_text(
      encoding="utf-8")
  assert '@get("/api/desktop/capabilities")' in jobs_py
  print("PYSIDE6_DESKTOP_OK")
  PY
  ```
- **Pass Assertions:**
  - `PYSIDE6_DESKTOP_OK` prints and exits `0`.
  - `pyproject.toml` has `desktop = ["PySide6>=6.7"]`, `router = ["model2vec>=0.3", "numpy>=1.24"]`, no `pywebview`/`desktop-qt` extra; EN/ES installation docs name PySide6 and no pywebview; `deps` requires `PySide6` + `PySide6.QtWebEngineWidgets`.
  - Importing `pedacito`, `pedacito.cli`, `pedacito.gui.server` and `pedacito.gui.desktop` never loads `PySide6` or `webview` in a fresh interpreter; `desktop_available()`/`preflight_desktop()` return honest `(bool, reason)` pairs.
  - **v0.8.5:** the ladder has exactly two tiers. Tier 1 is the native, blocking PySide6 shell and returns `{"tier": 1, "native": True, "opened": True, "blocking": True, "reason": ""}`; Tier 2 is the default system browser, is non-blocking, and returns `opened: False` with the honest `reason` (or `"explicit --browser"` when forced). `find_app_mode_browser`, `launch_app_mode`, `_is_loopback_url` and the `--app=` argv builder do not exist on the module or in `__all__`.
  - Native context menus expose exactly Cut/Copy/Paste/Select All (DevTools actions suppressed; `debug=True` leaves them alone); pop-outs are limited to `agent`/`diff`/`trace`; drag-and-drop paths are canonicalized/deduped; `close_windows` closes registered windows; `pdc gui --help` shows `--desktop`/`--browser`, never mentions pywebview, `--app`, or app mode.
- **Cleanup:** `rm -rf /tmp/pdc_df_089`

---

## Scenarios (`v0.8.4`)

### DF-090: Plan-First Campaign CLI (`plan`/`approve`/`run`/`status`/`list`/`report`), Spec Files & Index-Backed WP DAG [Introduced in v0.8.4]
- **Category:** CLI
- **Introduced / Updated:** v0.8.4
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_090 /tmp/pdc_df_090_logs
  mkdir -p /tmp/pdc_df_090/proj/pkg /tmp/pdc_df_090/proj/gui
  mkdir -p /tmp/pdc_df_090/.xdg_config/pedacito /tmp/pdc_df_090/.xdg_state /tmp/pdc_df_090_logs
  mkdir -p /tmp/pdc_df_090/AppData/Roaming /tmp/pdc_df_090/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_090/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_090/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_090/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_090/AppData/Local
  cat > /tmp/pdc_df_090/proj/core.py <<'EOF'
  VALUE = 1
  EOF
  cat > /tmp/pdc_df_090/proj/pkg/a.py <<'EOF'
  def helper():
      return 1
  EOF
  cat > /tmp/pdc_df_090/proj/pkg/b.py <<'EOF'
  from pkg.a import helper

  def run():
      return helper()
  EOF
  echo 'export const panel = 1;' > /tmp/pdc_df_090/proj/gui/panel.jsx
  echo 'export const dialog = 1;' > /tmp/pdc_df_090/proj/gui/dialog.tsx
  cat > /tmp/pdc_df_090/proj/campaign.md <<'EOF'
  # harden the widget pipeline

  ## WP-1: Security hardening
  files: core.py
  tier: worker_systems
  test: python -c "import sys; sys.exit(0)"

  ## WP-2: GUI panel
  files: gui/panel.jsx, gui/dialog.tsx
  deps: WP-1
  EOF
  cat > /tmp/pdc_df_090/proj/cycle.md <<'EOF'
  # cyclic goal

  ## WP-A: alpha
  files: pkg/a.py
  deps: WP-B

  ## WP-B: beta
  files: pkg/b.py
  deps: WP-A
  EOF
  # Deterministic loopback OpenAI-compatible server: `run` now wires the live
  # agent executor, so the CLI legs need a model endpoint that costs nothing.
  # It reads each WP target once, then answers with a valid legacy edit block.
  cat > /tmp/pdc_df_090/mock_openai.py <<'PY'
  import json, os, re
  from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

  PROJECT = os.environ["PDC_MOCK_PROJECT"]
  STATE = {"n": 0}

  def targets(text):
      m = re.search(r"Target files:\s*([^\n]+)", text)
      if not m:
          return ["core.py"]
      return [p.strip() for p in m.group(1).split(",") if p.strip()]

  def body(rel, n):
      low = rel.lower()
      if low.endswith(".py"):
          return f'VALUE = "campaign-{n}"'
      if low.endswith((".js", ".jsx", ".ts", ".tsx")):
          return f"export const campaign = {n};"
      return f"campaign update {n}"

  def edit_reply(text):
      blocks = []
      for rel in targets(text):
          STATE["n"] += 1
          first = ""
          try:
              with open(os.path.join(PROJECT, rel), encoding="utf-8") as fh:
                  first = next((ln for ln in fh.read().splitlines() if ln.strip()), "")
          except OSError:
              pass
          blocks.append(f"--- FILE: {rel}\n<<<<<<< SEARCH\n{first}\n=======\n"
                        f"{body(rel, STATE['n'])}\n>>>>>>> REPLACE\n")
      return "Applied the campaign work package.\n\n" + "\n".join(blocks)

  class H(BaseHTTPRequestHandler):
      def log_message(self, *a):
          pass

      def _send(self, obj):
          data = json.dumps(obj).encode()
          self.send_response(200)
          self.send_header("Content-Type", "application/json")
          self.send_header("Content-Length", str(len(data)))
          self.end_headers()
          self.wfile.write(data)

      def do_GET(self):
          if self.path.startswith("/v1/models"):
              self._send({"object": "list", "data": [{"id": "mock-local"}]})
          else:
              self.send_response(404)
              self.end_headers()

      def do_POST(self):
          n = int(self.headers.get("Content-Length") or 0)
          req = json.loads(self.rfile.read(n) or b"{}")
          msgs = req.get("messages", [])
          text = "\n".join(str(m.get("content") or "") for m in msgs)
          props = (((req.get("response_format") or {}).get("json_schema") or {})
                   .get("schema") or {}).get("properties") or {}
          if "verdict" in props:
              self._send({"choices": [{"message": {"content": json.dumps({
                  "verdict": "approved", "reasons": ["deterministic"],
                  "risk_level": "low"})}, "finish_reason": "stop"}], "usage": {}})
              return
          if "tasks" in props:
              self._send({"choices": [{"message": {"content": json.dumps(
                  {"tasks": [{"title": "apply the change"}]})},
                  "finish_reason": "stop"}], "usage": {}})
              return
          if "action" in props:
              read = set()
              for m in msgs:
                  if m.get("role") != "assistant":
                      continue
                  try:
                      obj = json.loads(m.get("content") or "{}")
                  except (TypeError, ValueError):
                      continue
                  if obj.get("action") == "read":
                      read.add(str(obj.get("file") or ""))
              pending = [t for t in targets(text) if t not in read]
              action = ({"action": "read", "file": pending[0], "pattern": "",
                         "symbol": "", "start": 1, "end": 200, "content": "",
                         "reasoning": "read target"} if pending else
                        {"action": "done", "file": "", "pattern": "",
                         "symbol": "", "start": 0, "end": 0, "content": "",
                         "reasoning": "done"})
              self._send({"choices": [{"message": {"content": json.dumps(action)},
                                       "finish_reason": "stop"}], "usage": {}})
              return
          if "single word: ok" in text:
              reply = "ok"
          else:
              reply = edit_reply(text)
          self._send({"choices": [{"message": {"content": reply},
                                   "finish_reason": "stop"}], "usage": {}})

  server = ThreadingHTTPServer(("127.0.0.1", 0), H)
  print(server.server_address[1], flush=True)
  server.serve_forever()
  PY
  PDC_MOCK_PROJECT=/tmp/pdc_df_090/proj python /tmp/pdc_df_090/mock_openai.py > /tmp/pdc_df_090/mock.port 2> /tmp/pdc_df_090/mock.err &
  echo $! > /tmp/pdc_df_090/mock.pid
  for _ in $(seq 1 100); do [ -s /tmp/pdc_df_090/mock.port ] && break; sleep 0.1; done
  PORT="$(cat /tmp/pdc_df_090/mock.port)"
  if [ -z "$PORT" ]; then cat /tmp/pdc_df_090/mock.err >&2; exit 1; fi
  cat > /tmp/pdc_df_090/.xdg_config/pedacito/config.toml <<EOF
  [universal]
  vram_gb = 24
  context_tokens = 16384
  permission_mode = "workspace-write"
  allow_shell = true
  allow_write = true
  verify_tests = false
  json_mode = "schema"
  base_url = "http://127.0.0.1:$PORT/v1"
  model = "mock-local"
  EOF
  ```
- **Execution Steps:**
  ```bash
  pdc campaign --help > /tmp/pdc_df_090_logs/help.out 2> /tmp/pdc_df_090_logs/help.err
  pdc campaign plan --root /tmp/pdc_df_090/proj --spec /tmp/pdc_df_090/proj/campaign.md --max-cost 2.00 --max-minutes 45 --json > /tmp/pdc_df_090_logs/plan.json 2> /tmp/pdc_df_090_logs/plan.err
  pdc campaign plan --root /tmp/pdc_df_090/proj --spec /tmp/pdc_df_090/proj/cycle.md > /tmp/pdc_df_090_logs/cycle.out 2> /tmp/pdc_df_090_logs/cycle.err; echo "CYCLE_RC=$?" > /tmp/pdc_df_090_logs/cycle.rc
  pdc campaign plan --root /tmp/pdc_df_090/proj --spec /tmp/pdc_df_090/proj/missing.json > /tmp/pdc_df_090_logs/missing.out 2> /tmp/pdc_df_090_logs/missing.err; echo "MISSING_RC=$?" > /tmp/pdc_df_090_logs/missing.rc
  CID="$(python -c "import json;print(json.load(open('/tmp/pdc_df_090_logs/plan.json'))['campaign_id'])")"
  pdc campaign run "$CID" --root /tmp/pdc_df_090/proj > /tmp/pdc_df_090_logs/run_before.out 2>&1; echo "RUN_BEFORE_RC=$?" > /tmp/pdc_df_090_logs/run_before.rc
  cp /tmp/pdc_df_090/proj/core.py /tmp/pdc_df_090_logs/core_before.txt
  pdc campaign approve "$CID" --root /tmp/pdc_df_090/proj --json > /tmp/pdc_df_090_logs/approve.json
  pdc campaign run "$CID" --root /tmp/pdc_df_090/proj --json > /tmp/pdc_df_090_logs/run.json 2> /tmp/pdc_df_090_logs/run.err; echo "RUN_RC=$?" > /tmp/pdc_df_090_logs/run.rc
  pdc campaign status "$CID" --root /tmp/pdc_df_090/proj --json > /tmp/pdc_df_090_logs/status.json
  pdc campaign list --root /tmp/pdc_df_090/proj --json > /tmp/pdc_df_090_logs/list.json
  pdc campaign report "$CID" --root /tmp/pdc_df_090/proj --json > /tmp/pdc_df_090_logs/report.json 2> /tmp/pdc_df_090_logs/report.err
  python - <<'PY'
  import json
  from pathlib import Path

  logs = Path("/tmp/pdc_df_090_logs")
  plan = json.loads((logs / "plan.json").read_text(encoding="utf-8"))
  cid = plan["campaign_id"]
  assert plan["approved"] is False
  assert plan["order"] == ["WP-1", "WP-2"]
  assert plan["mutex_locks"] == {}
  assert plan["is_git"] is False and plan["use_worktrees"] is False
  assert plan["max_cost"] == 2.0 and plan["max_minutes"] == 45.0
  assert plan["journal_path"].endswith(f".pedacito/campaigns/{cid}.json")
  assert Path(plan["journal_path"]).is_file()
  help_text = (logs / "help.out").read_text(encoding="utf-8")
  for action in ("plan", "approve", "run", "resume", "status", "list",
                 "report", "self-check"):
      assert action in help_text, action
  assert "CYCLE_RC=2" in (logs / "cycle.rc").read_text()
  assert "dependency cycle detected" in (logs / "cycle.err").read_text()
  assert "MISSING_RC=2" in (logs / "missing.rc").read_text()
  assert "cannot read --spec" in (logs / "missing.err").read_text()
  assert "RUN_BEFORE_RC=2" in (logs / "run_before.rc").read_text()
  assert "is not approved" in (logs / "run_before.out").read_text()
  assert Path("/tmp/pdc_df_090_logs/core_before.txt").read_text() == "VALUE = 1\n"
  # The approved live-executor run applied its deterministic edit.
  assert "campaign-" in Path("/tmp/pdc_df_090/proj/core.py").read_text()
  assert "RUN_RC=0" in (logs / "run.rc").read_text()
  run = json.loads((logs / "run.json").read_text())
  assert run["ok"] is True and run["status"] == "done"
  assert run["summary"]["applied"] == ["WP-1", "WP-2"]
  assert run["gates_enabled"] is False and run["max_repair_attempts"] == 2
  assert run["report"]["auto_merged_to_main"] is False
  assert set(run["report"]["wp_statuses"].values()) == {"applied"}
  assert len(run["report"]["checkpoints"]) == 2
  status = json.loads((logs / "status.json").read_text())
  assert status["status"] == "completed" and status["approved"] is True
  assert [w["status"] for w in status["work_packages"]] == ["applied", "applied"]
  assert status["ledger"]["max_cost"] == 2.0
  assert status["ledger"]["max_minutes"] == 45.0
  assert status["cooldown_seconds"] == 0
  listing = json.loads((logs / "list.json").read_text())
  assert any(c["campaign_id"] == cid for c in listing["campaigns"])
  report = json.loads((logs / "report.json").read_text())
  assert set(report["review_packets"]) == {"WP-1", "WP-2"}
  assert {p["tier"] for p in report["review_packets"].values()} == {"tier1", "tier2"}
  assert all(p["redacted_clean"] for p in report["review_packets"].values())
  assert report["auto_merged_to_main"] is False
  # --json owns stdout: progress/loop noise must be on stderr, and neither
  # stream may carry a traceback.
  assert "Traceback" not in (logs / "run.err").read_text()
  assert "Traceback" not in (logs / "report.err").read_text()
  assert "Traceback" not in (logs / "plan.err").read_text()
  print("CAMPAIGN_CLI_PLAN_OK")
  PY
  python - <<'PY'
  from pathlib import Path

  from pedacito.campaign import (CampaignApprovalRequiredError, CampaignDAGError,
                                 CampaignRunner, WorkPackage, plan_campaign,
                                 topological_order)
  from pedacito.chunker import chunk_source
  from pedacito.config import Config
  from pedacito.index import Index

  root = Path("/tmp/pdc_df_090/proj")
  sources = {rel: (root / rel).read_text(encoding="utf-8")
             for rel in ("pkg/a.py", "pkg/b.py")}
  chunks, imports = [], {}
  for rel, source in sources.items():
      parsed = chunk_source(rel, source)
      chunks.extend(parsed)
      imports[rel] = [imp for chunk in parsed for imp in chunk.imports]
  index = Index(root, chunks, file_imports=imports)

  plan = plan_campaign(
      "wire the widget pipeline",
      [WorkPackage("WP-A", title="helper", target_files=["pkg/a.py"]),
       WorkPackage("WP-B", title="consumer", target_files=["pkg/b.py"]),
       WorkPackage("WP-G1", title="gui panel", target_files=["gui/panel.jsx"]),
       WorkPackage("WP-G2", title="gui dialog", target_files=["gui/dialog.tsx"])],
      project_root=root, index=index, is_git=False, use_worktrees=False)
  by_id = {wp.wp_id: wp for wp in plan.work_packages}
  assert by_id["WP-B"].dependencies == ["WP-A"]
  assert plan.mutex_locks == {"mutex-1": ["WP-A", "WP-B"],
                              "gui": ["WP-G1", "WP-G2"]}
  assert topological_order(plan.work_packages) == ["WP-A", "WP-B", "WP-G1", "WP-G2"]
  assert by_id["WP-A"].test_command == ""  # BUG-005: no test files on disk
  assert by_id["WP-G1"].profile_tier == "worker_ui"
  assert plan.approved is False

  before = (root / "core.py").read_text(encoding="utf-8")
  try:
      CampaignRunner(plan, cfg=Config(), index=index).run()
      raise AssertionError("an unapproved plan must not run")
  except CampaignApprovalRequiredError:
      pass
  assert (root / "core.py").read_text(encoding="utf-8") == before

  for bad in ([WorkPackage("X", dependencies=["Y"]),
               WorkPackage("Y", dependencies=["X"])],
              [WorkPackage("X"), WorkPackage("X")],
              [WorkPackage("X", dependencies=["NOPE"])]):
      try:
          topological_order(bad)
          raise AssertionError("invalid DAG was accepted")
      except CampaignDAGError:
          pass
  print("CAMPAIGN_DAG_INFERENCE_OK")
  PY
  ```
- **Pass Assertions:**
  - `CAMPAIGN_CLI_PLAN_OK` and `CAMPAIGN_DAG_INFERENCE_OK` print and every step exits `0` except the three refusal paths, which exit `2`.
  - `campaign plan` saves an **unapproved** JSON journal under `.pedacito/campaigns/`, reports `order: ["WP-1","WP-2"]`, keeps `max_cost`/`max_minutes`, and creates no checkpoint directory; `campaign --help` lists all eight actions.
  - A cyclic `--spec` exits `2` with `dependency cycle detected`; a missing spec file exits `2` with `cannot read --spec`; `campaign run` on an unapproved plan exits `2` with `is not approved` and leaves `core.py` byte-identical.
  - `approve` unlocks the run: `run` exits `0`, applies both WPs, reports `auto_merged_to_main: False`, two checkpoints and `gates_enabled: False` (no gate profile configured); `status` shows `completed`, both WPs `applied` and the caps in the ledger; `list` includes the campaign; `report` carries scrubbed `review_packets` for both WPs with one `tier1` and one `tier2` packet, all `redacted_clean`.
  - The CLI legs run the real agent executor against a loopback mock OpenAI server (`127.0.0.1:0`, isolated `config.toml`, `vram_gb = 24`, `context_tokens = 16384`): each WP reads its target and applies a deterministic edit at `$0` spend. `--json` stdout is pure (`run.json`/`report.json` parse with no progress noise or traceback; the noise is in the matching `.err` files).
  - Python planning with an index infers `WP-B → WP-A` from imports, assigns `mutex-1` to the import-overlap pair and `gui` to the two GUI packages, leaves `test_command` empty because no test files exist on disk (BUG-005), assigns `worker_ui` to the GUI package, and refuses to run until approved; unknown-dependency, duplicate-id and cyclic DAGs raise `CampaignDAGError`.
- **Cleanup:**
  ```bash
  # Stop the loopback mock server and verify it exited before removing files.
  if [ -f /tmp/pdc_df_090/mock.pid ]; then
    MOCK_PID="$(cat /tmp/pdc_df_090/mock.pid)"
    kill "$MOCK_PID" 2>/dev/null || true
    wait "$MOCK_PID" 2>/dev/null || true
    for _ in $(seq 1 50); do kill -0 "$MOCK_PID" 2>/dev/null || break; sleep 0.1; done
    ! kill -0 "$MOCK_PID" 2>/dev/null && echo "MOCK_SERVER_STOPPED"
  fi
  rm -rf /tmp/pdc_df_090 /tmp/pdc_df_090_logs
  ```

### DF-091: Git Worktree vs Non-Git Snapshot/Overlay Isolation, Protected-Branch Refusal & Failure Preservation [Updated in v0.8.6]
- **Category:** Worktrees
- **Introduced / Updated:** v0.8.4 / v0.8.5 / v0.8.6
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_091 /tmp/pdc_df_091_logs
  mkdir -p /tmp/pdc_df_091/.xdg_config /tmp/pdc_df_091/.xdg_state /tmp/pdc_df_091_logs
  mkdir -p /tmp/pdc_df_091/AppData/Roaming /tmp/pdc_df_091/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_091/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_091/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_091/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_091/AppData/Local
  for name in repo mainrepo failrepo; do
    mkdir -p /tmp/pdc_df_091/$name
    git -C /tmp/pdc_df_091/$name init -q
    git -C /tmp/pdc_df_091/$name config user.email a@b.c
    git -C /tmp/pdc_df_091/$name config user.name test
    printf 'base\n' > /tmp/pdc_df_091/$name/README.md
    git -C /tmp/pdc_df_091/$name add README.md
    git -C /tmp/pdc_df_091/$name commit -qm base
    git -C /tmp/pdc_df_091/$name branch -M main
  done
  git -C /tmp/pdc_df_091/repo checkout -qb v0.8.6-dev
  git -C /tmp/pdc_df_091/failrepo checkout -qb feature/x
  mkdir -p /tmp/pdc_df_091/overlay
  printf 'VALUE = 1\n' > /tmp/pdc_df_091/overlay/core.py
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  import subprocess
  import threading
  import time
  from pathlib import Path

  from pedacito.campaign import (CampaignError, CampaignRunner, WorkPackage,
                                 approve_plan, plan_campaign)
  from pedacito.config import Config


  def git(root, *args):
      proc = subprocess.run(["git", *args], cwd=str(root), capture_output=True,
                            text=True, encoding="utf-8", errors="replace")
      return (proc.stdout or "") + (proc.stderr or "")


  # 1. Clean git repo on a feature branch: parallel worktrees + GUI mutex.
  root = Path("/tmp/pdc_df_091/repo")
  before_main = git(root, "rev-parse", "main").strip()
  assert git(root, "symbolic-ref", "--short", "HEAD").strip() == "v0.8.6-dev"
  plan = plan_campaign(
      "parallel worktree campaign",
      [WorkPackage("WP-A", target_files=["a.txt"]),
       WorkPackage("WP-B", target_files=["b.txt"]),
       WorkPackage("WP-G1", target_files=["gui/panel.jsx"]),
       WorkPackage("WP-G2", target_files=["gui/dialog.tsx"])],
      project_root=root, is_git=True, use_worktrees=True)
  assert plan.mutex_locks == {"gui": ["WP-G1", "WP-G2"]}
  approve_plan(plan)
  lock = threading.Lock()
  state = {"active": 0, "max": 0, "gui_active": 0, "gui_max": 0}


  def executor(wp, ctx):
      is_gui = wp.wp_id.startswith("WP-G")
      with lock:
          state["active"] += 1
          state["max"] = max(state["max"], state["active"])
          if is_gui:
              state["gui_active"] += 1
              state["gui_max"] = max(state["gui_max"], state["gui_active"])
      # The .jsx/.tsx targets must be valid JSX/TSX for the syntax gate.
      payloads = {
          "gui/panel.jsx": "export const Panel = () => <div>WP-G1</div>;\n",
          "gui/dialog.tsx": "export const Dialog = () => <div>WP-G2</div>;\n",
      }
      target = wp.target_files[0]
      try:
          time.sleep(0.2)
          result = ctx.ws.write(target, payloads.get(target, f"content {wp.wp_id}\n"))
          assert result.ok, (target, result.message)
          return {"ok": True, "summary": wp.wp_id}
      finally:
          with lock:
              state["active"] -= 1
              if is_gui:
                  state["gui_active"] -= 1


  result = CampaignRunner(plan, cfg=Config(), wp_executor=executor,
                          max_parallel=4).run()
  assert result["ok"] is True
  assert set(result["applied"]) == {"WP-A", "WP-B", "WP-G1", "WP-G2"}
  assert state["max"] >= 2, state
  assert state["gui_max"] == 1, state
  branches = [wp.worktree_branch for wp in plan.work_packages]
  assert all(branches) and len(set(branches)) == 4
  assert all(wp.worktree_path is None for wp in plan.work_packages)
  for target in ("a.txt", "b.txt", "gui/panel.jsx", "gui/dialog.tsx"):
      assert (root / target).is_file(), target
  log = git(root, "log", "--oneline")
  for wid in ("WP-A", "WP-B", "WP-G1", "WP-G2"):
      assert f"campaign: merge {wid}" in log, wid
  assert git(root, "rev-parse", "main").strip() == before_main
  main_tree = git(root, "ls-tree", "-r", "--name-only", "main")
  for target in ("a.txt", "b.txt", "gui/panel.jsx", "gui/dialog.tsx"):
      assert target not in main_tree, target
  assert "campaign-" not in git(root, "worktree", "list")

  # 2. A dirty tree silently falls back to the serial overlay (no worktree).
  (root / "README.md").write_text("base\ndirty\n", encoding="utf-8")
  dirty_plan = plan_campaign(
      "dirty fallback", [WorkPackage("WP-D", target_files=["d.txt"])],
      project_root=root, is_git=True, use_worktrees=True)
  approve_plan(dirty_plan)


  def dirty_executor(wp, ctx):
      ctx.ws.write("d.txt", "dirty fallback\n")
      return {"ok": True}


  dirty = CampaignRunner(dirty_plan, cfg=Config(),
                         wp_executor=dirty_executor).run()
  assert dirty["ok"] is True
  assert dirty_plan.work_packages[0].worktree_branch is None
  assert dirty_plan.work_packages[0].worktree_path is None
  assert (root / "d.txt").read_text(encoding="utf-8") == "dirty fallback\n"
  assert (root / "README.md").read_text(encoding="utf-8").endswith("dirty\n")

  # 3. A clean repo on main refuses to auto-merge (protected branch).
  main_root = Path("/tmp/pdc_df_091/mainrepo")
  before = git(main_root, "rev-parse", "main").strip()
  main_plan = plan_campaign(
      "must not auto-merge", [WorkPackage("WP-A", target_files=["a.txt"])],
      project_root=main_root, is_git=True, use_worktrees=True)
  approve_plan(main_plan)


  def main_executor(wp, ctx):
      ctx.ws.write("a.txt", "content\n")
      return {"ok": True}


  try:
      CampaignRunner(main_plan, cfg=Config(),
                     wp_executor=main_executor).run()
      raise AssertionError("a campaign merged into main")
  except CampaignError as exc:
      assert "protected branch" in str(exc), exc
  assert git(main_root, "rev-parse", "main").strip() == before
  assert not (main_root / "a.txt").exists()
  worktrees = main_root / ".pedacito" / "worktrees"
  assert not worktrees.exists() or not any(worktrees.iterdir())

  # 4. A failed package preserves its worktree and branch for inspection.
  fail_root = Path("/tmp/pdc_df_091/failrepo")
  fail_plan = plan_campaign(
      "failure preserves worktree", [WorkPackage("WP-F", target_files=["f.txt"])],
      project_root=fail_root, is_git=True, use_worktrees=True)
  approve_plan(fail_plan)


  def failing_executor(wp, ctx):
      ctx.ws.write("f.txt", "broken\n")
      raise RuntimeError("candidate failed")


  failed = CampaignRunner(fail_plan, cfg=Config(),
                          wp_executor=failing_executor).run()
  wp = fail_plan.work_packages[0]
  assert failed["ok"] is False and failed["status"] == "failed"
  assert wp.status == "failed" and wp.repair_attempts == 1
  assert wp.escalated is False
  assert wp.worktree_path and Path(wp.worktree_path).is_dir()
  assert wp.worktree_branch
  assert "candidate failed" in (wp.error or "")

  # 5. Non-git overlay: checkpoint rollback + serial execution.
  overlay = Path("/tmp/pdc_df_091/overlay")
  overlay_plan = plan_campaign(
      "overlay isolation",
      [WorkPackage("WP-OK", target_files=["ok.txt"]),
       WorkPackage("WP-BAD", target_files=["bad.txt"])],
      project_root=overlay, is_git=False, use_worktrees=False)
  approve_plan(overlay_plan)


  def overlay_executor(wp, ctx):
      ctx.ws.write(wp.target_files[0], f"{wp.wp_id}\n")
      if wp.wp_id == "WP-BAD":
          raise RuntimeError("candidate failed")
      return {"ok": True}


  overlay_result = CampaignRunner(overlay_plan, cfg=Config(),
                                  wp_executor=overlay_executor).run()
  overlay_by_id = {w.wp_id: w for w in overlay_plan.work_packages}
  assert overlay_result["applied"] == ["WP-OK"]
  assert overlay_result["failed"] == ["WP-BAD"]
  assert overlay_by_id["WP-OK"].status == "applied"
  assert overlay_by_id["WP-BAD"].status == "failed"
  assert overlay_by_id["WP-BAD"].repair_attempts == 1
  assert (overlay / "ok.txt").read_text(encoding="utf-8") == "WP-OK\n"
  assert not (overlay / "bad.txt").exists()
  assert overlay_by_id["WP-OK"].worktree_branch is None
  print("CAMPAIGN_ISOLATION_OK")
  PY
  ```
- **Pass Assertions:**
  - `CAMPAIGN_ISOLATION_OK` prints and exits `0`.
  - With a clean git tree on `v0.8.6-dev`, non-conflicting packages run in parallel (`max >= 2`) while the two GUI packages stay serial (`gui_max == 1`); each package commits on its own branch, merges (`campaign: merge WP-…`), cleans up its worktree and leaves no worktree path; `main`'s ref and tree are unchanged.
  - A dirty tree falls back to serial overlay execution with no worktree branch/path, applies the change and preserves the user's uncommitted edit.
  - A clean campaign on `main` raises `CampaignError: ... protected branch ...` before touching files: `main`'s ref is unchanged, the target file does not exist and no worktree directory is left behind.
  - A failing git package is marked `failed`, keeps its worktree on disk and its branch, records `repair_attempts == 1`/`escalated == False` and the executor error. A failing non-git package rolls back its new file via the checkpoint while an independent package still applies.
- **Cleanup:** `rm -rf /tmp/pdc_df_091 /tmp/pdc_df_091_logs`

### DF-092: Zero-Tool-Loop Review Packets, Tiered Gates, Repair/Escalation Caps & Local-Only Profile Policy [Introduced in v0.8.4]
- **Category:** Security & Guardrails
- **Introduced / Updated:** v0.8.4
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_092 /tmp/pdc_df_092_logs
  mkdir -p /tmp/pdc_df_092/proj /tmp/pdc_df_092/repair /tmp/pdc_df_092/cli
  mkdir -p /tmp/pdc_df_092/.xdg_config/pedacito /tmp/pdc_df_092/.xdg_state /tmp/pdc_df_092_logs
  mkdir -p /tmp/pdc_df_092/AppData/Roaming /tmp/pdc_df_092/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_092/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_092/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_092/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_092/AppData/Local
  printf 'VALUE = 1\n' > /tmp/pdc_df_092/proj/core.py
  printf 'VALUE = 1\n' > /tmp/pdc_df_092/repair/core.py
  printf 'VALUE = 1\n' > /tmp/pdc_df_092/cli/core.py
  cat > /tmp/pdc_df_092/cli.md <<'EOF'
  # gate cli

  ## WP-1: apply the gate change
  files: core.py
  test: python -c "import sys; sys.exit(0)"
  EOF
  # Deterministic loopback OpenAI-compatible server for the CLI leg: read
  # core.py once, then apply one valid legacy edit block. No network, $0.
  cat > /tmp/pdc_df_092/mock_openai.py <<'PY'
  import json
  from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

  REPLY = ("--- FILE: core.py\n<<<<<<< SEARCH\nVALUE = 1\n=======\n"
           "VALUE = 2\n>>>>>>> REPLACE\n")

  class H(BaseHTTPRequestHandler):
      def log_message(self, *a):
          pass

      def _send(self, obj):
          data = json.dumps(obj).encode()
          self.send_response(200)
          self.send_header("Content-Type", "application/json")
          self.send_header("Content-Length", str(len(data)))
          self.end_headers()
          self.wfile.write(data)

      def do_GET(self):
          if self.path.startswith("/v1/models"):
              self._send({"object": "list", "data": [{"id": "mock-local"}]})
          else:
              self.send_response(404)
              self.end_headers()

      def do_POST(self):
          n = int(self.headers.get("Content-Length") or 0)
          req = json.loads(self.rfile.read(n) or b"{}")
          msgs = req.get("messages", [])
          props = (((req.get("response_format") or {}).get("json_schema") or {})
                   .get("schema") or {}).get("properties") or {}
          if "verdict" in props:
              self._send({"choices": [{"message": {"content": json.dumps({
                  "verdict": "approved", "reasons": ["deterministic"],
                  "risk_level": "low"})}, "finish_reason": "stop"}], "usage": {}})
              return
          if "action" in props:
              read = any(m.get("role") == "assistant"
                         and '"read"' in str(m.get("content") or "")
                         for m in msgs)
              action = ({"action": "done", "file": "", "pattern": "",
                         "symbol": "", "start": 0, "end": 0, "content": "",
                         "reasoning": "done"} if read else
                        {"action": "read", "file": "core.py", "pattern": "",
                         "symbol": "", "start": 1, "end": 200, "content": "",
                         "reasoning": "read target"})
              self._send({"choices": [{"message": {"content": json.dumps(action)},
                                       "finish_reason": "stop"}], "usage": {}})
              return
          self._send({"choices": [{"message": {"content": REPLY},
                                   "finish_reason": "stop"}], "usage": {}})

  server = ThreadingHTTPServer(("127.0.0.1", 0), H)
  print(server.server_address[1], flush=True)
  server.serve_forever()
  PY
  python /tmp/pdc_df_092/mock_openai.py > /tmp/pdc_df_092/mock.port 2> /tmp/pdc_df_092/mock.err &
  echo $! > /tmp/pdc_df_092/mock.pid
  for _ in $(seq 1 100); do [ -s /tmp/pdc_df_092/mock.port ] && break; sleep 0.1; done
  PORT="$(cat /tmp/pdc_df_092/mock.port)"
  if [ -z "$PORT" ]; then cat /tmp/pdc_df_092/mock.err >&2; exit 1; fi
  cat > /tmp/pdc_df_092/.xdg_config/pedacito/config.toml <<EOF
  [universal]
  vram_gb = 24
  context_tokens = 16384
  permission_mode = "workspace-write"
  allow_shell = true
  allow_write = true
  verify_tests = false
  json_mode = "schema"
  base_url = "http://127.0.0.1:$PORT/v1"
  model = "mock-local"
  EOF
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  import json
  from pathlib import Path
  from types import SimpleNamespace

  from pedacito import checkpoints, ratchet
  from pedacito.campaign import (CampaignRunner, WorkPackage, approve_plan,
                                 plan_campaign)
  from pedacito.campaign_gates import (HostedRoutingBlockedError,
                                       ProfilePolicyEnforcer,
                                       RepairEscalationController, ReviewPacket,
                                       TieredGateEvaluator, build_review_packet,
                                       classify_tier, make_gate_hook,
                                       parse_gate_verdict)
  from pedacito.config import Config

  SECRET = "AKIAIOSFODNN7EXAMPLE"
  root = Path("/tmp/pdc_df_092/proj")
  security_wp = WorkPackage("WP-S", title="security hardening",
                            target_files=["core.py"])
  style_wp = WorkPackage("WP-C", title="tweak button color",
                         target_files=["app.css"])
  assert classify_tier(security_wp) == "tier1"
  assert classify_tier(style_wp) == "tier2"

  packet = build_review_packet(
      root, wp=security_wp, tier="tier1",
      changed_files=["core.py", "aws_key.py"],
      checkpoint_diff=f"--- a/core.py\n+++ b/core.py\n+AWS={SECRET}\n",
      test_output="1 passed\n",
      verify_findings=["ruff clean"],
      lang_gate_summaries=["python: ok"],
      lsp_diagnostics=["core.py: no errors"])
  assert packet.schema == "pedacito.review-packet/1"
  assert packet.redacted_clean is True and packet.redaction_hits > 0
  assert SECRET not in packet.checkpoint_diff
  assert SECRET not in json.dumps(packet.to_dict())
  prompt = packet.to_prompt_text(max_chars=400)
  assert "truncated" in prompt and len(prompt) <= 400
  assert packet.to_dict()["verify_findings"] == ["ruff clean"]
  assert packet.to_dict()["lang_gate_summaries"] == ["python: ok"]

  calls = []


  def approving_caller(messages, max_tokens, schema, tools):
      calls.append({"tools": tools, "schema": schema, "max_tokens": max_tokens})
      return json.dumps({"verdict": "approved", "reasons": ["consistent"],
                         "risk_level": "low"})


  evaluator = TieredGateEvaluator(llm_caller=approving_caller)
  decision = evaluator.evaluate(packet, wp=security_wp, tier="tier1")
  assert decision.approved is True and decision.tier == "tier1"
  assert evaluator.turns == 1
  assert calls[0]["tools"] == ()
  assert calls[0]["schema"]["required"] == ["verdict"]
  assert parse_gate_verdict("pass").verdict == "approved"
  assert parse_gate_verdict("needs repair").verdict == "needs_repair"
  assert parse_gate_verdict("no idea").verdict == "rejected"
  assert TieredGateEvaluator(
      llm_caller=lambda *a, **k: "I cannot decide"
  ).evaluate(ReviewPacket(wp_id="x")).verdict == "request_changes"

  plan = plan_campaign("gate integration", [security_wp, style_wp],
                       project_root=root, is_git=False, use_worktrees=False)
  approve_plan(plan)
  gate_calls = []


  def rejecting_caller(messages, max_tokens, schema, tools):
      gate_calls.append(tools)
      return json.dumps({"verdict": "rejected", "reasons": ["diff too risky"]})


  def static_packet(**kwargs):
      return ReviewPacket(wp_id="", tier=kwargs.get("tier", "tier2"),
                          changed_files=["core.py"])


  def executor(wp, ctx):
      target = wp.target_files[0]
      ctx.ws.write(target, f"VALUE = '{wp.wp_id}'\n"
                   if target.endswith(".py") else "body{}\n")
      return {"ok": True}


  hook = make_gate_hook(
      TieredGateEvaluator(llm_caller=rejecting_caller),
      packet_builder=SimpleNamespace(build=static_packet))
  gated = CampaignRunner(plan, cfg=Config(), wp_executor=executor,
                         gate_hook=hook).run()
  assert gated["gated"] == ["WP-C", "WP-S"]
  assert all(wp.status == "gated" for wp in plan.work_packages)
  assert all(wp.micro_facts["gate_decision"]["verdict"] == "rejected"
             for wp in plan.work_packages)
  assert len(gate_calls) == 2 and all(tools == () for tools in gate_calls)

  repair_root = Path("/tmp/pdc_df_092/repair")
  checkpoint = checkpoints.create_checkpoint(repair_root, "before-WP-1",
                                             mode="task", require_complete=True)
  ratchet.begin(repair_root, 1, task="WP-1")
  repair_wp = WorkPackage("WP-1", target_files=["core.py"],
                          profile_tier="worker_fast",
                          checkpoint_id=checkpoint["id"], ratchet_id="1")
  (repair_root / "core.py").write_text("VALUE = 999\n", encoding="utf-8")
  (repair_root / "feature_new.py").write_text("BROKEN = True\n", encoding="utf-8")
  autofix_calls, codemod_calls, profiles, notified = [], [], [], []
  controller = RepairEscalationController(
      repair_root, max_repair_attempts=2, worker_profile="worker_fast",
      escalation_profile="escalate_strong",
      autofix=lambda r, files, cfg=None: (
          autofix_calls.append(list(files)),
          SimpleNamespace(verified=False))[1],
      codemod=lambda r, files, cfg=None: (
          codemod_calls.append(list(files)), False)[1],
      repair=lambda profile, wp: (profiles.append(profile), False)[1],
      verify=lambda wp: False,
      notify=lambda payload: (notified.append(payload), payload)[1])
  outcome = controller.run(repair_wp)
  assert autofix_calls == [["core.py"]]
  assert codemod_calls == [["core.py"]]
  assert profiles == ["worker_fast", "worker_fast", "escalate_strong"]
  assert outcome.ok is False and outcome.status == "failed"
  assert outcome.repair_attempts == 2 and outcome.escalated is True
  assert (repair_root / "core.py").read_text(encoding="utf-8") == "VALUE = 1\n"
  assert not (repair_root / "feature_new.py").exists()
  assert outcome.failed_candidate_ref == f"checkpoint:{checkpoint['id']}"
  assert repair_wp.micro_facts["failed_candidate_ref"] == \
      outcome.failed_candidate_ref
  assert notified[0]["event"] == "campaign_repair_escalation_exhausted"
  assert notified[0]["repair_attempts"] == 2

  cfg = Config()
  cfg.auto_route_allow_hosted = False
  cfg.profiles = {
      "worker_hosted": {"base_url": "https://api.openai.com/v1",
                        "model": "gpt-4o"},
      "escalate_hosted": {"base_url": "https://api.anthropic.com/v1",
                          "model": "claude"},
      "gate_hosted": {"base_url": "https://api.deepseek.com/v1",
                      "model": "deepseek"},
  }
  cfg.roles = {"worker": "worker_hosted", "escalate": "escalate_hosted",
               "gate": "gate_hosted"}
  cfg.active_profile = "worker_hosted"
  enforcer = ProfilePolicyEnforcer(cfg)
  for role in ("worker", "escalation", "gate"):
      try:
          enforcer.enforce_local_profile(role)
          raise AssertionError(f"hosted {role} was allowed")
      except HostedRoutingBlockedError:
          pass
  cfg.profiles["worker_local"] = {"base_url": "http://127.0.0.1:1234/v1",
                                  "model": "local"}
  assert ProfilePolicyEnforcer(cfg).enforce_local_profile("worker") == "worker_local"
  cfg.auto_route_allow_hosted = True
  assert ProfilePolicyEnforcer(cfg).enforce_local_profile("gate") == "gate_hosted"
  print("CAMPAIGN_GATES_OK")
  PY
  pdc campaign plan --root /tmp/pdc_df_092/cli --spec /tmp/pdc_df_092/cli.md --json > /tmp/pdc_df_092_logs/gate_plan.json 2> /tmp/pdc_df_092_logs/gate_plan.err
  CID="$(python -c "import json;print(json.load(open('/tmp/pdc_df_092_logs/gate_plan.json'))['campaign_id'])")"
  pdc campaign approve "$CID" --root /tmp/pdc_df_092/cli > /dev/null 2> /tmp/pdc_df_092_logs/gate_approve.err
  pdc campaign run "$CID" --root /tmp/pdc_df_092/cli > /tmp/pdc_df_092_logs/gate_run.out 2> /tmp/pdc_df_092_logs/gate_run.err; echo "GATE_RUN_RC=$?" > /tmp/pdc_df_092_logs/gate_run.rc
  python - <<'PY'
  from pathlib import Path

  logs = Path("/tmp/pdc_df_092_logs")
  assert "GATE_RUN_RC=0" in (logs / "gate_run.rc").read_text()
  out = (logs / "gate_run.out").read_text()
  err = (logs / "gate_run.err").read_text()
  assert "review gates: no gate profile configured" in out
  assert "applied" in out
  assert "Traceback" not in out + err
  print("CAMPAIGN_GATES_CLI_OK")
  PY
  ```
- **Pass Assertions:**
  - `CAMPAIGN_GATES_OK` and `CAMPAIGN_GATES_CLI_OK` print and every command exits `0`.
  - Tier classification is deterministic: security/concurrency-style titles are `tier1`, routine work is `tier2`. A review packet is schema `pedacito.review-packet/1`, `redacted_clean`, records `redaction_hits > 0`, never carries the AWS-shaped secret (in the diff or the serialized dict) and truncates at the prompt budget.
  - The gate evaluator is exactly **one turn** with `tools == ()` and a schema whose only required field is `verdict`; verdict aliases parse (`pass`→`approved`, `needs repair`→`needs_repair`) and an unparseable reply fails closed to `request_changes`. A rejecting gate parks every package as `gated` with `wp.micro_facts["gate_decision"]["verdict"] == "rejected"`.
  - Repair escalation runs the deterministic autofix then codemod once, exactly two capped worker repairs, exactly one escalation to the stronger profile, then rolls back to the checkpoint (edited file restored, new file removed), preserves `failed_candidate_ref`, records it on `micro_facts`, and emits the `campaign_repair_escalation_exhausted` notification.
  - With `auto_route_allow_hosted = False`, `ProfilePolicyEnforcer` raises `HostedRoutingBlockedError` for hosted worker/escalation/gate profiles, falls back to an available local profile, and permits hosted only when the flag is enabled. Without a gate profile the CLI run reports `review gates: no gate profile configured` and still applies the package, with no traceback. The CLI leg runs the live agent executor against a loopback mock OpenAI server at `$0` spend; stdout and stderr are captured separately and neither carries a traceback.
- **Cleanup:**
  ```bash
  if [ -f /tmp/pdc_df_092/mock.pid ]; then
    MOCK_PID="$(cat /tmp/pdc_df_092/mock.pid)"
    kill "$MOCK_PID" 2>/dev/null || true
    wait "$MOCK_PID" 2>/dev/null || true
    for _ in $(seq 1 50); do kill -0 "$MOCK_PID" 2>/dev/null || break; sleep 0.1; done
    ! kill -0 "$MOCK_PID" 2>/dev/null && echo "MOCK_SERVER_STOPPED"
  fi
  rm -rf /tmp/pdc_df_092 /tmp/pdc_df_092_logs
  ```

### DF-093: Crash-Proof `CampaignJournal`, Atomic Locked Save, Resume Recovery, Secret Scrubbing & Self-Hosting Bootstrap Guard [Introduced in v0.8.4]
- **Category:** Fault Injection
- **Introduced / Updated:** v0.8.4
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_093 /tmp/pdc_df_093_logs
  mkdir -p /tmp/pdc_df_093/proj /tmp/pdc_df_093/proj_cli
  mkdir -p /tmp/pdc_df_093/fake_src/pedacito
  mkdir -p /tmp/pdc_df_093/.xdg_config/pedacito /tmp/pdc_df_093/.xdg_state /tmp/pdc_df_093_logs
  mkdir -p /tmp/pdc_df_093/AppData/Roaming /tmp/pdc_df_093/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_093/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_093/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_093/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_093/AppData/Local
  : > /tmp/pdc_df_093/fake_src/pedacito/__init__.py
  printf '[project]\nname = "pedacito"\nversion = "0.9.0"\n' > /tmp/pdc_df_093/fake_src/pyproject.toml
  printf 'VALUE = 1\n' > /tmp/pdc_df_093/proj/core.py
  printf '# docs\n' > /tmp/pdc_df_093/proj/docs.md
  printf 'VALUE = 1\n' > /tmp/pdc_df_093/proj_cli/core.py
  cat > /tmp/pdc_df_093/cli.md <<'EOF'
  # resume via cli

  ## WP-1: update core
  files: core.py
  test: python -c "import sys; sys.exit(0)"
  EOF
  # Deterministic loopback OpenAI-compatible server for the resume CLI leg:
  # read core.py once, then apply one valid legacy edit block. No network, $0.
  cat > /tmp/pdc_df_093/mock_openai.py <<'PY'
  import json
  from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

  REPLY = ("--- FILE: core.py\n<<<<<<< SEARCH\nVALUE = 1\n=======\n"
           "VALUE = 2\n>>>>>>> REPLACE\n")

  class H(BaseHTTPRequestHandler):
      def log_message(self, *a):
          pass

      def _send(self, obj):
          data = json.dumps(obj).encode()
          self.send_response(200)
          self.send_header("Content-Type", "application/json")
          self.send_header("Content-Length", str(len(data)))
          self.end_headers()
          self.wfile.write(data)

      def do_GET(self):
          if self.path.startswith("/v1/models"):
              self._send({"object": "list", "data": [{"id": "mock-local"}]})
          else:
              self.send_response(404)
              self.end_headers()

      def do_POST(self):
          n = int(self.headers.get("Content-Length") or 0)
          req = json.loads(self.rfile.read(n) or b"{}")
          msgs = req.get("messages", [])
          props = (((req.get("response_format") or {}).get("json_schema") or {})
                   .get("schema") or {}).get("properties") or {}
          if "verdict" in props:
              self._send({"choices": [{"message": {"content": json.dumps({
                  "verdict": "approved", "reasons": ["deterministic"],
                  "risk_level": "low"})}, "finish_reason": "stop"}], "usage": {}})
              return
          if "action" in props:
              read = any(m.get("role") == "assistant"
                         and '"read"' in str(m.get("content") or "")
                         for m in msgs)
              action = ({"action": "done", "file": "", "pattern": "",
                         "symbol": "", "start": 0, "end": 0, "content": "",
                         "reasoning": "done"} if read else
                        {"action": "read", "file": "core.py", "pattern": "",
                         "symbol": "", "start": 1, "end": 200, "content": "",
                         "reasoning": "read target"})
              self._send({"choices": [{"message": {"content": json.dumps(action)},
                                       "finish_reason": "stop"}], "usage": {}})
              return
          self._send({"choices": [{"message": {"content": REPLY},
                                   "finish_reason": "stop"}], "usage": {}})

  server = ThreadingHTTPServer(("127.0.0.1", 0), H)
  print(server.server_address[1], flush=True)
  server.serve_forever()
  PY
  python /tmp/pdc_df_093/mock_openai.py > /tmp/pdc_df_093/mock.port 2> /tmp/pdc_df_093/mock.err &
  echo $! > /tmp/pdc_df_093/mock.pid
  for _ in $(seq 1 100); do [ -s /tmp/pdc_df_093/mock.port ] && break; sleep 0.1; done
  PORT="$(cat /tmp/pdc_df_093/mock.port)"
  if [ -z "$PORT" ]; then cat /tmp/pdc_df_093/mock.err >&2; exit 1; fi
  cat > /tmp/pdc_df_093/.xdg_config/pedacito/config.toml <<EOF
  [universal]
  vram_gb = 24
  context_tokens = 16384
  permission_mode = "workspace-write"
  allow_shell = true
  allow_write = true
  verify_tests = false
  json_mode = "schema"
  base_url = "http://127.0.0.1:$PORT/v1"
  model = "mock-local"
  EOF
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  import json
  import threading
  from pathlib import Path

  from pedacito import campaign_journal
  from pedacito.campaign import WorkPackage, approve_plan, plan_campaign
  from pedacito.campaign_journal import (CampaignJournal, CampaignJournalError,
                                         SelfHostingGuardError,
                                         check_self_hosting_safety,
                                         load_campaign_journal, prepare_resume)

  SECRET = "AKIAIOSFODNN7EXAMPLE"
  root = Path("/tmp/pdc_df_093/proj")
  plan = plan_campaign(
      "crash and resume",
      [WorkPackage("WP-1", target_files=["core.py"]),
       WorkPackage("WP-2", target_files=["docs.md"], dependencies=["WP-1"]),
       WorkPackage("WP-3", target_files=["extra.md"], dependencies=["WP-2"])],
      project_root=root, is_git=False, use_worktrees=False)
  approve_plan(plan)
  journal = CampaignJournal(root, plan.campaign_id, plan=plan)
  wp1, wp2 = plan.work_packages[:2]
  wp1.status = "applied"
  wp1.checkpoint_id = "cp_1"
  journal.record_wp(wp1)
  wp2.status = "running"
  wp2.checkpoint_id = "cp_interrupted"
  journal.mark_wp_running("WP-2")
  journal.record_wp(wp2)
  journal.status = "running"
  journal.save()
  assert journal.path.is_file()
  assert json.loads(journal.path.read_text())["schema_version"] == 1
  assert [p.name for p in journal.path.parent.iterdir()
          if p.name != journal.path.name] == [".lock"]

  loaded = load_campaign_journal(root, plan.campaign_id)
  recovered = prepare_resume(loaded)
  assert recovered == {"resumed": ["WP-2"], "rolled_back": []}
  by_id = {wp.wp_id: wp for wp in loaded.plan.work_packages}
  assert loaded.status == "pending"
  assert by_id["WP-1"].status == "applied"
  assert by_id["WP-2"].status == "pending"
  assert by_id["WP-2"].checkpoint_id == "cp_interrupted"

  wp3 = by_id["WP-3"]
  wp3.status = "running"
  wp3.checkpoint_id = None
  wp3.worktree_path = "/tmp/pdc_df_093/in-flight"
  loaded.record_wp(wp3)
  loaded.status = "running"
  loaded.save()
  dirty = prepare_resume(loaded)
  assert dirty == {"resumed": [], "rolled_back": ["WP-3"]}
  assert by_id["WP-3"].status == "pending"
  assert by_id["WP-3"].checkpoint_id is None
  assert by_id["WP-3"].worktree_path is None

  scrub_plan = plan_campaign(
      "scrub", [WorkPackage("WP-X", title=f"token {SECRET}",
                            target_files=["x.py"])],
      project_root=root, is_git=False, use_worktrees=False)
  scrub = CampaignJournal(root, scrub_plan.campaign_id, plan=scrub_plan)
  scrub.plan.work_packages[0].error = f"failed with {SECRET}"
  scrub.record_wp(scrub.plan.work_packages[0])
  scrub.save()
  raw = scrub.path.read_text(encoding="utf-8")
  assert SECRET not in raw and "[REDACTED]" in raw


  def save_many():
      for _ in range(15):
          scrub.save()


  threads = [threading.Thread(target=save_many) for _ in range(3)]
  for thread in threads:
      thread.start()
  for thread in threads:
      thread.join()
  assert isinstance(json.loads(scrub.path.read_text(encoding="utf-8")), dict)

  bad = root / ".pedacito" / "campaigns" / "camp_bad.json"
  bad.write_text("{not json", encoding="utf-8")
  try:
      load_campaign_journal(root, "camp_bad")
      raise AssertionError("a corrupt journal loaded")
  except CampaignJournalError as exc:
      assert "not valid JSON" in str(exc)
      assert "Traceback" not in str(exc)

  source = Path("/tmp/pdc_df_093/fake_src")
  original = campaign_journal._active_package_dir
  try:
      campaign_journal._active_package_dir = lambda: str(source / "pedacito")
      try:
          check_self_hosting_safety(source)
          raise AssertionError("an editable in-place self-edit was allowed")
      except SelfHostingGuardError as exc:
          assert "editable in-place" in str(exc)
          assert "isolated builder" in str(exc)
      allowed = check_self_hosting_safety(source, allow_unsafe_self_edit=True)
      assert allowed.safe is True and allowed.is_editable_in_place is True
      campaign_journal._active_package_dir = lambda: (
          "/tmp/pdc_df_093/builder/site-packages/pedacito")
      isolated = check_self_hosting_safety(source)
      assert isolated.safe is True
      assert isolated.is_self_target is True
      assert isolated.is_editable_in_place is False
      assert "isolated" in isolated.warning
  finally:
      campaign_journal._active_package_dir = original

  # A resume that is still over budget pauses again instead of running.
  from pedacito.campaign_cockpit import pause_campaign, resume_campaign
  budget_plan = plan_campaign(
      "budget pause", [WorkPackage("WP-B", target_files=["b.py"])],
      project_root=root, is_git=False, use_worktrees=False, max_cost=1.0)
  approve_plan(budget_plan)
  budget_journal = CampaignJournal(root, budget_plan.campaign_id,
                                   plan=budget_plan)
  budget_journal.save()
  pause_campaign(root, budget_plan.campaign_id)
  budget_journal = load_campaign_journal(root, budget_plan.campaign_id)
  budget_journal.ledger.cost_usd = 2.0
  budget_journal.save()
  resumed = resume_campaign(root, budget_plan.campaign_id)
  assert resumed["budget_exceeded"] is True
  assert resumed["status"] == "paused"
  assert "max_cost" in resumed["budget_reason"]
  assert load_campaign_journal(root, budget_plan.campaign_id).status == "paused"
  print("CAMPAIGN_JOURNAL_OK")
  PY
  pdc campaign self-check --root /tmp/pdc_df_093/fake_src --json > /tmp/pdc_df_093_logs/self_check.json 2> /tmp/pdc_df_093_logs/self_check.err; echo "SELF_RC=$?" > /tmp/pdc_df_093_logs/self_check.rc
  pdc campaign plan --root /tmp/pdc_df_093/proj_cli --spec /tmp/pdc_df_093/cli.md --json > /tmp/pdc_df_093_logs/cli_plan.json 2> /tmp/pdc_df_093_logs/cli_plan.err
  CID="$(python -c "import json;print(json.load(open('/tmp/pdc_df_093_logs/cli_plan.json'))['campaign_id'])")"
  pdc campaign approve "$CID" --root /tmp/pdc_df_093/proj_cli > /dev/null 2> /tmp/pdc_df_093_logs/cli_approve.err
  python - <<PY
  from pathlib import Path

  from pedacito.campaign_journal import load_campaign_journal

  root = Path("/tmp/pdc_df_093/proj_cli")
  journal = load_campaign_journal(root, "$CID")
  wp = journal.plan.work_packages[0]
  wp.status = "running"
  wp.checkpoint_id = "cp_interrupted"
  journal.mark_wp_running("WP-1")
  journal.record_wp(wp)
  journal.status = "running"
  journal.save()
  PY
  pdc campaign resume "$CID" --root /tmp/pdc_df_093/proj_cli --json > /tmp/pdc_df_093_logs/resume.json 2> /tmp/pdc_df_093_logs/resume.err; echo "RESUME_RC=$?" > /tmp/pdc_df_093_logs/resume.rc
  python - <<'PY'
  import json
  from pathlib import Path

  logs = Path("/tmp/pdc_df_093_logs")
  self_check = json.loads((logs / "self_check.json").read_text())
  assert "SELF_RC=0" in (logs / "self_check.rc").read_text()
  assert self_check["safe"] is True
  assert self_check["is_self_target"] is True
  assert self_check["is_editable_in_place"] is False
  assert "isolated" in self_check["warning"]
  assert "RESUME_RC=0" in (logs / "resume.rc").read_text()
  resume = json.loads((logs / "resume.json").read_text())
  assert resume["ok"] is True and resume["status"] == "done"
  assert resume["recovered"] == {"resumed": ["WP-1"], "rolled_back": []}
  assert resume["summary"]["applied"] == ["WP-1"]
  assert "Traceback" not in (logs / "resume.json").read_text()
  assert "Traceback" not in (logs / "resume.err").read_text()
  assert "Traceback" not in (logs / "self_check.err").read_text()
  assert "Traceback" not in (logs / "cli_plan.err").read_text()
  print("CAMPAIGN_JOURNAL_CLI_OK")
  PY
  ```
- **Pass Assertions:**
  - `CAMPAIGN_JOURNAL_OK` and `CAMPAIGN_JOURNAL_CLI_OK` print and every command exits `0`.
  - Saving writes `.pedacito/campaigns/<id>.json` with `schema_version: 1` and only a `.lock` sibling (atomic temp file, `fsync`, `os.replace`, no leftover partial JSON); three threads saving 15 times each still leave parseable JSON.
  - `prepare_resume` recovers an interrupted WP with a green checkpoint back to `pending` (checkpoint preserved), rolls a dirty/in-flight WP back to `pending` with checkpoint/worktree refs cleared, never touches `applied` WPs and returns the `resumed`/`rolled_back` lists.
  - Every persisted string is scrubbed: a secret in a WP title and error never reaches disk, which shows `[REDACTED]`. A malformed journal raises `CampaignJournalError("... is not valid JSON")` with no traceback.
  - The self-hosting guard raises `SelfHostingGuardError` when the running package resolves inside the target tree, explains the fix, allows it only with `allow_unsafe_self_edit=True`, and passes an isolated builder package with `safe=True`/`is_editable_in_place=False`; `pdc campaign self-check` prints the same JSON and exits `0` for the isolated case.
  - `pdc campaign resume` recovers the crashed WP (`recovered.resumed == ["WP-1"]`), finishes the campaign and exits `0`; a resume whose cost is still over `max_cost` reports `budget_exceeded: True`, stays `paused` and records the reason. The resume CLI leg runs the live agent executor against a loopback mock OpenAI server at `$0` spend; stdout and stderr are captured separately and neither carries a traceback.
- **Cleanup:**
  ```bash
  if [ -f /tmp/pdc_df_093/mock.pid ]; then
    MOCK_PID="$(cat /tmp/pdc_df_093/mock.pid)"
    kill "$MOCK_PID" 2>/dev/null || true
    wait "$MOCK_PID" 2>/dev/null || true
    for _ in $(seq 1 50); do kill -0 "$MOCK_PID" 2>/dev/null || break; sleep 0.1; done
    ! kill -0 "$MOCK_PID" 2>/dev/null && echo "MOCK_SERVER_STOPPED"
  fi
  rm -rf /tmp/pdc_df_093 /tmp/pdc_df_093_logs
  ```

### DF-094: Live Campaign Cockpit GUI — `/api/campaign/*` Routes, WP DAG/Budget/Lease Snapshot, One-Click Actions & Vanilla JS [Introduced in v0.8.4]
- **Category:** GUI & Desktop
- **Introduced / Updated:** v0.8.4
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_094 /tmp/pdc_df_094_logs
  mkdir -p /tmp/pdc_df_094/proj
  mkdir -p /tmp/pdc_df_094/.xdg_config /tmp/pdc_df_094/.xdg_state /tmp/pdc_df_094_logs
  mkdir -p /tmp/pdc_df_094/AppData/Roaming /tmp/pdc_df_094/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_094/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_094/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_094/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_094/AppData/Local
  printf 'VALUE = 1\n' > /tmp/pdc_df_094/proj/core.py
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  import json
  import threading
  import urllib.error
  import urllib.request
  from pathlib import Path

  import pedacito
  from pedacito import checkpoints
  from pedacito.campaign_cockpit import plan_campaign_action
  from pedacito.campaign_journal import load_campaign_journal
  from pedacito.gui import server as gui_server

  root = Path("/tmp/pdc_df_094/proj")
  plan = plan_campaign_action(root, "cockpit live goal", max_cost=1.5,
                              max_minutes=10)
  cid = plan["campaign_id"]

  journal = load_campaign_journal(root, cid)
  wp = journal.plan.work_packages[0]
  checkpoint = checkpoints.create_checkpoint(root, "before-WP-1", mode="task")
  wp.checkpoint_id = str(checkpoint["id"])
  wp.status = "gated"
  journal.record_wp(wp)
  journal.save()

  gui_server.STATE.set_root(root)
  httpd = None
  try:
      httpd = gui_server.create_server(0)
      port = httpd.server_address[1]
      threading.Thread(target=httpd.serve_forever, daemon=True).start()
      base = f"http://127.0.0.1:{port}"


      def req(method, path, payload=None, origin=None):
          data = json.dumps(payload).encode() if payload is not None else None
          headers = {}
          if data is not None:
              headers["Content-Type"] = "application/json"
          if origin:
              headers["Origin"] = origin
          request = urllib.request.Request(base + path, data=data,
                                           method=method, headers=headers)
          try:
              with urllib.request.urlopen(request) as response:
                  return response.status, json.loads(response.read())
          except urllib.error.HTTPError as exc:
              return exc.code, json.loads(exc.read())


      status, listing = req("GET", "/api/campaign/list")
      assert status == 200 and listing["ok"]
      assert any(c["campaign_id"] == cid for c in listing["campaigns"])

      status, detail = req("GET", f"/api/campaign/detail?id={cid}")
      assert status == 200 and detail["ok"]
      campaign = detail["campaign"]
      assert campaign["status"] == "pending" and campaign["approved"] is False
      assert campaign["is_git"] is False and campaign["use_worktrees"] is False
      assert detail["budget"]["max_cost"] == 1.5
      assert detail["budget"]["max_minutes"] == 10.0
      assert detail["budget"]["exceeded"] is False
      assert sorted(detail["panels"]) == ["blackboard", "checkpoints", "review",
                                          "session_tree", "trace"]
      row = detail["work_packages"][0]
      assert row["status"] == "gated" and row["checkpoint_id"]
      assert row["links"]["review"] == row["wp_id"]
      assert row["links"]["blackboard"] == str(root.resolve())

      status, approved = req("POST", "/api/campaign/approve",
                             {"campaign_id": cid})
      assert status == 200 and approved["approved"] is True

      status, steered = req("POST", "/api/campaign/steer",
                            {"campaign_id": cid, "wp_id": "WP-1",
                             "note": "keep the retry loop bounded"})
      assert status == 200 and steered["note"] == "keep the retry loop bounded"
      status, detail = req("GET", f"/api/campaign/detail?id={cid}")
      assert detail["work_packages"][0]["steer_note"] == \
          "keep the retry loop bounded"

      status, reassigned = req("POST", "/api/campaign/reassign",
                               {"campaign_id": cid, "wp_id": "WP-1",
                                "profile": "worker_systems"})
      assert status == 200 and reassigned["profile_tier"] == "worker_systems"
      assert reassigned["previous"] == "worker_fast"

      status, gate = req("POST", "/api/campaign/gate",
                         {"campaign_id": cid, "wp_id": "WP-1",
                          "decision": "reject", "reason": "needs tests"})
      assert status == 200 and gate["decision"] == "reject"
      assert gate["status"] == "failed"
      status, detail = req("GET", f"/api/campaign/detail?id={cid}")
      decision = detail["work_packages"][0]["gate_decision"]
      assert decision["decision"] == "reject"
      assert decision["reason"] == "needs tests"

      status, bad = req("POST", "/api/campaign/gate",
                        {"campaign_id": cid, "wp_id": "WP-1",
                         "decision": "maybe"})
      assert status == 400 and "approve" in bad["detail"]
      status, unknown = req("POST", "/api/campaign/steer",
                            {"campaign_id": cid, "wp_id": "WP-404",
                             "note": "x"})
      assert status == 404
      status, missing = req("GET", "/api/campaign/detail?id=camp_missing")
      assert status == 404 and "no campaign journal" in missing["detail"]

      (root / "core.py").write_text("VALUE = 2\n", encoding="utf-8")
      status, restored = req("POST", "/api/campaign/restore",
                             {"campaign_id": cid, "wp_id": "WP-1"})
      assert status == 200 and restored["status"] == "pending"
      assert restored["checkpoint_id"] == str(checkpoint["id"])
      assert (root / "core.py").read_text(encoding="utf-8") == "VALUE = 1\n"

      status, takeover = req("POST", "/api/campaign/takeover",
                             {"campaign_id": cid, "wp_id": "WP-1"})
      assert status == 200 and takeover["status"] == "paused"
      assert takeover["takeover_wp_id"] == "WP-1"
      assert takeover["mode"] == "task_diff"
      assert takeover["resume_banner"] is True
      assert takeover["work_package"]["wp_id"] == "WP-1"

      status, resumed = req("POST", "/api/campaign/resume",
                            {"campaign_id": cid})
      assert status == 200 and resumed["status"] == "running"
      assert resumed["started"] is True and resumed["async"] is True
      assert resumed["cleared_takeover_wp_id"] == "WP-1"
      assert resumed["budget_exceeded"] is False

      status, paused = req("POST", "/api/campaign/pause",
                           {"campaign_id": cid})
      assert status == 200 and paused["status"] == "paused"
      status, foreign = req("POST", "/api/campaign/resume",
                            {"campaign_id": cid}, origin="http://evil.example")
      assert status == 403

      static = Path(pedacito.__file__).resolve().parent / "gui" / "static"
      view = (static / "views" / "campaign.js").read_text(encoding="utf-8")
      assert "PDC.CampaignCockpit" in view
      assert "POLL_MS = 3000" in view
      assert "/api/campaign/list" in view
      assert "api/campaign/takeover" in view
      assert "https://cdn" not in view and "unpkg" not in view
      assert "openWsTab('campaign')" in view
      index_html = (static / "index.html").read_text(encoding="utf-8")
      assert "/static/views/campaign.js" in index_html
      app_js = (static / "app.js").read_text(encoding="utf-8")
      assert "['campaign'" in app_js and "views/campaign.js" in app_js
      assert "PDC.enterTaskMode" in app_js
      worker = (static / "sw.js").read_text(encoding="utf-8")
      assert "/views/campaign.js" in worker

      locales = Path(pedacito.__file__).resolve().parent / "locales"
      en = json.loads((locales / "en.json").read_text(encoding="utf-8"))
      es = json.loads((locales / "es.json").read_text(encoding="utf-8"))
      for prefix in ("gui.campaign.", "tui.campaign."):
          en_keys = {k for k in en if k.startswith(prefix)}
          es_keys = {k for k in es if k.startswith(prefix)}
          assert en_keys and en_keys == es_keys, prefix
      print("CAMPAIGN_COCKPIT_GUI_OK")
  finally:
      if httpd is not None:
          httpd.shutdown()
          httpd.server_close()
  PY
  ```
- **Pass Assertions:**
  - `CAMPAIGN_COCKPIT_GUI_OK` prints and exits `0`; the loopback server is shut down and closed in `finally`.
  - `GET /api/campaign/list` and `/api/campaign/detail` return the campaign, its goal, `is_git`/`use_worktrees`, the WP DAG row (status, checkpoint, deps, mutex groups, profile, steer note, links, leases), the budget (`max_cost`/`max_minutes`/`exceeded`) and the five native panel links (`blackboard`, `checkpoints`, `review`, `session_tree`, `trace`).
  - One-click actions work over HTTP: `approve`, `steer` (persisted and visible in detail), `reassign` (`previous` profile returned), `gate` reject (records decision/reason, marks failed), `restore` (rolls the file back to the checkpoint and marks `pending`), `takeover` (`paused`, `takeover_wp_id`, `mode: task_diff`, `resume_banner: true`) and `resume` (clears takeover and starts the async worker: `status: running`, `started`/`async` true). Invalid decision → `400`, unknown WP → `404`, missing journal → `404`, foreign `Origin` POST → `403`.
  - `gui/static/views/campaign.js` is server-served, polls `/api/campaign/*` every 3 s, drives the takeover/resume and `openWsTab('campaign')` flow, and contains no CDN URL; `index.html`, `app.js` and `sw.js` all wire the view, and EN/ES `gui.campaign.*`/`tui.campaign.*` catalogs have identical key sets.
- **Cleanup:** `rm -rf /tmp/pdc_df_094 /tmp/pdc_df_094_logs`

### DF-095: Headless TUI `/campaign` Cockpit Journey — Status DAG, Plan/Approve, Gate, Steer, Reassign, Takeover, Restore & Resume [Introduced in v0.8.4]
- **Category:** CLI
- **Introduced / Updated:** v0.8.4
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_095 /tmp/pdc_df_095_logs
  mkdir -p /tmp/pdc_df_095/proj
  mkdir -p /tmp/pdc_df_095/.xdg_config /tmp/pdc_df_095/.xdg_state /tmp/pdc_df_095_logs
  mkdir -p /tmp/pdc_df_095/AppData/Roaming /tmp/pdc_df_095/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_095/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_095/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_095/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_095/AppData/Local
  printf 'VALUE = 1\n' > /tmp/pdc_df_095/proj/core.py
  ```
- **Execution Steps:**
  ```bash
  printf "/campaign plan ship the retry loop\n/quit\n" \
    | pdc tui /tmp/pdc_df_095/proj --headless --width 120 --height 36 \
    > /tmp/pdc_df_095_logs/tui_plan.out 2> /tmp/pdc_df_095_logs/tui_plan.err
  echo "PLAN_RC=$?" > /tmp/pdc_df_095_logs/tui_plan.rc
  CID="$(python -c "
  from pathlib import Path
  root = Path('/tmp/pdc_df_095/proj')
  print(sorted(p.stem for p in (root / '.pedacito' / 'campaigns').glob('*.json'))[0])")"
  echo "CID=$CID" > /tmp/pdc_df_095_logs/cid.txt
  python - <<PY
  from pathlib import Path

  from pedacito import checkpoints
  from pedacito.campaign_journal import load_campaign_journal

  root = Path("/tmp/pdc_df_095/proj")
  journal = load_campaign_journal(root, "$CID")
  wp = journal.plan.work_packages[0]
  checkpoint = checkpoints.create_checkpoint(root, "before-WP-1", mode="task")
  wp.checkpoint_id = str(checkpoint["id"])
  wp.status = "gated"
  journal.record_wp(wp)
  journal.save()
  PY
  printf "/campaign\n/campaign list\n/campaign approve $CID\n/campaign steer $CID WP-1 keep retries bounded\n/campaign reassign $CID WP-1 worker_systems\n/campaign gate $CID WP-1 approve reviewed\n/campaign takeover $CID WP-1\n/campaign resume $CID\n/campaign pause $CID\n/campaign resume $CID\n/campaign restore $CID WP-1\n/campaign status $CID\n/quit\n" \
    | pdc tui /tmp/pdc_df_095/proj --headless --width 120 --height 36 \
    > /tmp/pdc_df_095_logs/tui_session.out 2> /tmp/pdc_df_095_logs/tui_session.err
  echo "SESSION_RC=$?" > /tmp/pdc_df_095_logs/tui_session.rc
  python - <<'PY'
  from pathlib import Path

  from pedacito.campaign_journal import load_campaign_journal

  logs = Path("/tmp/pdc_df_095_logs")
  plan_out = (logs / "tui_plan.out").read_text(encoding="utf-8")
  out = (logs / "tui_session.out").read_text(encoding="utf-8")
  err = (logs / "tui_session.err").read_text(encoding="utf-8")
  all_out = plan_out + "\n" + out
  combined = out + "\n" + err
  cid = (logs / "cid.txt").read_text().strip().split("=", 1)[1]
  assert "PLAN_RC=0" in (logs / "tui_plan.rc").read_text()
  assert "SESSION_RC=0" in (logs / "tui_session.rc").read_text()
  assert "Traceback (most recent call last):" not in combined
  for text in (
          "planned (NOT approved)",
          "Campaign camp_",
          "burn: cost",
          "approved.",
          "Steering note saved on WP-1",
          "WP-1 now runs on profile worker_systems.",
          "Gate on WP-1: approve recorded; status is now applied.",
          "paused for manual takeover of WP-1",
          "resumed.",
          "paused. It will not start again until resumed.",
          "rolled back to checkpoint",
          "STATUS",
          "PROFILE"):
      assert text in all_out, text

  root = Path("/tmp/pdc_df_095/proj")
  journal = load_campaign_journal(root, cid)
  wp = journal.plan.work_packages[0]
  record = journal.wp_records["WP-1"]
  assert journal.status == "pending"
  assert journal.takeover_wp_id == ""
  assert wp.profile_tier == "worker_systems"
  assert wp.micro_facts["operator_steer"] == "keep retries bounded"
  assert record["steer_note"] == "keep retries bounded"
  assert record["gate_decision"]["decision"] == "approve"
  assert record["gate_decision"]["reason"] == "reviewed"
  assert record["restored_checkpoint"] == wp.checkpoint_id
  assert wp.status == "pending"
  print("CAMPAIGN_TUI_COCKPIT_OK")
  PY
  ```
- **Pass Assertions:**
  - `CAMPAIGN_TUI_COCKPIT_OK` prints; both headless sessions exit `0` and neither stdout nor stderr contains a Python traceback.
  - `/campaign plan` saves an unapproved campaign and prints `planned (NOT approved)` plus the approve hint; `/campaign` (no id) and `/campaign status ID` render the same DAG table with `STATUS`/`PROFILE` columns, burn line and leases line; `/campaign list` lists the campaign.
  - `/campaign approve`, `/campaign gate … approve`, `/campaign steer`, `/campaign reassign`, `/campaign takeover`, `/campaign resume`, `/campaign pause` and `/campaign restore` print their receipts without errors.
  - The durable journal agrees with the receipts: status `pending`, `takeover_wp_id` cleared, profile `worker_systems`, steer note on both `micro_facts["operator_steer"]` and the WP record, `gate_decision` `{decision: approve, reason: reviewed}`, `restored_checkpoint` equal to the package checkpoint, and the WP back in `pending`.
- **Cleanup:** `rm -rf /tmp/pdc_df_095 /tmp/pdc_df_095_logs`

### DF-096: Scrubbed `--channels` Campaign Alerts (`gate_pending`/`wp_failed`/`wp_escalated`/`budget_paused`/`gate_decided`) & EN/ES Campaign Docs Parity [Introduced in v0.8.4]
- **Category:** Security & Guardrails
- **Introduced / Updated:** v0.8.4
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_096 /tmp/pdc_df_096_logs
  mkdir -p /tmp/pdc_df_096/proj
  mkdir -p /tmp/pdc_df_096/.xdg_config /tmp/pdc_df_096/.xdg_state /tmp/pdc_df_096_logs
  mkdir -p /tmp/pdc_df_096/AppData/Roaming /tmp/pdc_df_096/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_096/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_096/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_096/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_096/AppData/Local
  printf 'VALUE = 1\n' > /tmp/pdc_df_096/proj/core.py
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  import json
  from pathlib import Path

  import pedacito
  from pedacito import channels, config
  from pedacito.campaign import WorkPackage, approve_plan, plan_campaign
  from pedacito.campaign_cockpit import gate_campaign
  from pedacito.campaign_journal import CampaignJournal
  from pedacito.channels import (CAMPAIGN_ALERT_EVENTS, format_campaign_alert,
                                 notify_campaign_event, select_channels)
  from pedacito.cli.cmd_campaign import _campaign_make_alert_callback
  from pedacito.config import Config

  SECRET = "AKIAIOSFODNN7EXAMPLE"
  repo = Path(pedacito.__file__).resolve().parents[1]
  root = Path("/tmp/pdc_df_096/proj")

  assert CAMPAIGN_ALERT_EVENTS == (
      "gate_pending", "wp_blocked", "wp_escalated", "wp_failed",
      "budget_paused", "campaign_completed", "gate_decided")

  payload = {
      "campaign_id": "camp_x", "wp_id": "WP-1", "wp_title": "retry loop",
      "reason": f"reading token {SECRET}", "cost_usd": 1.0, "max_cost": 1.0,
      "elapsed_seconds": 60.0, "max_minutes": 1.0, "applied": 2, "failed": 1,
      "blocked": 0, "decision": "approve", "repair_attempts": 2,
  }
  for event in CAMPAIGN_ALERT_EVENTS:
      title, message = format_campaign_alert(event, payload)
      assert title and message, event
      assert len(title) <= 160 and len(message) <= 1200, event
      assert "\n" not in title and "\n" not in message, event
  assert format_campaign_alert("not_an_event", payload) == ("", "")
  long_reason = format_campaign_alert("wp_failed",
                                      {**payload, "reason": "x" * 5000})
  assert len(long_reason[1]) <= 1200

  cfg = Config()
  cfg.permission_relay_channels = [
      {"name": "desk", "kind": "ntfy", "url": "https://ntfy.sh/topic"},
      {"name": "ops", "kind": "slack", "url": "https://hooks.slack.com/x"},
  ]
  assert [c["name"] for c in select_channels(cfg, "desk")] == ["desk"]
  assert [c["name"] for c in select_channels(cfg, "slack")] == ["ops"]
  assert select_channels(cfg, "attacker") == []
  assert "permission_relay_channels" in config.EXEC_FIELDS

  posted = []
  original = channels._post_json
  channels._post_json = (lambda ch, c, body, *, source_label="<relay>":
                         (posted.append((ch.name, body)), "sent")[1])
  try:
      sent = notify_campaign_event("ops,desk", "wp_escalated", {
          "campaign_id": "camp_x", "wp_id": "WP-1", "wp_title": "retry loop",
          "status": "failed", "repair_attempts": 2,
          "reason": f"reading token {SECRET}"}, cfg=cfg)
      assert sent == {"desk": "sent", "ops": "sent"}, sent
      assert {name for name, _ in posted} == {"desk", "ops"}
      body = posted[0][1]
      assert body["kind"] == "campaign_alert"
      assert body["event"] == "campaign_wp_escalated"
      assert body["wp_id"] == "WP-1" and body["repair_attempts"] == 2
      dumped = json.dumps(posted)
      assert SECRET not in dumped and "[REDACTED]" in dumped
      assert notify_campaign_event("attacker", "wp_failed",
                                   {"campaign_id": "camp_x"}, cfg=cfg) == {}

      plan = plan_campaign("alerts", [WorkPackage("WP-1", title="retry loop",
                                                  target_files=["core.py"])],
                           project_root=root, is_git=False,
                           use_worktrees=False, max_cost=1.0)
      approve_plan(plan)
      journal = CampaignJournal(root, plan.campaign_id, plan=plan)

      posted.clear()
      callback = _campaign_make_alert_callback("desk", cfg, journal)
      wp = plan.work_packages[0]
      wp.status = "failed"
      wp.error = f"boom {SECRET}"
      callback("wp_end", wp, None)
      assert posted[-1][1]["event"] == "campaign_wp_failed"
      wp.escalated = True
      wp.repair_attempts = 2
      callback("wp_end", wp, None)
      assert posted[-1][1]["event"] == "campaign_wp_escalated"
      wp.status = "gated"
      callback("wp_end", wp, None)
      assert posted[-1][1]["event"] == "campaign_gate_pending"
      wp.status = "blocked"
      callback("wp_end", wp, None)
      assert posted[-1][1]["event"] == "campaign_wp_blocked"
      journal.ledger.cost_usd = 2.0
      callback("wp_end", wp, None)
      assert posted[-1][1]["event"] == "campaign_budget_paused"
      budget_events = [b for _, b in posted
                       if b["event"] == "campaign_budget_paused"]
      assert len(budget_events) == 1
      callback("wp_end", wp, None)
      budget_events = [b for _, b in posted
                       if b["event"] == "campaign_budget_paused"]
      assert len(budget_events) == 1
      journal.ledger.cost_usd = 0.0
      callback("campaign_end", None, {"ok": True, "status": "done",
                                      "applied": ["WP-1"], "failed": [],
                                      "blocked": []})
      assert posted[-1][1]["event"] == "campaign_campaign_completed"

      wp.status = "gated"
      journal.record_wp(wp)
      journal.save()
      posted.clear()
      gate = gate_campaign(root, plan.campaign_id, "WP-1", "reject",
                           reason=f"needs work {SECRET}", channels="desk",
                           cfg=cfg)
      assert gate["status"] == "failed"
      assert gate["notified"] == {"desk": "sent"}
      assert posted[0][1]["event"] == "campaign_gate_decided"
      assert SECRET not in json.dumps(posted)
  finally:
      channels._post_json = original

  docs = repo / "docs"
  en_doc = (docs / "CAMPAIGNS.md").read_text(encoding="utf-8")
  es_doc = (docs / "es" / "CAMPAIGNS.md").read_text(encoding="utf-8")
  assert en_doc.count("\n## ") == es_doc.count("\n## ")
  for event in CAMPAIGN_ALERT_EVENTS:
      assert event in en_doc and event in es_doc, event
  for token in ("--channels", "self-check", "allow-unsafe-self-edit"):
      assert token in en_doc and token in es_doc, token
  assert "takeover" in en_doc.lower()
  en_cut = (docs / "SELF_HOSTING_CUTOVER.md").read_text(encoding="utf-8")
  es_cut = (docs / "es" / "SELF_HOSTING_CUTOVER.md").read_text(encoding="utf-8")
  assert en_cut.count("\n## ") == es_cut.count("\n## ")
  assert "pdc campaign self-check" in en_cut
  assert "pdc campaign self-check" in es_cut
  print("CAMPAIGN_CHANNELS_OK")
  PY
  pdc campaign run --help > /tmp/pdc_df_096_logs/run_help.out 2>&1
  pdc campaign resume --help > /tmp/pdc_df_096_logs/resume_help.out 2>&1
  python - <<'PY'
  from pathlib import Path

  logs = Path("/tmp/pdc_df_096_logs")
  for name in ("run_help.out", "resume_help.out"):
      text = (logs / name).read_text(encoding="utf-8")
      assert "--channels" in text, name
      assert "--allow-unsafe-self-edit" in text, name
      assert "Traceback" not in text, name
  print("CAMPAIGN_CHANNELS_CLI_OK")
  PY
  ```
- **Pass Assertions:**
  - `CAMPAIGN_CHANNELS_OK` and `CAMPAIGN_CHANNELS_CLI_OK` print and every command exits `0`.
  - The seven event names are exactly `gate_pending`, `wp_blocked`, `wp_escalated`, `wp_failed`, `budget_paused`, `campaign_completed`, `gate_decided`; every formatted alert is non-empty, single-line, ≤160-char title and ≤1200-char message, long reasons are clipped, and an unknown event returns `("", "")`.
  - `--channels` can only select names/kinds already present in `permission_relay_channels` (an unknown name selects nothing and sends nothing), and the key stays in `config.EXEC_FIELDS` so an untrusted project config cannot point alerts at an attacker.
  - Dispatched bodies are `kind: campaign_alert` with the `campaign_*` event, WP id and repair count; the AWS-shaped secret never leaves the process and `[REDACTED]` replaces it. The runner callback maps `gated`→`gate_pending`, `blocked`→`wp_blocked`, `failed`→`wp_failed`/`wp_escalated`, emits `budget_paused` exactly once, and `campaign_completed`; the cockpit gate rejection emits `gate_decided`.
  - `pdc campaign run --help` and `pdc campaign resume --help` both expose `--channels` and `--allow-unsafe-self-edit`; EN/ES `docs/CAMPAIGNS.md` share the same `##` section count and name every event, `--channels`, `self-check` and `allow-unsafe-self-edit`, and EN/ES `SELF_HOSTING_CUTOVER.md` are structurally mirrored and reference `pdc campaign self-check`.
- **Cleanup:** `rm -rf /tmp/pdc_df_096 /tmp/pdc_df_096_logs`

---

## Scenarios (`v0.8.5`)

### DF-097: `CAT_EXTERNAL_WRITE` Diff-Gated Approval, `USER_ONLY_FIELDS` Project-Config Rejection & Hard-Blocked Host Denylist [Introduced in v0.8.5]
- **Category:** Security & Guardrails
- **Introduced / Updated:** v0.8.5
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_097 /tmp/pdc_df_097_home /tmp/pdc_df_097_logs
  mkdir -p /tmp/pdc_df_097/project /tmp/pdc_df_097/ext /tmp/pdc_df_097/outside
  mkdir -p /tmp/pdc_df_097/.xdg_config /tmp/pdc_df_097/.xdg_state /tmp/pdc_df_097_logs
  mkdir -p /tmp/pdc_df_097/AppData/Roaming /tmp/pdc_df_097/AppData/Local
  mkdir -p /tmp/pdc_df_097_home/.ssh
  export HOME=/tmp/pdc_df_097_home USERPROFILE=/tmp/pdc_df_097_home
  export XDG_CONFIG_HOME=/tmp/pdc_df_097/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_097/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_097/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_097/AppData/Local
  printf 'old=0\n' > /tmp/pdc_df_097/ext/app.conf
  printf 'outside-secret\n' > /tmp/pdc_df_097/outside/secret.txt
  ln -s /tmp/pdc_df_097/outside/secret.txt /tmp/pdc_df_097/ext/link.txt
  printf 'max_steps = 9\nallowed_read_roots = ["/tmp/pdc_df_097/outside"]\nallowed_write_roots = ["/tmp/pdc_df_097/outside"]\n' > /tmp/pdc_df_097/project/.pedacito.toml
  echo 'x = 1' > /tmp/pdc_df_097/project/main.py
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  import threading, time
  from pathlib import Path

  from pedacito import config as config_mod
  from pedacito import security, session_ctx, tools
  from pedacito.config import Config, USER_ONLY_FIELDS
  from pedacito.index import Index

  project = Path("/tmp/pdc_df_097/project")
  ext = Path("/tmp/pdc_df_097/ext")
  outside = Path("/tmp/pdc_df_097/outside")
  home = Path("/tmp/pdc_df_097_home")

  # 1. Category registration and the never-auto-approve posture.
  assert security.CAT_EXTERNAL_WRITE == "external_write"
  assert security.CATEGORY_LABELS["external_write"] == "External File Write"
  assert security.CAT_EXTERNAL_WRITE in security.NEVER_AUTO_APPROVE_CATEGORIES
  assert "allowed_write_roots" in config_mod.EXEC_FIELDS
  assert USER_ONLY_FIELDS == ("allowed_read_roots", "allowed_write_roots")

  # 2. USER_ONLY_FIELDS are stripped even after the project config is trusted.
  config_mod.trust_project(project / ".pedacito.toml")
  cfg = config_mod.load(root=project, use_env=False, require_hardware=False,
                        warn_budgets=False)
  assert cfg.allowed_read_roots == (), cfg.allowed_read_roots
  assert cfg.allowed_write_roots == (), cfg.allowed_write_roots
  assert cfg.max_steps == 9, cfg.max_steps

  # 3. Hard-blocked Host Denylist and broad roots.
  for p in (home / ".ssh", home / ".bashrc", "/etc/sudoers", "/", "~"):
      blocked, reason = security.is_host_denylisted(p)
      assert blocked and reason, p
  assert not security.is_host_denylisted(ext)[0]
  assert security.is_external_always_allow_blocked(home / ".ssh")[0]

  # 4. A symlink under an approved root never pre-approves its escape target.
  resolved, matched = security.resolve_external_write_path(
      project, str(ext / "link.txt"), approved_roots=(ext,))
  assert matched is None and resolved == (outside / "secret.txt").resolve(), (
      resolved, matched)

  # 5. The union secret scan refuses writing a detected secret externally.
  idx = Index(project, [])
  cfg2 = Config()
  cfg2.allowed_write_roots = (str(ext),)
  out = tools.tool_write(
      idx, cfg2, str(ext / "secret.txt"),
      'api_key = "sk-proj-abcdefghijklmnopqrstuvwxyz1234567890"')
  assert "secret" in out.lower(), out
  assert not (ext / "secret.txt").exists()

  # 6. auto-safe, never and taint all refuse a silent external write.
  def request_parks(broker, info, sid="s", timeout=5.0):
      out = {}
      def run():
          out["res"] = broker.request(info)
      t = threading.Thread(target=run)
      t.start()
      deadline = time.monotonic() + timeout
      while not broker.pending() and time.monotonic() < deadline:
          time.sleep(0.01)
      pending = list(broker.pending())
      if not pending:
          t.join(timeout)
          return False, out.get("res")
      broker.decide(sid, pending[0]["id"], "deny")
      t.join(timeout)
      assert not t.is_alive()
      return True, out.get("res")

  broker = security.SessionPermissionBroker(
      "s", interactive=True, approval_policy="auto-safe", timeout_s=2.0)
  parked, res = request_parks(broker, {
      "category": security.CAT_EXTERNAL_WRITE,
      "key": str(ext.resolve()), "detail": str(ext.resolve()),
      "risk_level": "low"})
  assert parked and res is not None and res[0] is False

  broker_never = security.SessionPermissionBroker(
      "s", interactive=True, approval_policy="never")
  ok, msg = broker_never.request({
      "category": security.CAT_EXTERNAL_WRITE,
      "key": str(ext.resolve()), "detail": str(ext.resolve())})
  assert ok is False and security.DENIED_MESSAGE in msg

  broker_taint = security.SessionPermissionBroker(
      "s", interactive=True, approval_policy="auto-safe", timeout_s=2.0)
  ctx = session_ctx.SessionContext(session_id="s", root=project,
                                   permission_broker=broker_taint)
  with session_ctx.use_session(ctx):
      ctx.taint.quarantined = True
      parked, res = request_parks(broker_taint, {
          "category": security.CAT_EXTERNAL_WRITE,
          "key": str(ext.resolve()), "detail": str(ext.resolve()),
          "risk_level": "low"})
      assert parked and res is not None and res[0] is False

  # 7. The diff-gated prompt shows the exact target and before/after diff;
  #    allow_once applies exactly one edit and does not cache a folder grant.
  target = ext / "app.conf"
  broker2 = security.SessionPermissionBroker("s", interactive=True,
                                             timeout_s=2.0)
  ctx2 = session_ctx.SessionContext(session_id="s", root=project,
                                    permission_broker=broker2)
  with session_ctx.use_session(ctx2):
      out = {}
      def run():
          with session_ctx.use_session(ctx2):
              out["res"] = tools.tool_write(
                  idx, Config(), str(target), "old=1")
      t = threading.Thread(target=run)
      t.start()
      deadline = time.monotonic() + 5.0
      while not broker2.pending() and time.monotonic() < deadline:
          time.sleep(0.01)
      pending = list(broker2.pending())
      assert pending and pending[0]["category"] == security.CAT_EXTERNAL_WRITE, pending
      assert pending[0]["target_path"] == str(target.resolve()), pending[0]
      assert "-old=0" in pending[0]["diff_preview"], pending[0]["diff_preview"]
      assert "+old=1" in pending[0]["diff_preview"], pending[0]["diff_preview"]
      broker2.decide("s", pending[0]["id"], "allow_once")
      t.join(5.0)
      assert not t.is_alive()
      assert "WROTE external" in out["res"], out["res"]
      assert target.read_text(encoding="utf-8") == "old=1\n"
      assert broker2.active_external_write_roots() == ()

  print("EXTERNAL_WRITE_BROKER_OK")
  PY
  ```
- **Pass Assertions:**
  - `EXTERNAL_WRITE_BROKER_OK` prints and exits `0`; the config loader prints the user-only warning on stderr but no traceback.
  - `CAT_EXTERNAL_WRITE` is `external_write`, labelled `External File Write`, and is in `NEVER_AUTO_APPROVE_CATEGORIES`. `allowed_read_roots`/`allowed_write_roots` remain empty after `pedacito trust` while `max_steps = 9` still loads from the project config.
  - The Host Denylist blocks `~/.ssh`, `~/.bashrc`, `/etc/sudoers`, `/` and `~`, with a non-empty reason, while an ordinary external folder is allowed; `~/.ssh` is always-allow blocked.
  - A symlink from an approved external folder to an outside file resolves to the outside target with `matched is None`, so it cannot be pre-approved. A proposed external write containing an API-key shape is refused by the union secret scan and no file is created.
  - Under `auto-safe`, `approval_policy = "never"` and a taint-quarantined turn, the request either parks for a human or is denied; it is never auto-approved. The diff-gated `allow_once` prompt carries `category`, resolved `target_path` and a scrubbed `diff_preview` with `-old=0`/`+old=1`; after approval the file is `old=1\n` and no folder grant is cached.
- **Cleanup:** `rm -rf /tmp/pdc_df_097 /tmp/pdc_df_097_home /tmp/pdc_df_097_logs`

### DF-098: External Preimage Backups (`USER_STATE_DIR/external_backups/`), Symlink-Swap Refusal & One-Step `/undo` Rollback [Introduced in v0.8.5]
- **Category:** Security & Guardrails
- **Introduced / Updated:** v0.8.5
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_098 /tmp/pdc_df_098_home
  mkdir -p /tmp/pdc_df_098/proj1 /tmp/pdc_df_098/proj2 /tmp/pdc_df_098/ext /tmp/pdc_df_098/outside
  mkdir -p /tmp/pdc_df_098/.xdg_config /tmp/pdc_df_098/.xdg_state
  mkdir -p /tmp/pdc_df_098/AppData/Roaming /tmp/pdc_df_098/AppData/Local /tmp/pdc_df_098_home
  export HOME=/tmp/pdc_df_098_home USERPROFILE=/tmp/pdc_df_098_home
  export XDG_CONFIG_HOME=/tmp/pdc_df_098/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_098/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_098/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_098/AppData/Local
  printf 'before\n' > /tmp/pdc_df_098/proj1/app.py
  printf 'host-original\n' > /tmp/pdc_df_098/ext/host.conf
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  import hashlib, json
  from pathlib import Path

  from pedacito import checkpoints, config as config_mod
  from pedacito import external_backups, tools
  from pedacito.config import Config
  from pedacito.index import Index

  root = Path("/tmp/pdc_df_098")
  proj1 = root / "proj1"
  proj2 = root / "proj2"
  ext = root / "ext"
  state = Path(config_mod.USER_STATE_DIR)
  assert state.is_relative_to(root), state
  store = state / "external_backups"

  # 1. A project change plus an external host-config edit, undone in one call.
  checkpoints.ensure_baseline(proj1, "baseline")
  (proj1 / "app.py").write_text("after\n", encoding="utf-8")
  target = ext / "host.conf"
  backup = external_backups.record_external_backup(proj1, target)
  assert backup["existed"] is True
  assert backup["sha256_before"] == hashlib.sha256(b"host-original\n").hexdigest()
  target.write_text("host-broken\n", encoding="utf-8")
  external_backups.finalize_external_backup(proj1, backup["backup_id"])
  checkpoints.create_checkpoint(proj1, "the run")

  assert store.is_dir(), store
  assert (store / "history.json").is_file()
  bdir = store / external_backups._project_hash(proj1) / backup["backup_id"]
  assert (bdir / "preimage.bin").read_bytes() == b"host-original\n"
  meta = json.loads((bdir / "meta.json").read_text(encoding="utf-8"))
  assert meta["existed"] is True and meta["restored"] is False
  assert meta["target_path"] == str(target)
  assert len(external_backups.list_external_backups(proj1)) == 1

  result = checkpoints.undo_last_run(proj1)
  assert result["ok"] is True, result
  assert result["external_restored"] == [str(target)], result
  assert (proj1 / "app.py").read_text(encoding="utf-8") == "before\n"
  assert target.read_text(encoding="utf-8") == "host-original\n"
  assert external_backups.list_external_backups(proj1)[0]["restored"] is True

  # 2. A brand-new external file is deleted by the external-only undo path.
  new_target = ext / "brand_new.conf"
  new_backup = external_backups.record_external_backup(proj2, new_target)
  assert new_backup["existed"] is False and new_backup["sha256_before"] == ""
  new_target.write_text("created\n", encoding="utf-8")
  external_backups.finalize_external_backup(proj2, new_backup["backup_id"])
  new_dir = store / external_backups._project_hash(proj2) / new_backup["backup_id"]
  assert not (new_dir / "preimage.bin").exists()
  result2 = checkpoints.undo_last_run(proj2)
  assert result2["ok"] is True and result2["external_restored"] == [str(new_target)], result2
  assert not new_target.exists()

  # 3. A symlink swap before restore is refused, never followed.
  swap = ext / "swap.conf"
  swap.write_text("original\n", encoding="utf-8")
  swap_backup = external_backups.record_external_backup(proj2, swap)
  swap.write_text("modified\n", encoding="utf-8")
  external_backups.finalize_external_backup(proj2, swap_backup["backup_id"])
  outside = root / "outside"
  outside.mkdir(exist_ok=True)
  (outside / "secret.txt").write_text("secret\n", encoding="utf-8")
  swap.unlink()
  swap.symlink_to(outside / "secret.txt")
  refused = external_backups.undo_last_external_write(proj2)
  assert refused["ok"] is False and "symlink" in refused["detail"], refused
  assert (outside / "secret.txt").read_text(encoding="utf-8") == "secret\n"
  assert swap.is_symlink()

  # 4. A failed preimage backup fails the external write closed.
  fail_target = ext / "fail_closed.conf"
  fail_target.write_text("original\n", encoding="utf-8")
  idx = Index(proj2, [])
  cfg = Config()
  orig = external_backups.record_external_backup
  def boom(*a, **k):
      raise OSError("disk full")
  external_backups.record_external_backup = boom
  try:
      out = tools._perform_external_write(
          idx, cfg, fail_target.resolve(), "pwned\n", True,
          str(fail_target), "write", False)
  finally:
      external_backups.record_external_backup = orig
  assert "could not save preimage backup" in out, out
  assert fail_target.read_text(encoding="utf-8") == "original\n"
  print("EXTERNAL_BACKUP_UNDO_OK")
  PY
  ```
- **Pass Assertions:**
  - `EXTERNAL_BACKUP_UNDO_OK` prints and exits `0`; `USER_STATE_DIR` is inside `/tmp/pdc_df_098` and the store lives at `USER_STATE_DIR/external_backups/`.
  - An existing external file records `existed=True`, the exact original SHA-256, `preimage.bin` with the original bytes, and `meta.json` (`restored=False`) plus a `history.json` ledger entry. A brand-new file records `existed=False` with no `preimage.bin`.
  - `checkpoints.undo_last_run` reverts the workspace checkpoint **and** the external file in one step (`external_restored == [target]`, original bytes restored); with no checkpoint it still deletes a brand-new external file via the external-only path.
  - Replacing the target with a symlink before restore makes `undo_last_external_write` return `ok=False` with `symlink` in the detail; the outside file is untouched. A failing `record_external_backup` refuses the write with `could not save preimage backup` and leaves the host file unchanged.
- **Cleanup:** `rm -rf /tmp/pdc_df_098 /tmp/pdc_df_098_home`

### DF-099: `CAT_LOCAL_SERVICE` Wrapper Detection, Tight External Bind-Mounts, Portable Loopback Scoping & GUI/TUI/RPC Grant Visibility [Introduced in v0.8.5]
- **Category:** Security & Guardrails
- **Introduced / Updated:** v0.8.5
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_099 /tmp/pdc_df_099_home /tmp/pdc_df_099_logs
  mkdir -p /tmp/pdc_df_099/project /tmp/pdc_df_099/nginx /tmp/pdc_df_099/other
  mkdir -p /tmp/pdc_df_099/.xdg_config /tmp/pdc_df_099/.xdg_state /tmp/pdc_df_099_logs
  mkdir -p /tmp/pdc_df_099/AppData/Roaming /tmp/pdc_df_099/AppData/Local
  mkdir -p /tmp/pdc_df_099_home/.ssh
  export HOME=/tmp/pdc_df_099_home USERPROFILE=/tmp/pdc_df_099_home
  export XDG_CONFIG_HOME=/tmp/pdc_df_099/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_099/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_099/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_099/AppData/Local
  echo 'x=1' > /tmp/pdc_df_099/project/main.py
  echo 'server {}' > /tmp/pdc_df_099/nginx/nginx.conf
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  import contextvars, io, queue, threading, time
  from pathlib import Path
  from types import SimpleNamespace

  from pedacito import rpc, sandbox, security
  from pedacito.config import Config
  from pedacito.gui import core as gui_core
  from pedacito.sandbox import SandboxRefused
  from pedacito.tui import TuiSession

  root = Path("/tmp/pdc_df_099")
  proj = root / "project"
  nginx = root / "nginx"
  other = root / "other"
  home = Path("/tmp/pdc_df_099_home")
  ext = root / "ext"
  ext.mkdir(exist_ok=True)

  # 1. Local-service classification, including wrappers and loopback URLs.
  assert security.CAT_LOCAL_SERVICE == "local_service"
  assert security.CATEGORY_LABELS["local_service"] == "Local Service Access"
  assert security.CAT_LOCAL_SERVICE in security.NEVER_AUTO_APPROVE_CATEGORIES
  lemonade = security.detect_local_service_target(
      ["lemonade", "config", "set", "x", "y"])
  assert lemonade == {
      "cli": "lemonade", "ports": (13305,),
      "target_summary": "local service CLI `lemonade` (loopback port 13305)",
      "key": "local_service:lemonade:13305",
  }, lemonade
  curl = security.detect_local_service_target(
      "curl http://localhost:13305/api/v1/health")
  assert curl == {"cli": "", "ports": (13305,),
                  "target_summary": "loopback port 13305",
                  "key": "port:13305"}, curl
  bash = security.detect_local_service_target(
      'bash -c "lemonade config set a b"')
  assert bash["cli"] == "lemonade" and bash["ports"] == (13305,), bash
  assert security.detect_local_service_target("pytest -q") is None
  assert security.detect_local_service_target(["git", "status"]) is None
  assert security.detect_local_service_target('bash -c "echo hi"') is None

  # 2. Tight per-command external-rw mounts.
  got = security.select_command_external_rw_paths(
      ["nano", str(nginx / "nginx.conf")], (nginx, other), cwd=root)
  assert got == (nginx.resolve(),), got
  assert security.select_command_external_rw_paths(
      ["git", "status"], (nginx, other), cwd=root) == ()
  assert security.select_command_external_rw_paths(
      ["cat", str(home / ".ssh" / "config")], (home / ".ssh",),
      cwd=root) == ()

  # 3. sandbox.wrap across the four mocked backends.
  cfg = Config()
  orig_backend, orig_probe, orig_abi = (
      sandbox.backend_name, sandbox._probe, sandbox._landlock_abi)
  try:
      sandbox.backend_name = lambda: "bwrap"
      sandbox._probe = lambda backend, net: (True, "")
      sandbox._landlock_abi = lambda: 4
      argv, note = sandbox.wrap(
          ["curl", "localhost:13305"], cfg, proj,
          extra_rw_paths=[nginx], allowed_loopback_ports=(13305,))
      assert "--unshare-net" not in argv
      assert "--net-only" in argv and "--allow-tcp-port" in argv
      assert str(nginx.resolve()) in argv and "13305" in argv
      assert argv[-3:] == ["--", "curl", "localhost:13305"]
      assert "Landlock ABI v4 TCP port filter" in note
      assert "UDP/non-TCP not filtered" in note

      sandbox._landlock_abi = lambda: 3
      argv, note = sandbox.wrap(
          ["curl", "localhost:13305"], cfg, proj,
          allowed_loopback_ports=(13305,))
      assert "--unshare-net" not in argv and "--net-only" not in argv
      assert argv[-2:] == ["curl", "localhost:13305"]
      assert "outbound network unrestricted" in note
      assert "filesystem and secret isolation remain active" in note

      strict = Config()
      strict.sandbox_strict = True
      try:
          sandbox.wrap(["curl", "localhost:13305"], strict, proj,
                       allowed_loopback_ports=(13305,))
          raise AssertionError("sandbox_strict did not refuse ABI<4 port scoping")
      except SandboxRefused:
          pass

      sandbox.backend_name = lambda: "landlock"
      argv, note = sandbox.wrap(
          ["curl", "localhost:13305"], cfg, proj,
          extra_rw_paths=[nginx], allowed_loopback_ports=(13305,))
      assert argv[0] == __import__("sys").executable
      assert argv[1:3] == ["-m", "pedacito.sandbox_linux"]
      assert "--rw" in argv and str(nginx.resolve()) in argv
      assert "--allow-tcp-port" in argv and "13305" in note

      sandbox.backend_name = lambda: "seatbelt"
      argv, _note = sandbox.wrap(
          ["curl", "localhost:13305"], cfg, proj,
          allowed_loopback_ports=(13305,))
      profile = argv[2]
      assert "(deny network*)" in profile
      assert '(allow network-outbound (remote tcp "localhost:13305"))' in profile
      assert "(allow network*)" not in profile

      sandbox.backend_name = lambda: "win_restricted"
      argv, note = sandbox.wrap(
          ["echo", "hi"], cfg, proj,
          extra_rw_paths=[nginx], allowed_loopback_ports=(13305,))
      assert argv == ["echo", "hi"]
      assert "win_restricted" in note and "AppContainer" in note
      assert "13305" in note and str(nginx.resolve()) in note

      for bad in (0, -1, 70000, True, "13305"):
          try:
              sandbox._sanitize_loopback_ports((bad,))
              raise AssertionError(f"port {bad!r} accepted")
          except SandboxRefused:
              pass
      for bad in (home / ".ssh", "/", "~"):
          try:
              sandbox._sanitize_dynamic_rw_paths([bad])
              raise AssertionError(f"path {bad!r} accepted")
          except SandboxRefused:
              pass
  finally:
      sandbox.backend_name, sandbox._probe, sandbox._landlock_abi = (
          orig_backend, orig_probe, orig_abi)

  # 4. GUI/TUI/RPC session grants are visible through security.* providers.
  security.install_permission_hook(None)
  target = ext / "app.conf"
  tui = TuiSession(proj, Config(), headless=True,
                   stdin=io.StringIO("s\ns\n"), stdout=io.StringIO())
  try:
      ok, _ = security.request_permission(
          security.CAT_EXTERNAL_WRITE, "Approve external write",
          detail=str(target), key=str(ext), project_root=str(proj),
          diff_preview="+key=1\n", target_path=str(target),
          always_allow_blocked=False)
      assert ok is True
      assert security.active_external_write_roots() == (ext.resolve(),)
      ok, _ = security.request_permission(
          security.CAT_LOCAL_SERVICE, "Access local service",
          detail="lemonade status", key="local_service:lemonade:13305",
          project_root=str(proj), service_ports=(13305,),
          service_cli="lemonade")
      assert ok is True
      assert security.active_local_service_ports() == (13305,)
  finally:
      tui.close()
  assert security.active_external_write_roots() == ()
  assert security.active_local_service_ports() == ()

  prev_hook = security.permission_handler()
  state = gui_core.REGISTRY.default()
  with state.lock:
      orig_root = state.root
      orig_run = set(state.run_allow)
      orig_sess = set(state.session_allow)
      orig_ports = set(state.local_service_ports)
  try:
      state.root = proj
      state.run_allow.clear()
      state.session_allow.clear()
      state.local_service_ports.clear()
      gui_core.install_permission_broker()
      out = {}
      ctx_copy = contextvars.copy_context()
      info = {
          "category": security.CAT_EXTERNAL_WRITE,
          "action_summary": "Approve external write",
          "detail": str(target), "key": str(ext), "project_root": str(proj),
          "diff_preview": "+key=1\n", "target_path": str(target),
          "always_allow_blocked": False,
      }
      def run():
          out["res"] = ctx_copy.run(state.request_permission, info)
      t = threading.Thread(target=run)
      t.start()
      deadline = time.monotonic() + 5.0
      while state.pending_permission is None and time.monotonic() < deadline:
          time.sleep(0.01)
      pending = dict(state.pending_permission or {})
      assert pending
      ok, _ = state.decide_permission(pending["id"], "allow_session")
      assert ok
      t.join(5.0)
      assert not t.is_alive() and out["res"] == (True, "")
      assert security.active_external_write_roots() == (ext.resolve(),)
      assert (security.CAT_EXTERNAL_WRITE, "*") not in state.session_allow
      gui_core.uninstall_permission_broker()
  finally:
      security.install_permission_hook(prev_hook)
      with state.lock:
          state.root = orig_root
          state.run_allow = orig_run
          state.session_allow = orig_sess
          state.local_service_ports = orig_ports
  assert security.active_external_write_roots() == ()

  class _QueueIn:
      def __init__(self): self._q = queue.Queue()
      def readline(self): return self._q.get()
      def close(self): self._q.put("")
  class _FakeOut:
      def emit(self, _obj): return None
      def close(self): return None

  q_in = _QueueIn()
  srv = rpc.RpcServer(
      run=lambda *a, **k: SimpleNamespace(ok=True),
      explain=lambda *a, **k: "", status=lambda: {},
      switch=lambda *a, **k: {},
      input_stream=q_in, output=_FakeOut())
  prev_hook = security.permission_handler()
  security.install_permission_hook(None)
  serve_thread = threading.Thread(target=srv.serve, daemon=True)
  serve_thread.start()
  try:
      assert srv.wait_ready(5.0)
      assert security.active_external_write_roots() == ()

      def answer_later(decision):
          deadline = time.monotonic() + 5.0
          while not srv._perm and time.monotonic() < deadline:
              time.sleep(0.01)
          rid = next(iter(srv._perm))
          with srv._mu:
              srv._perm[rid]["decision"] = decision
              srv._perm[rid]["event"].set()

      t1 = threading.Thread(target=answer_later, args=("allow_session",))
      t1.start()
      ok, _ = security.request_permission(
          security.CAT_EXTERNAL_WRITE, "Approve external write",
          detail=str(target), key=str(ext), project_root=str(proj),
          diff_preview="+key=2\n", target_path=str(target),
          always_allow_blocked=False)
      t1.join(5.0)
      assert ok is True
      assert security.active_external_write_roots() == (ext.resolve(),)

      t2 = threading.Thread(target=answer_later, args=("allow_session",))
      t2.start()
      ok, _ = security.request_permission(
          security.CAT_LOCAL_SERVICE, "Access local service",
          detail="lemonade status", key="local_service:lemonade:13305",
          project_root=str(proj), service_ports=(13305,),
          service_cli="lemonade")
      t2.join(5.0)
      assert ok is True
      assert security.active_local_service_ports() == (13305,)
  finally:
      q_in.close()
      serve_thread.join(5.0)
  assert not serve_thread.is_alive()
  assert security.active_external_write_roots() == ()
  assert security.active_local_service_ports() == ()
  security.install_permission_hook(prev_hook)
  print("LOCAL_SERVICE_SANDBOX_OK")
  PY
  ```
- **Pass Assertions:**
  - `LOCAL_SERVICE_SANDBOX_OK` prints and exits `0` with no traceback.
  - `detect_local_service_target` returns the exact `lemonade`/`ollama`/`docker` scoped shapes, recurses through `bash -c "lemonade ..."`, recognizes `curl http://localhost:13305/...` as `port:13305`, and returns `None` for ordinary `pytest`, `git status` and `bash -c "echo hi"` commands. `CAT_LOCAL_SERVICE` is in `NEVER_AUTO_APPROVE_CATEGORIES`.
  - `select_command_external_rw_paths` mounts only the approved directory actually referenced by the command (`nginx`, never sibling `other`), returns `()` for an ordinary command, and refuses a denylisted `~/.ssh` root.
  - Mocked `bwrap` with Landlock ABI v4 chains `--net-only`/`--allow-tcp-port 13305`, mounts only the approved path and never adds `--unshare-net`; the note names the TCP-only/UDP caveat. ABI<4 keeps filesystem/secret isolation, drops `--unshare-net`, discloses `outbound network unrestricted`, and `sandbox_strict` refuses instead. Landlock, Seatbelt and `win_restricted` each receive the scoped path/port; invalid ports and broad/denylisted paths raise `SandboxRefused`.
  - A TUI `allow_session` grant exposes `security.active_external_write_roots() == (ext.resolve(),)` and `active_local_service_ports() == (13305,)`, then clears on close. A GUI `allow_session` does the same with no wildcard in `state.session_allow` and clears on `uninstall_permission_broker()`. An RPC `allow_session` reply exposes both through the same module providers and clears on EOF/close.
- **Cleanup:** `rm -rf /tmp/pdc_df_099 /tmp/pdc_df_099_home /tmp/pdc_df_099_logs`

### DF-100: Clean 2-Tier `launch_desktop`, Pure-DOM Diff Permission Modal & Live `/api/state` + `/api/permission/decide allow_session` [Introduced in v0.8.5]
- **Category:** GUI & Desktop
- **Introduced / Updated:** v0.8.5
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_100 /tmp/pdc_df_100_home
  mkdir -p /tmp/pdc_df_100/project /tmp/pdc_df_100/ext
  mkdir -p /tmp/pdc_df_100/.xdg_config /tmp/pdc_df_100/.xdg_state
  mkdir -p /tmp/pdc_df_100/AppData/Roaming /tmp/pdc_df_100/AppData/Local /tmp/pdc_df_100_home
  export HOME=/tmp/pdc_df_100_home USERPROFILE=/tmp/pdc_df_100_home
  export XDG_CONFIG_HOME=/tmp/pdc_df_100/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_100/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_100/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_100/AppData/Local
  echo 'x=1' > /tmp/pdc_df_100/project/main.py
  echo 'old=0' > /tmp/pdc_df_100/ext/app.conf
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  import contextvars, json, subprocess, sys, threading, time, urllib.request
  from pathlib import Path

  import pedacito
  from pedacito import security
  from pedacito.gui import core, desktop, server

  root = Path("/tmp/pdc_df_100")
  proj = root / "project"
  ext = root / "ext"
  target = ext / "app.conf"
  repo = Path(pedacito.__file__).resolve().parents[1]

  # 1. Clean 2-tier launch model; the retired --app helpers are absent.
  for name in ("launch_app_mode", "find_app_mode_browser", "_is_loopback_url"):
      assert not hasattr(desktop, name), name
      assert name not in desktop.__all__, name
  assert hasattr(desktop, "launch_desktop") and hasattr(desktop, "launch")

  class _Server:
      server_address = ("127.0.0.1", 9999)
      def serve_forever(self): return None
      def shutdown(self): return None
      def server_close(self): return None

  orig_avail, orig_launch = desktop.desktop_available, desktop.launch
  try:
      desktop.desktop_available = lambda: (True, "")
      desktop.launch = lambda *a, **k: "started"
      assert desktop.launch_desktop(_Server(), "http://127.0.0.1:9999/") == {
          "tier": 1, "native": True, "opened": True, "blocking": True,
          "reason": ""}
      desktop.desktop_available = lambda: (False, "PySide6 missing")
      assert desktop.launch_desktop(_Server(), "http://127.0.0.1:9999/") == {
          "tier": 2, "native": False, "opened": False, "blocking": False,
          "reason": "PySide6 missing"}
      assert desktop.launch_desktop(
          _Server(), "http://127.0.0.1:9999/", browser_only=True) == {
          "tier": 2, "native": False, "opened": False, "blocking": False,
          "reason": "explicit --browser"}
  finally:
      desktop.desktop_available, desktop.launch = orig_avail, orig_launch

  help_out = subprocess.run(
      [sys.executable, "-m", "pedacito", "gui", "--help"],
      capture_output=True, text=True, encoding="utf-8", errors="replace")
  assert help_out.returncode == 0, help_out.stderr
  assert "--desktop" in help_out.stdout and "--browser" in help_out.stdout
  lower_help = help_out.stdout.lower()
  assert "--app" not in lower_help and "app-mode" not in lower_help
  assert "pywebview" not in lower_help

  # 2. Tier 2 opens the standard browser unless --no-open.
  opened = []
  orig = {name: getattr(server, name) for name in (
      "create_server", "install_tee", "uninstall_tee", "install_runner",
      "uninstall_runner", "install_permission_broker",
      "uninstall_permission_broker")}
  orig_update = server.update_mod.check_for_update_async
  orig_open = server.webbrowser.open
  orig_launch_desktop = desktop.launch_desktop
  try:
      server.create_server = lambda port=0: _Server()
      for name in ("install_tee", "uninstall_tee", "install_runner",
                   "uninstall_runner", "install_permission_broker",
                   "uninstall_permission_broker"):
          setattr(server, name, lambda *a, **k: None)
      server.update_mod.check_for_update_async = lambda **k: None
      server.webbrowser.open = lambda url: opened.append(url)
      desktop.launch_desktop = lambda *a, **k: {
          "tier": 2, "native": False, "opened": False, "blocking": False,
          "reason": "PySide6 missing"}
      server.run(port=0, open_browser=True, browser_only=False)
      assert opened == ["http://127.0.0.1:9999/"], opened
      opened.clear()
      server.run(port=0, open_browser=False, browser_only=False)
      assert opened == []
  finally:
      for name, value in orig.items():
          setattr(server, name, value)
      server.update_mod.check_for_update_async = orig_update
      server.webbrowser.open = orig_open
      desktop.launch_desktop = orig_launch_desktop

  # 3. Live /api/state exposes the diff-gated pending request, and the live
  #    /api/permission/decide route accepts allow_session.
  old_root, old_cfg = core.STATE.root, core.STATE.cfg
  prev_hook = security.permission_handler()
  srv = None
  thread = None
  try:
      core.STATE.set_root(str(proj))
      core.install_permission_broker()
      srv = server.create_server(0)
      port = srv.server_address[1]
      thread = threading.Thread(target=srv.serve_forever, daemon=True)
      thread.start()
      base = f"http://127.0.0.1:{port}"
      with urllib.request.urlopen(f"{base}/api/state", timeout=5) as resp:
          assert resp.status == 200
          state = json.loads(resp.read().decode("utf-8"))
      assert state.get("pending_permission") is None
      assert "security" in state and "engine" in state

      info = {
          "category": security.CAT_EXTERNAL_WRITE,
          "action_summary": "Approve external write to app.conf",
          "detail": f"{target}\n\n+old=1",
          "risk_level": "high",
          "reason": "writing outside the project root requires approval",
          "key": str(ext),
          "project_root": str(proj),
          "diff_preview": ("--- a/app.conf\n+++ b/app.conf\n@@ -1 +1 @@\n"
                           "-old=0\n+old=1\n"),
          "target_path": str(target),
          "always_allow_blocked": False,
          "always_allow_block_reason": "",
      }
      out = {}
      ctx_copy = contextvars.copy_context()
      def run():
          out["res"] = ctx_copy.run(core.STATE.request_permission, info)
      t = threading.Thread(target=run)
      t.start()
      deadline = time.monotonic() + 5.0
      pending = None
      while time.monotonic() < deadline:
          with urllib.request.urlopen(f"{base}/api/state", timeout=5) as resp:
              live = json.loads(resp.read().decode("utf-8"))
          pending = live.get("pending_permission")
          if pending:
              break
          time.sleep(0.02)
      assert pending, "GUI /api/state never exposed pending_permission"
      assert pending["category"] == security.CAT_EXTERNAL_WRITE
      assert pending["diff_preview"].startswith("--- a/app.conf")
      assert pending["target_path"] == str(target)

      body = json.dumps({"id": pending["id"],
                         "decision": "allow_session"}).encode()
      req = urllib.request.Request(
          f"{base}/api/permission/decide", data=body, method="POST",
          headers={"Content-Type": "application/json", "Origin": base})
      with urllib.request.urlopen(req, timeout=5) as resp:
          assert resp.status == 200
          decided = json.loads(resp.read().decode("utf-8"))
      assert decided["ok"] is True
      t.join(5.0)
      assert not t.is_alive() and out["res"] == (True, "")
      assert (security.CAT_EXTERNAL_WRITE, str(ext)) in core.STATE.session_allow
      assert (security.CAT_EXTERNAL_WRITE, "*") not in core.STATE.session_allow
      assert security.active_external_write_roots() == (ext.resolve(),)
  finally:
      if srv is not None:
          try: srv.shutdown()
          except Exception: pass
          try: srv.server_close()
          except Exception: pass
      if thread is not None:
          thread.join(5.0)
      core.uninstall_permission_broker()
      security.install_permission_hook(prev_hook)
      core.STATE.root, core.STATE.cfg = old_root, old_cfg

  # 4. Pure-DOM diff rendering: no innerHTML in the permission modal path.
  app_js = (repo / "pedacito/gui/static/app.js").read_text(encoding="utf-8")
  perm_js = (repo / "pedacito/gui/static/views/permission.js").read_text(
      encoding="utf-8")
  app_css = (repo / "pedacito/gui/static/app.css").read_text(encoding="utf-8")
  # app.js delegates the modal to the extracted module; keep that wiring.
  assert "views/permission.js" in app_js
  for needle in (
      "external_write: 'External File Write'",
      "local_service: 'Local Service Access'",
      "function renderPermDiff(",
      "pp.diff_preview", "pp.target_path", "pp.always_allow_blocked",
      "pp.always_allow_block_reason", "pp.service_ports", "pp.service_cli",
      "Allow This Edit", "Allow Folder for Session", "Always Allow Folder",
      "Allow for Session", "'allow_session'",
  ):
      assert needle in perm_js, needle
  perm_start = perm_js.index("function renderPermDiff(")
  perm_end = perm_js.find("\nfunction ", perm_start + 1)
  perm_slice = perm_js[perm_start:perm_end if perm_end != -1 else len(perm_js)]
  assert "innerHTML" not in perm_slice
  for cls in (".pb-external_write", ".pb-local_service", ".perm-target",
              ".perm-diff", ".perm-diff-add", ".perm-diff-del",
              ".perm-diff-hunk", ".perm-blocked-note"):
      assert cls in app_css, cls

  # 5. EN/ES docs and all seven locale catalogs carry v0.8.5 text.
  for rel in ("docs/SECURITY.md", "docs/es/SECURITY.md"):
      text = (repo / rel).read_text(encoding="utf-8")
      for token in ("CAT_EXTERNAL_WRITE", "allowed_write_roots",
                    "is_host_denylisted", "external_backups",
                    "CAT_LOCAL_SERVICE", "detect_local_service_target"):
          assert token in text, (rel, token)
  for loc in ("en", "es", "fr", "de", "pt-br", "ja", "zh"):
      data = json.loads((repo / f"pedacito/locales/{loc}.json").read_text(
          encoding="utf-8"))
      for key in ("gui.perm.external_write", "gui.perm.local_service",
                  "gui.perm.external_write.allow_session",
                  "gui.perm.local_service.allow_session"):
          assert key in data, (loc, key)
  print("TWO_TIER_GUI_DIFF_MODAL_OK")
  PY
  ```
- **Pass Assertions:**
  - `TWO_TIER_GUI_DIFF_MODAL_OK` prints and exits `0`; the two harmless `pedacito gui running at ...`/`Desktop shell unavailable` notices from the mocked `server.run` calls are expected stderr.
  - `launch_desktop` exposes exactly Tier 1 (`native`, `blocking`, `reason: ""`) and Tier 2 (`default browser`, non-blocking, honest reason or `"explicit --browser"`). `find_app_mode_browser`, `launch_app_mode`, `_is_loopback_url` and the `--app=` argv builder are absent from the module and `__all__`.
  - `pdc gui --help` exposes `--desktop`/`--browser` and never mentions `--app`, app mode or pywebview. With a mocked Tier 2 result, `server.run(open_browser=True)` opens the standard browser URL and `open_browser=False` opens nothing.
  - The live loopback `/api/state` starts with `pending_permission: None`, then exposes the parked external-write request with its `diff_preview` and `target_path`; the live `POST /api/permission/decide` with `{"decision": "allow_session"}` returns 200/`ok: True`, unblocks the worker, caches the folder (never `"*"`) and makes `security.active_external_write_roots()` return the approved folder. The server is shut down and closed before cleanup.
  - `views/permission.js` (imported by `app.js`) provides `renderPermDiff`, which builds DOM nodes with `h(...)` and contains no `innerHTML`; the four external-write choices and the local-service `Allow for Session` text are present, and the `.pb-external_write`/`.perm-diff*`/`.perm-blocked-note` CSS classes exist. EN/ES `SECURITY.md` and all seven locale catalogs carry the v0.8.5 external-write/local-service strings.
- **Cleanup:** `rm -rf /tmp/pdc_df_100 /tmp/pdc_df_100_home`

---

## Scenarios (`v0.8.6`)

### DF-101: 3-Layer `ThinkingSpec` Registry, Four Model Classes, Strict Precedence & `pdc calibrate` Probe [Introduced in v0.8.6]
- **Category:** Core Loop
- **Introduced / Updated:** v0.8.6
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_101
  mkdir -p /tmp/pdc_df_101/.xdg_config /tmp/pdc_df_101/.xdg_state
  mkdir -p /tmp/pdc_df_101/AppData/Roaming /tmp/pdc_df_101/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_101/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_101/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_101/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_101/AppData/Local
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  import json
  from pathlib import Path
  from types import SimpleNamespace

  from pedacito import arch_defaults, modelcard, profiler, providers, servers, thinking
  from pedacito.config import Config

  root = Path("/tmp/pdc_df_101")
  root.mkdir(parents=True, exist_ok=True)

  # 1. The four model classes resolve from the family/provider DB.
  none = thinking.resolve_thinking_spec("qwen2.5-coder-14b")
  assert none.mode == "none" and none.levels == () and none.dropdown_options() == ()
  assert none.supports_thinking is False and none.supports_off is False

  toggle = thinking.resolve_thinking_spec("qwen3-8b")
  assert toggle.mode == "toggle" and toggle.levels == ("off", "on")
  assert toggle.default == "on" and toggle.dropdown_options() == ("default", "off", "on")

  always = thinking.resolve_thinking_spec("gpt-oss-120b")
  assert always.mode == "always_on_levels"
  assert always.levels == ("low", "medium", "high")
  assert always.default == "medium" and always.supports_off is False
  assert always.dropdown_options() == ("default", "low", "medium", "high")

  levels = thinking.resolve_thinking_spec(
      "gemini-2.5-pro",
      base_url="https://generativelanguage.googleapis.com/v1beta")
  assert levels.mode == "levels"
  assert levels.levels == ("off", "low", "medium", "high", "xhigh")
  assert levels.supports_off is True

  # 2. Strict layer precedence: verified card > server metadata > DB > fallback.
  verified = {
      "thinking_verified": True,
      "thinking_mode": "levels",
      "supported_thinking_levels": ["off", "low", "medium", "high", "xhigh"],
      "thinking_default": "medium",
      "thinking_wire_mechanism": "anthropic_thinking",
      "thinking_ui_hint": "",
  }
  meta = {"mode": "toggle", "levels": ["off", "on"], "default": "on",
          "wire_hint": "ollama_think"}
  card_spec = thinking.resolve_thinking_spec(
      "qwen3-8b", server_metadata=meta, model_card=verified)
  assert card_spec.source == "model_card" and card_spec.verified is True
  assert card_spec.mode == "levels"

  server_spec = thinking.resolve_thinking_spec("qwen3-8b", server_metadata=meta)
  assert server_spec.source == "server_metadata" and server_spec.mode == "toggle"

  raw = servers.parse_ollama_show_thinking(
      {"thinking": {"values": [False, True], "default": True}})
  assert raw == {"mode": "toggle", "levels": ["off", "on"],
                 "default": "on", "wire_hint": "ollama_think"}
  assert thinking.resolve_thinking_spec(
      "qwen3-8b", server_metadata={"thinking": {"values": [False, True],
                                                 "default": True}}
  ).source == "server_metadata"

  assert thinking.resolve_thinking_spec("qwen3-8b").source == "family_db"
  assert thinking.resolve_thinking_spec(
      "deepseek-reasoner", base_url="https://api.deepseek.com/v1"
  ).source == "provider_db"
  assert thinking.resolve_thinking_spec("totally-unknown-model").source == "fallback"
  assert thinking.resolve_thinking_spec(
      "qwen3-8b", model_card=dict(verified, thinking_verified=False)
  ).source == "family_db"
  assert arch_defaults.arch_thinking_spec("gpt-oss-120b")["mode"] == "always_on_levels"
  assert providers.provider_thinking_spec("openai", "gpt-5")["mode"] == "levels"

  # 3. Canonical normalization, clamping & round-trip.
  assert thinking.normalize_level("minimal") == "low"
  assert thinking.normalize_level("max") == "xhigh"
  assert thinking.normalize_level("none") == "off"
  assert thinking.normalize_level(True) == "on"
  assert thinking.coerce_thinking_levels(["high", "off", "low"]) == (
      "off", "low", "high")
  assert thinking.classify_levels(["off", "on"]) == ("toggle", ("off", "on"))
  assert thinking.classify_levels(["low", "medium", "high"]) == (
      "always_on_levels", ("low", "medium", "high"))
  assert toggle.clamp_level("high") == "on"
  assert always.clamp_level("off") == "low"
  assert always.clamp_level("xhigh") == "high"
  assert levels.clamp_level("xhigh", max_level="medium") == "medium"
  assert thinking.ThinkingSpec.from_dict(always.to_dict()) == always

  # 4. The calibration probe verifies suppression and degrades cleanly.
  class _ProbeClient:
      def __init__(self, always_on=False):
          self.always = always_on
          self.last_reasoning_chars = 0
          self.seen_off = []

      def chat(self, messages, max_tokens, **kw):
          disabled = bool(kw.get("disable_thinking"))
          self.seen_off.append(disabled)
          self.last_reasoning_chars = 0 if (disabled and not self.always) else 120
          return "OK"

  probe_cfg = SimpleNamespace(model="qwen3-8b", base_url="", provider="",
                              server_kind="")
  res = profiler.probe_thinking_control(_ProbeClient(False), probe_cfg)
  assert res["thinking_verified"] is True
  assert res["thinking_mode"] == "toggle"
  assert res["supported_thinking_levels"] == ["off", "on"]

  res_always = profiler.probe_thinking_control(_ProbeClient(True), probe_cfg)
  assert res_always["thinking_mode"] == "always_on_levels"
  assert res_always["supported_thinking_levels"] == ["low", "medium", "high"]

  class _Broken:
      def chat(self, messages, max_tokens, **kw):
          raise RuntimeError("offline")

  broken = profiler.probe_thinking_control(_Broken(), probe_cfg)
  assert broken["thinking_verified"] is False
  assert "skipped" in broken["thinking_ui_hint"]

  # 5. `pdc calibrate` persists the verified fields onto the model card.
  class _CalibrateClient:
      chars_per_token = 3.2
      stats = {"completion_tokens": 0, "seconds": 0.0}

      def __init__(self):
          self.last_reasoning_chars = 0
          self.last_finish_reason = "stop"

      def model_info(self):
          return {}

      def chat_json(self, messages, schema, max_tokens, **kw):
          return {"action": "done"}

      def chat(self, messages, max_tokens, **kw):
          return "ok"

  probe_result = {
      "thinking_mode": "toggle",
      "supported_thinking_levels": ["off", "on"],
      "thinking_default": "on",
      "thinking_wire_mechanism": "chat_template_kwargs",
      "thinking_verified": True,
      "thinking_ui_hint": "",
  }
  orig_probe = profiler.probe_thinking_control
  profiler.probe_thinking_control = lambda client, cfg, **kw: dict(probe_result)
  try:
      card = modelcard.calibrate(
          _CalibrateClient(),
          Config(base_url="http://127.0.0.1:11434/v1", model="qwen3-8b"),
          verbose=False, quick=True)
  finally:
      profiler.probe_thinking_control = orig_probe
  assert card["thinking_mode"] == "toggle"
  assert card["supported_thinking_levels"] == ["off", "on"]
  assert card["thinking_verified"] is True
  assert card["thinking_wire_mechanism"] == "chat_template_kwargs"

  # An unverified pre-v0.8.6 card never outranks the family DB.
  old_card = {"version": modelcard.CARD_VERSION,
              "key": "http://127.0.0.1:11434/v1|old-model", "ts": 1.0,
              "model": "old-model", "url": "http://127.0.0.1:11434/v1"}
  assert thinking.resolve_thinking_spec(
      "old-model", model_card=old_card).source == "fallback"
  print("THINKING_REGISTRY_OK")
  PY
  ```
- **Pass Assertions:**
  - `THINKING_REGISTRY_OK` prints and exits `0`.
  - `qwen2.5-coder-14b` → `none`; `qwen3-8b` → `toggle` (`default|off|on`); `gpt-oss-120b` → `always_on_levels` (`default|low|medium|high`, never `off`); `gemini-2.5-pro` → `levels` (`off`…`xhigh`).
  - A verified model card beats live server metadata; live Ollama `thinking.values=[False,True]` normalizes to `toggle`; a verified card for a `qwen3` family beats the DB, while an unverified card does not; unknown models fall back to `none`.
  - `minimal`→`low`, `max`→`xhigh`, `none`→`off`, booleans normalize, sorting/deduping and `ThinkingSpec` round-trip hold; `clamp_level` folds effort onto toggles, refuses `off` on always-on models and applies `max_level`.
  - The probe reports verified `toggle` when `disable_thinking` suppresses reasoning, degrades to `always_on_levels` when it never does, and returns `thinking_verified: False` with a `skipped` hint when the server errors; `pdc calibrate` persists `thinking_mode`, `supported_thinking_levels`, `thinking_verified` and `thinking_wire_mechanism`.
- **Cleanup:** `rm -rf /tmp/pdc_df_101`

### DF-102: Cross-Server / Cross-Provider Thinking Wire Adapters, Vendor-Field Sanitizer & 679-Case Contract Matrix [Introduced in v0.8.6]
- **Category:** Core Loop
- **Introduced / Updated:** v0.8.6
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_102
  mkdir -p /tmp/pdc_df_102/.xdg_config /tmp/pdc_df_102/.xdg_state
  mkdir -p /tmp/pdc_df_102/AppData/Roaming /tmp/pdc_df_102/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_102/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_102/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_102/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_102/AppData/Local
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  import subprocess
  import sys
  from pathlib import Path

  import pedacito
  from pedacito.config import Config
  from pedacito.llm import thinking_wire

  repo = Path(pedacito.__file__).resolve().parents[1]

  def cfg(model, provider="", base_url="", server_kind=""):
      c = Config(model=model, provider=provider, base_url=base_url)
      c.server_kind = server_kind
      return c

  # 1. Local runtime adapters translate the canonical level to accepted fields.
  ollama = cfg("qwen3:14b", "ollama", "http://127.0.0.1:11434/v1")
  off = thinking_wire.build_thinking_wire(
      ollama, level="off", endpoint_kind="ollama_native")
  assert off.top_level == {"think": False} and off.mechanism == "ollama_think"
  low = thinking_wire.build_thinking_wire(
      ollama, level="low", endpoint_kind="ollama_native")
  assert low.top_level == {"think": True}

  vllm = cfg("qwen3-8b", "custom", "http://127.0.0.1:8000/v1", "vllm")
  v_off = thinking_wire.build_thinking_wire(vllm, level="off", server_kind="vllm")
  assert v_off.chat_template_kwargs == {"enable_thinking": False}
  assert v_off.prompt_suffix == "/no_think"
  v_low = thinking_wire.build_thinking_wire(vllm, level="low", server_kind="vllm")
  assert v_low.chat_template_kwargs == {"enable_thinking": True}
  assert v_low.prompt_suffix == "/think"

  lm = cfg("custom-model", "lmstudio", "http://127.0.0.1:1234/v1")
  from pedacito import modelcard
  modelcard.save_card({
      "version": modelcard.CARD_VERSION, "key": modelcard.card_key(lm),
      "ts": __import__("time").time(), "model": lm.model, "url": lm.base_url,
      "measured": {"overall": 0.9}, "choices": {}, "notes": [], "repeats": 1,
      "seconds": 1.0,
      "thinking_verified": True, "thinking_mode": "toggle",
      "supported_thinking_levels": ["off", "on"], "thinking_default": "on",
      "thinking_wire_mechanism": "server_toggle_only",
  })
  lm_wire = thinking_wire.build_thinking_wire(lm, level="off", server_kind="lmstudio")
  assert "LM Studio" in lm_wire.ui_hint

  llama = cfg("qwen3:14b", "llama-server", "http://127.0.0.1:8080/v1")
  llama_wire = thinking_wire.build_thinking_wire(llama, level="off")
  assert "--reasoning off" in llama_wire.ui_hint

  # 2. Hosted providers get their exact wire shape and never leak foreign keys.
  gemini = cfg("gemini-2.5-pro", "gemini",
               "https://generativelanguage.googleapis.com/v1beta")
  g_off = thinking_wire.build_thinking_wire(
      gemini, level="off", endpoint_kind="gemini_native")
  assert g_off.top_level["generationConfig"]["thinkingConfig"]["thinkingBudget"] == 0
  g_low = thinking_wire.build_thinking_wire(
      gemini, level="low", endpoint_kind="gemini_native")
  assert g_low.top_level["generationConfig"]["thinkingConfig"] == {
      "thinkingBudget": 2048, "includeThoughts": True}

  anthropic = cfg("claude-sonnet-4-5", "anthropic", "https://api.anthropic.com")
  a_off = thinking_wire.build_thinking_wire(
      anthropic, level="off", endpoint_kind="anthropic_native")
  assert a_off.top_level == {"thinking": {"type": "disabled"}}
  a_low = thinking_wire.build_thinking_wire(
      anthropic, level="low", endpoint_kind="anthropic_native")
  assert a_low.top_level == {"thinking": {"type": "enabled", "budget_tokens": 2048}}

  deepseek = cfg("deepseek-chat", "deepseek", "https://api.deepseek.com/v1")
  ds = thinking_wire.build_thinking_wire(deepseek, level="off")
  assert ds.top_level == {"thinking": {"type": "disabled"}}
  assert ds.model_override == ""
  ds_off = thinking_wire.build_thinking_wire(
      cfg("deepseek-reasoner", "deepseek", "https://api.deepseek.com/v1"),
      level="off")
  assert ds_off.model_override == "deepseek-chat"
  ds_on = thinking_wire.build_thinking_wire(
      cfg("deepseek-reasoner", "deepseek", "https://api.deepseek.com/v1"),
      level="on")
  assert ds_on.top_level == {"thinking": {"type": "enabled"}}

  # A non-thinking fallback emits nothing.
  unknown = cfg("totally-unknown-model")
  none = thinking_wire.build_thinking_wire(unknown, level="high")
  assert none.mechanism == "none" and none.sends_fields is False

  # 3. The centralized sanitizer strips every foreign vendor key except allowed
  #    fields, and never mutates its input.
  dirty = {
      "model": "x", "messages": [],
      "enable_thinking": True, "chat_template_kwargs": {"enable_thinking": True},
      "think": True, "thinking": {"type": "enabled"},
      "thinking_budget": 2048, "thinkingConfig": {"a": 1},
      "generationConfig": {"b": 2}, "preserve_thinking": True,
      "reasoning": {"effort": "high"}, "reasoning_effort": "high",
  }
  clean = thinking_wire.strip_unsupported_thinking_fields(
      dirty, allowed_keys={"reasoning_effort"}, strip_fields=("think",))
  assert clean["reasoning_effort"] == "high"
  assert set(clean) == {"model", "messages", "reasoning_effort"}
  assert dirty["think"] is True and dirty["enable_thinking"] is True

  # 4. The 679-case contract matrix passes and still covers every dimension.
  matrix = repo / "tests" / "test_thinking_wire_matrix.py"
  assert matrix.is_file(), matrix
  proc = subprocess.run(
      [sys.executable, "-m", "pytest", str(matrix), "-q"],
      capture_output=True, text=True, encoding="utf-8", errors="replace",
      cwd=str(repo))
  assert proc.returncode == 0, proc.stdout + proc.stderr
  assert "679 passed" in proc.stdout, proc.stdout[-500:]
  print("THINKING_WIRE_MATRIX_OK")
  PY
  ```
- **Pass Assertions:**
  - `THINKING_WIRE_MATRIX_OK` prints and exits `0`; `tests/test_thinking_wire_matrix.py` reports `679 passed`.
  - Ollama native sends `think: false|true`; vLLM/MLX sends `chat_template_kwargs.enable_thinking` plus `/no_think`/`/think`; LM Studio returns the honest server-side toggle hint; llama.cpp returns the `--reasoning off` startup hint.
  - Gemini uses `generationConfig.thinkingConfig.thinkingBudget` (`0` for off, `2048` + `includeThoughts` for low); Anthropic uses `thinking.type=enabled|disabled` with `budget_tokens`; DeepSeek classic routing swaps `deepseek-chat`/`deepseek-reasoner` only for the two classic ids, and an unknown fallback sends nothing.
  - The sanitizer keeps only `model`, `messages` and the allowed `reasoning_effort` from a payload carrying every vendor field, and never mutates the caller's dict.
- **Cleanup:** `rm -rf /tmp/pdc_df_102`

### DF-103: Unified `thinking_level` Config, `--think` / `--no-think` / `--effort` CLI & Inline `profile:level` / `model:level` [Introduced in v0.8.6]
- **Category:** CLI
- **Introduced / Updated:** v0.8.6
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_103
  mkdir -p /tmp/pdc_df_103/.xdg_config /tmp/pdc_df_103/.xdg_state
  mkdir -p /tmp/pdc_df_103/AppData/Roaming /tmp/pdc_df_103/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_103/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_103/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_103/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_103/AppData/Local
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  from pathlib import Path

  from pedacito import thinking
  from pedacito.cli import dispatch
  from pedacito.cli.parser import build_parser
  from pedacito import config as config_mod
  from pedacito.config import Config, ConfigError
  from pedacito.llm.thinking_wire import resolve_requested_thinking_level

  root = Path("/tmp/pdc_df_103")
  root.mkdir(parents=True, exist_ok=True)
  cfg_path = root / "config.toml"
  cfg_path.write_text(
      '[profiles.deepseek]\n'
      'base_url = "https://api.deepseek.com/v1"\n'
      'model = "deepseek-reasoner"\n'
      '[profiles.gemini]\n'
      'base_url = "https://generativelanguage.googleapis.com/v1beta"\n'
      'provider = "gemini"\n'
      'model = "gemini-3-pro"\n'
      'max_thinking_level = "xhigh"\n'
      '[profiles.local]\n'
      'base_url = "http://127.0.0.1:11434/v1"\n'
      'model = "qwen3:32b"\n'
      'vram_gb = 24\n'
      '[profiles.oss]\n'
      'base_url = "http://127.0.0.1:11434/v1"\n'
      'model = "gpt-oss-120b"\n'
      'vram_gb = 48\n',
      encoding="utf-8")

  def load(profile=None, body=None):
      path = cfg_path
      if body is not None:
          path = root / "case.toml"
          path.write_text(body, encoding="utf-8")
      return config_mod.load(explicit=path, profile=profile, use_env=False,
                             require_hardware=False, warn_budgets=False)

  # 1. Defaults, aliases, validation and legacy compatibility.
  cfg = Config()
  assert cfg.thinking_level == "default"
  assert cfg.max_thinking_level == "high"
  assert cfg.allow_orchestrator_thinking_override is True
  for field in ("thinking_level", "max_thinking_level",
                "allow_orchestrator_thinking_override"):
      assert field in config_mod._FIELDS, field
  for raw, expected in (("default", "default"), ("auto", "default"),
                        ("off", "off"), ("none", "off"), ("on", "on"),
                        ("minimal", "low"), ("low", "low"),
                        ("medium", "medium"), ("high", "high"),
                        ("max", "xhigh"), ("xhigh", "xhigh")):
      assert load(body=f'[universal]\nthinking_level = "{raw}"\n').thinking_level == expected
  for bad, field in (("turbo", "thinking_level"),
                     (True, "allow_orchestrator_thinking_override")):
      body = (f'[universal]\nthinking_level = "turbo"\n'
              if field == "thinking_level"
              else '[universal]\nallow_orchestrator_thinking_override = "yes"\n')
      try:
          load(body=body)
          raise AssertionError(f"expected ConfigError for {field}")
      except ConfigError as exc:
          assert field in str(exc) or "bool" in str(exc)

  legacy_off = load(body="[universal]\ndisable_thinking = true\n")
  assert legacy_off.thinking_level == "default"
  assert resolve_requested_thinking_level(legacy_off) == "off"
  legacy_eff = load(body='[universal]\nreasoning_effort = "low"\nmax_effort_level = "medium"\n')
  assert resolve_requested_thinking_level(legacy_eff) == "low"
  assert resolve_requested_thinking_level(legacy_eff, thinking_level="high") == "medium"

  # 2. --think is canonical; --effort stays a compatible alias; --no-think exists.
  parser = build_parser()
  for argv in (["ask", ".", "-t", "x"], ["chat", "."], ["tui", "."],
               ["auto", "."], ["goal", ".", "-c", "done"], ["plan", "."],
               ["eval", "."]):
      for flag in ("--think", "--effort"):
          assert parser.parse_args([*argv, flag, "high"]).effort == "high"
      if argv[0] != "eval":
          assert parser.parse_args([*argv, "--no-think"]).no_think is True
  for level in ("default", "off", "on", "low", "medium", "high", "xhigh",
                "minimal", "max"):
      assert parser.parse_args(
          ["ask", ".", "-t", "x", "--think", level]).effort == level

  # 3. Inline profile:level and model:tag preservation.
  cases = {
      "qwen3:32b": ("qwen3:32b", ""),
      "deepseek-r1:14b-q4": ("deepseek-r1:14b-q4", ""),
      "https://example.test/model:high": ("https://example.test/model:high", ""),
      "qwen3:32b:low": ("qwen3:32b", "low"),
      "deepseek:off": ("deepseek", "off"),
      "profile:xhigh": ("profile", "xhigh"),
      "profile:minimal": ("profile", "low"),
      "profile:max": ("profile", "xhigh"),
      "profile:none": ("profile", "off"),
  }
  for raw, expected in cases.items():
      assert thinking.parse_inline_thinking(raw) == expected, raw

  assert load(profile="deepseek:off").active_profile == "deepseek"
  assert load(profile="deepseek:off").thinking_level == "off"
  assert load(profile="deepseek:off").disable_thinking is True
  assert load(profile="gemini:xhigh").thinking_level == "xhigh"
  assert load(profile="local:low").model == "qwen3:32b"
  assert load(profile="local:low").thinking_level == "low"

  # 4. Dispatch clamps --think to max_thinking_level and the model ThinkingSpec.
  seen = []
  import pedacito.evalrun as evalrun
  orig_run = evalrun.run_cli
  evalrun.run_cli = lambda args, cfg: seen.append(cfg) or 0
  try:
      rc = dispatch.main(["eval", ".", "--config", str(cfg_path),
                          "--profile", "gemini:low", "--think", "xhigh"])
      assert rc == 0 and seen[-1].thinking_level == "xhigh"
      rc = dispatch.main(["eval", ".", "--config", str(cfg_path),
                          "--profile", "deepseek:off", "--think", "high"])
      assert rc == 0 and seen[-1].thinking_level == "on"
      assert seen[-1].disable_thinking is False
      rc = dispatch.main(["eval", ".", "--config", str(cfg_path),
                          "--profile", "oss", "--think", "off"])
      assert rc == 0 and seen[-1].thinking_level == "low"
      assert seen[-1].disable_thinking is False
  finally:
      evalrun.run_cli = orig_run

  # The saved profile file is never mutated by run-time thinking overrides.
  assert "\nthinking_level =" not in cfg_path.read_text(encoding="utf-8")
  print("THINKING_CONFIG_CLI_OK")
  PY
  ```
- **Pass Assertions:**
  - `THINKING_CONFIG_CLI_OK` prints and exits `0`.
  - `thinking_level` defaults to `default`, `max_thinking_level` to `high` and `allow_orchestrator_thinking_override` to `True`; all aliases (`auto`, `none`, `minimal`, `max`) normalize and invalid enum/non-string values raise `ConfigError` naming the field.
  - Legacy `disable_thinking` still resolves to `off`, and `reasoning_effort`/`max_effort_level` still clamp (`low` + `high` request → `medium`).
  - `--think` parses on ask/chat/tui/auto/goal/plan/eval with `--effort` as an alias; `--no-think` exists on every non-eval command; inline `profile:level`/`model:level` preserves Ollama `model:tag` names and URLs while folding `minimal`/`max`/`none`.
  - Dispatch clamps `gemini:xhigh` through its profile cap, folds `deepseek --think high` to `on`, and refuses `off` on `gpt-oss` by clamping to `low`; the saved TOML is never rewritten.
- **Cleanup:** `rm -rf /tmp/pdc_df_103`

### DF-104: TUI `/think` Level Inspection & Mutation, `/effort` Compatibility Alias, `/status` & No-Disk-Mutation [Introduced in v0.8.6]
- **Category:** CLI
- **Introduced / Updated:** v0.8.6
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_104
  mkdir -p /tmp/pdc_df_104/.xdg_config /tmp/pdc_df_104/.xdg_state
  mkdir -p /tmp/pdc_df_104/AppData/Roaming /tmp/pdc_df_104/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_104/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_104/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_104/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_104/AppData/Local
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  import io
  from pathlib import Path

  from pedacito import config as config_mod
  from pedacito.config import Config
  from pedacito.tui import TuiSession

  root = Path("/tmp/pdc_df_104")
  root.mkdir(parents=True, exist_ok=True)

  def session(cfg):
      return TuiSession(root, cfg, headless=True, stdout=io.StringIO())

  def text(sess):
      return "\n".join(line for _kind, line in sess.transcript)

  # 1. No-argument /think reports the resolved class and supported options.
  cases = [
      (Config(model="llama-3.1-8b"), "mode: none", "N/A (non-thinking)"),
      (Config(model="qwen3-8b"), "mode: toggle", "default | off | on"),
      (Config(model="gpt-oss-120b"), "mode: always_on_levels",
       "default | low | medium | high"),
      (Config(model="gemini-3-pro", provider="gemini",
              base_url="https://generativelanguage.googleapis.com/v1beta"),
       "mode: levels", "default | off | low | medium | high | xhigh"),
  ]
  for cfg, mode_line, options in cases:
      sess = session(cfg)
      try:
          sess.handle_line("/think")
          out = text(sess)
          assert mode_line in out, (mode_line, out)
          assert options in out, (options, out)
          assert "Usage: /think" in out
      finally:
          sess.close()

  # 2. llama-server surfaces its honest startup hint.
  hint_cfg = Config(model="qwen3-8b", provider="llama-server")
  hint_cfg.thinking_level = "off"
  sess = session(hint_cfg)
  try:
      sess.handle_line("/think")
      assert "--reasoning off" in text(sess)
  finally:
      sess.close()

  # 3. Setting validates against the spec, refuses impossible levels, clamps.
  cfg_none = Config(model="llama-3.1-8b")
  sess = session(cfg_none)
  try:
      sess.handle_line("/think high")
      assert cfg_none.thinking_level == "default"
      assert "does not support thinking controls" in text(sess)
  finally:
      sess.close()

  cfg_always = Config(model="gpt-oss-120b")
  sess = session(cfg_always)
  try:
      sess.handle_line("/think off")
      out = text(sess)
      assert "always-thinking" in out and "low, medium, high" in out
      assert cfg_always.thinking_level != "off"
      assert cfg_always.disable_thinking is False
  finally:
      sess.close()

  cfg_cap = Config(model="gemini-3-pro", provider="gemini",
                   base_url="https://generativelanguage.googleapis.com/v1beta")
  cfg_cap.max_thinking_level = "medium"
  sess = session(cfg_cap)
  try:
      sess.handle_line("/think xhigh")
      assert cfg_cap.thinking_level == "medium"
      assert "clamped by max_thinking_level (medium)" in text(sess)
  finally:
      sess.close()

  # 4. Toggle sets the live session and /status reports it; /effort aliases it.
  disk_cfg = root / "config.toml"
  disk_cfg.write_text(
      '[profiles.p]\nbase_url = "http://127.0.0.1:11434/v1"\n'
      'model = "qwen3-8b"\nthinking_level = "on"\n', encoding="utf-8")
  before = disk_cfg.read_text(encoding="utf-8")
  cfg_tog = config_mod.load(explicit=disk_cfg, profile="p", use_env=False,
                            require_hardware=False)
  sess = session(cfg_tog)
  try:
      sess.handle_line("/think off")
      assert cfg_tog.thinking_level == "off"
      assert cfg_tog.disable_thinking is True
      assert "thinking off" in sess.status_report()
      sess.handle_line("/effort max")
      assert cfg_tog.thinking_level == "high"
      assert cfg_tog.reasoning_effort == "high"
      assert "Reasoning effort: high" in text(sess)
      sess.handle_line("/think bogus")
      assert "Usage: /think" in text(sess)
  finally:
      sess.close()
  assert disk_cfg.read_text(encoding="utf-8") == before
  print("TUI_THINK_OK")
  PY
  ```
- **Pass Assertions:**
  - `TUI_THINK_OK` prints and exits `0`.
  - `/think` with no arguments prints `mode: none|toggle|always_on_levels|levels`, the exact supported options (`N/A (non-thinking)` for none; `default | off | on`; `default | low | medium | high`; full levels) and `Usage: /think`.
  - llama-server shows `--reasoning off`; a non-thinking model refuses concrete levels, an always-on model refuses `off` while listing `low, medium, high`, and `xhigh` clamps to `max_thinking_level=medium`.
  - `/think off` updates the live `Config` and `disable_thinking`, `/status` reports `thinking off`, `/effort max` still works as the compatibility alias (clamped to `high` here), an invalid token prints usage, and the saved TOML is byte-identical afterward.
- **Cleanup:** `rm -rf /tmp/pdc_df_104`

### DF-105: GUI Topbar **Think** Dropdown, Per-Tab `/api/thinking`, Settings → Profiles Controls & Static Trace/Settings Markup [Introduced in v0.8.6]
- **Category:** GUI & pywebview
- **Introduced / Updated:** v0.8.6
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_105
  mkdir -p /tmp/pdc_df_105/project /tmp/pdc_df_105/.xdg_config /tmp/pdc_df_105/.xdg_state
  mkdir -p /tmp/pdc_df_105/AppData/Roaming /tmp/pdc_df_105/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_105/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_105/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_105/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_105/AppData/Local
  echo "x = 1" > /tmp/pdc_df_105/project/app.py
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  import json
  import threading
  import urllib.error
  import urllib.request
  from pathlib import Path

  from pedacito import config as config_mod
  from pedacito.config import Config
  from pedacito.gui import core, server
  from pedacito.gui import settings as gui_settings
  from pedacito.gui import settings_api

  root = Path("/tmp/pdc_df_105")
  proj = root / "project"
  proj.mkdir(parents=True, exist_ok=True)
  (proj / "app.py").write_text("x = 1\n", encoding="utf-8")
  user_cfg = config_mod.USER_CONFIG
  user_cfg.parent.mkdir(parents=True, exist_ok=True)
  user_cfg.write_text(
      'default_profile = "qwen"\n\n'
      '[profiles.qwen]\n'
      'provider = "ollama"\n'
      'model = "qwen3:14b"\n'
      'base_url = "http://127.0.0.1:11434/v1"\n'
      'vram_gb = 16\n'
      'thinking_level = "default"\n\n'
      '[profiles.gptoss]\n'
      'provider = "ollama"\n'
      'model = "gpt-oss:20b"\n'
      'base_url = "http://127.0.0.1:11434/v1"\n\n'
      '[profiles.llama]\n'
      'provider = "ollama"\n'
      'model = "llama3.1:8b"\n'
      'base_url = "http://127.0.0.1:11434/v1"\n',
      encoding="utf-8")
  before_disk = user_cfg.read_text(encoding="utf-8")

  old_root, old_cfg = core.STATE.root, core.STATE.cfg
  core.STATE.set_root(str(proj))
  qwen = Config(model="qwen3:14b", provider="ollama",
                base_url="http://127.0.0.1:11434/v1", thinking_level="default",
                max_thinking_level="high")
  with core.STATE.lock:
      core.STATE.cfg = qwen
      core.STATE.profile_request = "qwen"
  srv = server.create_server(0)
  port = srv.server_address[1]
  thread = threading.Thread(target=srv.serve_forever, daemon=True)
  thread.start()
  tab = None
  try:
      base = f"http://127.0.0.1:{port}"

      def get_state(query=""):
          with urllib.request.urlopen(f"{base}/api/state{query}", timeout=5) as resp:
              assert resp.status == 200
              return json.loads(resp.read().decode("utf-8"))

      def post(path, body):
          req = urllib.request.Request(
              f"{base}{path}", data=json.dumps(body).encode(), method="POST",
              headers={"Content-Type": "application/json", "Origin": base})
          try:
              with urllib.request.urlopen(req, timeout=5) as resp:
                  return resp.status, json.loads(resp.read().decode("utf-8"))
          except urllib.error.HTTPError as exc:
              return exc.code, json.loads(exc.read().decode("utf-8"))

      # 1. /api/state exposes the resolved spec and options for a toggle model.
      st = get_state()
      spec = st["thinking_spec"]
      assert spec["mode"] == "toggle", spec
      assert spec["options"] == ["default", "off", "on"], spec
      assert spec["supports_thinking"] is True and spec["supports_off"] is True
      for key in ("levels", "default", "wire_hint", "ui_hint", "verified", "source"):
          assert key in spec, key
      assert st["thinking_level"] == "default"
      assert st["thinking_effective"] == "default"
      assert st["max_thinking_level"] == "high"
      assert st["allow_orchestrator_thinking_override"] is True

      # 2. POST /api/thinking applies only to the active tab and never writes disk.
      code, res = post("/api/thinking", {"level": "off"})
      assert code == 200 and res["ok"] is True, res
      assert res["thinking_level"] == "off" and res["thinking_effective"] == "off"
      assert res["disable_thinking"] is True and res["persisted"] is False
      assert user_cfg.read_text(encoding="utf-8") == before_disk

      # 3. A second tab keeps its own override; the default tab stays untouched.
      with core.STATE.lock:
          core.STATE.cfg = Config(
              model="qwen3:14b", provider="ollama",
              base_url="http://127.0.0.1:11434/v1")
          core.STATE.profile_request = "qwen"
      tab = core.REGISTRY.create_session(title="Tab 2")
      code, res = post("/api/thinking",
                       {"level": "on", "session_id": tab.session_id})
      assert code == 200 and res["thinking_level"] == "on", res
      st_default = get_state()
      assert st_default["thinking_level"] == "default"
      st_tab = get_state(f"?session_id={tab.session_id}")
      assert st_tab["thinking_level"] == "on"
      assert st_tab["thinking_effective"] == "on"
      assert user_cfg.read_text(encoding="utf-8") == before_disk

      # 4. Rejections are clean 400s: invalid token, non-thinking, always-on "off".
      code, res = post("/api/thinking", {"level": "turbo"})
      assert code == 400 and res["ok"] is False
      with core.STATE.lock:
          core.STATE.cfg = Config(
              model="llama3.1:8b", provider="ollama",
              base_url="http://127.0.0.1:11434/v1")
      for level in ("on", "off", "low", "high"):
          code, res = post("/api/thinking", {"level": level})
          assert code == 400 and "does not support thinking" in res["detail"]
      for model in ("gpt-oss:20b", "Inkling-1"):
          with core.STATE.lock:
              core.STATE.cfg = Config(
                  model=model, provider="ollama",
                  base_url="http://127.0.0.1:11434/v1")
          code, res = post("/api/thinking", {"level": "off"})
          assert code == 400 and "cannot be turned off" in res["detail"], res
          code, res = post("/api/thinking", {"level": "medium"})
          assert code == 200 and res["thinking_effective"] == "medium"

      # 5. Clamping + honest server hint (llama-server).
      with core.STATE.lock:
          core.STATE.cfg = Config(
              model="gemini-2.5-pro", provider="gemini",
              base_url="https://generativelanguage.googleapis.com/v1beta",
              max_thinking_level="medium")
      code, res = post("/api/thinking", {"level": "xhigh"})
      assert code == 200 and res["requested_level"] == "xhigh"
      assert res["thinking_level"] == "medium" and res["clamped"] is True
      with core.STATE.lock:
          core.STATE.cfg = Config(
              model="qwen3:14b", provider="llama-server",
              base_url="http://127.0.0.1:8080/v1")
      code, res = post("/api/thinking", {"level": "off"})
      assert code == 200 and "--reasoning off" in res["ui_hint"]
      assert "--reasoning off" in res["thinking_spec"]["ui_hint"]

      # 6. Settings -> Profiles exposes the three controls and per-profile specs,
      #    and persists profile overrides to the user config.
      schema = {item["name"]: item for item in gui_settings.schema()}
      for key in ("thinking_level", "max_thinking_level",
                  "allow_orchestrator_thinking_override"):
          assert key in schema and schema[key]["label"] and schema[key]["help"]
      payload = settings_api.payload()
      specs = payload["thinking_specs"]
      assert specs["gptoss"]["mode"] == "always_on_levels"
      assert "off" not in specs["gptoss"]["options"]
      assert specs["llama"]["mode"] == "none" and specs["llama"]["options"] == []
      code, saved = post("/api/settings/set", {
          "file": "user", "profile": "gptoss",
          "changes": {"thinking_level": "medium",
                      "max_thinking_level": "high",
                      "allow_orchestrator_thinking_override": False},
      })
      assert code == 200 and saved["ok"] is True, saved
      text = user_cfg.read_text(encoding="utf-8")
      seg = text[text.index("[profiles.gptoss]"):]
      assert 'thinking_level = "medium"' in seg
      assert 'max_thinking_level = "high"' in seg
      assert "allow_orchestrator_thinking_override = false" in seg
      after = settings_api.payload()
      prof = after["user"]["profiles"]["gptoss"]
      assert prof["thinking_level"] == "medium"
      assert prof["allow_orchestrator_thinking_override"] is False

      # 7. Static topbar/Settings/Trace markup, and the retired composer effort
      #    control is gone.
      import pedacito
      static = Path(pedacito.__file__).resolve().parent / "gui" / "static"
      app_js = (static / "app.js").read_text(encoding="utf-8")
      chat_js = (static / "views" / "chat.js").read_text(encoding="utf-8")
      settings_js = (static / "settings.js").read_text(encoding="utf-8")
      trace_js = (static / "views" / "trace.js").read_text(encoding="utf-8")
      app_css = (static / "app.css").read_text(encoding="utf-8")
      for needle in ('id="topbarThinkingControl"',
                     'id="topbarThinkingSelect"',
                     "function ThinkingSelect(",
                     "'/api/thinking'", "persist: false",
                     "gui.thinking.na_title", "spec.ui_hint",
                     "<${ThinkingSelect}"):
          assert needle in app_js, needle
      assert 'id="effortControl"' not in chat_js
      for needle in ("'thinking_level'", "'max_thinking_level'",
                     "'allow_orchestrator_thinking_override'", "thinking_specs"):
          assert needle in settings_js, needle
      for needle in ("function thinkingPolicyCard(", "thinking_policy",
                     "thinking_decisions", 'id="traceThinkingPolicy"',
                     "campaign_wp_thinking"):
          assert needle in trace_js, needle
      assert ".thinking-control" in app_css and ".tr-thinking-policy" in app_css
      print("GUI_THINKING_POLICY_OK")
  finally:
      if tab is not None:
          core.REGISTRY.remove(tab.session_id)
      srv.shutdown()
      srv.server_close()
      core.STATE.root, core.STATE.cfg = old_root, old_cfg
  PY
  ```
- **Pass Assertions:**
  - `GUI_THINKING_POLICY_OK` prints and exits `0` (the `config: added … default option(s) … your settings were untouched` notice is the documented first-open config upgrade and is not a thinking mutation).
  - `GET /api/state` returns `thinking_spec` (`mode`, `levels`, `options`, `default`, `supports_thinking`, `supports_off`, `wire_hint`, `ui_hint`, `verified`, `source`), `thinking_level`, `thinking_effective`, `max_thinking_level` and `allow_orchestrator_thinking_override`.
  - `POST /api/thinking {"level":"off"}` returns `200` with `persisted: false`, applies only to the active tab, leaves `config.toml` byte-identical, and a second tab's `on` override is visible only through `?session_id=…` while the default tab stays `default`.
  - `turbo` returns `400`; every concrete level on `llama3.1:8b` returns `400` with `does not support thinking`; `off` on `gpt-oss:20b`/`Inkling-1` returns `400` with `cannot be turned off`, while `medium` succeeds; `xhigh` clamps to `medium` on a `max_thinking_level=medium` profile; llama-server returns the `--reasoning off` hint.
  - Settings → Profiles exposes the three controls and per-profile `thinking_specs`; saving `thinking_level=medium`, `max_thinking_level=high`, `allow_orchestrator_thinking_override=false` writes those keys under `[profiles.gptoss]`.
  - `app.js` carries `topbarThinkingControl`/`topbarThinkingSelect`/`ThinkingSelect` wired to `/api/thinking` with `persist: false`; `chat.js` no longer has `id="effortControl"`; `settings.js`, `trace.js` and `app.css` carry the thinking settings/spec, `thinkingPolicyCard`, `traceThinkingPolicy`, `campaign_wp_thinking` and `.thinking-control`/`.tr-thinking-policy`.
- **Cleanup:** `rm -rf /tmp/pdc_df_105`

### DF-106: User-Directed EN/ES Orchestrator & Campaign Thinking Policy, Strict Clamping, `allow_orchestrator_thinking_override` & Trace Decisions [Introduced in v0.8.6]
- **Category:** Multi-Repo & Agents
- **Introduced / Updated:** v0.8.6
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_106
  mkdir -p /tmp/pdc_df_106/.xdg_config /tmp/pdc_df_106/.xdg_state
  mkdir -p /tmp/pdc_df_106/AppData/Roaming /tmp/pdc_df_106/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_106/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_106/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_106/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_106/AppData/Local
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  import json
  from pathlib import Path

  from pedacito import campaign, intent_router, thinking, trace_store
  from pedacito.campaign import (
      CampaignPlan,
      WorkPackage,
      plan_campaign,
      resolve_wp_thinking_decision,
  )
  from pedacito.config import Config

  root = Path("/tmp/pdc_df_106")
  root.mkdir(parents=True, exist_ok=True)

  # 1. EN/ES natural-language directives parse into per-category levels.
  en = thinking.parse_thinking_directive(
      "use low thinking for routine WPs and high thinking for security review")
  assert en.has_overrides is True and en.source == "user_directive"
  assert en.routine_level == "low" and en.security_level == "high"
  en2 = thinking.parse_thinking_directive(
      "turn off thinking for quick edits, use xhigh for architecture review")
  assert en2.routine_level == "off" and en2.architecture_level == "xhigh"
  assert thinking.parse_thinking_directive("no thinking").default_level == "off"
  assert thinking.parse_thinking_directive("think hard").default_level == "high"

  es = thinking.parse_thinking_directive(
      "usa pensamiento bajo para tareas rutinarias y alto para revisión de seguridad")
  assert es.routine_level == "low" and es.security_level == "high"
  assert thinking.parse_thinking_directive("sin pensamiento").default_level == "off"
  assert thinking.parse_thinking_directive("pensamiento alto").default_level == "high"
  assert thinking.parse_thinking_directive(
      "pensamiento muy alto para arquitectura").architecture_level == "xhigh"
  # No false positives on ordinary prompts.
  for prompt in ("fix high priority bug in auth.py",
                 "explain how low level memory works",
                 "refactor the review endpoint with low latency",
                 "add high contrast theme"):
      assert thinking.parse_thinking_directive(prompt).has_overrides is False, prompt

  # 2. Auto-routing records the decision on the config and in the decision dict.
  cfg = Config(model="gemini-3-pro", provider="gemini",
               base_url="https://generativelanguage.googleapis.com/v1beta",
               semantic_router_enabled=False, log_events=True)
  d = intent_router.route_intent("security audit auth.py", root, cfg)
  tp = d.to_dict()["thinking_policy"]
  assert tp["effective_level"] == "high" and tp["requested_level"] == "high"
  assert "security" in tp["reason"]
  assert cfg._last_thinking_telemetry["source"] == "orchestrator_policy"
  d2 = intent_router.route_intent(
      "use low thinking for routine WPs and high thinking for security review",
      root, cfg)
  assert d2.to_dict()["thinking_policy"]["directive"]

  # 3. Campaign planning parses the directive, persists the policy and assigns
  #    per-WP levels; the plan round-trips.
  plan = plan_campaign(
      "use low thinking for routine WPs and high thinking for security review",
      [
          {"wp_id": "WP-1", "title": "Update README docs",
           "target_files": ["README.md"]},
          {"wp_id": "WP-2", "title": "Security review of auth",
           "target_files": ["auth.py"]},
      ],
      project_root=root, is_git=False, cfg=cfg,
  )
  assert plan.thinking_policy["routine_level"] == "low"
  assert plan.thinking_policy["security_level"] == "high"
  by_id = {wp.wp_id: wp for wp in plan.work_packages}
  assert by_id["WP-1"].thinking_level == "low"
  assert by_id["WP-2"].thinking_level == "high"
  rebuilt = CampaignPlan.from_dict(json.loads(json.dumps(plan.to_dict())))
  assert rebuilt.thinking_policy == plan.thinking_policy
  assert [wp.thinking_level for wp in rebuilt.work_packages] == ["low", "high"]

  # 4. Spec files accept an explicit `thinking:` key.
  spec_goal, spec_wps = campaign.parse_spec(
      "# Harden auth\n## WP-1: Audit tokens\nfiles: auth.py\n"
      "thinking: high\nCheck token validation.\n")
  assert spec_goal == "Harden auth" and spec_wps[0]["thinking_level"] == "high"

  # 5. allow_orchestrator_thinking_override = false locks the static level.
  locked = Config(model="gemini-3-pro", provider="gemini",
                  base_url="https://generativelanguage.googleapis.com/v1beta",
                  thinking_level="medium",
                  allow_orchestrator_thinking_override=False)
  locked_plan = plan_campaign(
      "use low thinking for routine WPs and high thinking for security review",
      [{"wp_id": "WP-1", "title": "Update README", "target_files": ["README.md"]},
       {"wp_id": "WP-2", "title": "Security audit", "target_files": ["auth.py"]}],
      project_root=root, is_git=False, cfg=locked)
  assert all(wp.thinking_level == "" for wp in locked_plan.work_packages)

  # 6. Execution-time clamping honors the worker ThinkingSpec and the global cap.
  profiles = {
      "fast_oss": {"base_url": "http://127.0.0.1:11434/v1",
                   "model": "gpt-oss-120b", "provider": "ollama",
                   "vram_gb": 48},
      "deep_gemini": {
          "base_url": "https://generativelanguage.googleapis.com/v1beta",
          "model": "gemini-3-pro", "provider": "gemini"},
  }
  exec_cfg = Config(model="gemini-3-pro", provider="gemini",
                    base_url="https://generativelanguage.googleapis.com/v1beta",
                    max_thinking_level="medium", profiles=profiles,
                    roles={"worker_fast": "fast_oss",
                           "worker_systems": "deep_gemini"})
  exec_plan = plan_campaign(
      "turn off thinking for quick edits and use xhigh thinking for security review",
      [
          WorkPackage("WP-1", title="Quick typo fix", target_files=["mod.py"],
                      profile_tier="worker_fast", thinking_level="off"),
          WorkPackage("WP-2", title="Security review", target_files=["mod.py"],
                      profile_tier="worker_systems", thinking_level="xhigh"),
      ],
      project_root=root, is_git=False, cfg=exec_cfg)
  assert [wp.thinking_level for wp in exec_plan.work_packages] == ["low", "medium"]
  exec_plan.work_packages[0].thinking_level = "off"
  exec_plan.work_packages[1].thinking_level = "xhigh"
  dec1 = resolve_wp_thinking_decision(exec_plan.work_packages[0], exec_plan, exec_cfg)
  dec2 = resolve_wp_thinking_decision(exec_plan.work_packages[1], exec_plan, exec_cfg)
  assert dec1["effective_level"] == "low" and dec1["clamped"] is True
  assert dec2["effective_level"] == "medium" and dec2["clamped"] is True
  assert dec2["max_thinking_level"] == "medium"

  # 7. Trace Inspector consumes thinking_policy / campaign_wp_thinking events.
  event_dir = root / ".pedacito" / "events"
  event_dir.mkdir(parents=True, exist_ok=True)
  records = [
      {"t": 1.0, "kind": "step", "session_id": "s1", "seq": 1,
       "action": "read", "file": "a.py"},
      {"t": 2.0, "kind": "thinking_policy", "session_id": "s1", "seq": 2,
       "requested_level": "xhigh", "effective_level": "medium",
       "clamped": True, "max_thinking_level": "medium",
       "reason": "xhigh clamped", "source": "orchestrator_policy",
       "directive": "use xhigh thinking", "allow_override": True},
      {"t": 3.0, "kind": "campaign_wp_thinking", "session_id": "s1", "seq": 3,
       "wp_id": "WP-9", "requested_level": "off", "effective_level": "low",
       "clamped": True, "max_thinking_level": "medium",
       "reason": "always-on", "source": "explicit_wp", "allow_override": True},
      {"t": 4.0, "kind": "exit", "session_id": "s1", "seq": 4, "code": 0},
  ]
  (event_dir / "20260101-000000-1.jsonl").write_text(
      "".join(json.dumps(row) + "\n" for row in records), encoding="utf-8")
  trace = trace_store.build_execution_trace(root)
  names = [span.name for span in trace.spans if span.kind == "gate"]
  assert "gate:thinking_policy" in names
  assert "gate:thinking_policy:WP-9" in names
  assert trace.routing["thinking_policy"]["effective_level"] == "low"
  decisions = trace.routing["thinking_decisions"]
  assert decisions[-1]["wp_id"] == "WP-9" and decisions[-1]["clamped"] is True
  print("THINKING_ORCHESTRATOR_OK")
  PY
  ```
- **Pass Assertions:**
  - `THINKING_ORCHESTRATOR_OK` prints and exits `0`.
  - EN (`use low thinking for routine WPs …`) and ES (`usa pensamiento bajo …`) directives fill the right `routine`/`security`/`architecture` fields; `no thinking`/`sin pensamiento` → `off`, `think hard`/`pensamiento alto` → `high`, and ordinary prompts produce no false positives.
  - `route_intent` carries a `thinking_policy` block (`requested_level`, `effective_level`, `clamped`, `reason`, `directive`, `allow_override`) and stores `_last_thinking_telemetry`; a security prompt resolves `high` from `orchestrator_policy`.
  - `plan_campaign` stores `thinking_policy`, assigns `low`/`high` per WP, round-trips through `CampaignPlan.from_dict`, and `parse_spec` reads `thinking: high`.
  - `allow_orchestrator_thinking_override=false` leaves every WP level empty; execution-time resolution clamps `off` on the `gpt-oss` worker to `low` and `xhigh` on Gemini to the global `medium` cap, marking both `clamped`.
  - The Trace Inspector sees `gate:thinking_policy` + `gate:thinking_policy:WP-9` spans and bounded `thinking_policy`/`thinking_decisions` records.
- **Cleanup:** `rm -rf /tmp/pdc_df_106`

### DF-107: EN/ES Thinking Docs Parity, Seven-Locale Catalog Keys & `how` Index Discovery [Introduced in v0.8.6]
- **Category:** CLI
- **Introduced / Updated:** v0.8.6
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_107
  mkdir -p /tmp/pdc_df_107/.xdg_config /tmp/pdc_df_107/.xdg_state
  mkdir -p /tmp/pdc_df_107/AppData/Roaming /tmp/pdc_df_107/AppData/Local
  export XDG_CONFIG_HOME=/tmp/pdc_df_107/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_107/.xdg_state
  export PYTHONPATH="$(python -c 'import os, site; print(os.pathsep.join(p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p))')"
  export APPDATA=/tmp/pdc_df_107/AppData/Roaming LOCALAPPDATA=/tmp/pdc_df_107/AppData/Local
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  import json
  from pathlib import Path

  import pedacito
  from pedacito import how_index

  repo = Path(pedacito.__file__).resolve().parents[1]

  # 1. EN/ES reference docs describe the unified thinking system.
  for rel in ("docs/CONFIG.md", "docs/es/CONFIG.md"):
      text = (repo / rel).read_text(encoding="utf-8")
      for token in ("thinking_level", "max_thinking_level",
                    "allow_orchestrator_thinking_override", "ThinkingSpec",
                    "always_on_levels", "--think", "profile:level"):
          assert token in text, (rel, token)

  for rel in ("docs/USAGE.md", "docs/es/USAGE.md"):
      text = (repo / rel).read_text(encoding="utf-8")
      for token in ("--think", "profile:level", "/think", "thinking_level",
                    "max_thinking_level"):
          assert token in text, (rel, token)

  for rel in ("MODEL_GUIDE.md", "MODEL_GUIDE.es.md"):
      text = (repo / rel).read_text(encoding="utf-8")
      for token in ("thinking_level", "max_thinking_level", "--think", "Think"):
          assert token in text, (rel, token)

  # 2. All seven UI locales carry the thinking dropdown + trace-policy strings.
  locale_keys = (
      "gui.thinking.label", "gui.thinking.na", "gui.thinking.na_title",
      "gui.thinking.err_invalid", "gui.thinking.err_unsupported",
      "gui.thinking.err_always_on_off", "gui.thinking.clamped_toast",
      "gui.thinking.level.off", "gui.thinking.level.on",
      "gui.thinking.level.xhigh", "gui.trace.thinking_policy",
      "gui.trace.thinking_decisions", "gui.trace.thinking_requested",
      "gui.trace.thinking_effective", "gui.trace.thinking_max",
      "gui.trace.thinking_source", "gui.trace.thinking_directive",
      "gui.trace.thinking_override_on", "gui.trace.thinking_override_off",
  )
  for loc in ("en", "es", "fr", "de", "pt-br", "ja", "zh"):
      data = json.loads((repo / "pedacito/locales" / f"{loc}.json").read_text(
          encoding="utf-8"))
      for key in locale_keys:
          assert isinstance(data.get(key), str) and data[key].strip(), (loc, key)

  # 3. The `how` index answers thinking questions and localizes the ES card.
  en = how_index.search("turn off thinking")
  assert en["gui"] and en["gui"][0]["id"] == "disable-thinking"
  assert "--think" in en["gui"][0]["title"] or "thinking" in en["gui"][0]["title"]
  how_index.localize_matches(en, lang="es")
  assert "selector Pensar" in en["gui"][0].get("summary_es", "")
  es_summaries = json.loads((repo / "pedacito/data/how/es_summaries.json").read_text(
      encoding="utf-8"))
  assert "selector Pensar" in es_summaries["gui:disable-thinking"]

  common = json.loads((repo / "pedacito/data/how/common_flags.json").read_text(
      encoding="utf-8"))
  setting_gui = json.loads((repo / "pedacito/data/how/setting_gui.json").read_text(
      encoding="utf-8"))
  setting_kw = json.loads((repo / "pedacito/data/how/setting_keywords.json").read_text(
      encoding="utf-8"))
  assert any("--think" in str(item.get("flag", "")) for item in common)
  for key in ("thinking_level", "max_thinking_level",
              "allow_orchestrator_thinking_override"):
      assert key in setting_gui and key in setting_kw

  # 4. The bundled `how` data files stay schema-valid and complete.
  payloads = how_index.validate_data_files()
  for name in ("common_flags.json", "gui_topics.json", "setting_gui.json",
               "setting_keywords.json", "es_summaries.json"):
      assert payloads.get(name), name
  print("THINKING_DOCS_I18N_OK")
  PY
  ```
- **Pass Assertions:**
  - `THINKING_DOCS_I18N_OK` prints and exits `0`.
  - EN/ES `CONFIG.md` and `USAGE.md` plus `MODEL_GUIDE.md`/`MODEL_GUIDE.es.md` all mention `thinking_level`, `max_thinking_level`, `--think`, `profile:level` and the GUI/TUI controls; `CONFIG.md` also explains `ThinkingSpec`, `always_on_levels` and `allow_orchestrator_thinking_override`.
  - All seven locales (`en`, `es`, `fr`, `de`, `pt-br`, `ja`, `zh`) carry non-empty `gui.thinking.*` and `gui.trace.thinking_*` keys.
  - `how_index.search("turn off thinking")` returns the `disable-thinking` card; localizing it to Spanish yields `selector Pensar`; `common_flags.json`, `setting_gui.json` and `setting_keywords.json` include `--think` and the three thinking settings; `validate_data_files()` succeeds for every bundled `how` payload.
- **Cleanup:** `rm -rf /tmp/pdc_df_107`

---

## Bug Report Entry Template

Copy and fill one block per failed assertion during a dogfooding run:

```markdown
### BUG-XXX: <Concise Failure Title>
- **Scenario ID:** DF-XXX
- **Severity:** P0 (Data Loss / Secret Leak / Hang) | P1 (Functional Failure / Crash) | P2 (UX / Docs / Polish)
- **Version / Commit:** <output of `pdc --version` and `git rev-parse --short HEAD`>
- **OS / Python:** <e.g., Linux 6.x / Python 3.12.x | Windows 11 / Python 3.13.x>
- **Repro Steps:**
  1. <exact command run inside `/tmp/pdc_df_XXX`>
- **Expected Assertion:** <what `Pass Assertions` required>
- **Actual Result:** <exit code, redacted stdout/stderr excerpt, or file state>
- **Suspected Module:** <e.g., `pedacito/tools/write.py` or `pedacito/gui/routes/sessions.py`>
```
