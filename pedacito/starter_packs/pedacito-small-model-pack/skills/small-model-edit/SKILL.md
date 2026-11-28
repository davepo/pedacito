---
name: small-model-edit
description: Produce one exact search/replace edit that applies first try
triggers: edit block, search and replace, patch failed, small model
---
1. Read the exact lines you will change and keep them short: three to eight lines around the edit.
2. Use one block per file. Put unique surrounding text in SEARCH, never a whole large function.
3. Preserve indentation and blank lines byte for byte; the match is exact.
4. If a block fails, re-read the region and copy it again instead of guessing.
5. After the edit, read the changed lines only to confirm, then run the check.
