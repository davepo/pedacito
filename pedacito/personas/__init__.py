"""Unified Personas package: functional AgentPersona roles + stylistic Persona Packs.

* ``roles.py`` preserves 100% backwards-compatibility for the declarative
  capability-narrowing ``AgentPersona`` roles (``planner``, ``builder``,
  ``reviewer``, ``tester``, ``documenter``, ``creator``).
* ``packs.py`` implements data-driven stylistic Persona Packs (``persona_pack``,
  5 built-in EN/ES archetypes + user packs in ``~/.config/pedacito/personas/``).
"""

from __future__ import annotations

from .packs import (
    BUNDLED_PACK_IDS,
    DEFAULT_PACK_ID,
    MAX_NUDGE_CHARS,
    MAX_NUDGE_TOKENS,
    PACK_ID_RE,
    PERSONA_LABEL_SLOTS,
    PersonaPack,
    PersonaPackError,
    bundled_personas_dir,
    effective_pack_id,
    list_persona_packs,
    load_persona_pack,
    persona_label,
    persona_labels_map,
    persona_nudge,
    resolve_persona_pack,
    user_personas_dir,
    validate_persona_pack_id,
)
from .roles import (
    AGENTS_SUBDIR,
    BUNDLED_PERSONAS,
    USER_AGENTS_SUBDIR,
    AgentPersona,
    PersonaError,
    YamlSubsetError,
    _BUNDLED_SPECS as _BUNDLED_SPECS,
    _contained_file as _contained_file,
    _persona_from_dir as _persona_from_dir,
    _user_agents_dir as _user_agents_dir,
    apply_persona_to_config,
    list_personas,
    load_persona,
    parse_persona_text,
    parse_yaml_subset,
)

__all__ = [
    # Functional AgentPersona roles (roles.py)
    "AGENTS_SUBDIR",
    "USER_AGENTS_SUBDIR",
    "BUNDLED_PERSONAS",
    "AgentPersona",
    "PersonaError",
    "YamlSubsetError",
    "apply_persona_to_config",
    "list_personas",
    "load_persona",
    "parse_yaml_subset",
    "parse_persona_text",
    # Stylistic Persona Packs (packs.py)
    "BUNDLED_PACK_IDS",
    "DEFAULT_PACK_ID",
    "MAX_NUDGE_CHARS",
    "MAX_NUDGE_TOKENS",
    "PACK_ID_RE",
    "PERSONA_LABEL_SLOTS",
    "PersonaPack",
    "PersonaPackError",
    "bundled_personas_dir",
    "effective_pack_id",
    "list_persona_packs",
    "load_persona_pack",
    "persona_label",
    "persona_labels_map",
    "persona_nudge",
    "resolve_persona_pack",
    "user_personas_dir",
    "validate_persona_pack_id",
]
