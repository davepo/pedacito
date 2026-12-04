Run the security-review audit on the given project or paths.

Target:
$ARGUMENTS

1. Scan read-only first (`pdc audit --offline <target>`): report deterministic
   and DAG findings, ordered by severity, with redacted evidence.
2. Never edit or run anything during the scan.
3. For remediation, apply fixes only for the explicitly selected finding IDs
   (`pdc audit --fix ID ...`) inside an isolated git worktree, never the user's branch.
4. Verify with the deterministic checks and show the redacted unified diff.
5. Hooks and codemods stay untrusted until `pdc trust`; never auto-merge or push.
