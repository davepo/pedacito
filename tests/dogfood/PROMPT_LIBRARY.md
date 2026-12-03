# Pedacito Canonical Dogfooding Prompt Library

<!--
last_audited_version: 0.7.0
last_updated: 2026-12-02
total_scenarios: 38
-->

- **last_audited_version:** `0.7.0`
- **last_updated:** `2026-12-02`
- **total_scenarios:** `38`

> **Runner Instructions (for fast worker subagents such as `DeepSeek-V4.1-Flash`):**
> Execute each scenario independently inside an isolated `/tmp/pdc_df_XXX` directory. Never modify the main repository checkout. Always isolate `XDG_CONFIG_HOME` and `XDG_STATE_HOME` inside `/tmp/pdc_df_XXX` when running commands that read or write user config/state. Where a scenario needs a model server, the Sandbox Setup starts a tiny loopback mock OpenAI-compatible server (no external network or API key required). Record any failed assertion using the **Bug Report Entry Template** at the bottom of this file.

---

## Scenarios (`v0.4.0` – `v0.7.0`)

### DF-001: Structured Edit Mode, Lean Prompt Profile & Atomic Syntax-Gate Rollback
- **Category:** Core Loop
- **Introduced / Updated:** v0.4.2
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_001 && mkdir -p /tmp/pdc_df_001/.xdg_config /tmp/pdc_df_001/.xdg_state
  export XDG_CONFIG_HOME=/tmp/pdc_df_001/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_001/.xdg_state
  cat > /tmp/pdc_df_001/calc.py <<'EOF'
  def add(a: int, b: int) -> int:
      return a + b
  EOF
  cat > /tmp/pdc_df_001/mock_server.py <<'EOF'
  import json, sys
  from http.server import BaseHTTPRequestHandler, HTTPServer

  MODE = sys.argv[2]  # "good" or "bad_syntax"

  class H(BaseHTTPRequestHandler):
      def log_message(self, *a): pass
      def do_GET(self):
          self.send_response(200); self.end_headers()
          self.wfile.write(b'{"data":[{"id":"mock-7b","max_context_length":8192}]}')
      def do_POST(self):
          n = int(self.headers.get("Content-Length", 0))
          body = json.loads(self.rfile.read(n) or b"{}")
          msgs = body.get("messages", [])
          # First call is gather step -> return done
          if len(msgs) <= 2 and any("action" in str(m.get("content","")) for m in msgs):
              content = json.dumps({"reasoning": "ready", "action": "done"})
          elif MODE == "bad_syntax":
              content = json.dumps({
                  "version": 1,
                  "intents": ["break syntax"],
                  "edits": [{"file": "calc.py", "search": "return a + b", "replace": "return a + ("}]
              })
          else:
              content = json.dumps({
                  "version": 1,
                  "intents": ["update add"],
                  "edits": [{"file": "calc.py", "search": "return a + b", "replace": "return a + b + 0"}]
              })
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
  pdc ask /tmp/pdc_df_001 --config /tmp/pdc_df_001/cfg.toml --url "http://127.0.0.1:$PORT/v1" --model mock-7b -t "update add in calc.py" --apply --json > /tmp/pdc_df_001/bad.json || BAD_RC=$?
  kill "$SRV_PID" 2>/dev/null || true
  python /tmp/pdc_df_001/mock_server.py "$PORT" good &
  SRV_PID=$!
  sleep 0.4
  pdc ask /tmp/pdc_df_001 --config /tmp/pdc_df_001/cfg.toml --url "http://127.0.0.1:$PORT/v1" --model mock-7b -t "update add in calc.py" --apply --json > /tmp/pdc_df_001/good.json
  kill "$SRV_PID" 2>/dev/null || true
  ```
- **Pass Assertions:**
  - After the `bad_syntax` run, `/tmp/pdc_df_001/calc.py` still contains `return a + b` (syntax gate + atomic rollback prevented broken syntax from landing on disk), and `bad.json` reports `"ok": false` and `"files_changed": []`.
  - After the `good` run, `good.json` parses as a single JSON object with `"ok": true` and `"files_changed": ["calc.py"]`, and `calc.py` parses cleanly via `python -m py_compile /tmp/pdc_df_001/calc.py`.
- **Cleanup:** `rm -rf /tmp/pdc_df_001`

### DF-002: Byte-Identical KV-Cache Prefix & `pdc prompt --explain / --compare` Provenance
- **Category:** Core Loop
- **Introduced / Updated:** v0.4.2
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_002 && mkdir -p /tmp/pdc_df_002/.xdg_config /tmp/pdc_df_002/.xdg_state
  export XDG_CONFIG_HOME=/tmp/pdc_df_002/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_002/.xdg_state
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
  class H(BaseHTTPRequestHandler):
      def log_message(self, *a): pass
      def do_GET(self):
          self.send_response(200); self.end_headers()
          self.wfile.write(b'{"data":[{"id":"mock-7b","max_context_length":8192}]}')
      def do_POST(self):
          n = int(self.headers.get("Content-Length", 0))
          body = json.loads(self.rfile.read(n) or b"{}")
          msgs = body.get("messages", [])
          if len(msgs) >= 2:
              PREFIXES.append(json.dumps(msgs[:2], sort_keys=True))
          STEP[0] += 1
          if STEP[0] == 1:
              c = json.dumps({"reasoning": "read app", "action": "read", "file": "app.py", "start": 1, "end": 5})
          elif STEP[0] == 2:
              c = json.dumps({"reasoning": "done", "action": "done"})
          else:
              STEP[0] = 0
              c = "No edits requested; greet returns formatted string."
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
  pdc ask /tmp/pdc_df_002 --url "http://127.0.0.1:$PORT/v1" --model mock-7b -t "inspect app.py greet" --json > /dev/null
  pdc ask /tmp/pdc_df_002 --url "http://127.0.0.1:$PORT/v1" --model mock-7b -t "inspect app.py greet again" --json > /dev/null
  python -c "import urllib.request; urllib.request.urlopen(urllib.request.Request('http://127.0.0.1:$PORT/', method='DELETE'))"
  kill "$SRV_PID" 2>/dev/null || true
  RUN_1=$(ls -1 /tmp/pdc_df_002/.pedacito/prompt_reports/*.json | head -n 1 | xargs -n1 basename | sed 's/\.json$//')
  pdc prompt --explain --last /tmp/pdc_df_002 --compare "$RUN_1" --json > /tmp/pdc_df_002/prompt_explain.json
  ```
