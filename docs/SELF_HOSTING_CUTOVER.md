🌐 **English** | [Español](es/SELF_HOSTING_CUTOVER.md)

# Self-Hosting Cutover Checklist

This operator checklist is the cutover plan for building Pedacito **v0.9.0 and later natively inside Pedacito**, retiring OpenCode as the builder. Treat every checkbox as a release condition; do not enable unattended or automatic merges.

## 1. Isolate the builder

- [ ] Start from a clean, reviewed checkout of the Pedacito source repository. Keep the source checkout that will receive changes separate from the environment that runs the builder.
- [ ] Choose one isolated builder:
  - a dedicated virtual environment installed from the source checkout, with the editable package and its dependencies installed there; or
  - a separate builder worktree on a stable base revision, not the worktree being modified by a campaign.
- [ ] Confirm `pdc --version` and `pdc campaign self-check --root /path/to/pedacito-source` use the intended builder and target. The **Self-Hosting Bootstrap Guard must pass** before planning or running work. If it detects an in-place editable self-edit, stop and correct the isolation; do not bypass it with `--allow-unsafe-self-edit`.
- [ ] Keep builder state, campaign journals, logs and credentials out of the target changes. Confirm the target branch and working-tree status before each campaign.

## 2. Configure profiles, policy and budgets

- [ ] Configure and test local worker profiles backed by **Lemonade** and/or **Ollama**. Assign ordinary implementation, repair and review work to local profiles by default.
- [ ] Optionally configure a **frontier Tier 1 Gate profile** for the narrowly scoped gate that needs it. Record which gate may use it, what scrubbed review packet it receives, and the cost ceiling. Do not make hosted routing an implicit fallback.
- [ ] Inspect `auto_route_allow_hosted` in the effective trusted configuration. Keep hosted selection disabled unless the release owner explicitly approves the frontier gate use; verify that a denied hosted route falls back or pauses rather than silently crossing the policy boundary.
- [ ] Set campaign-wide `--max-cost USD` and `--max-minutes N` to approved limits. Choose limits before approval, and verify that hitting either cap pauses the campaign.
- [ ] Configure only approved relay destinations in `permission_relay_channels`. Pass their names with `--channels NAME[,NAME...]` when running or resuming, and verify that gate, failure, escalation, budget-pause and completion alerts reach the intended operators without secrets.
- [ ] Record the selected profile IDs, hosted-policy decision, budgets and alert recipients in the campaign review notes.

## 3. Plan, review and execute campaigns

- [ ] Create the campaign with `pdc campaign plan` (or a reviewed spec file), setting its whole-campaign budget caps at planning time. Planning must produce an unapproved journal; it must not modify source files:

  ```bash
  pdc campaign plan "reviewed goal" --max-cost USD --max-minutes N
  ```
- [ ] Review the complete WP DAG before approval: scope, dependencies, inferred mutex locks, worker/profile tier, test command and expected outputs. Resolve missing dependencies, conflicting file ownership and oversized packages in the plan.
- [ ] Confirm the isolation check, profiles, hosted-routing policy, budgets and alert channels again. Then explicitly authorize the plan:

  ```bash
  pdc campaign approve CAMPAIGN_ID
  ```

- [ ] Start the approved campaign with the selected budgets and channels:

  ```bash
  pdc campaign run CAMPAIGN_ID --channels NAME[,NAME...]
  ```

- [ ] Monitor the **Live Campaign Cockpit** throughout execution. Track WP states, dependencies and mutex locks, active profiles, leases, spend, elapsed time and gate outcomes. Investigate blocked, failed or escalated packages before continuing.
- [ ] At every review gate, inspect the diff and test output; approve or reject it deliberately. A completed worker is not permission to merge.
- [ ] Use **1-click Manual Takeover** when an operator needs to inspect or finish a package. Confirm the campaign is paused, inspect its worktree and diff, make any manual changes deliberately, then use `pdc campaign resume CAMPAIGN_ID` only after review.
- [ ] After a crash, pause or budget stop, inspect the journal and checkpoints before `pdc campaign resume CAMPAIGN_ID`. Confirm already-applied WPs will not be repeated and that any still-exceeded budget will pause the run again.
- [ ] Save the final campaign report and verify that every WP is accounted for, every gate decision has an operator and reason, and the resulting branch contains only reviewed work.

