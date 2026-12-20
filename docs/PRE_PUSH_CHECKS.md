🌐 **English** | [Español](es/PRE_PUSH_CHECKS.md)

# Pre-push checks and release rehearsal

`scripts/pre_push_check.py` is the shared, stdlib-only engine that catches CI
failures locally before a push and rehearses the release merge before it is
published. It serves two boundaries with one implementation: the Git
`pre-push` hook (opt-in, per repository) and the release procedure. It never
modifies your checkout, never installs hooks itself, makes no model calls,
never polls GitHub and never pushes automatically.

Related: [CONTRIBUTING.md](CONTRIBUTING.md), [USAGE.md](USAGE.md), and the
release checklist in [RELEASE.md](../RELEASE.md).

## Prerequisites

* Git 2.25+ and Python 3.11+ (the engine is stdlib-only).
* `pytest` and `ruff` importable by the interpreter that runs the engine, so
  candidate checks can execute. The engine never installs anything.
* An enforceable isolation mechanism for candidate execution, proven by an
  empirical self-test (a mechanism that silently skips isolation is
  rejected):
  * Linux: `bubblewrap` (`bwrap --unshare-all`, which drops capabilities and
    brings loopback up natively in an isolated network namespace); it masks
    `/tmp`, `/run`, `/var/tmp`, `/home`, `/mnt`, `/media`, `/srv`, `/root`
    (plus the real home and checkout directories if located elsewhere) with
    `tmpfs`, remounts owner/host masks read-only, mounts `/` read-only,
    exposes only the resolved Python interpreter prefix/venv/symlink chain
    read-only, binds only the disposable work directory read-write, and caps
    CPU/write size. Plain `unshare --map-root-user` is rejected because it
    retains `CAP_SYS_ADMIN` inside the user namespace.
  * macOS: `sandbox-exec` (untested on the v0.9.6 development hardware; it
    blocks unless its self-test passes).
* Snapshot/sandbox work dirs must live outside the sandbox-hidden prefixes
  (`/tmp`, `/run`, `/dev/shm`, `/media`, `/srv`, `/root`); a `--work-dir`
  under one of them is redirected to `/var/tmp` with a note. Inside `bwrap`,
  `/var/tmp` itself is masked read-only except for the single bound work
  directory.
* When no mechanism is available the engine **blocks candidate execution**
  (fail-safe). Static inspection still runs, because it treats candidate
  content as data only.

Verify the boundary any time:

```bash
python scripts/pre_push_check.py selftest
```

It proves out-of-sandbox canaries under real `$HOME` and `/var/tmp` are
unreadable, unwritable and left intact, `umount2('/tmp', 0)` and
`mount(MS_REMOUNT)` fail with `EPERM` (effective capabilities zero), egress
to TEST-NET-1 is denied (`ENETUNREACH`), loopback works inside the sandbox
(fake-server/GUI tests on 127.0.0.1), a fresh network namespace exists, an
in-sandbox control runs, owner credentials are scrubbed and the sandbox home
is in use. Exit code 0 means the boundary is enforced.

## Checking a push

From a Git `pre-push` hook, Git feeds one line per outgoing ref on stdin:

```bash
python scripts/pre_push_check.py check --stdin --remote-name origin
```

Without a hook (manual or scripted use):

```bash
python scripts/pre_push_check.py check \
  --ref "refs/heads/main $(git rev-parse main) refs/heads/main $(git rev-parse origin/main)"
```

Exit codes: `0` allow the push, `1` block it, `2` usage/engine error. With
`--json` you get the full structured, sanitized report instead of the short
summary. Useful flags: `--cache-dir`, `--work-dir`, `--timeout`, `--budget`,
`--skip-candidate` (static checks only), `--integration-base` (a verified base
for new branches).

Every outgoing ref is inspected, from Git's advertised input: non-HEAD
branches, new branches, tags, ref deletions and multiple refs in one push. The
engine uses the advertised remote base and the actual source SHA (never HEAD
implicitly), and distinguishes the direct push diff from a PR merge-base diff:

* **Fast-forward** — the direct diff `remote_base..source` is checked.
* **Divergent base** — blocked with recovery guidance (merge or rebase first);
  the merge-base diff is still reported for review.
* **New branch/tag** — the diff is taken against a verified integration base
  (remote-tracking `HEAD`/`main`/`master`, local `main`/`master`, or
  `--integration-base`). Without one, the push is blocked with recovery
  guidance. Release tags (`v*` with a version contract) are also checked
  against `pyproject.toml`, `pedacito/__init__.py` and `CHANGELOG.md`.
* **Missing or shallow history** — blocked with `git fetch` guidance; the
  engine never guesses.

The candidate is checked as a **clean disposable snapshot** of the committed
tree, so dirty working files and stale build output cannot mask failures.
Candidate tests and build scripts run only inside the enforced isolation
boundary (no owner credentials, no real home, no external egress, no implicit
installs; time and write sizes are bounded). Immediately before the verdict,
the outgoing SHA and base are revalidated: if a ref moved during the check,
the push is blocked as stale.

Failures report the first actionable diagnostic per distinct cause, the
affected job/test, elapsed time and a copyable reproduction command. Output is
sanitized (secrets redacted, output truncated) before it is printed or cached.

## Result cache

Successful, deterministic results are cached and reused only when the base,
candidate SHA and tree, planned commands, workflow and selector versions,
interpreter, OS, tools and fixtures all match. Failures are never cached, and
timing or race results are never reused. Point `--cache-dir` at a stable path
to keep the cache across runs.