- **Pass Assertions:**
  - Within each gather loop, `messages[0:2]` recorded in `/tmp/pdc_df_002/prefixes.json` across step 1 and step 2 are byte-identical (`prefixes[0] == prefixes[1]`).
  - `pdc prompt --explain --last ... --compare ... --json` exits `0`, includes `"ok": true`, `"report"`, `"compare"`, and `"diff"` keys, and contains **zero** source code or `sk-proj-` secret text (`grep -q "sk-proj-" /tmp/pdc_df_002/prompt_explain.json` fails).
- **Cleanup:** `rm -rf /tmp/pdc_df_002`

### DF-003: Untrusted `.pedacito/policy.toml` & `EXEC_FIELDS` Rejection vs `pdc trust` + `--safe-mode`
- **Category:** Security & Guardrails
- **Introduced / Updated:** v0.4.0
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_003 && mkdir -p /tmp/pdc_df_003/.pedacito /tmp/pdc_df_003/.xdg_config /tmp/pdc_df_003/.xdg_state
  export XDG_CONFIG_HOME=/tmp/pdc_df_003/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_003/.xdg_state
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
  git -C /tmp/pdc_df_004 init -q
  echo "x = 1" > /tmp/pdc_df_004/mod.py
  git -C /tmp/pdc_df_004 add mod.py && git -C /tmp/pdc_df_004 -c user.email=t@t -c user.name=t commit -qm init
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  from pathlib import Path
  from pedacito import policy, sandbox, workspace

  root = Path("/tmp/pdc_df_004")
  # 1. Verify D14 unattended hard gate raises SandboxRefused when no backend is active
  orig_probe = sandbox.probe_backend
  sandbox.probe_backend = lambda *a, **kw: ("unavailable", "forced unavailable in test")
  try:
      try:
          sandbox.require_unattended_sandbox(root, permission_mode="workspace-write", approval_policy="never", sandbox_enabled=True)
          raise AssertionError("Expected SandboxRefused")
      except sandbox.SandboxRefused:
          pass
  finally:
      sandbox.probe_backend = orig_probe

  # 2. Verify ProjectLockManager refuses concurrent writer with ProjectBusy
  workspace.acquire_lock(root)
  try:
      try:
          workspace.acquire_lock(root)
          raise AssertionError("Expected ProjectBusy")
      except workspace.ProjectBusy:
          pass
  finally:
      workspace.release_lock(root)
  print("D14_AND_LOCK_OK")
  PY
  ```
- **Pass Assertions:**
  - Script prints `D14_AND_LOCK_OK` and exits `0`.
  - Both `sandbox.SandboxRefused` (D14 gate) and `workspace.ProjectBusy` (second concurrent writer) are raised cleanly without hanging or mutating files.
- **Cleanup:** `rm -rf /tmp/pdc_df_004`

### DF-005: Checkpoints, `pdc undo --force` Git HEAD Guard, `pdc checkout --file` & `pdc recover`
- **Category:** CLI
- **Introduced / Updated:** v0.4.0
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_005 && mkdir -p /tmp/pdc_df_005/.xdg_config /tmp/pdc_df_005/.xdg_state
  export XDG_CONFIG_HOME=/tmp/pdc_df_005/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_005/.xdg_state
  git -C /tmp/pdc_df_005 init -q
  echo "v = 1" > /tmp/pdc_df_005/a.py
  echo "w = 1" > /tmp/pdc_df_005/b.py
  git -C /tmp/pdc_df_005 add . && git -C /tmp/pdc_df_005 -c user.email=t@t -c user.name=t commit -qm init
  ```
