---
name: git-safe-commit
description: Stage and commit only the reviewed change, with a clear message
triggers: commit, stage, git status, git diff, commit message
---
1. Run `git status` and `git diff` first; know every changed file before staging.
2. Stage explicit paths, never `git add -A`, unless the task asks for everything.
3. Scan the diff for secrets (keys, tokens, `.env`) and unrequested files.
4. Write an imperative subject up to 72 characters; explain why in the body when it is not obvious.
5. Commit only after the relevant check passes; report the hash and the check result.
