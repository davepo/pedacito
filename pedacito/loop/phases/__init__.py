"""Run phases for :class:`pedacito.loop.coordinator.RunCoordinator`.

The outer loop's monolith was decomposed (WP-8202a) into five explicit phase
modules, each owning one slice of the run lifecycle and delegating to the
existing ``pedacito.loop.verify`` / ``pedacito.loop.repair`` modules:

- :mod:`pedacito.loop.phases.prepare`      -- budget/checkpoint preparation.
- :mod:`pedacito.loop.phases.execute_step` -- gather/answer/tool execution.
- :mod:`pedacito.loop.phases.verify`       -- verdict evaluation gates.
- :mod:`pedacito.loop.phases.repair`       -- bounded repair/continuation notes.
- :mod:`pedacito.loop.phases.finalize`     -- accounting & summary helpers.

``RunCoordinator`` (in ``pedacito.loop.coordinator``) coordinates these phases
through a :class:`~pedacito.loop.coordinator.PhaseState` container, while
``pedacito.loop.orchestrator`` remains the backwards-compatible facade.

The submodules are imported explicitly by their consumers (``coordinator`` and
``orchestrator``); this ``__init__`` stays import-light to avoid pulling the
whole phase graph eagerly.
"""

from __future__ import annotations