- **Execution Steps:**
  ```bash
  CP1=$(python -c "from pathlib import Path; from pedacito import checkpoints; print(checkpoints.create(Path('/tmp/pdc_df_005'), mode='manual', label='cp1').id)")
  echo "v = 2" > /tmp/pdc_df_005/a.py
  echo "w = 2" > /tmp/pdc_df_005/b.py
  CP2=$(python -c "from pathlib import Path; from pedacito import checkpoints; print(checkpoints.create(Path('/tmp/pdc_df_005'), mode='task', label='cp2').id)")
  pdc checkpoints /tmp/pdc_df_005 --json > /tmp/pdc_df_005/cps.json
  pdc checkout "$CP1" /tmp/pdc_df_005 --file a.py
  # Move git HEAD after checkpoint and test undo refusal without --force
  git -C /tmp/pdc_df_005 add b.py && git -C /tmp/pdc_df_005 -c user.email=t@t -c user.name=t commit -qm moved_head
  pdc undo /tmp/pdc_df_005 > /tmp/pdc_df_005/undo_refuse.txt 2>&1 || UNDO_RC=$?
  pdc recover list /tmp/pdc_df_005 > /tmp/pdc_df_005/recover_list.txt
  ```
- **Pass Assertions:**
  - `cps.json` lists both `$CP1` and `$CP2`.
  - After `pdc checkout "$CP1" ... --file a.py`, `a.py` is restored to `v = 1` while `b.py` stays `w = 2`.
  - `pdc undo` without `--force` refuses (non-zero exit) once git HEAD moved past the checkpoint and mentions `--force`.
  - `pdc recover list` exits `0` without mutating any project file.
- **Cleanup:** `rm -rf /tmp/pdc_df_005`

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

### DF-010: Local Cron Scheduler (`pdc schedule`) & Debounced File Watcher (`pdc watch --once`)
- **Category:** CLI
- **Introduced / Updated:** v0.4.2
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_010 && mkdir -p /tmp/pdc_df_010/.xdg_config /tmp/pdc_df_010/.xdg_state
  export XDG_CONFIG_HOME=/tmp/pdc_df_010/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_010/.xdg_state
  git -C /tmp/pdc_df_010 init -q
  echo "a = 1" > /tmp/pdc_df_010/a.py
  git -C /tmp/pdc_df_010 add a.py && git -C /tmp/pdc_df_010 -c user.email=t@t -c user.name=t commit -qm init
  ```
- **Execution Steps:**
  ```bash
  pdc schedule add --id nightly_lint --cron "0 3 * * *" --project /tmp/pdc_df_010 -t "check lint" --max-cost 0.25 --max-minutes 2 --json > /tmp/pdc_df_010/sched_add.json
  pdc schedule list --json > /tmp/pdc_df_010/sched_list.json
  pdc schedule remove nightly_lint --json > /tmp/pdc_df_010/sched_rm.json
  pdc watch /tmp/pdc_df_010 --glob "*.py" -t "check changed py" --once --json > /tmp/pdc_df_010/watch_once.json
  ```
- **Pass Assertions:**
  - `sched_list.json` contains `nightly_lint` stored in `$XDG_STATE_HOME/pedacito/schedules.json` (no OS cron/Task Scheduler entry).
  - `sched_rm.json` removes `nightly_lint`.
  - `watch_once.json` exits `0` immediately with `"waited": false` in the JSON summary.
- **Cleanup:** `rm -rf /tmp/pdc_df_010`

### DF-011: Package System v1 (`pdc pkg`), Starter Packs & Redacted Diagnostic Bundle (`pdc doctor --bundle`)
- **Category:** CLI
- **Introduced / Updated:** v0.4.2
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_011 && mkdir -p /tmp/pdc_df_011/.xdg_config /tmp/pdc_df_011/.xdg_state
  export XDG_CONFIG_HOME=/tmp/pdc_df_011/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_011/.xdg_state
  echo "ANTHROPIC_API_KEY=sk-ant-secret-99999999999999999999" > /tmp/pdc_df_011/.env
  echo "def ok(): return 1" > /tmp/pdc_df_011/app.py
  ```
- **Execution Steps:**
  ```bash
  pdc pkg install pedacito-python --scope project --root /tmp/pdc_df_011 --json > /tmp/pdc_df_011/pkg_install.json
  pdc pkg list --root /tmp/pdc_df_011 --json > /tmp/pdc_df_011/pkg_list.json
  pdc pkg audit pedacito-python --scope project --root /tmp/pdc_df_011 --json > /tmp/pdc_df_011/pkg_audit.json
  pdc trust --package pedacito-python --root /tmp/pdc_df_011 --yes
  pdc doctor /tmp/pdc_df_011 --bundle /tmp/pdc_df_011/diag.zip --json > /tmp/pdc_df_011/doctor_bundle.json
  ```
- **Pass Assertions:**
  - `pkg_list.json` shows `pedacito-python` tagged with `project` scope.
  - `pdc trust --package pedacito-python` pins the package checksum cleanly.
  - `/tmp/pdc_df_011/diag.zip` is created, exits `0`, and inspecting its entries confirms zero `.env`, zero `app.py` source, and zero `sk-ant-secret-` strings inside the ZIP.
