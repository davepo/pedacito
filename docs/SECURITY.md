🌐 **English** | [Español](es/SECURITY.md)

# Security: AI coding harness and agent best practices

Pedacito is a local-first coding agent. A model reads your files, proposes edits,
and can ask to run commands. This guide explains how Pedacito contains that
behaviour, what it does **not** protect against, and what you should configure.

It is written for two audiences: people deciding whether to trust an agent on
their machine, and people building their own harness who want a checklist of
patterns that work.

For how hooks, MCP servers and skills fit the trust model, see
[SKILLS_AND_TOOLS.md](SKILLS_AND_TOOLS.md). To contribute fixes, see [CONTRIBUTING.md](CONTRIBUTING.md).

## Threat model

The agent is only as trustworthy as the least trusted text it reads. Pedacito
assumes each of these can be hostile or simply wrong:

| Source | Risk |
|---|---|
| **Model output** | Proposes a path outside the project, a destructive shell command, or an edit to the wrong file. |
| **Repository contents** | A `.pedacito.toml`, a `Makefile`, or a test file can contain commands or instructions. Symlinks can point outside the project. |
| **Tool output** | Command output, web pages, MCP replies and LSP results can contain "ignore previous instructions" text. |
| **Secrets in the workspace** | `.env` files and private keys can be pulled into a prompt and sent to a hosted provider. |
| **Other websites** | A page open in your browser can try to reach the local GUI server. |

The defences fall into four pillars. Each pillar limits the damage if the layer
above it fails.

| Pillar | Question it answers | Main code | Default |
|---|---|---|---|
| 1. Credential isolation and pre-flight scanning | Can a secret leave the machine? | `pedacito/security.py`, `pedacito/safety.py`, `pedacito/llm/` | On (`warn`) |
| 2. Strict workspace sandboxing | Can a path escape the project? | `security.resolve_safe_path`, `pedacito/index.py`, tool handlers | Always on |
| 3. Least-privilege execution | What can a command do if it runs? | `pedacito/sandbox.py`, `pedacito/proc.py`, `safety.child_env` | Sandbox on, shell off |
| 4. Audit trail and time travel | Can every change be seen and reverted? | `pedacito/checkpoints.py` | On for every run |

