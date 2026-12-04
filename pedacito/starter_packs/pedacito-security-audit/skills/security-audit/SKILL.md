---
name: security-audit
description: Scan read-only first, then patch only user-selected findings in a worktree
triggers: security, audit, vulnerability, secret, sast, injection, shell injection
---
1. Scan read-only first (`pdc audit --offline`); report deterministic + DAG findings.
2. Never edit, delete or run anything during the scan; mask any secret value.
3. For `--fix`, patch ONLY the user-selected finding IDs inside an isolated git worktree.
4. Verify the fix with the deterministic checks and show a redacted diff; never auto-merge.
5. Hooks and codemods stay untrusted until `pdc trust`; report, never silently apply.
