🌐 **English** | [Español](es/CAMPAIGNS.md)

# Campaigns

A campaign turns one multi-part goal into work packages (WPs) that Pedacito plans first, runs
under your approval, pauses at review gates, and resumes safely after a crash. This guide covers
the CLI, the live cockpit in the GUI, the `/campaign` command in the TUI, and the `--channels`
alerts. For the everyday commands, see [USAGE.md](USAGE.md). For the settings that gate relay
channels, see [CONFIG.md](CONFIG.md). For the operator plan to build Pedacito natively inside
Pedacito and retire OpenCode, see the [Self-Hosting Cutover Checklist](SELF_HOSTING_CUTOVER.md).

## Campaign mode

Plan a campaign with a goal, or with a spec file that lists the packages:

```bash
pedacito campaign plan "add retries to the HTTP client" --max-cost 2.00 --max-minutes 45
pedacito campaign plan --spec campaign.md          # WP headings, files:, deps:, tier:, test:
pedacito campaign status                           # list campaigns
pedacito campaign status camp_0123abcd4567ef89     # one campaign: WPs, ledger, leases
pedacito campaign report camp_0123abcd4567ef89     # handoff report
```

Pedacito builds the WP dependency graph from the code index, infers mutex locks so packages that
touch the same files never run together, and assigns a worker tier and a test command to each
package. The DAG is validated before the plan is saved, so cycles and unknown dependencies are
refused up front.

Where packages run depends on the project:

- **Git repository, clean tree, worktrees on (the default).** Each WP runs in its own git worktree
  on its own branch. A successful package commits, merges back and cleans up. A failed package
  keeps its worktree so you can inspect it.
- **Non-git folder, dirty tree, or `--no-worktrees`.** Packages run one at a time. Each package is
  preceded by a native checkpoint and runs through a virtual workspace overlay, so a failed package
  rolls back with `restore_checkpoint`.

Both modes take a checkpoint before every package and track it with the green-ratchet, so a
package can always be undone with the Checkpoints / Undo panel.

`--max-cost` (USD) and `--max-minutes` cap the whole campaign. When a cap is reached the campaign
pauses cleanly, and a `budget_paused` alert goes out when `--channels` selects a channel.

## Plan-first approval

`plan` saves an **unapproved** journal under `.pedacito/campaigns/<id>.json`. Nothing edits a file
until you approve it:

```bash
pedacito campaign approve camp_0123abcd4567ef89
pedacito campaign run camp_0123abcd4567ef89
```

`run` refuses a plan that is not approved and tells you the approve command. Review the plan
first: the order, the mutex locks, the worker tier and the test command of every package. The
cockpit's **Approve Plan** button and `/campaign approve` do the same thing.

## Review gates

Before a package is applied, a tiered gate reviews its diff and test output. The gate builds a
scrubbed review packet, so secrets are removed before any model sees it. Hosted routing is
refused where the policy requires local-only review. A package the gate does not clear is parked
in the `gated` state, and the campaign waits for a person.

A gated package is decided in one of three places:

- the cockpit: **Approve Gate** or **Reject Gate** on the package;
- the TUI: `/campaign gate CAMPAIGN_ID WP approve|reject [REASON]`;
- the API: `POST /api/campaign/gate` with `wp_id` and `decision`.

**Approve** marks the package `applied` in the journal, so a later resume does not run it again.
**Reject** marks it `failed` and records the reason. Neither decision rolls files back on its own:
use **Restore Checkpoint** for that. Every decision is recorded on the package with its reason and
time, and a `gate_decided` alert goes out if channels are configured.

### Gate before merge, autofix and rollback are worktree-scoped

In worktree mode the gate runs **inside the package's own worktree, before the branch merges back**
into the campaign root. Nothing is committed to the campaign root, and no root ratchet/status
advances, until the gate clears and the runner merges the branch. A package that fails the gate
keeps its worktree for inspection; its changes never touch your main checkout.

The same scoping applies to the two repair paths. **Autofix** applies a bounded fix inside the
package worktree and re-runs the gate on the worktree diff, never on the live root. **Rollback**
discards the worktree's changes (or restores the serial-mode checkpoint) and returns the package
to `pending`, so the next resume starts it again from a clean state.

### Handoff reports are source-grounded