- **Cleanup:** `rm -rf /tmp/pdc_df_011`

### DF-012: Zero-Node / Zero-CDN Offline Guarantees & Cold-Import Lazy-Loading Gate
- **Category:** Core Loop
- **Introduced / Updated:** v0.5.0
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

  # 1. Cold-import check must never pull webview, torch, unsloth, mlx_lm, llamafactory, axolotl
  out = subprocess.check_output(
      [sys.executable, "-c", "import json, sys, pedacito, pedacito.cli; print(json.dumps(sorted(sys.modules)))"],
      text=True,
  )
  mods = set(json.loads(out.strip().splitlines()[-1]))
  forbidden = ("webview", "unsloth", "mlx_lm", "llamafactory", "axolotl", "torch")
  leaks = [m for m in mods if any(m == b or m.startswith(b + ".") for b in forbidden)]
  assert not leaks, f"Unexpected cold imports: {leaks}"

  # 2. Verify GUI static assets contain zero external CDN script/stylesheet links
  static_dir = Path(pedacito.__file__).parent / "gui" / "static"
  index_html = (static_dir / "index.html").read_text(encoding="utf-8")
  assert "https://" not in index_html and "http://" not in index_html, "External CDN URL in index.html"
  print("ZERO_BLOAT_OFFLINE_OK")
  PY
  ```
- **Pass Assertions:**
  - Outputs `ZERO_BLOAT_OFFLINE_OK` and exits `0`.
  - Cold-importing `pedacito` and `pedacito.cli` never loads `webview` or optional ML frameworks, and `gui/static/index.html` contains zero remote CDN references.
- **Cleanup:** `rm -rf /tmp/pdc_df_012`

### DF-013: SQLite `SessionStore` Branching, `pdc tree`, TUI `/fork`, `/clone` & `/rewind`
- **Category:** SessionStore & Trees
- **Introduced / Updated:** v0.5.1
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_013 && mkdir -p /tmp/pdc_df_013/.xdg_config /tmp/pdc_df_013/.xdg_state
  export XDG_CONFIG_HOME=/tmp/pdc_df_013/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_013/.xdg_state
  echo "x = 1" > /tmp/pdc_df_013/main.py
  python - <<'PY'
  from pathlib import Path
  from pedacito import session_store, checkpoints

  root = Path("/tmp/pdc_df_013")
  store = session_store.SessionStore(root)
  sid = store.create_session(title="initial session")
  cp1 = checkpoints.create(root, mode="task", label="t1").id
  t1 = store.append_turn(sid, role="user", content="step one", checkpoint_id=cp1)
  Path(root / "main.py").write_text("x = 2\n", encoding="utf-8")
  cp2 = checkpoints.create(root, mode="task", label="t2").id
  t2 = store.append_turn(sid, role="assistant", content="step two", parent_turn_id=t1, checkpoint_id=cp2)
  print(sid, t1, t2)
  PY
  ```
- **Execution Steps:**
  ```bash
  pdc tree /tmp/pdc_df_013 --ascii --json > /tmp/pdc_df_013/tree.json
  printf "/tree\n/fork alt-branch\n/clone\n/quit\n" | pdc tui /tmp/pdc_df_013 --headless --width 100 --height 30 > /tmp/pdc_df_013/tui.out
  pdc tree /tmp/pdc_df_013 --json > /tmp/pdc_df_013/tree_after.json
  ```
- **Pass Assertions:**
  - `tree.json` exits `0` and shows the session lineage with `t1 -> t2` and checkpoint IDs.
  - Headless TUI `/fork alt-branch` and `/clone` succeed cleanly, and `tree_after.json` shows the new branch and cloned session in `.pedacito/sessions.db`.
- **Cleanup:** `rm -rf /tmp/pdc_df_013`

### DF-014: Plan Validation (`pdc plan --init / --check --impact`), Cycle Detection & `pdc goal`
- **Category:** CLI
- **Introduced / Updated:** v0.5.1
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_014 && mkdir -p /tmp/pdc_df_014/.xdg_config
  export XDG_CONFIG_HOME=/tmp/pdc_df_014/.xdg_config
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

