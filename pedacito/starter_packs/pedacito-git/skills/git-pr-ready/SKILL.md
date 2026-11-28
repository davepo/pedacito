---
name: git-pr-ready
description: Prepare a focused branch and a reviewable pull request
triggers: pull request, pr, branch, review, diff, merge
---
1. Compare the branch with its base (`git log --oneline base..HEAD`, `git diff base...HEAD`).
2. Keep the PR to one concern; list follow-ups instead of mixing them in.
3. Run the project's checks and note the exact commands and results.
4. Describe what changed, why, how it was verified, and any migration or rollback note.
5. Do not push or open the PR unless asked; show the proposed title and body first.
