---
name: python-test-first
description: Add a failing pytest first, then the smallest passing change
triggers: python, pytest, test first, unit test, regression
---
1. Read the module and the nearest test file before writing code.
2. Add one failing test for the requested behaviour; run it and quote the failure.
3. Implement the smallest change that makes it pass.
4. Run the focused test, then the module's test file.
5. Keep fixtures and naming consistent with the suite; never weaken an assertion.
