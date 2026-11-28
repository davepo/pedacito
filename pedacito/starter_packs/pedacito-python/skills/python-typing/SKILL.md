---
name: python-typing
description: Match the project's typing style without adding dependencies
triggers: python, typing, annotations, mypy, pyright, type hints
---
1. Match the project's typing style: read two existing modules first.
2. Annotate public functions and their return types; use `X | None` when the code does.
3. Prefer precise types (`Sequence[str]`, `Mapping[str, int]`) over `Any`; keep `Any` at boundaries only.
4. Run the type checker the project configures; if none, run `python -m compileall` and the tests.
5. Do not add a new dependency for typing.