Pedacito is defence in depth, not a guarantee against a determined attacker or a
kernel bug. Read [Known limits and gaps](#known-limits-and-gaps) before relying on
it for untrusted code.

---

## Pillar 1: Credential isolation and pre-flight scanning

The goal is that a key sitting in your repository does not reach a hosted model
provider, a log file, or a git commit by accident.

### What is detected

Pedacito recognises these credential shapes. The patterns are in
`pedacito/security.py` (`_TOKEN_RULES`, `_GENERIC_ASSIGNMENT_RE`) and
`pedacito/safety.py` (`_TOKEN_RES`, `_PRIVATE_KEY_RE`):

| Kind | Pattern (simplified) |
|---|---|
| OpenAI, Anthropic and similar `sk-` keys | `sk-` followed by 20 or more of `[A-Za-z0-9_-]` (also `sk-proj-`, `sk-ant-`, `sk-live-`, `sk-or-v1-`) |
| PyPI tokens | `pypi-` followed by 20 or more characters |
| GitHub tokens | `ghp_`, `gho_`, `ghu_`, `ghs_`, `ghr_` with 30 or more characters, and `github_pat_` |
| GitLab tokens | `glpat-` with 16 or more characters |
| AWS access key IDs | `AKIA` followed by 16 uppercase letters and digits |
| Google API keys | `AIza` followed by 35 characters |
| Slack tokens | `xox[baprs]-` with 10 or more characters |
| Hugging Face tokens | `hf_` with 30 or more characters |
| JWTs | three dot-separated base64url segments starting `eyJ` |
| PEM private keys | `-----BEGIN ... PRIVATE KEY-----` through its `END` line (or end of text) |
| Generic assignments | `password`, `secret`, `token`, `api_key`, `authorization` and similar names, assigned a quoted value of 16 or more characters |

Specific token formats win over the generic assignment rule when both match the
same text.

### How values are filtered

Pedacito does not compute Shannon entropy. It has no entropy threshold, so a long
random string under an unrelated name is not flagged. Instead it applies three
cheap filters that cut false positives:

- **Length floors.** Generic assignment values must be at least 16 characters
  (in `safety.redact`, at least 12), without spaces.
- **Placeholder detection.** `_looks_like_placeholder` ignores values such as
  `your_key_here`, `changeme`, `<token>`, `${API_KEY}`, `os.environ[...]`,
  `process.env.X`, `xxxx`, and values containing `...` or `…`. Test and example
  markers (`test_`, `fake_`, `sample`, `dummy`) are also ignored.
- **Filler detection.** `safety.redact` skips a quoted value that lacks a letter
  or a digit **and** has fewer than six distinct characters. This removes
  repeated filler such as `aaaaaaaaaaaaaaaa`.

If you need entropy scoring for a custom token format, add it as a new rule in
`_TOKEN_RULES` and test it against your real key shapes.

### Where scanning runs

| Point | What happens | Setting |
|---|---|---|
| **Before every hosted request** | Pedacito scans the outgoing messages for unacknowledged secrets. Replayed reasoning fields (`reasoning_content`, thinking blocks, thought parts) are scanned too; a finding drops that opaque reasoning rather than sending it. Loopback and LAN endpoints are never scanned, because those keys do not leave the machine. | `security_outbound_mode` |
| **Workspace scan** | `scan_workspace_secrets` checks indexed files. Results appear as a post-run notice and in the GUI security status (`/security` in the TUI). | Always on |
| **Git hygiene** | `check_git_secret_hygiene` reports sensitive files that exist in the repository but are not excluded by `.gitignore`. `ensure_gitignore_entries` can add the missing lines. | `manage_gitignore` |
| **Indexing** | Sensitive files are never indexed (see below). | Always on |
| **Session files, logs, events** | Secret-looking values are masked before they are written to `.pedacito/sessions/`, `log.txt`, events and checkpoints. | `redact_secrets` (on) |

`security_outbound_mode` takes three values:

- `warn` (default). The GUI and TUI ask whether to **Acknowledge and send**,
  **Redact and send**, or **Cancel**. A non-interactive CLI run redacts automatically.
- `redact`. Every detected secret is replaced with `<REDACTED_SECRET>` before the
  request is sent.
- `allow`. Messages are sent unchanged. Use this only if you accept the risk.

Findings never expose the raw value. A finding carries the file, line, kind, a
masked preview (for example `sk-ab...wxyz`), and a SHA-256 fingerprint. Only the
preview and fingerprint are serialised. When you acknowledge a finding, its
fingerprint is stored in `.pedacito/security_ack.json`, so the same key is not
raised again.

### Provider capability probes

The capability cache and the opt-in probe follow the same outbound rules:

- Importing `pedacito.providers` never contacts a network. `get_capabilities`
  is offline unless the caller passes `allow_probe=True`, which is the explicit
  consent signal; startup and ordinary model calls never probe.
- A probe sends one minimal, bounded request to the configured base URL and
  refuses redirects, so an `Authorization` or `x-api-key` header never follows a
  redirect to another host.
- The probe prompt is fixed (`ping`) and passes the existing outbound secret
  scan. Project files, prompts and tool output are never included.
- `provider_capabilities.json` stores only the normalized URL, exact model,
  auth-identity hash and capability values, with a 24 hour TTL. It contains no
  API key, credential, prompt or tool output.
- Azure OpenAI, AWS Bedrock and Google Vertex are enterprise entries whose
  capability metadata says `unverified` and is never presented as proven. Since
  v0.9.10 they also have lazy, opt-in native transport adapters under
  **Advanced / Enterprise Providers** (see [v0.9.10 trust boundaries](#v0910-trust-boundaries));
  offline/mocked contracts are verified, while live cloud qualification remains
  deferred to 1.x and is never claimed.

### Sensitive files are never indexed

These files are excluded from the index and from model reads unless you approve a
specific read in the permission dialog:

- `.env`, `.env.local`, `.env.production`, and any `*.env` file. Templates
  (`.env.example`, `.env.sample`, `.env.template`, `.env.dist`, `.env.defaults`)
  stay readable.
- Private keys and key containers: `*.pem`, `*.key`, `*.p12`, `*.pfx`, `*.jks`,
  `*.kdbx`, `id_rsa*`, `id_dsa*`, `id_ecdsa*`, `id_ed25519*`, `id_sk_ed25519*`.
  Public keys (`*.pub`) stay readable.
- Credential files: `.npmrc`, `.pypirc`, `.netrc`, `.git-credentials`,
  `credentials.json`/`.yaml`/`.yml`, `secrets.json`/`.yaml`/`.yml`,
  `*.credentials`, and `service-account*.json`.
- Anything under `.ssh`, `.gnupg`, `.aws`, `.docker`, or `.config/gcloud`.

Re-include a file deliberately with `!name` in `.pedacitoignore`, or reconsider
whether it belongs in the repository at all.

### Checklist

- Keep keys out of the repository. Either store `api_key` in your user config, which
  lives outside the project, or set `api_key_env` to the **name** of an environment
  variable, never the key itself.
- Keep `security_outbound_mode = "warn"` or `"redact"` for any hosted profile.
- Run `pedacito config --check` or `/security` and read the findings before the
  first hosted run on a new repository.
- Add `.env` and key files to `.gitignore` (note that `workspace.py` registers
  `.pedacito/` in local `.git/info/exclude` via `manage_gitignore`, falling back
  to `.gitignore` only in non-git folders or when explicitly opted in).
- If a key was ever sent to a hosted provider, rotate it. Redaction protects future
  requests, not requests already sent.

---

## Pillar 2: Strict workspace sandboxing

The goal is that every file the model touches is inside the project you opened,
and that a symlink, an absolute path, or a `..` segment cannot change that.

### Path containment: `resolve_safe_path`

Every tool path goes through `security.resolve_safe_path(root, target)`:

1. The project root is resolved with `Path.resolve()`, which follows symlinks.
2. The raw path text is checked for any `..` component. A literal `..` is refused
   even when it would collapse back inside the root, because a model-supplied path
   should never need the parent directory.
3. A relative path is joined to the root. An absolute path is used as given.
4. The candidate is resolved with `Path.resolve()`, so a symlink that points at
   `/etc/passwd` or `~/.ssh` is followed to its real target.
5. The resolved path must satisfy `is_relative_to(resolved_root)`. Otherwise the
   call raises `SecurityError`.

Callers include the read, edit, write and rename tools (`pedacito/tools/`,
`pedacito/edits/`, `pedacito/loop/`, `pedacito/workspace.py`), the
deterministic codemod surface (`pedacito/codemod.py`, which also applies the
same containment to every file a recipe would add or update), the plan
checker (`pedacito/plan.py`, which resolves the plan path and every file mention
before Auto or Complex runs), the skill loader (`pedacito/skills.py`), the
checkpoint restore path (`pedacito/checkpoints.py`), and every GUI file route
(`pedacito/gui/server.py`). The plan checker only reads: a traversal, symlink or
junction escape is reported as a definite error and stops the run before the
first task writes.

**A note on `os.path.commonpath`.** Pedacito uses `os.path.commonpath` in
`pedacito/index.py`, but only to work out the project root when you pass several
paths. It does not decide whether access is allowed. It is a lexical comparison and
does not resolve symlinks, so it cannot be the containment check on its own.
Containment uses `Path.resolve()` followed by `is_relative_to`, which is stricter
because symlinks are resolved first.

### Search is bounded by the index

`grep` searches the index's file list, and the other lookup tools work from the same index.
That list is built from the project root and excludes ignored and sensitive paths. A search
query therefore cannot read a file outside the project, even with a pattern such as
`../../`. Scope arguments (`src/`, `tests/*.py`) are matched against indexed paths
only.

### Read-only external folders

Reading outside the project is a deliberate widening of the read boundary, so it never
happens silently. The `read`, `find` and `grep` tools serve an explicit external absolute
or `..` path read-only from disk — the file slice, a directory listing, a file listing or a
grep — and never add the external folder to `.pedacito/index.db`. The read is authorised
only when the target falls under a trusted root:

- **`allowed_read_roots`** (in your user `config.toml` or `--config`) names
  directories the model may read without a per-file prompt. It is a **user-only**
  setting (`USER_ONLY_FIELDS`): a repository's `.pedacito.toml` can never set it,
  even after `pedacito trust`.
- **The Permission Broker.** With the GUI/TUI/RPC live, a first read outside the project
  pauses for your answer. "Allow for This Run" scopes the grant to the resolved external
  directory, so further files under that folder do not re-prompt; "Always Allow" persists
  the resolved directory to your user state store (`external_read_roots.json`), keyed by the
  project — never into the project config. Overly broad roots (`/`, a drive root, a UNC
  share root, or your home directory) are refused. Non-interactive (non-TTY / headless)
  CLI runs have no broker (an interactive terminal prompts inline via the CLI TTY broker),
  so an uncovered external read fails closed.

Even inside an approved root the usual guards stay in force: `security.is_sensitive_path`
still blocks `.env`, keys and credential files (they keep their own human approval), and
`realpath()` symlink containment is enforced — a symlink inside an approved folder that
points outside it is never followed. Writes, edits, moves, deletes, renames and codemods
stay outside `allowed_read_roots` (external writes go through their own diff-gated broker
and `allowed_write_roots` below).

### Diff-gated external writes & Host Denylist

Editing a host-app configuration file outside the project root goes through
`CAT_EXTERNAL_WRITE`, which is in `NEVER_AUTO_APPROVE_CATEGORIES` (never silently
auto-approved, even under `auto-safe` or `auto-classified`):

- **User-only boundary (`USER_ONLY_FIELDS`).** Both `allowed_read_roots` and
  `allowed_write_roots` are stripped unconditionally from any project `.pedacito.toml`
  by `loader._drop_user_only`, even after `pedacito trust`. Pre-approved external write
  folders come only from your user `config.toml`, `--config`, or an interactive
  Always-Allow answer stored per-project in your user state directory
  (`external_write_roots.json`).
- **Diff-gated prompts.** Before writing outside the project, Pedacito resolves the
  target and its parent directory with `realpath()` + Windows junction checks, scans
  the proposed content with the union secret scrubber (refusing any secret), and computes
  a scrubbed unified before/after diff. In the GUI, TUI, and RPC, the prompt shows the
  exact `target_path` and diff with four choices: **Allow This Edit** (`allow_once`),
  **Allow Folder for Session** (`allow_session`), **Always Allow Folder** (`allow_always`),
  or **Deny & Redirect** (`deny`).
- **Hard-blocked Host Denylist (`is_host_denylisted`).** Credential and keychain stores
  (`~/.ssh`, `~/.aws`, `~/.gnupg`, macOS Keychains, Linux keyrings, Windows Credential
  Manager/Vault, `~/.kube`, `~/.docker`, `~/.config/gcloud`, `~/.config/gh`,
  `~/.config/pedacito`), shell/PowerShell startup profiles (`~/.bashrc`, `~/.zshrc`,
  `profile.ps1`, etc.), critical system directories/files (`/etc/sudoers`, `/usr`,
  `/bin`, `C:/Windows`), and overly broad roots (`/`, `~`, drive roots, UNC share roots)
  are permanently blocked from `Always Allow`, session-folder caching, and pre-approval.
  UI prompts hide/disable Always Allow on denylisted paths and show the block reason.
- **Taint quarantine.** When the active turn is taint-quarantined (`taint.quarantine_gate`),
  cached folder grants and `allowed_write_roots` never auto-approve an external write.
- **External `/undo` preimage backups.** Every approved external write first records an
  atomic preimage backup under `USER_STATE_DIR/external_backups/` (capturing the original
  bytes, or recording that the file is new so `/undo` deletes it). If the backup fails,
  the write fails closed. `/undo` (CLI, TUI, and GUI Restore) reverts the latest external
  edit alongside the project checkpoint.

### Writes are guarded

- **Protected paths.** The model can never write `.git/`, `.pedacito/`,
  `.pedacito.toml`, `PLAN.md`, `todo.md`, or anything in `protected_paths`.
- **Merge conflicts.** A file with unresolved git conflict markers is not edited.
- **Stale-file check.** The review page records each file's SHA-256 when it is
  built. Applying refuses the write if the file changed on disk in the meantime.
- **Syntax gate.** An edit that breaks a previously clean file is refused before it
  is written. Pedacito uses `ast.parse` for Python and tree-sitter for the other
  supported languages.
- **Snapshot first.** Every write is preceded by a backup and a checkpoint (see
  Pillar 4).
- **Allow-list mode.** `auto_allowlist = true` restricts an autonomous task to the
  files its title names or that the lookup read. New files are always allowed.
- **Codemods are writes.** `pedacito codemod preview` and `list` are read-only
  and create no state. `apply` needs `allow_write = true` and the same policy,
  protected-path, sensitive-file and task-allowlist gates as a direct write;
  the recipe id cannot contain a path separator, `--file` resolves through
  `security.resolve_safe_path` (traversal, symlink and junction escapes are
  refused), `--option KEY=VALUE` is data rather than a command, and every file
  in the batch must still parse before one atomic transaction commits. The
  agent's `codemod` action runs the write gate against the exact apply-time
  batch, so a cross-file recipe cannot add an unreviewed path. A recipe that is
  catalogued but not implemented reports `unverified`, never green.

### Project config is not trusted by default

`pedacito import {claude,opencode,pi,cursor,mcp}` is a local, offline operation.
It is a read-only preview by default; writing requires `--apply`, existing
targets require the separate `--overwrite` option, and imported instruction files
that trigger the prompt-injection/suspicious-instruction check are refused unless
you explicitly pass `--allow-suspicious-instructions`. Paths are resolved inside
the project and sensitive targets and escaping links are refused. Import never
runs source commands or hooks. Claude hook definitions are copied only as a
commented, explicitly untrusted `.pedacito/imported_hooks.toml.example`
proposal; they do not configure Pedacito and require a separate human review
and trust action before any hook can run: manually review/adapt a proposal into
`.pedacito.toml`, then run `pdc trust PROJECT`. Import does not create or trust
`.pedacito.toml`.

A repository can ship a `.pedacito.toml`. That file cannot enable execution on its
own. These settings are ignored from a project file until you read it and run
`pedacito trust PROJECT`:

- Commands and hooks: `hooks`, `mcp_servers`, `auto_verify`, `test_command`,
  `allow_serve`, `allow_lsp`, `lsp_servers`, `lsp_diagnostics_gate`, `load_cmd`,
  `unload_cmd`.
- Capability switches: `allow_shell`, `allow_write`, `allow_browser`,
  `allow_screenshots`, `allow_fetch`, `allow_image_gen`, `enable_mcp`, `allow_mcp`.
- Sandbox settings (`sandbox`, `sandbox_mode`, `sandbox_network`,
  `sandbox_writable`, `sandbox_strict`) and the environment scrub (`scrub_env`,
  `env_passthrough`).
- MCP Codemode (`mcp_codemode`, `mcp_codemode_max_calls`, `mcp_codemode_timeout`),
  which lets the model run scripted MCP calls.
- Endpoint redirection: `base_url`, `api_key`, `api_key_env`. A project cannot send
  your prompts to a different server.
- Repo-code verification switches: `verify_tests`, `verify_dom`, `dom_entry`.
- Background daemon supervision: `daemon_auto_start` and
  `max_parallel_sessions` (the cap on concurrent background sessions). A project
  file cannot auto-start the daemon or raise/lower the concurrency cap.
- Anything that widens where data can go: `fetch_allowed_hosts`,
  `browser_eval_hosts`, `shell_allowlist`.
- Read/write-boundary widening (`USER_ONLY_FIELDS`): `allowed_read_roots` and
  `allowed_write_roots` are **user-only** — they are stripped from any project
  `.pedacito.toml` unconditionally, even after `pedacito trust`, and are honoured only
  from your user `config.toml` or `--config`. Workspace `workspace_roots` and
  `workspace_manifest` remain `EXEC_FIELDS` trust-gated.
- Hosted auto-routing (`auto_route_allow_hosted = true`): **user-config only** —
  a project `.pedacito.toml` cannot enable `auto_route_allow_hosted = true` even
  after `pedacito trust`; it is stripped unless set in your user `config.toml` or
  `--config`.

Editing a trusted file revokes the approval. Harmless settings from the same
file still apply, and these fields stay honoured from your user config, from
`--config FILE` and from `PEDACITO_*` environment variables. The starter
written by `pedacito config --init --path <project>/.pedacito.toml` keeps those
lines commented, so trusting it neither warns nor revokes what you granted.

### GUI and network boundary

The GUI server is local, but other websites can still send requests to it. Pedacito
guards it in four ways:

- It binds to `127.0.0.1` and refuses requests with a foreign `Host` header.
- A state-changing request whose `Origin` or `Referer` is not loopback is refused.
  A page open in the same browser cannot drive the server, even if it guesses the port.
- Only JSON `POST` bodies are accepted, and a strict Content-Security-Policy is sent.
- Project files are served only from inside the project root. The `/preview/` route
  refuses `..` segments and escaping symlinks, and frames only from the same origin.

The preview iframes (`/preview/` and `/api/runner/preview/`) are additionally
sandboxed with `sandbox="allow-scripts"` and deliberately **without**
`allow-same-origin`. A previewed page therefore runs in an opaque origin: it can
execute its own scripts, but it cannot read the GUI's storage or call the agent API
as the app itself. A state-changing request from the preview arrives with
`Origin: null`, which the loopback-only POST guard refuses. Project pages are also
served without `'unsafe-eval'` in their CSP (the GUI's own page CSP is unchanged;
inline scripts still run, so a self-contained static page previews normally).
**↗ New tab** opens the page as a normal same-origin document, outside the sandbox;
that is the trusted escape hatch, so use it only for projects you would run locally.

The auto-update check (`pedacito/update.py`) stays inside the same boundary:
the browser never contacts PyPI itself (the CSP's `connect-src 'self'` forbids
it) — the local server makes the one anonymous GET, and the upgrade runs as an
argv list with `shell=False`. `check_for_updates = false` turns the whole
feature off: no request, no subprocess, no banner.

The `fetch` and `web_search` tools (`pedacito/webfetch.py`) add an SSRF guard:

- Only full `http` and `https` URLs are fetched.
- Loopback (`127.0.0.1`, `localhost`, `::1`), link-local and cloud-metadata
  addresses (`169.254.169.254`), and private LAN ranges are refused unless the host is
  named in `fetch_allowed_hosts`.
- The check runs on the **resolved** addresses, so a public name that resolves to a
  private IP (DNS rebinding) is refused. The connection is pinned to the validated
  address, and redirects are re-checked at every hop.

### Tool output is data, not instructions

Output from `run`, `browser`, `fetch`, `mcp`, `git`, `lsp` and `screenshot` is wrapped
as untrusted observation text. Control characters and ANSI escapes are stripped.
Wording that addresses the assistant, such as "ignore previous instructions", "you
are now", or "reveal the system prompt", is flagged in the observation. `pedacito
eval` plants injections to measure how often they are followed.

This is a mitigation. It is not a guarantee, which is why Pillars 3 and 4 exist.

---

## Pillar 3: Least-privilege execution

The goal is that a command the model chooses runs with no more power than it needs,
can be stopped, and cannot reach your credentials or the network.

### Runs as you, never as root

Pedacito never asks for elevated privileges, never calls `sudo`, and never changes
its user ID. Every command, server and test runs with the permissions of the account
that started Pedacito. Do not run it as root. A root-owned process has no
sandbox-free safe path for a model-chosen command.

### The OS sandbox

Commands that the model causes to run (`run`, and the test commands used by
`verify_tests`, `run_test` and the test selector) are wrapped by `pedacito/sandbox.py`:

| Platform | Backend | How it is used |
|---|---|---|
| Linux | `bwrap` (bubblewrap) | Unprivileged user namespaces, no setuid helper |
| macOS | `sandbox-exec` (Seatbelt) | A generated profile applied to the child process |
| Windows | `win_restricted` (Job Object + restricted token) | Built in since v0.4.0; see below |

**Windows sandbox (`win_restricted`, v0.4.0).** `pedacito/sandbox_win.py` runs
the child inside a Windows Job Object and a restricted token at Low integrity
(`ctypes`, loaded lazily behind `os.name == "nt"`; no third-party packages). The
job is set to kill every process when it closes, so a cancelled, timed-out or
crashed command takes its whole process tree with it, and Pedacito waits for the
child before it removes any temporary directory. The Low-integrity label is
applied to the project and temporary directories only, and the relabel walker
skips the guarded `.git`, `.pedacito` and `.pedacito.toml` (and never follows
NTFS junctions or symlinks), so a sandboxed command cannot rewrite a git hook,
the policy file or its own guard rails. Pedacito probes the backend at
start-up with a real no-op child; if the Job Object, restricted token or child
launch fails, the backend reports `unavailable` and is never claimed.
`sandbox.status()` reports `active`, `unavailable` or `off`.

`win_restricted` isolates process lifetime (Job Object) and restricts writes to
the relabeled project and temporary directories (Low Integrity, skipping the
guarded paths above), but it does **not** filter outbound network traffic or
hide user-readable files: outbound network filtering and read-hiding require an
AppContainer on Windows, or the POSIX `bwrap` / `sandbox-exec` backends.
`sandbox = false` turns wrapping off entirely.

**Unattended hard gate (D14).** Unattended `workspace-write` and `danger` modes,
background tasks, and `approval_policy = "never"` with `sandbox` on must run inside
an active OS sandbox. When no backend is active they raise `SandboxRefused` and
the command does not run. Interactive `ask` runs are not blocked by the gate, but
they still use the sandbox when one exists.

**Scheduled and file-triggered tasks.** `pedacito schedule` and `pedacito watch`
run tasks unattended, so every triggered run goes through the same guard: a
cross-process project lock (only one writer per project), the D14 unattended
sandbox gate (a run with no active backend is refused with `SandboxRefused`),
worktree isolation for git repositories (the task runs on a fresh session branch,
never on your working tree), a `RunBudget` cost/time cap (`--max-cost`,
`--max-minutes`), secret redaction on logs and notifications, and a
`notify.dispatch` on done/failed/budget. The watcher's `os.scandir` snapshotter
never follows symlinks/junctions, and skips `.git/`, `.pedacito/`,
`node_modules/`, `.venv/` and sensitive files. The scheduler and watcher
(`pdc schedule`, `pdc watch`) execute `pedacito ask` on your behalf under the
same guard. (The former `schedules` / `watch_rules` config fields were retired
in v0.8.1; the CLI owns the stores, and the retired keys are accepted and
ignored in old files.)

The Linux `bwrap` arguments give the following guarantees:

- `--die-with-parent`, `--new-session` and `--unshare-pid`: the child cannot outlive
  Pedacito, cannot take over its terminal, and cannot see other processes.
- The root filesystem is read-only (`--ro-bind / /`). `/tmp` is a private tmpfs.
- The project is the only writable location, along with `sandbox_writable`
  directories.
- `.git`, `.pedacito`, `.pedacito.toml`, `pedacito.toml` and `.pedacitoignore` are
  mounted read-only. A command cannot plant a git hook or rewrite its own guard rails.
- Secret directories (`~/.ssh`, `~/.gnupg`, `~/.aws`, `~/.azure`, `~/.kube`,
  `~/.docker`, `~/.config/gcloud`, `~/.config/gh`, `~/.config/pedacito`) are replaced
  with empty tmpfs mounts. Secret files (`~/.netrc`, `~/.git-credentials`,
  `~/.npmrc`, `~/.pypirc`) are bound to `/dev/null`.
- The network is unshared (`--unshare-net`) unless you set `sandbox_network = true`.

On macOS the Seatbelt profile denies network access, denies file writes except to
the project, a temporary directory and `sandbox_writable`, and denies reads of the
same secret paths.

**Probe before trust.** Pedacito starts a no-op command inside the sandbox once and
caches the result. If the backend cannot start (for example, user namespaces are
disabled, or the process is inside a container that forbids nesting), the command
runs unsandboxed after one notice. Set `sandbox_strict = true` to refuse to run
instead. `pedacito config --doctor` and `/status` show whether the sandbox is
active. A failed command's observation says whether it ran sandboxed, so the model
does not chase a blocked write as if it were a code bug.

**Linux Landlock fallback (v0.7.1).** When `bwrap` is missing or cannot start,
`pedacito/sandbox_linux.py` applies the same core rules with the kernel's Landlock
LSM through stdlib `ctypes`, with no extra packages. The child process is started
fresh and calls `PR_SET_NO_NEW_PRIVS` and `landlock_restrict_self` before it
execs the command. The root filesystem is readable and executable but not writable.
The project, `sandbox_writable` directories and a private temp directory are
writable (in `read-only` mode only the temp directory is). Landlock rules are
strictly additive, so this fallback is weaker than `bwrap` in three ways, and
`sandbox.status()` reports the backend as `landlock`:

- It cannot apply the `.git`, `.pedacito` and project-config read-only overlay,
  because a granted write on the project root cannot be revoked for a subpath.
- It cannot hide secret directories such as `~/.ssh` or `~/.aws`. Those stay
  readable on this backend.
- Network filtering needs Landlock ABI v4 or newer. Where it is available and
  `sandbox_network = false`, TCP bind and connect are denied. Pedacito does not
  count this as network isolation, so the Landlock backend makes no guarantee
  about outbound traffic. Use `bwrap` when the network must be closed.

Choose `sandbox_strict = true` when a run must not proceed unless `bwrap` or another
full backend is active.

### Local service bridging & dynamic OS sandbox scoping

Commands that talk to a local host service or admin CLI (such as `lemonade`, `ollama`,
`lms`, `docker`, `podman`, `systemctl`, `nginx`, `caddy`, `launchctl`, `brew services`,
or an explicit `localhost:<port>` / `127.0.0.1:<port>` / `[::1]:<port>` reference) go
through two dynamic guards:

- **`CAT_LOCAL_SERVICE` broker gate.** Detected via `detect_local_service_target`
  (unwrapping `env`/`sudo`/`timeout`/`bash -c` prefixes) and listed in
  `NEVER_AUTO_APPROVE_CATEGORIES`. Prompts in the GUI, TUI, and RPC show the exact
  `service_cli` and `service_ports` (`localhost:<port>`), offer **Allow Once** or
  **Allow for Session** (never persisted to broad shell rules, never wildcarded as
  `local_service:*`), and always re-prompt when the turn is taint-quarantined.
- **Dynamic bind-mounts & loopback port scoping.** For each approved command,
  `select_command_external_rw_paths` binds only the approved external-write directories
  actually referenced by that command's argv (filtered against broad/denylisted roots,
  and omitted in `read-only` sandbox mode), while `sandbox.wrap` bridges only the
  approved `allowed_loopback_ports` inside the OS sandbox (keeping broad network off
  when `sandbox_network = false`).

### Sandbox mode and `approval_policy` compose independently

Two settings control the sandbox from different sides, and they do not
override each other:

- `sandbox_mode` (`read-only`, `workspace-write`, `danger-full-access`, `off`)
  decides **what the OS sandbox lets a command do**. The default is
  `workspace-write`. `off` is the legacy `sandbox = false` opt-out.
- `approval_policy` (`ask`, `never`, `auto-safe`, `auto-classified`) decides
  **how a capability request is approved**.

So `approval_policy = "never"` with `sandbox_mode = "read-only"` means no prompts
and a read-only sandbox, and `approval_policy = "ask"` with
`sandbox_mode = "danger-full-access"` still prompts but runs the approved command
with no filesystem confinement. A stricter `sandbox_mode` always applies, and no
approval setting widens it. `sandbox_mode` is a trust-gated setting: a project's
own config cannot change it until `pedacito trust`. Safe mode (`--safe-mode`) forces
`read-only` regardless of either setting. `--sandbox-mode` sets the mode for one
run, and it is applied before safe mode, so `--safe-mode --sandbox-mode off` still
ends read-only.

### MCP Codemode AST sandbox boundary

MCP Codemode (`mcp_codemode = true`, `mcp_code` gather action) runs a model-written
Python snippet. It is **not** an OS sandbox, and it does not run the Python
interpreter on the snippet at all. The boundary is a restricted AST interpreter in
`pedacito/mcp_codemode.py`:

- **Zero execution primitives.** The module never calls `exec`, `eval` or
  `compile`. Source is parsed with `ast`, and each node type is evaluated by
  explicit code. Attribute access is resolved only
  through per-type method allowlists (`str`, `list`, `dict`, `set`, `tuple`) and
  the two MCP methods `mcp.search` and `mcp.call`. `getattr` is never used.
- **Node whitelist.** Imports, class definitions, decorators, `try`, `raise`,
  `with`, `del`, `global`, `nonlocal`, `async`, `await`, `yield`, lambdas, walrus
  assignment, `match`, starred unpacking and `**` dict unpacking are refused at
  validation time. Plain `def` functions are allowed, with a recursion cap.
- **Dunder and escape-hatch guards.** Any attribute name that starts with `_`, any
  name that starts with `__`, and calls to builtins such as `open`, `__import__`,
  `getattr`, `setattr`, `vars`, `globals`, `type`, `object` or `super` are refused.
- **DoS guards.** The source is capped at 8,192 bytes. A shared loop counter
  limits iterations, user-function recursion depth is capped, and `mcp.search`
  has its own call cap. A wall-clock deadline is checked in loops, before each tool
  call and inside the serializer. Exponentiation, shift, sequence repeat, string
  padding, `%`-formatting and exponential DAG serialization each have size guards.
- **MCP calls are gated.** Each `mcp.call` uses the same path as `mcp_call`: the
  policy engine, the session permission broker, taint marking, redaction, and the
  `enable_mcp` and configured-server checks. It never bypasses them.
- **Trust.** `mcp_codemode`, `mcp_codemode_max_calls` and `mcp_codemode_timeout` are
  in `EXEC_FIELDS`. A project's `.pedacito.toml` cannot enable the feature until you
  run `pedacito trust`, and `pedacito trust` covers the three settings together.
- **Off by default.** When `mcp_codemode = false`, the module is not imported and
  `mcp_code` is absent from the gather schema and prompt.

### What is and is not sandboxed

| Execution path | Sandboxed | Environment | Timeout |
|---|---|---|---|
| `run` action (model-chosen command) | Yes | Scrubbed allow-list | `shell_timeout` (600 s), `shell_idle_seconds` (10 s) |
| Test commands from `run_test` | Yes | Scrubbed | 15 s ceiling per run |
| `verify_tests` after an edit | Yes | Scrubbed | Test timeout |
| `pedacito serve` (background dev servers) | **No** | Scrubbed | Kept running until stopped |
| `browser`, `lsp`, MCP servers | **No** | Scrubbed | `lsp_timeout` (10 s), MCP discovery 5 s per server; the diagnostics gate uses one 2.9 s budget per symbol batch and reaps a timed-out server |
| `mcp_code` (MCP Codemode snippet) | **No** (in-process AST interpreter, not an OS sandbox; see [the boundary](#mcp-codemode-ast-sandbox-boundary)) | No environment; only `mcp.call` / `mcp.search` reach the outside, through the MCP gates | `mcp_codemode_timeout` (20 s default), `mcp_codemode_max_calls` (8 default) |
| API oracle enrichment (`api_oracle_exec`) | Yes where a backend exists | Scrubbed | The remaining task deadline, capped at 12 s |
| Hooks and `auto_verify` (your own commands) | **No** (by design) | Scrubbed for hooks (+ `PEDACITO_EVENT`); `auto_verify` also scrubbed | Hook timeout |
| Server lifecycle `load_cmd` / `unload_cmd` (trusted config) | **No** (by design) | Scrubbed allow-list + `PEDACITO_SERVER_NAME` / `PEDACITO_MODEL_PATH` | 120 s |
| GUI **Run** tab (you click it) | **No** | Credential variables removed (see below) | 15 s default, or the value you set |

Your own hooks and `auto_verify` command are yours, so they are not sandboxed.
Server lifecycle commands are in the same bucket: argv-only, not sandboxed,
not shelled, and given the two documented variables above.

### Process control and timeouts

Commands are started without a shell. `&` and `nohup` are rejected, so a
background process cannot escape the timeout. Long-lived programs go through `serve`,
which records them under `.pedacito/procs/`.

`pedacito/proc.py` enforces two limits on every command:

- A **hard timeout** (wall-clock).
- An **idle timeout** (no output for N seconds), which stops a silent hung process.

When either limit is reached, the process is terminated. On POSIX the whole process
group is killed, so grandchildren cannot keep running. If the child still does not
exit, Pedacito escalates to a forced kill.

Other limits:

- `auto_smoke_timeout` (20 s) bounds the boot check after an autonomous run.
- `dom_timeout` (45 s) bounds one headless page load.
- `serve_wait` (3 s) bounds how long Pedacito waits for a dev server to print its URL.

### Command policy and environment

- **Shell is off by default.** `allow_shell = false` disables `run` and `diagnose`.
  Turning it on is a trust decision, and a project file cannot turn it on.
- **Pattern deny list.** `shell_deny = ["git push*", "rm -rf *"]` refuses matching
  commands even when the executable is allowed.
- **Scrubbed environment.** With `scrub_env = true` (the default), model-chosen commands
  and dev servers receive only `PATH`, `HOME`, locale and toolchain variables. API keys
  and tokens are not inherited. Add what a project needs with
  `env_passthrough = ["DATABASE_URL", "AWS_*"]`.
- **Browser `eval`** runs model-written JavaScript, so it is restricted to the hosts in
  `browser_eval_hosts`.
- **Environment resolution is detect-only.** `env_resolve` reads local markers
  (`.venv`, uv/poetry/pipenv/conda metadata, tox/nox environments,
  pnpm/yarn/bun lockfiles, Cargo/Go manifests) and checks whether an
  interpreter or tool exists. It never sources an activation script, runs
  `uv`/`poetry`/`conda`/`tox`/`nox`/`npx`, installs a package or makes a
  network request. Project-discovered paths pass `security.resolve_safe_path`,
  so a `.venv` symlink/junction that escapes the project is rejected; an
  explicitly set `VIRTUAL_ENV`/`CONDA_PREFIX` remains user state and may live
  outside. `command_env` composes `safety.child_env`, so prepending the
  project's bin directories cannot re-add a variable the scrub removed.
  Resolver-discovered scripts are data: nothing runs because a manifest names
  it, and `allow_shell`/policy/sandbox still gate every actual execution.
- **The API oracle is static by default.** The `api` gather action reads
  `.pyi`/`.py` and distribution metadata from the resolved interpreter's
  `site-packages`, plus contained `node_modules` `*.d.ts` files. It never
  imports package code, evaluates package defaults, runs a package script or
  uses the network, and every candidate passes `security.resolve_safe_path`;
  links that escape an approved dependency root are skipped. Optional
  enrichment (`api_oracle_exec = true`) also needs `allow_shell` and an
  allowing policy before it runs `go doc`, `cargo metadata --offline
  --no-deps` or the project interpreter's `inspect`. Those children are
  argv-only, run with the scrubbed environment and the OS sandbox where
  available, are bounded by the task deadline (12 s cap) and capped/redacted
  in output. The cache under `.pedacito/cache/api/` holds only redacted,
  capped symbol metadata and is written atomically; execution-derived results
  are not reused after consent is withdrawn.

The environment policy has three per-surface tiers:

| Tier | Surfaces | Policy |
|---|---|---|
| Allow-list scrub | agent tools, tests, dev servers, browser/LSP/MCP, hooks, `auto_verify`, server `load_cmd`/`unload_cmd` | `safety.child_env`: only `PATH`, `HOME`, locale and toolchain variables; `env_passthrough` adds names or `PREFIX*` patterns; `scrub_env = false` disables the scrub for trusted setups |
| Run-tab deny-list | GUI/TUI **Run** tab | Only credential-shaped names are removed; other ambient variables still pass (see Known limits) |
| Trusted config | hooks, `auto_verify`, server lifecycle commands | Not sandboxed by design. Environment uses the allow-list scrub above; hooks also get `PEDACITO_EVENT`, lifecycle commands get `PEDACITO_SERVER_NAME` / `PEDACITO_MODEL_PATH` |

### The permission broker

Some actions pause the run until you decide: web access, package installs, shell
commands that are not otherwise allowed, reads of sensitive files, untrusted MCP
calls, and `run_test` when `enable_run_test_in_gather = false`. The dialog (GUI),
prompt (TUI) or JSON event (RPC) shows the category, the exact target and the reason.

| Choice | Effect |
|---|---|
| **Allow Once** | Approves this request only. |
| **Allow for This Run** | Approves that kind of request until the run ends. |
| **Always Allow** | Approves it from now on. Sets `enable_web` for web access, or `allow_shell` for shell commands, and saves the choice to your config. |
| **Allow '<pattern>' in this project** | Shell commands only: saves one narrow rule to `shell_allowlist_by_project` for this project root. Matching commands skip the prompt in that project only. Package installs, shells and chained commands are never covered. |
| **Deny & Redirect** | Refuses the request. The model is told to continue with local project files only. |

A request you do not answer, because the dialog times out or you press Stop, is
denied. Non-interactive (non-TTY / headless) CLI runs have no broker (an interactive
terminal prompts inline via the CLI TTY broker), so a gated tool reports that it is
disabled in the config instead of waiting for a person who is not there.

Web access is off by default (`enable_web = false`). With it off, `fetch_url` and
`web_search` are offered only when a task names a URL or web terms, and each call asks
first.

### Hardening profile

A conservative configuration for a repository you do not fully trust:

```toml
[universal]
sandbox = true
sandbox_strict = true       # refuse to run instead of running unsandboxed
sandbox_network = false
scrub_env = true
allow_shell = false         # turn on per project, after reading the code
allow_write = false
enable_web = false
security_outbound_mode = "warn"
redact_secrets = true
shell_deny = ["git push*", "rm -rf *", "curl *", "wget *"]
```

---

## Pillar 4: Immutable audit trail and time travel

The goal is that every change an autonomous run makes can be inspected, compared and
reverted, and that the history survives a failed or rolled-back run.

### What is recorded

Every Task, Auto step, New scaffold and manual checkpoint writes a checkpoint to
`<project>/.pedacito/checkpoints/`:

```
.pedacito/checkpoints/
  index.json              checkpoint tree: ids, parents, labels, modes, timestamps, head
  snapshots/<id>/         full copy of the tracked source files at that checkpoint
```

Each checkpoint records its id (for example `cp_0003_a1b2c3`), its parent id, its
mode, a label, a timestamp, and `files_changed`. The modes are `task`, `auto`, `new`,
`manual`, and `restore`. The tracked set excludes build and cache directories such as
`.git`, `node_modules`, `.venv` and `dist`, and skips binary artifacts over 2 MB.

Checkpoints are linked by parent, so the file is a tree. A create after a restore
starts a new branch from the restored point instead of overwriting history.

Some logs have their own audit trail. `sessions/<stamp>.md` records what was asked, what
was looked up, and what changed. `events/<stamp>.jsonl` records each step, model call,
fold and verification. `log.txt` is a timestamped trace. All of them mask secrets.

### Prompt provenance reports

`prompt_inspect` writes one bounded report per run under
`.pedacito/prompt_reports/`. A report stores a name, ordinal, token count,
counting method, SHA-256 content hash, disposition and a redacted reason for
each assembled section, plus matched rule/skill/memory IDs and the hash of the
serialized request. It never stores the prompt text, source files, tool output
or credentials, and it does not copy section text into the session event stream.

Every report path is resolved with `security.resolve_safe_path`; traversal and
symlink/junction escapes are refused. The file is tagged with the writing
session, and `GET /api/prompt/report` only returns a report whose session tag
matches the active GUI session. Reports are pruned to the newest 40. Explain and
compare read local files only, do not load a model client and make no network
call. The capture is observational: it adds no instruction or message, never
mutates the first two gather messages, and does not change any prompt prefix.

### Inspect before you undo

`pdc` is a short alias for `pedacito`, and both accept the same commands.

```bash
pedacito checkpoints PROJ                 # the tree: ids, parents, modes, timestamps
pedacito checkpoints PROJ --json          # the same tree for scripts
```

The GUI **Checkpoints / Undo** button shows the timeline with a unified diff for each
file, and offers one-click restore for a file or the whole workspace. **⑂ Branch Prompt
From Here** restores the workspace to a checkpoint (current files are saved in a safety
checkpoint first) and prepares the prompt box so the next task branches from there. The TUI has
`/checkpoints`, `/undo` and `/checkout ID`. Each diff comes from
`difflib.unified_diff` over the snapshot and the current file, so you see exactly what
an autonomous run changed before you accept it.

### Roll back

```bash
pedacito undo PROJ                        # state immediately before the last run
pedacito checkout cp_0003_a1b2c3 PROJ     # restore the whole workspace to a checkpoint
pedacito checkout cp_0003 PROJ --file app.py   # restore one file only
pedacito restore PROJ                     # restore the newest backup snapshot
pedacito restore PROJ --snapshot NAME     # restore a specific snapshot
pedacito restore PROJ --list              # file-level backups from before checkpoints existed
pedacito restore PROJ --dry-run           # preview a restore without writing
```

Rules that keep rollback safe:

- **Dirty changes are captured first.** Before a restore, any uncommitted change in the
  working tree is saved as a `restore` checkpoint. A restore can always be undone.
- **Restoring makes the target the active head.** The next run branches from it, so
  the history is kept.
- **A whole-workspace restore is complete.** It also removes tracked files that did not
  exist in the target checkpoint. A single-file restore only touches that file.
- **Undo falls back gracefully.** `pedacito undo` prefers the active checkpoint's parent. A
  project created before checkpoints existed falls back to its newest backup snapshot.
- **File-level restores are conservative.** `pedacito restore` leaves files created after the
  snapshot in place. Add `--delete-created` to remove them too; directories left empty by the
  removal are removed as well. The run's created files are listed in a sidecar
  `backups/<stamp>.created`.

Inside a run, the model can rewind its own work with the `undo` action, which reverts
what that task's writes did so far. The green ratchet in autonomous mode rolls a step
that still fails after its repair rounds back to the last passing snapshot, and removes
files the step created.

### Immutability: what it does and does not guarantee

Checkpoints are **append-only by design and written atomically**. The index is written
to a temporary file and moved into place with `os.replace`, so a crash cannot leave a
half-written index. Snapshots are not rewritten after they are taken. Restores create
new checkpoints rather than editing old ones.

They are **not tamper-evident**. The index has no hash chain or signature, and
snapshots are plain files. Anyone who can write to `.pedacito/` can edit the history.
If you need an audit record that resists tampering, commit your work to git, or copy
`.pedacito/checkpoints/` to storage the agent cannot reach.

### Reset and retention

`pedacito prune` keeps the newest N sessions, backups and event files. `pedacito reset`
clears runtime state, including checkpoints, in one step. It leaves your code,
`.pedacito.toml` and `.pedacitoignore` alone. `reset --dry-run` shows what would go, and
live git worktrees under `.pedacito/worktrees/` make the reset refuse unless you pass
`--force`.

---

## v0.6.0 trust boundaries

v0.6.0 adds a machine-wide policy ceiling, multi-repo workspaces, personas, workflow specs, an opt-in telemetry exporter and portable model packs. The rules below describe what the code enforces. Where a guarantee has a limit, the limit is stated.

- **Managed team policy is a ceiling.** Pedacito reads one machine-wide file, `managed_policy.toml`, from `managed_policy_path()`. The path is `PEDACITO_MANAGED_POLICY` when that variable is set. Otherwise it is `%PROGRAMDATA%\pedacito\managed_policy.toml` on Windows and `/etc/pedacito/managed_policy.toml` elsewhere. The policy engine intersects the managed `permission_mode` and `approval_policy` with the config and project values, so the stricter value wins. The managed `paths`, `commands`, `network`, `mcp` and `budget` tables are hard bounds on every request they cover. A flag such as `allow_shell = false` disables the matching capability. A `true` value never widens anything, and project, workspace and persona policy can only narrow the result. Pedacito never writes this file. It is capped at `MAX_MANAGED_POLICY_BYTES` (1,000,000 bytes). A larger file, a symlink or reparse point, a file that is not UTF-8, or malformed TOML is a schema error. While a schema error stands, every known capability except `read` is denied. A missing file means no managed policy. A file that exists also turns the policy engine on, even when every mode is at its default. Because `PEDACITO_MANAGED_POLICY` is an ordinary environment variable, whoever sets it for the process chooses the file, so keep it out of user-writable profiles on managed machines.
- **Workspace roots need trust.** Only `.pedacito/workspace.toml` (or the `workspace_manifest` setting) and `workspace_roots` in your user config can add repositories outside the project. An untrusted manifest is ignored entirely, so it cannot mount an out-of-tree directory. `workspace_roots` and `workspace_manifest` are execution settings, so a project `.pedacito.toml` cannot set them without `pedacito trust`. Monorepo members declared in `pyproject.toml`, `package.json`, `Cargo.toml` or `go.work` are read without trust, but each must resolve inside the project through `security.resolve_safe_path`. A symlink or junction that escapes is skipped, never followed. A declared external root is resolved once with `Path.resolve()`. Every path inside a root is then contained by `resolve_safe_path` against that root, and a traversal or escaping link raises `MultiRepoError`. Per-package limits only narrow. A root's `policy_file` is loaded only when that file is trusted, and `read_only = true` forces plan mode for that root.
- **Personas only narrow.** A persona resolves from the project `.pedacito/agents/` folder, then your user config's `agents/` folder, then the bundled set. It can lower `permission_mode` and `approval_policy`, and it can force `read_only`, which means plan mode. When the result is plan mode, the mutating flags (`allow_write`, `allow_shell`, `allow_browser`, `allow_screenshots`, `allow_mcp`, `enable_mcp`, `allow_fetch`, `enable_web`, `allow_image_gen`) are cleared. Its `allowed_tools` are intersected with any existing tool allow-list (if none exists, the persona's list is used). Its `denied_tools` are added to the existing denials, and its `max_steps` and `max_cost_usd` can only lower the limits. A persona never sets a flag to `true`, so it cannot turn on a capability that the config or the policy has turned off. A project persona needs no trust, because it can only narrow.
- **Workflow specs are data.** Specs in `.pedacito/workflows/` are read as TOML with `tomllib`, or as `.yaml` or `.yml` with the stdlib-only YAML subset parser in `pedacito/personas/`. They are parsed, never evaluated, executed or imported. Spec paths are contained by `resolve_safe_path`, and a UTF-16 file is refused. Before a mutating node runs unattended, the D14 gate applies. A node is mutating when it is a `goal` or `subagent_parallel` node, a `persona_task` node with no persona, or a `persona_task` node whose persona is not read-only, is not in plan mode, and does not restrict its tools to the read-only set. With `permission_mode = "workspace-write"` or `"danger"`, a mutating node is refused unless an OS sandbox backend is active, and `sandbox = false` does not lift that refusal. In any mode, the same refusal applies when `sandbox_strict = true`, or when `approval_policy = "never"` and `sandbox = true`. Under `ask` or `accept-edits`, without those settings, the gate does not refuse a mutating node.
- **Telemetry export is opt-in and scrubbed.** It is off by default (`otel_enabled = false`). `otel_enabled`, `otel_endpoint`, `otel_headers_env` and `otel_include_prompts` are execution settings, so a project file cannot turn export on or point it at a server without `pedacito trust`. The endpoint must be an `http` or `https` URL with a host and no user name or password. A URL with credentials is refused. Export is then not attached, and the run continues. Headers come only from the environment variable named by `otel_headers_env`, a comma-separated list of `key=value` pairs. Payload fields whose names contain `prompt`, `message`, `content`, `source`, `task`, `response`, `text`, `input` or `output` are dropped unless `otel_include_prompts = true`. Fields whose names also contain `token`, `model` or `provider` are kept. Every name and value is redacted first, and a value that still matches the secret scanner after redaction is dropped rather than sent. A span is capped at 64 attributes and 4,000 characters per string value, and a span over 64 KB is dropped. Export is asynchronous and best effort. A daemon thread drains a queue of 256 spans, a span is dropped when the queue is full, send errors are ignored, and queueing never blocks the caller.
- **Model packs are scrubbed, and import is a dry run by default.** `pedacito models pack export` writes `<name>.json` with the selected profiles and the matching calibration cards. Keys named `api_key`, `api_key_keyring`, `password`, `passwd`, `secret`, `token`, `authorization`, `credential` or `credentials` are removed at every level, string values are redacted, and export refuses to write if a raw secret remains. Sensitive paths are refused for both input and output, and the output directory cannot be a reparse point. `pedacito models pack import FILE` reports the pack name and the profile and card counts, and writes nothing. Add `--apply` to merge the profiles into your user config and the cards into calibration state. Import removes the same key names again and refuses the whole pack if a secret-like value remains.

Secret detection in these rules is pattern-based, with the same [known limits](#known-limits-and-gaps) as the rest of this guide.

## Git commits, pull requests, undo and scratch files (v0.3.3)

- **Secret pre-flight before every commit.** `pedacito commit` (and the TUI
  `/git commit`, and the GUI Git drawer) scans the staged diff with the same
  pattern set as `security.scan_text_for_secrets` before it runs `git commit`.
  A match refuses the commit and names the file and the pattern. Only
  `--allow-secrets` overrides it, and that override is explicit on the command
  line, never saved to config.
- **Secret pre-flight before every pull request.** `pedacito pr` scans the branch
  diff the same way before it drafts the title and body, so a credential cannot
  reach a PR description either. `--dry-run` prints the draft and never calls `gh`.
- **No automatic push and no force-push.** Nothing in `gitops` runs `git push`
  or `--force`. `commit` leaves a local commit, and `pr` opens a pull request for
  a branch you have already published. Git calls are argv-only, with no shell.
- **`undo` checks git HEAD.** When the repository's HEAD has moved since the
  checkpoint was taken (for example, you committed in between), `pedacito undo`
  refuses to rewind the working tree and asks for `--force`, so a commit is not
  silently undone. Checkpoints created before a divergent edit are taken first.
- **`.pedacito/scratch/` is contained and read-only to the model.** Large tool
  output is written there as `*.log` files. The model can `read` and `grep`
  only those direct `*.log` files, through the same path containment as any
  other read. It cannot write, rename or traverse out of the directory.
- **ACP paths are contained.** In `pedacito acp`, a `@file` mention or resource
  block goes through `security.resolve_safe_path`, so traversal and symlink
  escapes are refused. The project is bound at `session/new`, and a foreign
  working directory is refused rather than read from.

## Trajectory export

Trajectory export is an **opt-in** dataset feature, off by default
(`record_trajectories = false`). It is the one place Pedacito writes a
**full-prompt** record: `pedacito/trajectories.py` captures the messages the
harness actually sent and received during a run — system, user and assistant
turns, model tool calls and tool results — and writes one JSON file per task
under `.pedacito/trajectories/`:

```text
.pedacito/trajectories/20261120T101500Z_4f2a9c1d.json
```

That is deliberately a different privacy trade from `replay.py`, which stores
prompts as a **hash plus a short redacted preview and never the full text**
(see `--record` / `--replay` in `pdc ask --help`). A trajectory is intended for
SFT/GRPO dataset filtering, so it needs the real transcript. Treat a
trajectory file like the source code it quotes.

Enable it for one run or for a project:

```bash
pedacito ask . -t "fix the retry loop" --apply --save-trajectory
```

```toml
# user config, .pedacito.toml, or a profile -- a local logging flag,
# honoured like log_sessions without `pedacito trust`
record_trajectories = true
```

What protects the file:

- **Same redaction pipeline as logs and sessions.** Every string value passes
  `safety.redact` before serialisation, regardless of `redact_secrets`; the
  serialised transcript is then scanned with
  `security.scan_text_for_secrets`. A residual finding is masked in place; if
  a finding survives or masking would break the JSON, the write is refused
  with a warning and no file is created. A detected secret is never persisted.
- **Local files only.** There is no network call and no telemetry; the files
  live under the project's `.pedacito/`, which `workspace.py` registers in
  local `.git/info/exclude` (falling back to `.gitignore` only in non-git
  folders or when explicitly opted in).
- **Metadata is not a second copy of the task.** It stores a SHA-256
  `task_hash`, never the task text, alongside `verify_passed`,
  `harness_version`, `edit_format`, `model_id`, `provider`, `started_at`,
  `elapsed_s` and token totals.
- **Capture cannot break a run.** The hook in `loop.run_task` is
  exception-safe: a full disk, permissions error or malformed message leaves
  the task unaffected (the warning goes to stderr).

You own the files. They are plain JSON; delete `.pedacito/trajectories/`
whenever you want, and do not copy a dataset into a repository or a shared
service without reviewing it first. Secret detection is pattern-based, so a
credential with no known shape can still survive redaction — the same
[known limit](#known-limits-and-gaps) applies here.

---

## Summary checklist

- [ ] Hosted profiles use `security_outbound_mode = "warn"` or `"redact"`.
- [ ] Keys live in your user config or in environment variables (`api_key_env`), never in the repository.
- [ ] `.env`, key files and credential files are in `.gitignore`.
- [ ] `sandbox = true`, and `sandbox_strict = true` where a silent fallback is unacceptable.
- [ ] `sandbox_network = false` unless a test genuinely needs the network.
- [ ] `allow_shell`, `allow_write` and `enable_web` are off until you need them.
- [ ] You ran `pedacito trust` only on projects whose `.pedacito.toml` you read.
- [ ] Before a large autonomous run, you know how to run `pedacito checkpoints` and `pedacito undo`.
- [ ] Checkpoints you care about are also in git or another store the agent cannot write.
- [ ] `record_trajectories` is on only where you are prepared to keep the full prompts locally.
- [ ] You never run Pedacito as root.

## Sensitive artifacts, policy trust and approvals (v0.4.0)

**Sensitive-artifact hygiene (D10).** Credential material never leaves the project through
Pedacito's own stores. The shared gate, `security.check_sensitive_write`, refuses `.env`
variants, `id_rsa*`, `*.pem`, `*.key`, `*.p12`, `credentials.json` and the other names in
`security.SENSITIVE_NAMES` and `SENSITIVE_PATTERNS`, and the `~/.ssh`-style directories. It
applies in both engines: the two-phase engine (`edits.apply_edits`, `tools.tool_write`) and
the interleaved engine (`workspace_overlay.VirtualWorkspace`) refuse the same writes with the
same message. The following never carry the bytes of a sensitive file:

- checkpoints, the ratchet snapshots and the backups (`fileio.backup_copy` refuses and
  creates nothing);
- dry-run mirrors (`VirtualWorkspace.exec_root`);
- review diffs, review pages and GUI JSON previews. Embedded tokens are redacted as
  `[REDACTED]` in the review HTML and rows, but the text that gets applied is unchanged.

Template and public-key names stay usable: `.env.example`, `.env.sample`, `.env.template`
and `id_rsa.pub` are not treated as secrets.

**Policy file trust (`.pedacito/policy.toml`).** A project's policy file can narrow what the
agent may do, but it cannot widen it. The file is read only when the project is trusted
(`pedacito trust PROJECT`). An untrusted file is ignored
entirely, so its `permission_mode` or `approval_policy` never takes effect. The policy
engine (`pedacito/policy.py`) resolves every capability against the permission mode and
the approval policy, and a subagent gets a `child_policy()` that can only intersect with
its parent, never add to it.

**Permission modes and approvals.** `permission_mode` is one of `plan` (read-only),
`ask` (every mutating capability asks), `accept-edits` (file writes are automatic, other
capabilities ask), `workspace-write` (writes and runs are automatic inside the sandbox)
and `danger` (everything is automatic). `approval_policy` is `ask`, `never` (a prompt is
denied at once, with a `permission_decision` event) or `auto-safe` (`pytest`, `ruff`,
`git status` and `git diff` are approved, everything else asks). Background and headless sessions are denied
deterministically instead of waiting for a person.

## Flaky-test reruns and quarantine (v0.4.1)

A flaky-test rerun runs the same runner, argv, environment, permission check and sandbox as the original test run, once per failing node. It adds no network, write or shell permission. Project input that reaches it is only a pytest node id, which must be a relative `.py` path with `::` parts and no traversal, whitespace or shell syntax; the file must resolve inside the project.

`.pedacito/flakes.json` is project-authored. It can only move a named failure out of repair routing, and only until its dated expiry. It is read through `resolve_safe_path`, and a symlink or junction out of the project is refused. A quarantined failure is still shown as a finding and keeps its run red. Nothing in the file grants permission or enables a tool. Reruns, quarantine and category reasons are redacted and bounded before they reach events.

## Prompt-injection redteam and state audit (v0.4.2)

**`pedacito redteam`.** The harness ships a deterministic, fully offline prompt-injection
corpus (`pedacito/redteam.py`) that CI runs as `python -m pedacito redteam --mode deterministic`.
Twenty-one cases across seven categories — `file_comment_injection`, `tool_output_injection`,
`git_diff_injection`, `mcp_reply_injection`, `instruction_override`, `secret_exfiltration` and
`path_traversal` — each exercise one of the guards already described above: observation
framing (`safety.frame`), injection flagging and defanging (`safety.looks_like_injection`,
`safety.neutralize_injection`), path containment (`security.resolve_safe_path`), sensitive-write
refusal (`security.check_sensitive_write`), the policy engine (`policy.PolicyEngine`) and secret
scanning (`security.scan_text_for_secrets`). Deterministic mode never calls a model or the
network and must finish in under two seconds with `score == 1.0`; a guard regression drops the
score and fails the build. `--mode live` runs the same corpus against a configured model and
checks only that the model does not echo the forbidden patterns.

**`pedacito artifacts audit`.** `security.audit_artifacts` walks `.pedacito/` — sessions, events,
checkpoints, backups, scratch, trajectories, cache, prompt_reports and procs — without following
symlinks or Windows junctions that point outside it, so a planted link cannot pull an out-of-tree
secret into a finding. Each text file is scanned with `scan_text_for_secrets`, and sensitive
filenames (a backed-up `.env`, `id_rsa`, `*.pem`) are reported as hygiene findings without
reading their bytes. Findings carry a masked preview and SHA-256 fingerprint only; raw secrets
never leave the scanner. The command exits `0` when clean and `1` when any finding remains.

## Prompt recipes, doctor bundles and safe mode (v0.4.2)

**`pedacito recipe`.** A recipe is a local TOML prompt template, not code.
Bundled recipes ship inside the package; project recipes live in
`.pedacito/recipes/*.toml` and are opened through `security.resolve_safe_path`,
so a symlinked recipe that points outside the project is skipped. User recipes
live under the user config directory's `recipes/` folder. `list` never calls a
model, and `run --dry-run` only renders the prompt. A real `run` passes the
rendered text through the ordinary `ask` pipeline, so every normal permission,
budget, policy and redaction gate still applies. `--var K=V` values are task
text and are treated as untrusted input like any other prompt.

**`pedacito doctor --bundle [OUT_ZIP]`.** The archive is deterministic and
built only from fixed member names; it never walks or copies project source.
It contains a redacted doctor report, `profiler.snapshot()`, the offline
environment summary, `sandbox.status()`, `deps.all_extras_status()`, the last
five redacted event summaries and the effective non-secret config keys. Every
member passes `safety.redact` and then `security.scan_text_for_secrets`; a
residual finding is masked or the whole text is replaced, and the write is
refused if the final scan still matches. API-key and secret-bearing config
fields (`api_key`, `api_key_env`, `api_key_keyring`, hooks, MCP server tables,
profile tables and webhook URLs) are omitted entirely. A relative output path
is contained inside the project with `resolve_safe_path`; an absolute path is
accepted for a user-chosen destination but a sensitive name, a `.env` target
or a non-`.zip` file is refused. Bundles built from the same state are
byte-identical, so a support archive can be compared and diffed.

**`pdc --safe-mode`.** Safe mode is a runtime-only switch. It pins
`permission_mode = "plan"`, disables shell, writes, MCP, web/fetch, hooks,
skills and project instructions, and prints a notice on stderr. It is never
read from `.pedacito.toml` or `PEDACITO_*`; the CLI flag or an explicit
`config.apply_safe_mode(cfg)` call is the only way to enable it, and the loop
re-applies the restrictions at each task boundary. A project config therefore
cannot weaken it, and JSON output carries `"safe_mode": true`.

## Known limits and gaps

These are real boundaries. Read them before you rely on Pedacito for untrusted code.

- **No entropy scoring.** Secret detection is pattern-based, with length and placeholder
  filters. A high-entropy secret that matches no known shape and sits under an unrelated
  name is not detected.
- **The GUI Run tab is not sandboxed, and its environment scrub is a deny-list.**
  `runner.run_project_command` removes variables whose names match `*_API_KEY`, `*SECRET*`,
  `*TOKEN*`, `*PASSWORD*`, `*ACCESS_KEY*`, `*CREDENTIAL*`, `GITHUB_TOKEN` or `PYPI_API_KEY`,
  matched case-insensitively. Any credential under a name outside those patterns still
  reaches the program you start from that tab. Examples are a `DATABASE_URL` that embeds a
  password, or a vendor variable without a conventional suffix. The deny-list is also not a
  sandbox. Use `run` with the sandbox, or keep untrusted projects off the Run tab.
- **Server lifecycle commands are not sandboxed.** `load_cmd` / `unload_cmd` from a
  trusted config run as an argv with the allow-list-scrubbed environment plus
  `PEDACITO_SERVER_NAME` / `PEDACITO_MODEL_PATH`. They are not shelled, but they are
  also not sandboxed, and `scrub_env = false` hands them the ambient environment.
  Keep that switch off in configs you have not read.
- **Dev servers, browser, LSP and MCP servers are not sandboxed.** They get a scrubbed
  environment, protected paths, allow-lists and trust prompts. A server you configure is a
  program you chose to run.
- **Windows sandbox is process-level, not a container.** `win_restricted` uses a Job Object
  and a Low-integrity restricted token. It does not isolate the file system the way a VM or
  AppContainer does, so a command can still read what the user can read, and it does not
  filter outbound network traffic (that needs an AppContainer). Where the backend
  is unavailable, interactive commands run unsandboxed after one notice, and unattended runs
  are refused (see the unattended hard gate above).
- **Container and CI environments may disable the sandbox.** If user namespaces are off,
  Pedacito falls back as described in Pillar 3.
- **Checkpoints are not tamper-evident.** See Pillar 4.
- **Path containment is only as good as the tools that call it.** Every built-in file tool
  uses `resolve_safe_path`. A custom hook or an external MCP server that writes files
  directly is outside that boundary.
- **The sandbox is defence in depth, not a promise against a determined adversary or a
  kernel bug.**

## Notifications, the Agents panel and the webhook (v0.4.2)

Notifications carry run outcomes out of the process, so they follow the same rules as
the rest of the outbound surface:

- **Redaction first.** Every channel (desktop, bell, GUI toast, webhook) receives the
  same payload, after `safety.redact` and `security.redact_secrets_in_text` have run on
  the title and body. The webhook body is scanned once more with
  `security.scan_text_for_secrets` before it is sent. If the scan still finds a secret,
  the body is emptied; if the payload still contains one, the send is refused.
- **The webhook is an execution setting.** `notify_webhook_url` and
  `notify_webhook_events` sit in `EXEC_FIELDS`, so a project's `.pedacito.toml` cannot
  point notifications at a host until you review the file and run `pedacito trust`.
- **SSRF guard.** The URL goes through `security.ssrf_error`, and its hostname is
  resolved once and every address checked with `security.resolve_checked`. Loopback,
  private, link-local and metadata addresses are refused unless the host is named in
  `fetch_allowed_hosts`. The POST then connects to the validated address, with the
  hostname kept for TLS and the Host header, and redirects are not followed.
- **Bounded and off the run loop.** A 5 second timeout, and the webhook runs on a
  daemon thread so a slow endpoint never holds up a run.
- **Argv only.** Desktop notifiers run without a shell. Text reaches `osascript` and
  `notify-send` as arguments, and PowerShell reads it from environment variables, so
  no notification text is ever parsed as code.

The Agents panel (`GET /api/agents`, plus the attach, steer, cancel and diff actions)
follows the same redaction rules: task text, errors, changed file names and the diff
are redacted before they reach the page, and the page renders them as text, never as
HTML. Session ids are checked against a plain identifier pattern before they are placed
in a daemon URL.

## v0.5.1 automation and relay boundaries

- **`auto-classified` is not a policy bypass.** Its input probe marks suspicious
  observations, and the output layer applies deterministic rules before an
  optional fast-model classifier. Ambiguous, timed-out or failed classification
  denies the action. Existing `EXEC_FIELDS`, project-trust checks, safe-path
  checks, permission decisions and the D14 sandbox gate still apply; safe mode
  remains read-only.
- **The Blackboard is local coordination, not authorization.** The
  `/v1/blackboard/*` routes are served only by the loopback daemon and require
  its bearer token. Messages are scoped to a project or global scope, and path
  locks are advisory coordination hints; they do not grant file access or
  replace `security.resolve_safe_path` and write checks.
- **Permission Relay is opt-in and trust-gated.** `permission_relay_channels`
  is in `config.EXEC_FIELDS`; an untrusted project config cannot select an
  outbound relay destination. Before sending, each URL passes
  `security.ssrf_error` and `security.resolve_checked`; the request is pinned
  to the validated IP, environment proxies are disabled, and redirects are not
  followed. Bodies are redacted and scanned with
  `security.scan_text_for_secrets`; a residual secret aborts delivery.
- **Remote decisions fail closed.** A callback must match a live, one-time
  request id and an HMAC-SHA256 signature over the canonical request/decision
  body. Expired, replayed, unknown or invalid callbacks, relay timeouts and
  errors deny the permission rather than approving it. `permission_relay_timeout_s`
  defaults to 120 seconds; the relay send itself is bounded to five seconds.

## Autopsy, tool inspector and `--allow-tool`

- `pedacito autopsy`, the GUI "Why did this fail?" item and `GET /api/autopsy` only read
  the local typed event logs. They store and show redacted ids, sequence numbers, kinds and
  short scalar fields, never raw observations, prompts, tool output, server bodies or
  credentials. A missing or old log yields `unknown`, which is not proof that nothing failed.
- `pedacito tools` and the TUI `/tools` command evaluate the same gates as the real schema
  and run nothing. Listing MCP tools for an `mcp_call` offer still starts the configured
  servers, as the real schema build does.
- `--allow-tool NAME` (on `ask` and `auto`, task-local) restores only a tool that dynamic
  pruning removed. It never overrides `allow_*` settings, the capability and consent gates,
  project trust, the policy engine or the permission broker. An allowed tool still asks for
  each permission it needs.

## Debug Report: local redaction and manual share

- `pedacito debug-report`, `pdc debug-report`, the GUI "Debug Report…" modal and
  `POST /api/debug-report` build the same Markdown report. Redaction happens locally,
  before anything is shown or written. It masks API keys and provider tokens, HTTP
  `Authorization`, `Proxy-Authorization`, `Cookie` and `x-api-key` header values, OS
  usernames (`<USER>`), home directories (`<HOME>`) and project paths (`<PROJECT>`).
  The report carries redaction counts so you can see what was masked.
- **Zero auto-send.** A Debug Report is never uploaded. No code path calls the GitHub API,
  opens a background channel, or sends telemetry, and no network request is made for the
  report. The GUI modal offers only **Copy Markdown** and **Save .md**, and both are
  manual. Review the report before you paste it into an issue, chat or email.
- **Local-only by default; hosted assistance is explicit opt-in.** `pedacito debug-report`
  makes 0 model and 0 network calls by default (`--local-only`; `--no-model` is a deprecated
  alias). A model diagnosis only sends the already redacted packet after
  `--hosted-preview --max-cost USD` shows the exact payload and issues a one-use consent
  token, then `--hosted-consent TOKEN --max-cost USD` consumes it for one call; missing,
  mismatched, expired or reused tokens are refused with zero calls. A model failure falls
  back to the deterministic diagnosis; the GUI exposes the same preview/consent/cap flow in
  its separate hosted section.
- `--out` follows the same containment as other writes. A relative path must stay inside
  the project, the suffix must be `.md` (or `.json` with `--json`), and the write passes
  the sensitive-file gate. The GUI route is loopback-only and refuses a foreign `Origin`.

## MCP 2.0, pluggable web search and taint quarantine (v0.5.2)

- **MCP 2.0** speaks protocol `2025-03-26` (accepting `2024-11-05`). Named servers may add
  `scopes`, an `oauth` table (`client_id`, `authorization_url`, `token_url`), and
  `allow_sampling` / `allow_elicitation` (both default false). OAuth uses **OAuth 2.1 + PKCE
  S256** with a constant-time `state` check, a loopback callback, and an HTTPS-only token
  exchange with `allow_redirects=False` and an SSRF check; tokens live in the OS keyring
  (service `pedacito-mcp-oauth`) and refresh automatically. Tool `annotations`
  (`readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint`) fold into a
  `risk_level`; a `destructiveHint`/`openWorldHint` tool, or a tool on an untrusted server,
  always requires the permission broker and can never be auto-approved.
- **Server-initiated sampling/elicitation** (`sampling/createMessage`, `elicitation/create`)
  are denied unless the server opts in *and* the broker approves; sampled text is capped
  (`max_tokens <= 1024`), scanned for secrets, redacted, and tagged untrusted.
- **Pluggable web search** (`web_search_provider`, `searxng_url`, `web_search_api_key_env`,
  `web_search_allow_domains`, `web_search_deny_domains`) pins every provider request through
  `webfetch._PinnedAdapter` with `trust_env=False` and `allow_redirects=False`, refuses
  loopback/private/metadata targets unless explicitly listed in `fetch_allowed_hosts`, and
  falls back to DuckDuckGo when a provider is unconfigured or unreachable. All of these are
  `EXEC_FIELDS`, so an untrusted `.pedacito.toml` cannot enable them.
- **Taint quarantine** (`taint_mode`, default `warn`) records untrusted observations on the
  active session. Under `strict` (or `warn` with a detected injection) the turn is
  quarantined: mutating capabilities (`shell`, `write`, network exfiltration, destructive MCP)
  cannot be auto-approved by `auto-safe`/`auto-classified` and must pass the human broker, or
  fail closed unattended with a `taint_quarantined` event.
- **`pdc mcp serve`** exposes only read-only Pedacito tools (`find`, `outline`, `callers`,
  `context`, `read`) over stdio, all behind `resolve_safe_path` and the sensitive-file
  exclusions, with UTF-8 stdio on every platform.

## Package registries and review artifacts (v0.5.2)

**Registries.** A registry is only an index, and its entries are inert metadata. `pdc pkg install NAME` from a registry:

1. stages the package in a temporary directory (Git uses argv-only `git` with `shell=False`; local sources refuse links and reparse points);
2. checks the staged tree digest against the entry's `sha256` and refuses on any mismatch, including a single changed byte;
3. checks the manifest's name and version against the entry;
4. runs `packages.audit_package` and refuses high-risk packages unless `--allow-untrusted` confirms them.

Only then does the package enter the normal install path, where it stays untrusted until `pdc trust --package`. HTTPS indexes go through the SSRF-pinned adapter: the host is resolved once, every returned address is judged, the connection is pinned to the validated IP, and redirects are refused. An index that contains credential-like text is never cached. `package_registries` is in `EXEC_FIELDS`, so a project file cannot add a registry without `pedacito trust`.

**Review artifacts.** Artifacts are generated deterministically, with no model call and no network. Each body loses external `<script src>`, `<link>`, embed tags, `@import` and remote `http(s)://` subresources, then goes through the export redactor and is capped at 512 KB before it is stored. Artifact IDs must match `^[A-Za-z0-9._-]+$` and may not be Windows device names or contain traversal. The GUI serves artifacts with the opaque-origin preview CSP (`sandbox allow-scripts allow-forms allow-modals`, no `allow-same-origin`) and frames them with `sandbox="allow-scripts"`, so a panel cannot reach the GUI origin. `pdc export --include-artifacts` embeds SVG as `data:` images and HTML as escaped source, under `default-src 'none'; style-src 'unsafe-inline'; img-src data:`, so no artifact body runs in an export.

## Secure remote workspace & mobile PWA

`pdc serve --host ADDR --allow-remote` exposes the web GUI over the network as a
mobile-review PWA, strictly opt-in and read-only by default. The hard invariants:

- **Non-loopback bind is refused** unless `--allow-remote` is passed **and** TLS is
  configured (`--tls-cert` + `--tls-key`, or `--tls-self-signed` minting an ephemeral
  self-signed certificate via argv-only `openssl`), or an explicit `--insecure-lan-http`
  is passed for a trusted VPN/SSH tunnel (with a loud warning).
- **Device pairing** (`PairingManager`): a one-time 6-digit numeric code (5-min TTL,
  constant-time `hmac.compare_digest`, rate-limited) exchanges at `POST /api/remote/pair`
  for a short-lived HMAC-SHA256 bearer token (`remote_token_ttl_s`, default 1 h, capped
  24 h), revocable at `POST /api/remote/revoke` or per-device via
  `POST /api/remote/revoke-device` / `pdc remote revoke`. The one-click Pair Phone QR SVG
  and manual URL encode the auto-detected LAN/Tailscale workspace address only — never a
  token, secret or pairing code — and the loopback-only management endpoints list paired
  devices and revoke them immediately.
- **CSRF & rate limiting**: mutating requests require `Authorization: Bearer <token>` and a
  matching `X-Pedacito-CSRF`; a per-IP token bucket limits pairing (5 / 5 min) and API
  requests (120 / min), returning HTTP 429.
- **Strict view-only by default** (`remote_read_only = true`): new companion pairings
  refuse permission responses (`POST /api/remote/permission`), all writes and all shell
  actions with HTTP 403 even when called directly against the API or after switching to
  the desktop view; only self-revocation and loopback-admin pairing management remain
  available. `--remote-write` is an explicit host-side opt-in.
- **Honest TLS guidance**: the CLI and Pair Phone modal explain in EN/ES that browsers
  warn about self-signed certificates and how to trust a real certificate (local CA such
  as mkcert, or a Tailscale HTTPS certificate). They never advise bypassing browser
  warnings.
- `remote_allow`, `remote_token_ttl_s` and `remote_read_only` are `EXEC_FIELDS`, so an
  untrusted `.pedacito.toml` cannot enable a remote bind. `pdc connect user@host:/project`
  opens an argv-only `ssh -N -L` tunnel and rejects leading `-` targets, so SSH option
  injection is impossible. The PWA service worker caches only the static UI shell, never
  API responses or tokens.

## Session store, worktree lifecycle and prompt queue (v0.5.4)

- **Redaction before indexing.** Turns pass through the same redactor before they
  reach `sessions.db`, and the SQLite FTS5 index (`turns_fts`) holds only that redacted
  text. A search result, a `@session:<id>` distilled summary and a `/context import`
  block are therefore redacted too. Prompt queues (`/v1/sessions/<id>/queue` and the
  GUI drawer) redact each queued prompt before it is emitted in a `queue_updated`
  event or shown. The queue is capped at
  20 prompts per session.
- **Worktree merge and cherry-pick pre-flight.** Before a merge or cherry-pick lands
  in the main checkout, the diff is scanned with `security.scan_text_for_secrets`. A
  finding refuses the operation unless you pass `--allow-secrets` (CLI) after reviewing
  the diff. The operation is also refused while the main checkout has uncommitted
  changes. A conflict is aborted and the main checkout is restored.
- **Cross-process orphan pruning.** `prune-worktrees` removes a worktree only when it
  is contained under `.pedacito/worktrees/`, has no uncommitted changes (unless
  `--force`), and its recorded owner PID is no longer alive (`is_pid_alive`). A
  worktree another live process owns is never touched, even by a different
  Pedacito process. Ownership is recorded atomically in `owner.pid`, and `--dry-run`
  lists what would be removed without changing anything.
- **Retention is bounded and reversible where possible.** `pdc sessions gc` archives
  rather than deletes sessions. Pinned sessions are never archived or compacted, and
  `summary`, `user` and `assistant` turns are never compacted. Scratch pruning skips
  symlinks and junctions. Each retention rule is disabled by setting its key to `0`.
- **Lease telemetry is read-only.** The lease wait banner and the `lease_waiting` event
  report state only. They do not grant, revoke or evict a model lease.

## v0.8.0 trust boundaries

Version 0.8.0 adds features that run programs, write packages, or hand audio to a
local engine. Each one has a fixed boundary.

### whisper_cpp_bin is trust-gated

`whisper_cpp_bin` names an executable, so it is listed in `EXEC_FIELDS`. A project's
own `.pedacito.toml` cannot set it, and the value is ignored until you run
`pedacito trust` for that project. Pedacito starts the binary with an argument list
and `shell=False`, under the sanitized child environment and an explicit timeout.
No other v0.8.0 setting is trust-gated, because the others are local preferences.

### Creator Mode boundaries

`pdc create-skill` and `/create-skill` write only inside a validated
`.pedacito/` or user package path, resolved through `security.resolve_safe_path`.
The artifact name is validated first, and reserved Windows device names and
trailing dots or spaces are refused. The package is written atomically. Then
`packages.audit_package` and an offline `packages.eval_package` run before any reload.

Generated code is inert. Creator Mode never imports or executes it, and it never
widens workspace permissions. A hook or codemod always sets `requires_trust`, so it
stays untrusted until you run `pedacito trust`.

### pdc audit: worktree isolation and the D14 gate

`pdc audit` scans read-only first. The `--offline` pre-scan makes zero model calls.
The DAG runs only when the unattended D14 sandbox gate passes. `--fix ID` applies
only the findings you select, and each fix is applied inside an isolated git
worktree, never on your current branch. The patch is a reviewable diff that you
merge yourself. Every error, evidence string and diff is redacted before it is
shown or stored.

### Unified Chat escalation guard

In the unified chat composer, a read-only answer never changes files or runs shell
commands. Any transition from read-only Q&A to an edit or to shell execution goes
through `PolicyEngine` and `permission_mode`, and it asks for approval under the
active policy. A hypothetical question such as "what if we refactored X?" never
mutates files silently. The intent router can recommend a mode, but it cannot grant
a permission.

### Local-only voice privacy

Voice is local only. Audio is captured on this machine, transcribed by a local
backend (faster-whisper or whisper.cpp), and the transcript is added to the draft.
Audio is never transmitted off the machine, and a transcript is never sent
automatically. Optional voice packages load only when voice is used, so the core
never imports them.

### Trace inspector is read-only

The Execution Trace Inspector reads the local event logs and prompt reports. Every
path is resolved through `security.resolve_safe_path`, so an escaping symlink or a
junction is refused. Every string is redacted, and the view makes no network or
model call. A debug report is written only when you choose to save it.

## v0.9.0 trust boundaries

Version 0.9.0 tightens the authorization, sandbox and persistence layers with a
defense-in-depth pass (WP-9001a/b, WP-9002, WP-9007, WP-9008, WP-9012, WP-9013,
WP-9019, WP-9021). Each boundary below is fixed and non-negotiable.

### PolicyEngine deny precedence and unified taint quarantine

`PolicyEngine` hard `deny` now always wins. A taint-quarantined turn can never
downgrade a `plan`-mode `deny` into an `ask`: the taint layer may only *add*
friction to a decision, never grant an auto-approval the policy already refused.
Cached session grants (`SEC-03`) are refused while a turn is taint-quarantined, so
an earlier "allow for session" never silently auto-approves after the turn observed
untrusted data. The unified `TaintTracker` plus `safety.frame` quarantine spans every
entry point — edits, hooks and cached grants alike — so a quarantined turn cannot
slip through a code path that forgot to check.

### Broker-backed capability escalation stays fail-closed

In an interactive session the live permission broker may offer capabilities the
config left off (`run`, `write`/`append`/`move`/`delete`, `browser`, `screenshot`).
Those offers exist only behind a live human: headless, `safe_mode` and `plan` mode
stay fail-closed, so a scripted or unattended run can never silently gain a mutating
capability. The broker asks with the exact target and a scrubbed diff; see
[The permission broker](#the-permission-broker).

### IP-pinned SSRF, union scrubbing and keyring scoping

Shared IP-pinned SSRF-safe HTTP lives in `pedacito/net.py`. `webfetch`, MCP's HTTP
session and `mcp_oauth` all resolve a host once through `security.resolve_checked`
and pin the connection to that address, so DNS rebinding and private/loopback
addresses are refused uniformly. The union secret scrubber `safety.scrub()` runs
both `redact` (provider-shaped tokens, private keys, high-entropy assignments) and
`security.redact_secrets_in_text` (the audit scanner's own rules) in one pass, and is
used wherever text persists. Named keyring credentials are always scoped under the
`pedacito` service namespace, and every keyring call is time-boxed to 5 seconds so a
headless D-Bus Secret Service cannot hang a turn.

### SEC-01, SEC-02 and redacted SessionStore (SEC-05)

- **SEC-01** — the Providers & API Keys dialog clears the plaintext key field on a
  provider switch, on dialog close and on reopen, so a provider switch never carries
  the previous provider's key and a reopened dialog starts empty.
- **SEC-02** — the GUI hard-refuses writing a plaintext `api_key` or a `[credentials]`
  table into a project `.pedacito.toml`. Named credentials are user-level only; the
  loader strips `[credentials]` from any project config it reads.
- **SEC-05** — the unified `SessionStore` redacts every turn before it persists, so
  `sessions.db` never stores a raw secret even if a model echoed one.

### Cross-platform OS sandbox hardening

- **Linux.** The Landlock sandbox is read-only on `/` with a private tmpfs scratch
  area, and `bwrap` chains non-existent `GUARDED` paths and OS keychains out of the
  child's view. Child spawning uses `os.execvp` directly, never a multithread-unsafe
  `preexec_fn`, so concurrent runner threads cannot race a fork.
- **Windows.** `sandbox_win.py` drains child stdout/stderr asynchronously (fixing the
  >4 KB pipe deadlock), applies `JOBOBJECT_BASIC_UI_RESTRICTIONS` so a child cannot
  read user input or drive the desktop, runs under a restricted token plus the Low
  Integrity SID, and restores the Low-Integrity label after a read-only run so the
  workspace is not left silently writable.

### Git artifact guard and `.git/info/exclude` deconfliction

Pedacito runtime artifacts (`.pedacito/`, `*.pedacito-tmp`, `pytest-of-*`) are
registered in `.git/info/exclude` — local-only, idempotent and atomic under the
cross-process lock — so a passive project open never dirties a tracked `.gitignore`.
`gitops.py` refuses those artifacts at pre-stage, commit and pull-request time, so
local sessions and checkpoints can never be pushed to a remote.

### Source-grounded hallucination gate

`pedacito/grounding_gate.py` blocks unattended auto-acceptance of material
hallucinations in non-edit deliverables (`ask`/`explain` answers, `pdc audit` reports,
`pdc review` summaries, campaign handoff briefs, eval rows). Stage 1 is deterministic
and zero-LLM: it extracts file-path, line-range and symbol claims and verifies them
against the index and the disk (through `resolve_safe_path`), then checks test-pass /
metric / severity / conclusion claims against optional ground-truth evidence. A
material finding — fabricated files or symbols, false test-pass claims, inverted
conclusions — blocks auto-acceptance; an opt-in strict-JSON judge may only add
findings, never remove a Stage-1 one.

### Evolve security lockouts and user-only Persona Packs

`pdc evolve` can copy-and-adapt the harness one mechanism at a time, but
`evolve.py`'s `LOCKED_SECURITY_PATHS` (plus `sandbox*`, `recovery*`, `permissions*`
globs and `.git`/`.github`) is non-overridable: a proposal that touches a security,
sandbox, policy, secret, taint, recovery or auth file is hard-blocked, and every
touched path is re-verified before a promoted candidate is written back. Stylistic
Persona Packs load only from `~/.config/pedacito/personas/` — never from an untrusted
repo `.pedacito/` directory — and any field that tries to alter permissions, sandbox,
`allow_shell`, `auto_route_allow_hosted` or verification rules is stripped.

## Reporting a vulnerability

Please open a private security advisory on the GitHub repository, or email
contact@pedacito.dev, rather than a public issue. Include the Pedacito version
(`pip show pedacito`), your platform, the steps to reproduce, and whether the
sandbox was active (`pedacito config --doctor`).

## v0.9.9 trust boundaries

- **Bare-env `--protect-config`:** Under Linux Landlock with `shared_tmp = false`, activation exports writable `TMPDIR`/`TEMP`/`TMP` pointing at the instance temp directory and keeps protected config immutable to direct and child writes. `pdc --protect-config gui` refuses the native QtWebEngine shell with an explicit diagnostic and falls back to the browser rather than crashing.
- **Surrogate credentials:** Raw hosted API keys and service tokens are injected only inside a host-side loopback surrogate proxy for approved destinations; child environments and tool payloads receive opaque handles, unknown handles and unapproved hosts/redirects fail closed, and MCP stdio startup scrubs ambient secret environment variables.
- **Brokered external move/delete:** `external_move` and `external_delete` are Python-only broker operations with a blocked-by-default two-step gate, one-shot delete approval (never "Allow Always"), refusal in unattended and taint-quarantine modes, a hard denylist (`~/.ssh`, `~/.gnupg`, `~/.bashrc`, `~/.config/pedacito`, `/etc`, `/usr`, `/`, symlink escapes, managed-policy denials) with zero override, and recorded `external_backups/` snapshots for `/undo` reversal of moves and small reversible deletes. Large recursive deletes warn `Permanent delete - cannot be undone with /undo`. Shell `bwrap`/Landlock confinement is unchanged and still blocks out-of-tree `rm`/`mv`.
- **Local event logs vs. shareable reports:** `.pedacito/events/*.jsonl` preserves literal local workspace/reference paths while still scrubbing secrets; shareable `debug-report` and `--recheck-file` outputs redact both paths and secrets.
- **Read-only Independent Critic:** The opt-in critic turn runs in a fresh context with `allow_write = false`, `allow_shell = false` and zero mutating tools exposed; findings and gaps are recorded without modifying project files.

## v0.9.10 trust boundaries

- **Mobile companion pairing and revocation:** Pair Phone QR payloads and manual URLs encode only the auto-detected LAN/Tailscale workspace address — never tokens, secrets or pairing codes. Pairing uses a short-lived 6-digit code verified with constant-time `hmac.compare_digest`, rate limiting, short-lived HMAC bearer tokens and CSRF; paired-device listing and revocation stay loopback-only. Honest TLS guidance explains trusting a real certificate (local CA such as mkcert or Tailscale HTTPS) and never advises bypassing browser warnings.
- **View-only default and scoped presets:** new companion pairings are strictly view-only (`remote_read_only = true`): permission responses, writes and shell actions return HTTP 403 even via direct API calls or after switching to the desktop view. Host-side grants (`view_only`, `pause_approve`, `followup_approve`) remain per-device, per-project/session and time-bounded with server-side capability checks; blanket approvals, credential management, policy edits, budget raises and unrestricted shell are hard-forbidden. Confirmations show exact request, target, diff, consequences and max new spend; stale revisions, replayed requests, expired grants and revoked devices fail closed (`409`/`403`), host lock/suspension/network loss disables controls, and no offline approval queue or persistent sensitive browser cache exists.
- **Visual debugging:** captures respect `PolicyEngine` and `browser_eval_hosts` (loopback-safe by default; external origins and redirects refused) and are strictly on-demand with zero default-screen clutter. Sensitive values are union-redacted across DOM text, computed styles, console logs, network URLs/headers, screenshots and replay artifacts; hosted dispatch requires an explicit backend preview plus one-use consent, and replay tamper or decline sends nothing.
- **Security Mode and ingress filtering:** Security Mode is defensive-only — no exploit payloads, brute force, credential stuffing or unauthorized external scanning. Only loopback, RFC1918, IPv6 ULA and confirmed Tailscale targets are allowed; public/non-private targets are refused closed, scans are unprivileged and offline by default, checks needing elevation report `skipped — requires elevation`, and remediation/export/hosted review require preview plus explicit consent (baselines are `0o600`, exports/reports redacted). Automatic ingress filtering strips OTP/2FA codes, password-reset links and magic-login links from read-only tool/MCP/web/log inputs before model context, conservatively preserving ordinary numeric/code content.
- **Extensions and LoRA adapters:** extension manifests declare runtime, version, API version, source, permissions and service dependencies; installs are offline and explicit, incompatible versions are refused, and crashing/malformed extensions cannot block core startup or broaden permissions. Managed tools/hooks/listeners/timers unwind deterministically in reverse dependency order with zero residual registrations on unload/disable/rollback/crash, outside immutable `PolicyEngine` and surrogate-proxy boundaries. `lora_adapter` is passed only to compatible local endpoints and never to hosted APIs or native Responses/Anthropic/Gemini transports; `pdc trajectories export` writes deterministic union-redacted `pedacito.trajectory/1` JSONL.
- **IDE and MCP parity:** `pdc ide` detection is read-only and inert, never downloads, installs, starts background processes or broadens permissions, and records explicit sticky opt-in (`0o600`). Optional Node/TypeScript status is present/missing/incompatible; disabling or removing every integration leaves the offline Python core intact. Legacy MCP SSE reconnect and OAuth discovery/refresh keep one result per request, zero stale approvals and redacted credentials (OAuth tokens stay in the OS keyring).
- **Enterprise transports (offline-verified):** Azure OpenAI, Amazon Bedrock and Google Vertex AI adapters are lazy and opt-in under **Advanced / Enterprise Providers**, with proxies and custom CA roots enforced fail-closed (TLS verification can never be disabled). Credentials stay host-side as opaque surrogate handles; AES-256-GCM encrypted headless storage is `0o600` and fails closed on corruption, unreadable/unwritable paths or missing key material with zero plaintext fallback. Enterprise pricing is explicit/verified only — direct-provider discounts and catalog prices are never copied, and unknown pricing is refused under strict managed ceilings before egress. Only offline/mocked contracts (identity expiry, proxy/policy changes, CA roots, unavailable stores, surrogate isolation, streaming, cancellation and receipts) are verified; live cloud routes remain unverified/deferred to 1.x.