The Campaign Handoff Report (`pdc campaign report`, and the report panel in the cockpit) embeds a
**Grounding Check** per work package. `verify_handoff_grounding` runs each package's handoff brief
through the source-grounded material-hallucination gate: fabricated file paths, invented symbols
and false test-pass claims are flagged as **material** and block auto-acceptance, while small
line-offset slips are marked **minor**. A report with material flags tells the release owner to
re-review that package before signing off; see
[SECURITY.md](SECURITY.md#source-grounded-hallucination-gate).

### Persona Pack briefing and handoff headers

When a Persona Pack is active, its labels flow into the campaign too. The package **briefing
header** and the report's **handoff header** are resolved through the active pack (for example
`the_captain`), so the operator-facing copy matches the chosen persona. A pack can only change
these cosmetic labels — it can never alter permissions, sandbox, budgets or verification rules.
See [Personas](USAGE.md#personas).

## Crash-proof resume

The journal is written atomically (temporary file, `fsync`, then `os.replace`) under a
cross-process lock, and secrets are scrubbed before it is written. If Pedacito stops mid-campaign,
the file is still valid. Resume with:

```bash
pedacito campaign resume camp_0123abcd4567ef89
```

Resume first calls `prepare_resume`, which recovers any package left `running`:

- a package with a green checkpoint and a clean worktree goes back to `pending` and runs again
  from that checkpoint;
- a package with an in-flight worktree, or no green checkpoint, is rolled back to `pending`, and
  its checkpoint and worktree references are cleared;
- `applied` packages are never touched, so finished work is never run twice.

A campaign that was paused, or that hit a budget cap, resumes only when you resume it. A cap that
is still exceeded pauses it again straight away.

## Self-hosting bootstrap guard

A campaign that edits the Pedacito source tree while Pedacito runs from that same tree could
break the orchestrator halfway through. The guard checks this before any run:

```bash
pedacito campaign self-check --root /path/to/project
```

When the target is Pedacito's own repository and the running package is editable in place, the
guard refuses the run. Run from an isolated virtual environment or a separate builder worktree
instead. Only an explicit `--allow-unsafe-self-edit` on `run` or `resume` lets an editable
in-place self-campaign proceed, and the status output then names that choice.

## Live cockpit and manual takeover

The **Campaign** tab in the workspace panel (⚑) is the live cockpit. It polls the local
`/api/campaign/*` routes every few seconds and shows:

- the work-package DAG, with a status badge, dependency chips, mutex lock chips, the active worker
  profile, and the model lease for each package that holds one;
- the time and money burn against `max_minutes` and `max_cost`, with cumulative tokens;
- buttons for the native panels: **Checkpoints / Undo**, **Execution Trace**, **Diff / Review**,
  **Blackboard** and **Session Tree**;
- one-click operator actions: **Approve Plan**, **Pause**, **Resume**, **Steer**, **Reassign
  Profile**, **Approve Gate**, **Reject Gate**, **Restore Checkpoint** and **Take Over Manually**.

**Take Over Manually** pauses the campaign, records the package in the journal, switches the
composer to Task mode, and shows the package's worktree path and session branch in the cockpit.
Open the **Diff / Review** pane to see the changes. A banner stays on the cockpit until you press
**Resume Campaign**, which prepares the journal and clears the takeover.

**Restore Checkpoint** rolls the workspace back to the checkpoint taken before that package ran,
and marks the package `pending`, so the next resume runs it again. It asks for confirmation first,
because files changed since that checkpoint are overwritten.

The same actions exist in the TUI:

```text
/campaign                       status of the most recent campaign: DAG, leases, burn
/campaign list
/campaign plan GOAL             plan without approving
/campaign approve|pause|resume ID
/campaign steer ID WP NOTE
/campaign reassign ID WP PROFILE
/campaign gate ID WP approve|reject [REASON]
/campaign restore ID WP
/campaign takeover ID WP
```

**Steer** saves a note on the package. The note is carried as micro-facts, which the runner passes
to dependent packages and publishes to the campaign blackboard when they are dispatched. It is
not an interrupt.

Two limits matter. A pause, a takeover or a steer is durable journal state, and the runner reads
it when a run starts or resumes. A run already executing in another process is not interrupted,
and it overwrites the status the next time it saves. Stop that run first, then pause or take over.
The cockpit's blackboard panel shows the campaign scope and its mutex locks; it does not show live
blackboard messages.

## Channel alerts (`--channels`)

`pedacito campaign run` and `resume` accept `--channels NAME[,NAME...]`. The names select
relay channels that are already configured in `permission_relay_channels`, so the flag can never
send an alert to a host your trusted config does not name. The gate endpoint accepts the same
`channels` selection in its request body.

| Event | When it fires |
| --- | --- |
| `gate_pending` | a package is parked at a review gate |
| `wp_blocked` | a package cannot start (dependency failed or lock contention) |
| `wp_failed` | a package failed |
| `wp_escalated` | repair attempts are exhausted and the package is escalated |
| `budget_paused` | a cost or time cap paused the campaign |
| `campaign_completed` | the campaign finished, with a handoff report ready |
| `gate_decided` | a person approved or rejected a gate |

Every alert is scrubbed for secrets, and the body is checked again before it is sent. A failed
send is reported as `error` and never stops the campaign.