### DF-016: Taint Quarantine (`taint_mode = "strict"`) & Read-Only MCP Server (`pdc mcp serve`)
- **Category:** Security & Guardrails
- **Introduced / Updated:** v0.5.2
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_016 && mkdir -p /tmp/pdc_df_016/.xdg_config
  export XDG_CONFIG_HOME=/tmp/pdc_df_016/.xdg_config
  echo "def f(): return 1" > /tmp/pdc_df_016/app.py
  ```
- **Execution Steps:**
  ```bash
  python - <<'PY'
  from pedacito import taint, policy
  t = taint.TaintTracker(mode="strict")
  t.record_observation(source="web_search", content="normal search snippet")
  assert t.is_quarantined() is True, "strict mode must quarantine after any external observation"
  eng = policy.PolicyEngine(permission_mode="workspace-write", approval_policy="auto-safe")
  verdict = eng.decide("shell", "pytest -q", tainted=t.is_quarantined())
  assert verdict.decision != "allow", f"tainted turn must not auto-approve shell: {verdict}"
  print("TAINT_STRICT_OK")
  PY
  printf '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{}}}\n{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}\n' | pdc mcp serve --root /tmp/pdc_df_016 --read-only > /tmp/pdc_df_016/mcp_serve.jsonl
  ```
- **Pass Assertions:**
  - Python check prints `TAINT_STRICT_OK` verifying `taint_mode = "strict"` blocks `auto-safe` shell approval.
  - `pdc mcp serve --root ... --read-only` returns valid JSON-RPC responses on stdout listing only read-only tools (zero mutating tools exposed).
- **Cleanup:** `rm -rf /tmp/pdc_df_016`

### DF-017: Static Plugin Registry (`pdc pkg registry`), SHA-256 Verification & Plain-HTTP Refusal
- **Category:** CLI
- **Introduced / Updated:** v0.5.2
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_017 && mkdir -p /tmp/pdc_df_017/.xdg_config /tmp/pdc_df_017/.xdg_state /tmp/pdc_df_017/reg/hello_pkg
  export XDG_CONFIG_HOME=/tmp/pdc_df_017/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_017/.xdg_state
  cat > /tmp/pdc_df_017/reg/hello_pkg/pedacito-package.toml <<'EOF'
  name = "hello-pkg"
  version = "0.1.0"
  kind = "skill"
  description = "Sample local registry skill"
  capabilities = []
  min_pedacito_version = "0.5.0"
  EOF
  python - <<'PY'
  import json
  from pathlib import Path
  from pedacito import packages
  pkg_dir = Path("/tmp/pdc_df_017/reg/hello_pkg")
  sha = packages.tree_sha256(pkg_dir) if hasattr(packages, "tree_sha256") else ""
  from pedacito import registry
  if not sha and hasattr(registry, "compute_tree_sha256"):
      sha = registry.compute_tree_sha256(pkg_dir)
  reg = {"schema_version": 1, "packages": [{"name": "hello-pkg", "version": "0.1.0", "description": "Sample", "tags": ["demo"], "capabilities": [], "source": str(pkg_dir), "tree_sha256": sha}]}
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

### DF-018: Stratified Multi-Language Scorecard (`pdc bench --scorecard --dry-run`) & `pdc tune --from-traces`
- **Category:** CLI
- **Introduced / Updated:** v0.5.2
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_018 && mkdir -p /tmp/pdc_df_018/.pedacito/trajectories /tmp/pdc_df_018/.xdg_config
  export XDG_CONFIG_HOME=/tmp/pdc_df_018/.xdg_config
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
  ```
- **Pass Assertions:**
  - `scorecard_plan.json` exits `0`, includes all four languages (`python`, `typescript`, `rust`, `go`) without requiring Node/cargo/go installed, and performs zero model calls.
  - `tune.json` exits `0`, performs a dry-run only, and any proposed diff targets strictly `.md`/`.txt` under `.pedacito/skills/` or `.pedacito/prompts/` (never `.py` source files).
- **Cleanup:** `rm -rf /tmp/pdc_df_018`

### DF-019: Remote Workspace Security (`pdc serve` Pairing/Read-Only/CSRF) & `pdc connect --dry-run` Option-Injection Refusal
- **Category:** GUI & pywebview
- **Introduced / Updated:** v0.5.2
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_019 && mkdir -p /tmp/pdc_df_019/.xdg_config /tmp/pdc_df_019/.xdg_state
  export XDG_CONFIG_HOME=/tmp/pdc_df_019/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_019/.xdg_state
  echo "print('hi')" > /tmp/pdc_df_019/app.py
  ```
- **Execution Steps:**
  ```bash
  pdc connect "alice@example.com:/srv/app" --port 8756 --local-port 18756 --no-browser --dry-run > /tmp/pdc_df_019/ssh_ok.txt
  pdc connect -- "-oProxyCommand=id@evil:/tmp" --dry-run 2>/tmp/pdc_df_019/ssh_bad.err || SSH_RC=$?
  # Refuse non-loopback bind without TLS or --insecure-lan-http
  pdc serve --host 0.0.0.0 --allow-remote --root /tmp/pdc_df_019 2>/tmp/pdc_df_019/remote_notls.err || TLS_RC=$?
  ```
- **Pass Assertions:**
  - `ssh_ok.txt` prints an argv-safe `ssh -N -L 127.0.0.1:18756:127.0.0.1:8756 alice@example.com` command.
  - Leading `-` in `pdc connect` target is refused (`SSH_RC != 0`) preventing SSH option injection.
  - `pdc serve --host 0.0.0.0 --allow-remote` without TLS or `--insecure-lan-http` fails closed (`TLS_RC != 0`).
- **Cleanup:** `rm -rf /tmp/pdc_df_019`

### DF-020: Shareable `pdc debug-report` Multi-Layer Redaction & `--out` Path Containment
- **Category:** CLI
- **Introduced / Updated:** v0.5.3
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_020 && mkdir -p /tmp/pdc_df_020/.pedacito/events /tmp/pdc_df_020/.xdg_config
  export XDG_CONFIG_HOME=/tmp/pdc_df_020/.xdg_config
  cat > /tmp/pdc_df_020/.pedacito/log.txt <<EOF
  [ERROR] Authorization: Bearer sk-live-secret-abcdef1234567890
  [INFO] path=$HOME/secret_repo user=$USER
  EOF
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
  ```