## 4. Verify the pre-merge release gate

- [ ] Run the whole quality gate (dead-code, perf, prompt-bloat and lazy-imports in one pass) and resolve all findings:

  ```bash
  python scripts/quality_gate.py --all
  ```

  `--all` runs the four gates (`--dead-code`, `--perf`, `--prompt-bloat`,
  `--lazy-imports`) and exits non-zero unless every section reports `ok`. The
  performance gate compares against the checked-in `perf_budget.json`; inspect
  any changed measurement and require every budget to pass.
- [ ] Run the v0.9.0 release-gate test, which covers the self-hosting dogfood
  contracts, `pdc evolve` smoke (Pareto `min_delta`, security-file lockout,
  transfer matrices), packaging/WCAG and `quality_gate.py --all`:

  ```bash
  python -m pytest tests/test_wp9023_release_gate.py -x -q
  ```

- [ ] Run the black-box dogfood smoke runner (`DJ-01`–`DJ-10` at $0 LLM spend):
  the deterministic CLI/TUI/core tier and, when Playwright is available, the
  live GUI + headless Chromium tier:

  ```bash
  python scripts/dogfood_smoke.py --all
  ```

  The journeys are specified in `tests/dogfood/DOGFOOD_JOURNEYS.md`
  (Tier A `DJ-01`–`DJ-08`, Tier C `DJ-09`–`DJ-10`; Tier B `DJ-11`–`DJ-15` are
  the human/agent live-model friction journeys).
- [ ] Run `python -m pytest tests/test_doc_sync.py -x -q` and `python -m pytest tests/test_i18n_and_docs_integrity.py -x -q`. Verify EN/ES links, mirrors and documentation integrity.
- [ ] Run the full suite with the project-approved parallel runner:

  ```bash
  python -m pytest -n auto --dist worksteal
  ```

- [ ] Complete a **native Pedacito dogfood run** from the isolated builder: plan, approve, execute, monitor, exercise a gate and resume a representative campaign. Review the journal, report, diffs, test evidence, budget behavior and alerts.
- [ ] Confirm GitHub Actions CI is green on the exact candidate commit, with no skipped or unexplained failing required checks.
- [ ] Have a human release owner review the complete diff and sign-off below. **Merge to `main` manually only after every gate passes. Zero auto-merge: campaigns, bots and CI must never merge or push directly to `main`.**

## 5. Go / No-Go sign-off

| Gate | Go evidence | Owner / sign-off |
| --- | --- | --- |
| Builder isolation and bootstrap guard | Isolated builder identified; `pdc campaign self-check` passes against the target |  |
| Profiles, hosted policy, budgets and alerts | Local profiles verified; hosted exception documented; limits and channels tested |  |
| Campaign plan and execution | WP DAG/mutex review, explicit approval, cockpit monitoring and takeover/resume evidence |  |
| Code and performance quality | `quality_gate.py --all` passes 4/4; `test_wp9023_release_gate.py` passes; `dogfood_smoke.py --all` (Tier A + C) passes |  |
| Documentation and tests | Both documentation tests and full parallel pytest suite pass |  |
| Native dogfood and CI | Representative in-product run reviewed; required GitHub Actions checks are green |  |
| Human release authorization | All above are Go; manual merge to `main` authorized; automatic merge remains disabled |  |

**Decision:** ☐ GO — authorize manual merge to `main`  ☐ NO-GO — stop and record blockers

**Release owner:** ____________________  **Date:** ____________________  **Candidate commit:** ____________________