## Workflow drift detection

The engine compares the workflow files against an independently reviewed
expected inventory (embedded default, override with `--inventory <file>`):

```bash
python scripts/pre_push_check.py inventory
```

It reports deleted jobs, unexpected jobs, missing or renamed steps, newly
ignored steps (`continue-on-error`), disabled steps (`if: false`) and
python-version matrix gaps for both `ci.yml` and `release.yml`. For
`release.yml` it also enforces the release-integrity invariants: tag pushes
never publish; publish requires `workflow_dispatch`,
`approve_publication == 'approve'` and the `release-publication` environment;
external commit/digest verification and `evidence_validator.py manifest
verify` are present; `--clobber`, `skip-existing: true` and mutable action
branch refs are forbidden; and artifact upload/download actions meet the
minimum majors. A drift verdict blocks the push until the inventory is
reconciled by the owner.

## Opt-in hook setup (owner, per repository)

The engine never installs hooks. To opt in, first preserve any existing hook,
then save the generated template as the repository's `pre-push` hook:

```bash
# 1. Preserve the existing hook, if any (worktrees: use the common git dir).
gitdir=$(git rev-parse --git-common-dir)
[ -f "$gitdir/hooks/pre-push" ] && mv "$gitdir/hooks/pre-push" "$gitdir/hooks/pre-push.local"
# 2. Save the chained template and make it executable.
python scripts/pre_push_check.py hook-template > "$gitdir/hooks/pre-push"
chmod +x "$gitdir/hooks/pre-push"
```

The chained hook runs the previous hook (if any) and the Pedacito check with
the **same, byte-intact stdin**, and blocks the push if either fails. Remove
the hook by deleting it (or restoring `pre-push.local`). Bypassing the hook
(`git push --no-verify`) skips the local check — the release procedure below
requires its evidence regardless.

## Release rehearsal

Before pushing a release merge, rehearse it on the intended local merge
commit:

```bash
git merge --no-ff <release-branch>          # the intended merge, locally
python scripts/pre_push_check.py rehearse --merge-sha <merge-sha> --plan-only
python scripts/pre_push_check.py rehearse --merge-sha <merge-sha>
```

The plan covers full-tree Ruff, workflow and shard validation, drift
detection, full quality gates with CI settings, compatibility probes on
available supported interpreters, a clean distribution build, `twine check`,
`wheel-assets` (`ci_preflight.py wheel --dist dist`), `manifest-verify`
(manifest record + verify with independent sdist validation),
`release-hygiene` tests and an isolated wheel smoke outside the checkout. A
missing required local prerequisite **blocks** the rehearsal and lists what
is missing; the full `python -m pytest` suite stays reserved for the final
release gate (matching final-gate evidence is reused, not rerun per package).
Genuinely remote-only checks — the GitHub matrix on the pushed SHA and
`pip-audit` (network, needs authorization) — are listed as pending, never
converted into passes. Dependency-audit freshness and native runner gaps are
recorded separately.

Release order: land work on the release branch → rehearse the intended merge
→ push `main` only with rehearsal evidence → wait for the full CI matrix on
that SHA → tag → single build/manifest verification of the prebuilt bundle →
manual approval-gated exact-byte promotion (see [RELEASE.md](../RELEASE.md)).

## Troubleshooting

| Cause | Meaning | Recovery |
|---|---|---|
| `missing-history` | advertised base or source SHA not present locally | `git fetch origin` (or a full clone) |
| `diverged-base` | remote ref has commits the push lacks | merge or rebase, then re-check |
| `unknown-integration-base` | new branch without a verifiable base | `git fetch origin` or `--integration-base <sha>` |
| `isolation-unavailable` | no enforceable sandbox on this host | `python scripts/pre_push_check.py selftest`; install `bubblewrap` (`bwrap`) |
| `workflow-drift` | workflow differs from the reviewed inventory | reconcile the inventory with the owner |
| `revalidation-mismatch` | a ref moved during the check | re-run the check; nothing was pushed |

## Known limitations

* Host directories `/tmp`, `/run`, `/var/tmp`, `/home`, `/mnt`, `/media`,
  `/srv` and `/root` (plus the real home and checkout directories if located
  elsewhere) are masked with `tmpfs` inside `bwrap --unshare-all`, with
  owner/host masks remounted read-only; real `$HOME` (`~/.ssh`,
  `~/.gitconfig`), the live checkout and `/var/tmp` siblings are neither
  readable nor writable to candidate code. Only the resolved Python
  interpreter prefix/venv/symlink chain (read-only) and the disposable work
  directory (read-write) are exposed. System files under read-only `/`
  (`/usr`, `/lib`, `/etc`) remain readable as needed to run tools.
* Plain `unshare --map-root-user` is rejected on Linux because it retains
  `CAP_SYS_ADMIN` in the user namespace; Linux hosts without `bubblewrap`
  fail closed and block candidate execution.
* `RLIMIT_NPROC` and address-space caps are off by default to avoid breaking
  legitimate parallel test workers; CPU time and write size are always
  bounded.
* The `sandbox-exec` path is implemented but untested on the current
  development hardware; it blocks unless its self-test passes empirically.
* Trust bootstraps from the checkout the owner explicitly opts into: the
  engine binds its own version (and the shared preflight engine's) into every
  cached result, so a modified engine invalidates the cache.