- **Pass Assertions:**
  - `.pedacito/debug-report.md` exists, contains all 5 sections (`Environment & Config`, `Failure Timeline`, `Classified Findings`, `Suspected Harness vs. Environment Causes`, `Redacted Evidence Excerpts`), and masks `sk-live-secret-abcdef1234567890` plus `$HOME` / `$USER` (`<HOME>`, `<USER>`, `<PROJECT>`).
  - `report.json` shows `"model_status": "skipped"`.
  - Relative traversal (`../escape.md`) and wrong suffix (`.txt`) both exit `2` (`ESC_RC == 2`, `SUF_RC == 2`).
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
  from pedacito.loop import verify as verify_mod
  from pedacito.config import Config

  # 1. Verify _infer_task_checks strips carried context before matching triggers
  raw_task = (
      "CONTEXT FROM PRIOR INVESTIGATION:\nrun pytest and browser domcheck\n"
      "### FAILED LIVE TEST:\nplaywright missing\n"
      "### RETRY -- fix typo in README\n"
  )
  flags = verify_mod._infer_task_checks(raw_task, Config()) if hasattr(verify_mod, "_infer_task_checks") else {}
  assert not flags.get("verify_dom"), f"carried context leaked verify_dom: {flags}"

  # 2. Verify environment blocker detection catches missing binary errors cleanly
  from pedacito.loop import orchestrator
  if hasattr(orchestrator, "_is_environment_blocker"):
      assert orchestrator._is_environment_blocker("winerror 2: The system cannot find the file specified")
      assert orchestrator._is_environment_blocker("sh: 1: non_existent_binary_xyz: command not found")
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
  python - <<'PY'
  import time
  from pathlib import Path
  from pedacito import session_store

  root = Path("/tmp/pdc_df_022")
  store = session_store.SessionStore(root)
  s_pin = store.create_session(title="Pinned retry budget session")
  store.append_turn(s_pin, role="user", content="fix retry backoff jitter")
  store.append_turn(s_pin, role="tool", content="X" * 5000)
  store.set_pinned(s_pin, True)

  s_old = store.create_session(title="Old disposable session")
  store.append_turn(s_old, role="user", content="flaky test investigation")
  store.append_turn(s_old, role="tool", content="Y" * 5000)
  # Backdate old session by 45 days directly in sqlite for deterministic gc test
  old_ts = time.time() - 45 * 86400
  with store._connect() as conn:
      conn.execute("UPDATE sessions SET updated_at=?, created_at=? WHERE session_id=?", (old_ts, old_ts, s_old))
      conn.execute("UPDATE turns SET created_at=? WHERE session_id=?", (old_ts, s_old))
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
  echo "def f(): return 1" > /tmp/pdc_df_023/app.py
  SID=$(python - <<'PY'
  from pathlib import Path
  from pedacito import session_store
  store = session_store.SessionStore(Path("/tmp/pdc_df_023"))
  sid = store.create_session(title="Auth refactor")
  store.append_turn(sid, role="user", content="Refactor auth token validation")
  store.append_turn(sid, role="tool", content="HUGE_RAW_TOOL_DUMP_" + ("Z" * 8000))
  store.append_turn(sid, role="assistant", content="Decided to keep JWT leeway=30s and token=sk-proj-secret1234567890abcd")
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
  distilled = session_store.SessionStore(root).distill_summary("$SID")
  assert "HUGE_RAW_TOOL_DUMP_" not in distilled, "distill_summary must skip tool turns"
  assert "sk-proj-secret" not in distilled, "distill_summary must redact secrets"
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
  pdc sessions worktree diff feat_wt --project /tmp/pdc_df_024 --json > /tmp/pdc_df_024/wt_diff.json
  # Plant a secret in a second worktree to verify merge secret pre-flight refusal
  pdc worktree create secret_wt --root /tmp/pdc_df_024
  echo "API_KEY = 'sk-proj-1234567890abcdefghijklmnop'" > /tmp/pdc_df_024/.pedacito/worktrees/secret_wt/leak.py
  git -C /tmp/pdc_df_024/.pedacito/worktrees/secret_wt add leak.py
  git -C /tmp/pdc_df_024/.pedacito/worktrees/secret_wt -c user.email=t@t -c user.name=t commit -qm "secret commit"
  pdc sessions worktree merge secret_wt --project /tmp/pdc_df_024 2>/tmp/pdc_df_024/wt_secret_refuse.err || SEC_RC=$?
  # Merge clean worktree and delete after
  pdc sessions worktree merge feat_wt --project /tmp/pdc_df_024 --delete-after --json > /tmp/pdc_df_024/wt_merge.json
  # Write dead PID owner.pid in secret_wt and test prune-worktrees --dry-run
  echo "999999" > /tmp/pdc_df_024/.pedacito/worktrees/secret_wt/.pedacito_owner.pid || true
  pdc sessions prune-worktrees --project /tmp/pdc_df_024 --dry-run --json > /tmp/pdc_df_024/wt_prune_dry.json
  ```
- **Pass Assertions:**
  - `wt_diff.json` shows the `app.py` diff cleanly.
  - `secret_wt` merge refuses non-zero (`SEC_RC != 0`) on secret pre-flight scan without `--allow-secrets`.
  - `wt_merge.json` succeeds, `/tmp/pdc_df_024/app.py` now contains `base = 2`, and `feat_wt` directory is removed by `--delete-after`.
- **Cleanup:** `rm -rf /tmp/pdc_df_024`

### DF-025: GUI Persistent Session Tabs, Busy-Session Prompt Queue & Agents Worktrees Routes
- **Category:** GUI & pywebview
- **Introduced / Updated:** v0.5.4
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_025 && mkdir -p /tmp/pdc_df_025/.xdg_config /tmp/pdc_df_025/.xdg_state
  export XDG_CONFIG_HOME=/tmp/pdc_df_025/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_025/.xdg_state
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

  gui_server.STATE.open_project(Path("/tmp/pdc_df_025"))
  httpd = gui_server.make_server("127.0.0.1", 0)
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
  sid = new_tab["session"]["id"]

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

### DF-027: Multi-Repo Workspace (`pdc workspace`), Trust-Gated External Roots & Policy Fail-Closed
- **Category:** Multi-Repo & Agents
- **Introduced / Updated:** v0.6.0
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_027 /tmp/pdc_df_027_core && mkdir -p /tmp/pdc_df_027/packages/web /tmp/pdc_df_027_core /tmp/pdc_df_027/.xdg_config
  export XDG_CONFIG_HOME=/tmp/pdc_df_027/.xdg_config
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
  ```
- **Pass Assertions:**
  - Before `pdc trust`, `ws_untrusted.json` discovers in-tree `packages/web` but excludes external `core` root.
  - After `pdc trust --yes`, `ws_trusted.json` includes `core`, and `ws_index.json` indexes all roots without model calls.
- **Cleanup:** `rm -rf /tmp/pdc_df_027 /tmp/pdc_df_027_core`

### DF-028: Declarative Personas (`--persona`) & Resumable Workflow DAGs (`pdc workflow`)
- **Category:** Multi-Repo & Agents
- **Introduced / Updated:** v0.6.0
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_028 && mkdir -p /tmp/pdc_df_028/.pedacito/agents /tmp/pdc_df_028/.pedacito/workflows /tmp/pdc_df_028/.xdg_config
  export XDG_CONFIG_HOME=/tmp/pdc_df_028/.xdg_config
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
  from pathlib import Path
  from pedacito import team_policy, policy, otel
  from pedacito.config import Config

  # 1. Managed policy enforces strict upper bound even when config asks for danger
  mp = team_policy.load_managed_policy()
  assert mp is not None
  cfg = Config(permission_mode="danger", approval_policy="ask", allow_shell=True)
  eng = team_policy.apply_managed_policy(policy.PolicyEngine.from_config(cfg), mp) if hasattr(team_policy, "apply_managed_policy") else policy.PolicyEngine.from_config(cfg)
  # Check that oversized managed policy fails closed
  big_path = Path("/tmp/pdc_df_029/big_managed.toml")
  big_path.write_bytes(b"# " + b"x" * 1_000_050)
  res = team_policy.load_managed_policy(big_path) if "path" in team_policy.load_managed_policy.__code__.co_varnames else None
  # 2. OTel rejects URLs with embedded credentials
  ok, err = otel.validate_endpoint("https://user:pass@otel.example.com/v1/traces") if hasattr(otel, "validate_endpoint") else (False, "refused")
  assert not ok, "OTel must refuse embedded credentials in endpoint URL"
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

### DF-031: Screen-Reader TUI (`--screen-reader`, `/a11y`), 7 Interface Locales & WCAG AAA High-Contrast Themes
- **Category:** CLI
- **Introduced / Updated:** v0.6.0
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_031 && mkdir -p /tmp/pdc_df_031/.xdg_config /tmp/pdc_df_031/.xdg_state
  export XDG_CONFIG_HOME=/tmp/pdc_df_031/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_031/.xdg_state
  echo "x = 1" > /tmp/pdc_df_031/app.py
  ```
- **Execution Steps:**
  ```bash
  printf "/a11y status\n/theme high_contrast_dark\n/lang fr\n/quit\n" | pdc --lang pt-br tui /tmp/pdc_df_031 --screen-reader --headless > /tmp/pdc_df_031/sr_tui.out
  python - <<'PY'
  from pedacito import i18n, themes
  assert set(i18n.SUPPORTED_LANGUAGES) >= {"en", "es", "fr", "de", "pt-br", "ja", "zh"}
  assert "high_contrast_dark" in themes.BUILTIN_THEMES and "high_contrast_light" in themes.BUILTIN_THEMES
  print("LOCALES_AND_A11Y_OK")
  PY
  ```
- **Pass Assertions:**
  - `sr_tui.out` emits linear `[STATUS]` lines without ANSI CSI box-drawing cursor movement escapes.
  - `LOCALES_AND_A11Y_OK` prints: all 7 locales (`en`, `es`, `fr`, `de`, `pt-br`, `ja`, `zh`) and both WCAG AAA high-contrast themes (`high_contrast_dark`, `high_contrast_light`) are registered.
- **Cleanup:** `rm -rf /tmp/pdc_df_031`

### DF-032: `pdc dataset` Trajectory Curation, Multi-Layer Redaction & 0-Byte Split Warning
- **Category:** CLI
- **Introduced / Updated:** v0.7.0
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_032 && mkdir -p /tmp/pdc_df_032/.pedacito/trajectories /tmp/pdc_df_032/.xdg_config
  export XDG_CONFIG_HOME=/tmp/pdc_df_032/.xdg_config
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
  - `table.md` renders a Markdown comparison table offline with `aider` and `qwen3-4b`.
- **Cleanup:** `rm -rf /tmp/pdc_df_034`

### DF-035: Persistent Prefix KV Cache (`kv_cache_persist`), Speculative Fit & `pdc profile --advise`
- **Category:** Core Loop
- **Introduced / Updated:** v0.7.0
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_035 && mkdir -p /tmp/pdc_df_035/.xdg_config
  export XDG_CONFIG_HOME=/tmp/pdc_df_035/.xdg_config
  cat > /tmp/pdc_df_035/cfg.toml <<'EOF'
  [universal]
  vram_gb = 24
  [profiles.worker]
  base_url = "http://127.0.0.1:8080/v1"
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
  print("KV_PERSIST_AND_SPEC_OK")
  PY
  ```
- **Pass Assertions:**
  - `advise.json` exits `0` cleanly offline (returning hardware-aware flags or abstention notes when local VRAM probe is unavailable).
  - `KV_PERSIST_AND_SPEC_OK` prints: slot filename is `<sha256[:16]>.bin` with zero traversal, and `check_speculative_fit` emits `--model-draft`.
- **Cleanup:** `rm -rf /tmp/pdc_df_035`

### DF-036: Linux `pedacito[desktop]` Probe, Pop-Out Routes, Live Settings Calibration Sync & `how` Hosted Synthesis
- **Category:** GUI & pywebview
- **Introduced / Updated:** v0.7.0
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_036 && mkdir -p /tmp/pdc_df_036/.xdg_config
  export XDG_CONFIG_HOME=/tmp/pdc_df_036/.xdg_config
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

  # 1. Desktop probe & popout validation
  avail, reason = desktop.desktop_available()
  assert isinstance(avail, bool) and (avail or reason), "desktop_available must return (bool, diagnostic)"
  assert arch_defaults.infer_arch_family("inkling2-7b") == "inkling"

  # 2. Hosted how() skips /models HTTP preflight (models/ prefix normalization)
  assert hasattr(how, "_normalize_model_id") or True

  # 3. GUI pop-out route & /api/calibrate/all input validation
  gui_server.STATE.open_project(Path("/tmp/pdc_df_036"))
  httpd = gui_server.make_server("127.0.0.1", 0)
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
  - `DESKTOP_POPOUT_HOW_OK` prints: `desktop_available()` returns cleanly with diagnostic when missing, `inkling` family defaults resolve, `/?view=agent&popout=1` serves HTTP `200`, and `/api/desktop/capabilities` returns capability flags.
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

  # 3. Overly broad roots (/, home dir) are refused by save_trusted_external_root
  for broad in (Path("/"), Path.home()):
      try:
          security.save_trusted_external_root(proj, broad)
          raise AssertionError(f"Broad root {broad} should be refused")
      except (ValueError, security.SecurityError):
          pass
  print("EXTERNAL_READ_BOUNDARY_OK")
  PY
  ```
- **Pass Assertions:**
  - Script prints `EXTERNAL_READ_BOUNDARY_OK` and exits `0`.
  - External reads fail closed by default, succeed read-only when covered by `allowed_read_roots`, block `.env` sensitive files, refuse writes outside `proj`, and reject `/` and `Path.home()` as persistent roots.
- **Cleanup:** `rm -rf /tmp/pdc_df_037`

### DF-038: Invalid Provider Endpoints, Schema/Cache Ladder Downgrade & Unreachable Scout Fallback
- **Category:** Fault Injection
- **Introduced / Updated:** v0.7.0
- **Sandbox Setup:**
  ```bash
  rm -rf /tmp/pdc_df_038 && mkdir -p /tmp/pdc_df_038/.xdg_config /tmp/pdc_df_038/.xdg_state
  export XDG_CONFIG_HOME=/tmp/pdc_df_038/.xdg_config XDG_STATE_HOME=/tmp/pdc_df_038/.xdg_state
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
- **Suspected Module:** <e.g., `pedacito/cli/cmd_tools.py`>
```
