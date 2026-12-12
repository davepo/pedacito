"""Size-agnostic unified-chat intent routing (WP-8007, plan §3.7).

One deterministic classifier decides whether a prompt is a read-only question
(``ask``), a single-pass edit (``task``), a multi-step loop (``auto``) or a
planning request (``plan``). Explicit user pins always win; in ``auto-route``
the open-ended model bands from :mod:`pedacito.tiers` decide how much autonomy
the classifier is allowed to take:

* ``<=14b`` (``deterministic``) never promotes an ambiguous prompt to
  ``auto``; it needs an explicit multi-file/architecture request.
* ``15b-39b`` (``hybrid``) allows Task/Auto transitions behind the same
  deterministic safety gates.
* ``40b+`` / ``hosted`` (``autonomous``) may route a clear multi-step prompt
  straight to ``auto``.

Regardless of band, hypothetical/interrogative prompts ("what if we
refactored X?", "how does Y work?", "would changing Z break tests?") resolve
to read-only ``ask`` with ``requires_mutation=False``. The permission-mode
escalation guard itself lives in :meth:`pedacito.policy.PolicyEngine.evaluate_escalation`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from pathlib import Path

UNIFIED_MODES = ("auto-route", "ask", "task", "auto", "plan")
RESOLVED_ROUTES = ("ask", "task", "auto", "plan")

_BADGE_LABELS = {
    "ask": "Read-only Q&A",
    "task": "Single-step Task",
    "auto": "Multi-step Auto",
    "plan": "Plan",
}

# Routes that could touch the workspace or run commands.
_MUTATING_ROUTES = ("task", "auto")

# "what if we refactored X?" and friends are questions, never edits. These
# markers win over any edit verb in the same prompt.
_HYPOTHETICAL_RE = re.compile(
    r"(?<!\w)(?:what\s+if|what\s+would\s+happen\s+if|would\s+it|"
    r"would\s+changing|would\s+adding|would\s+removing|"
    r"how\s+does|how\s+do|how\s+would|why\s+does|why\s+do|why\s+is|"
    r"explain|describe|tell\s+me\s+about|walk\s+me\s+through|"
    # Spanish hypothetical / interrogative guards (EN/ES routing parity).
    r"qu[eé]\s+pasar[ií]a\s+si|c[oó]mo\s+funciona|por\s+qu[eé]|"
    r"expl[ií]ca(?:me)?|cu[eé]ntame\s+sobre|"
    r"mu[eé]strame\s+c[oó]mo)(?![\w-])",
    re.IGNORECASE,
)
# "could we" is weaker: an explicit imperative edit after it ("could we add a
# test for X") may proceed, while "could we refactor X?" stays read-only.
_COULD_WE_RE = re.compile(r"(?<!\w)could\s+we(?![\w-])", re.IGNORECASE)
_IMPERATIVE_EDIT_RE = re.compile(
    r"^\s*(?:please\s+)?(?:add|create|implement|fix|update|edit|change|"
    r"write|remove|delete|rename|move|refactor|build|apply|patch|modify|"
    r"replace|wire|integrate|migrate|install|insert|append|prepend|"
    r"annotate|format|"
    # Spanish imperative edit verbs.
    r"arregla|corrige|agrega|a[ñn]ade|crea|implementa|actualiza|edita|"
    r"cambia|escribe|elimina|borra|renombra|mueve|refactoriza|construye|"
    r"aplica|modifica|reemplaza|integra|migra|instala|inserta|formatea|"
    # BUG-001: UI/CSS polish verbs ("Mejora el estilo CSS...", "Ajusta el
    # diseño de la interfaz", "Rediseña el layout") are plain edit commands.
    r"mejora|mejorar|ajusta|ajustar|estiliza|estilizar|redise[ñn]a|"
    r"redise[ñn]ar|optimiza|optimizar|a[ñn]adir|actualizar|pule|pulir)\b",
    re.IGNORECASE,
)
_IMPERATIVE_RUN_RE = re.compile(
    r"^\s*(?:please\s+)?(?:run|execute|start|launch|"
    # Spanish imperative run verbs.
    r"ejecuta|corre|inicia|lanza)\b",
    re.IGNORECASE,
)

# Explicit leading slash commands. These are Tier 1 (0 ms) and never consult
# the semantic router: the user already named the route.
_SLASH_COMMAND_RE = re.compile(
    r"^\s*/(ask|task|auto|plan|how)\b", re.IGNORECASE)

# Explicit planning asks. Kept narrow so "explain the plan" stays a question.
_PLAN_RE = re.compile(
    r"(?<!\w)(?:multi[-\s]?step\s+plan|(?:make|create|write|draft|produce|"
    r"generate|build)\s+(?:a|an|the)?\s*(?:detailed\s+|short\s+)?plan|"
    r"plan\s+(?:the|a|an|out|for|how)\b|break\s+.{0,40}?\binto\s+"
    r"(?:small\s+)?(?:steps|tasks)\b|"
    # Spanish planning asks.
    r"haz(?:me)?\s+un\s+plan|cr[eé]a\s+un\s+plan|planifica|"
    r"dise[ñn]a\s+un\s+plan)(?![\w-])",
    re.IGNORECASE,
)

# Any of these reads as a request to change the workspace.
_EDIT_CMD_RE = re.compile(
    r"(?<!\w)(?:add|create|implement|fix|update|edit|change|write|remove|"
    r"delete|rename|move|refactor|build|apply|patch|modify|replace|wire|"
    r"integrate|migrate|install|scaffold|restyle|tweak|convert|organize|"
    r"improve|enhance|optimize|adjust|enable|disable|support|handle|"
    r"insert|append|prepend|annotate|format|"
    r"set\s+up|clean\s+up|style|"
    # Spanish edit verbs.
    r"arregla|corrige|agrega|agregar|a[ñn]ade|a[ñn]adir|crea|crear|"
    r"implementa|actualiza|actualizar|edita|cambia|escribe|escribir|elimina|"
    r"borra|renombra|mueve|refactoriza|construye|aplica|modifica|reemplaza|"
    r"integra|migra|instala|genera|generar|inserta|formatea|"
    # BUG-001: Spanish polish/optimise verbs were missing from the mutation
    # vocabulary, so "Mejora el estilo CSS..." fell through to read-only ask.
    r"mejora|mejorar|ajusta|ajustar|estiliza|estilizar|redise[ñn]a|"
    r"redise[ñn]ar|optimiza|optimizar|pule|pulir)(?![\w-])",
    re.IGNORECASE,
)
# Shell/execution asks mutate runtime state even without an edit verb.
_RUN_CMD_RE = re.compile(
    r"(?<!\w)(?:run|execute|start|launch|pytest|npm\s+test|make\s+test|"
    r"run\s+the\s+tests?|"
    # Spanish run verbs.
    r"ejecuta|corre|inicia|lanza)(?![\w-])",
    re.IGNORECASE,
)
_NEGATED_RE = re.compile(
    r"(?<!\w)(?:(?:do\s+not|don't|dont|never|without)\s+(?:change|edit|"
    r"modify|touch|write|delete|remove|run)|"
    # Spanish read-only / negation guards.
    r"no\s+(?:cambies|modifiques|edites|toques|escribas|borres|elimines|"
    r"ejecutes|corras)|sin\s+(?:modificar|editar|cambiar|tocar)|"
    r"s[oó]lo\s+explica)(?![\w-])",
    re.IGNORECASE,
)
# A negation scoped to a named target -- EXISTING files ("do not modify any
# existing file") or one named artifact ("don't edit the parser") -- is not a
# blanket read-only request: the same prompt may still ask to create a new
# file. Only a full read-only request (no create target at all) is `ask`.
_NEGATED_EXISTING_RE = re.compile(
    r"(?<!\w)(?:(?:do\s+not|don't|dont|never|without)\s+(?:change|edit|"
    r"modify|touch|write|delete|remove|overwrite)\s+"
    r"(?:"
    r"(?:any\s+|the\s+|those\s+|these\s+)?"
    r"(?:existing|other|current|old|pre-existing)\b"
    r"|(?:the|this|that|my|our|your)\s+[\w./-]+"
    r")"
    # Spanish: "no modifiques los archivos existentes" and
    # "no modifiques ningún archivo existente".
    r"|no\s+(?:cambies|modifiques|edites|toques|escribas|borres|elimines)\s+"
    r"(?:(?:los\s+|las\s+|ning[uú]n(?:o|a|os|as)?\s+|cualquier\s+)?"
    r"(?:archivos?\s+|ficheros?\s+)?(?:existentes?|actuales?)\b"
    r"|(?:el|la|los|las)\s+[\w./-]+)"
    r")(?![\w-])",
    re.IGNORECASE,
)
_CREATE_VERB_RE = re.compile(
    r"(?<!\w)(?:create|write|add|make|generate|scaffold|draft|produce|"
    # Spanish create verbs.
    r"crea|crear|escribe|escribir|a[ñn]ade|a[ñn]adir|agrega|agregar|"
    r"genera|generar)(?![\w-])",
    re.IGNORECASE,
)
# A concrete creation target: a file path/extension or an explicit "new file".
_CREATE_TARGET_RE = re.compile(
    r"(?<!\w)(?:new\s+(?:file|module|test|tests|script|component|page|"
    r"package|directory|folder)s?|"
    # Spanish concrete creation targets ("un archivo nuevo", "un nuevo fichero").
    r"(?:(?:un|una)\s+)?nuev[oa]s?\s+(?:archivo|fichero|m[oó]dulo|"
    r"prueba|test|script|componente|p[aá]gina|paquete|directorio|carpeta)s?|"
    r"(?:(?:un|una)\s+)?(?:archivo|fichero|m[oó]dulo|prueba|test|script|"
    r"componente|p[aá]gina|paquete|directorio|carpeta)s?\s+nuev[oa]s?|"
    r"(?:[\w.@+-]+/)+[\w.@+-]+|"
    r"[\w.@+-]+\.(?:py|js|mjs|cjs|ts|tsx|jsx|json|md|markdown|txt|css|"
    r"scss|html|htm|yaml|yml|toml|sh|bash|go|rs|java|kt|rb|php|c|h|cpp|"
    r"hpp|cs|swift|sql|ini|cfg|env|lock))(?![\w-])",
    re.IGNORECASE,
)
# "do not create ...", "no crees ...": a create verb the negation owns.
_NEGATED_CREATE_PREFIX_RE = re.compile(
    r"(?:\b(?:do\s+not|don't|dont|never|not)\s+(?:to\s+)?|"
    r"\bwithout\s+(?:to\s+)?|\bno\s+)$",
    re.IGNORECASE,
)
# BUG-011: a prompt that OPENS with an explicit edit/create command naming
# concrete files ("Create src/assets.js and update src/renderer.js ...") is an
# unambiguous instruction. When it names two or more concrete paths the user
# has already spelled out exactly what to touch, so an ask -> task
# mode-escalation prompt is noise. A single-target edit ("Edit app.py") still
# respects the escalation guard, and any question/hypothetical wording keeps
# the exemption off.
_LEADING_EDIT_DIRECTIVE_RE = re.compile(
    r"^\s*(?:please\s+)?(?:create|update|edit|modify|fix|add|refactor|write|"
    r"delete|crea|crear|actualiza|actualizar|edita|modifica|arregla|"
    r"agrega|a[ñn]ade|a[ñn]adir|refactoriza|escribe|borra|elimina)\b",
    re.IGNORECASE,
)
_CONCRETE_FILE_RE = re.compile(
    r"(?<![\w./-])(?:[\w.@+-]+/)*[\w.@+-]+\.(?:py|pyi|js|mjs|cjs|ts|tsx|"
    r"jsx|json|md|markdown|txt|css|scss|sass|less|html|htm|vue|svelte|"
    r"yaml|yml|toml|sh|bash|zsh|go|rs|java|kt|kts|rb|php|c|h|cpp|hpp|cc|"
    r"cs|swift|sql|ini|cfg|conf|env|lock|xml|svg|png|jpg|jpeg|gif|webp|"
    r"woff2?|ttf|otf)(?![\w-])",
    re.IGNORECASE,
)
# Explicit multi-step / architecture phrasing.
_MULTI_STEP_RE = re.compile(
    r"(?<!\w)(?:multi[-\s]?step|multi[-\s]?file|across\s+(?:several|multiple|"
    r"many)\s+(?:files|modules)|(?:several|multiple|many)\s+(?:files|"
    r"modules)|step\s+by\s+step|from\s+scratch|end[-\s]to[-\s]end)(?![\w-])",
    re.IGNORECASE,
)
_ARCHITECTURE_RE = re.compile(
    r"(?<!\w)(?:backend|frontend|middleware|database|migration|auth|"
    r"authentication|cli|api|endpoint|service|worker|scheduler|dashboard|"
    r"plugin|microservice|module|architecture|pipeline|whole\s+project|"
    r"entire\s+project)(?![\w-])",
    re.IGNORECASE,
)

# --- U-01/B-07: quoted/code sanitization & directive scoping -----------------
# Quoted test cases, inline CLI examples, fenced code and blockquoted spec
# prose are material the user is talking ABOUT, not directives TO the
# assistant. The interrogative/negation/thinking guards run on sanitized text.
_FENCED_CODE_RE = re.compile(r"(```|~~~).*?\1", re.DOTALL)
_UNTERMINATED_FENCE_RE = re.compile(r"(```|~~~).*", re.DOTALL)
_BLOCKQUOTE_LINE_RE = re.compile(r"^[ \t]*>[^\n]*", re.MULTILINE)
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_DOUBLE_QUOTED_RE = re.compile(r'"[^"\n]*"|\u201c[^\u201d\n]*\u201d|«[^»\n]*»')
# Single quotes only as paired quotation marks: the opening quote must follow
# start/whitespace/punctuation (never a letter, so "don't" keeps its apostrophe)
# and the closing quote must precede whitespace/punctuation/end.
_SINGLE_QUOTED_RE = re.compile(
    r"(?:(?<=^)|(?<=[\s(\[{,;:!?]))'[^'\n]+'(?=[\s)\]},;:.!?]|$)")

# On long prompts the interrogative/negation guards only scan the leading
# directive window: a question quoted 14 KB deep inside an execution sprint is
# not the user's question (U-01).
_LONG_PROMPT_CHARS = 1200
_LEADING_WINDOW = 400
_CLAUSE_BOUNDARY_RE = re.compile(
    r"[;.!?\n]|(?<!\w)(?:and|y)(?!\w)", re.IGNORECASE)
_LEADING_NEGATION_RE = re.compile(
    r"(?<!\w)(?:nothing|anything|nada)(?!\w)", re.IGNORECASE)
# B-07: in long specifications only clauses with explicit top-level directive
# framing may set thinking policy ("use low thinking for ...", "sin
# pensamiento"); meta-prose ("6): direct the campaign prompt to use ...") and
# CLI examples ("--think off", "/think low") never qualify.
_DIRECTIVE_FRAMING_RE = re.compile(
    r"^\s*(?:please\s+)?(?:use|usa|utiliza|turn|set|enable|disable|activa|"
    r"desactiva|no|sin|think|piensa|pensamiento|thinking)\b",
    re.IGNORECASE,
)


def _sanitize_for_guards(text: str) -> str:
    """Strip fenced/inline code, blockquotes and quoted spans (U-01/B-07).

    Used ONLY for the read-only question/negation guards and thinking-directive
    extraction; mutation detection and the semantic router still see the full
    original prompt (a quoted file name may be the edit target).
    """
    out = _FENCED_CODE_RE.sub(" ", str(text or ""))
    out = _UNTERMINATED_FENCE_RE.sub(" ", out)
    out = _BLOCKQUOTE_LINE_RE.sub(" ", out)
    out = _INLINE_CODE_RE.sub(" ", out)
    out = _DOUBLE_QUOTED_RE.sub(" ", out)
    out = _SINGLE_QUOTED_RE.sub(" ", out)
    return out


def _leading_clause_end(low: str) -> int:
    """End of the first directive clause (sentence/clause boundary)."""
    match = _CLAUSE_BOUNDARY_RE.search(low)
    return match.start() if match else len(low)


def _dominant_imperative(low: str) -> bool:
    """A concrete leading edit/run command is the prompt's primary directive.

    Incidental interrogatives or scoped negative constraints in later clauses
    ("Fix the bug in auth.py and explain what caused it", "Execute phase 0 ...
    NEVER edit game source code directly") must not downgrade it to read-only
    ``ask`` (U-01). A leading imperative whose own clause is negated ("Update
    nothing; just explain the config") is NOT dominant.
    """
    if not (_IMPERATIVE_EDIT_RE.match(low) or _IMPERATIVE_RUN_RE.match(low)):
        return False
    clause = low[:_leading_clause_end(low)]
    return not (_NEGATED_RE.search(clause)
                or _LEADING_NEGATION_RE.search(clause))


def _guard_window(low: str) -> str:
    """The text the interrogative/negation guards may scan (U-01 scoping)."""
    return low[:_LEADING_WINDOW] if len(low) > _LONG_PROMPT_CHARS else low


def _top_level_thinking_directive(prompt: str):
    """Parse a thinking directive only from the user's own top-level words.

    B-07: quoted CLI/TUI examples (``--think off``, ``/think low``) and spec
    prose ABOUT thinking settings are not directives for this turn. Short
    prompts are parsed whole (after quoted/code sanitization); long
    specifications only contribute clauses with explicit directive framing.
    An empty :class:`~pedacito.thinking.ThinkingDirective` suppresses scraping.
    """
    from . import thinking as thinking_mod

    cleaned = " ".join(_sanitize_for_guards(str(prompt or "")).split())
    if not cleaned:
        return thinking_mod.ThinkingDirective()
    if len(cleaned) <= _LONG_PROMPT_CHARS:
        return thinking_mod.parse_thinking_directive(cleaned)
    clauses = [c.strip() for c in re.split(r"[;\n]|(?<=[.!?])\s+", cleaned)
               if c.strip()]
    kept = [c for c in clauses if _DIRECTIVE_FRAMING_RE.match(c)]
    if not kept:
        return thinking_mod.ThinkingDirective()
    return thinking_mod.parse_thinking_directive("; ".join(kept))


@dataclass(frozen=True)
class IntentRouteDecision:
    """The resolved route for one unified-chat turn."""

    pinned_mode: str
    resolved_route: str
    badge_label: str
    requires_mutation: bool
    confidence: float
    band: str
    routing_strictness: str
    escalation_required: bool
    reason: str
    # --- routing telemetry (WP-8302) --------------------------------------
    # Backwards-compatible optional fields; every caller that omits them keeps
    # the heuristic defaults, so all existing callers/tests stay unchanged.
    # `router_backend` is "deterministic" (Tier 1 hard rule), a semantic backend
    # id such as "model2vec" (Tier 2), or "heuristic" (Tier 3 fallback).
    router_backend: str = "heuristic"
    router_model: str = ""
    router_confidence: float = 1.0
    router_latency_ms: float = 0.0
    router_fallback_reason: str = ""
    # --- dynamic thinking policy (WP-8603a) --------------------------------
    thinking_level: str = ""
    thinking_requested_level: str = ""
    thinking_clamped: bool = False
    thinking_reason: str = ""
    thinking_directive: str = ""
    thinking_allow_override: bool = True

    @property
    def route_badge(self) -> str:
        """Alias used by the GUI/API contract (`route_badge`)."""
        return self.badge_label

    def to_dict(self) -> dict:
        out = {
            "pinned_mode": self.pinned_mode,
            "resolved_route": self.resolved_route,
            "badge_label": self.badge_label,
            "route_badge": self.badge_label,
            "requires_mutation": self.requires_mutation,
            "confidence": self.confidence,
            "band": self.band,
            "routing_strictness": self.routing_strictness,
            "escalation_required": self.escalation_required,
            "reason": self.reason,
            "router_backend": self.router_backend,
            "router_model": self.router_model,
            "router_confidence": self.router_confidence,
            "router_latency_ms": self.router_latency_ms,
            "router_fallback_reason": self.router_fallback_reason,
        }
        if self.thinking_level or self.thinking_reason:
            out["thinking_policy"] = {
                "requested_level": self.thinking_requested_level,
                "effective_level": self.thinking_level,
                "clamped": bool(self.thinking_clamped),
                "reason": self.thinking_reason,
                "directive": self.thinking_directive,
                "allow_override": bool(self.thinking_allow_override),
            }
        return out


def normalize_mode(mode: str) -> str:
    value = str(mode or "").strip().lower()
    return value if value in UNIFIED_MODES else "auto-route"


def _decision(
    *,
    pinned_mode: str,
    resolved_route: str,
    confidence: float,
    band: str,
    strictness: str,
    reason: str,
    previous_route: str,
    router_backend: str = "heuristic",
    router_model: str = "",
    router_confidence: float = 1.0,
    router_latency_ms: float = 0.0,
    router_fallback_reason: str = "",
    prompt: str = "",
) -> IntentRouteDecision:
    route = resolved_route if resolved_route in RESOLVED_ROUTES else "ask"
    return IntentRouteDecision(
        pinned_mode=pinned_mode,
        resolved_route=route,
        badge_label=_BADGE_LABELS[route],
        requires_mutation=route in _MUTATING_ROUTES,
        confidence=round(max(0.0, min(1.0, confidence)), 2),
        band=band,
        routing_strictness=strictness,
        escalation_required=(
            # NOTE: pinned task/auto after an ask turn KEEPS the escalation
            # flag: the orchestrator/TUI enforcement seams re-route with an
            # internal pinned_mode and use this flag to consult
            # PolicyEngine.evaluate_escalation (plan mode must still deny).
            # Permissive permission modes return "allow" there, so an explicit
            # user pin never produces a spurious prompt.
            str(previous_route or "").strip().lower() == "ask"
            and route in _MUTATING_ROUTES
            and not _explicit_multi_file_edit(prompt)
        ),
        reason=reason,
        router_backend=router_backend,
        router_model=router_model,
        router_confidence=router_confidence,
        router_latency_ms=router_latency_ms,
        router_fallback_reason=router_fallback_reason,
    )


def _band_profile(cfg):
    """Resolve the model band without letting a bare/missing cfg break help."""
    from . import tiers

    try:
        return tiers.resolve_model_band(cfg)
    except Exception:
        try:
            from .config import Config
            return tiers.resolve_model_band(cfg or Config())
        except Exception:
            return None


def _could_we_with_imperative(low: str) -> bool:
    match = _COULD_WE_RE.search(low)
    if not match:
        return False
    tail = low[match.end():].strip()
    return bool(_IMPERATIVE_EDIT_RE.match(tail))


def _unnegated_create_target(low: str) -> bool:
    """True when the prompt asks to create/write something concrete.

    A create verb the negation itself owns ("do not create any new file") does
    not count; at least one un-negated verb must be followed by a file
    path/extension or an explicit "new file" phrase."""
    if not _CREATE_TARGET_RE.search(low):
        return False
    for match in _CREATE_VERB_RE.finditer(low):
        prefix = low[max(0, match.start() - 24):match.start()]
        if _NEGATED_CREATE_PREFIX_RE.search(prefix):
            continue
        return True
    return False


def _scoped_create_intent(low: str) -> bool:
    """A negation scoped to existing files plus an explicit create target.

    ``"Do not modify any existing file; create src/foo.js"`` is a create
    request, not a read-only question: the guard only protects what already
    exists. Pure read-only prompts keep no create target and stay ``ask``."""
    return bool(_NEGATED_EXISTING_RE.search(low)
                and _unnegated_create_target(low))


def _question_only(low: str) -> bool:
    """Read-only question detection on SANITIZED text (U-01).

    ``low`` must already have quoted/code material stripped. On long prompts
    the interrogative guards only scan the leading directive window, and a
    dominant leading imperative defeats incidental hypothetical markers in
    later clauses ("Fix X and explain what caused it" is an edit, not a
    question).
    """
    long_prompt = len(low) > _LONG_PROMPT_CHARS
    window = _guard_window(low)
    dominant = _dominant_imperative(low)
    clause_end = _leading_clause_end(low)
    hyp = _HYPOTHETICAL_RE.search(window)
    if hyp and not (
        dominant and (
            hyp.start() >= clause_end
            or (hyp.start() > 0
                and not low.rstrip().endswith("?")
                and bool(_CONCRETE_FILE_RE.search(low)))
        )
    ):
        return True
    # A prompt that ends in "?" and does not START with an imperative
    # edit/run command — or is a question-form planning request — is a
    # question, never a silent mutation or plan write. On long prompts a
    # trailing "?" alone is not evidence (the leading window decides).
    if not long_prompt and low.rstrip().endswith("?"):
        if _PLAN_RE.search(low):
            return True
        if not (_IMPERATIVE_EDIT_RE.match(low) or _IMPERATIVE_RUN_RE.match(low)):
            return True
    could = _COULD_WE_RE.search(window)
    if could and not _could_we_with_imperative(window):
        if not (dominant and could.start() >= clause_end):
            return True
    return False


def _explicit_multi_file_edit(prompt: str) -> bool:
    """True for a non-question prompt that opens with an explicit edit command
    naming at least two concrete files (BUG-011).

    ``"Create src/assets.js and update src/renderer.js ..."`` is a direct,
    fully-specified multi-file command: the user already chose exactly what to
    touch, so the ask -> task mode escalation is unnecessary. Questions,
    hypotheticals, prose without a leading directive and single-target edits
    ("Edit app.py") all keep the normal escalation guard."""
    low = " ".join(_sanitize_for_guards(str(prompt or "")).split()).lower()
    if not low or _question_only(low):
        return False
    if not _LEADING_EDIT_DIRECTIVE_RE.match(low):
        return False
    paths = {match.group(0).lower() for match in _CONCRETE_FILE_RE.finditer(low)}
    return len(paths) >= 2


def _mentions_files(prompt: str) -> list[str]:
    try:
        from .loop import planner as planner_mod
        return planner_mod._mode_file_mentions(prompt)
    except Exception:
        return []


def _planner_verdict(prompt: str, root: Path | None) -> dict:
    try:
        from .loop import planner as planner_mod
        return planner_mod.evaluate_mode_suitability(prompt, root, "auto")
    except Exception:
        return {"recommended_mode": "auto", "mismatch": False, "reason": ""}


def _complex_scaffold(prompt: str) -> bool:
    try:
        from .loop import planner as planner_mod
        return bool(planner_mod.detect_complex_scaffold(prompt))
    except Exception:
        return False


def _apply_semantic_route(semantic_route: str, *, has_mutation: bool,
                          strictness: str, text: str, low: str,
                          concrete_edit: bool = False) -> tuple[str, bool]:
    """Map a confident semantic chat route onto a safe resolved route.

    Returns ``(resolved_route, adjusted)``. ``adjusted`` is True when a safety
    gate changed the semantic verdict. The gates mirror the heuristic's own
    floors so the advisory router can only ever narrow toward read-only, never
    silently widen autonomy:

    * ``how`` is a read-only side channel (handled by the existing ``/how``
      overlay), not a resolved route -- map it to ``ask``.
    * B-28: a clear non-interrogative imperative edit directive naming a
      concrete edit target is never downgraded to ``ask`` by an advisory
      semantic ``ask``/``how`` prediction.
    * The ``<=14b`` deterministic band never promotes an ambiguous prompt to
      ``auto`` without explicit multi-file/architecture intent.
    * A confident ``task``/``auto`` is NOT demoted to ``ask`` merely because the
      English mutation regexes missed a phrasing (e.g. a Spanish imperative):
      the Tier-1 guards have already caught questions, hypotheticals and
      explicitly read-only prompts, so the semantic verdict is trusted here.
      This is the mutation floor for the hybrid/autonomous bands (WP-9007):
      a confident semantic ``task``/``auto`` keeps ``requires_mutation=True``
      and is never demoted below ``task`` by a regex miss. Only the ``<=14b``
      deterministic band narrows an unsupported ``auto`` (to ``task`` when
      mutation intent exists, else ``ask``).
    """
    route = semantic_route
    adjusted = False
    if route == "how":
        route, adjusted = "ask", True
    if route == "ask" and concrete_edit:
        route, adjusted = "task", True
    if route == "auto" and strictness == "deterministic":
        strong_multi = _complex_scaffold(text) or bool(_MULTI_STEP_RE.search(low))
        architecture = strong_multi or (
            bool(_EDIT_CMD_RE.search(low))
            and len(set(_ARCHITECTURE_RE.findall(low))) >= 2)
        if not (strong_multi or architecture):
            route, adjusted = ("task" if has_mutation else "ask"), True
    if route not in RESOLVED_ROUTES:
        route, adjusted = "ask", True
    return route, adjusted


def route_intent(
    prompt: str,
    root: Path | None,
    cfg,
    *,
    pinned_mode: str = "auto-route",
    previous_route: str = "",
    semantic_router_enabled: bool | None = None,
    semantic_router_model: str | None = None,
    semantic_router_threshold: float | None = None,
) -> IntentRouteDecision:
    """Resolve one unified-chat prompt and record its routing telemetry.

    The decision is computed by :func:`_resolve_intent`; the bounded router
    snapshot is then kept on ``cfg._last_router_telemetry`` so the status line,
    the prompt report and the execution trace can show what routed the turn.
    """
    decision = _resolve_intent(
        prompt, root, cfg, pinned_mode=pinned_mode,
        previous_route=previous_route,
        semantic_router_enabled=semantic_router_enabled,
        semantic_router_model=semantic_router_model,
        semantic_router_threshold=semantic_router_threshold)
    try:
        from . import thinking as thinking_mod
        raw_model = str(getattr(cfg, "model", "") or "")
        clean_model, _ = thinking_mod.parse_inline_thinking(raw_model)
        spec = thinking_mod.resolve_thinking_spec(
            clean_model or raw_model,
            base_url=str(getattr(cfg, "base_url", "") or ""),
            provider=str(getattr(cfg, "provider", "") or ""),
            server_kind=str(getattr(cfg, "server_kind", "") or ""),
            cfg=cfg,
        )
        complexity = (
            "complex" if decision.resolved_route in ("auto", "plan")
            else ("routine" if decision.resolved_route == "ask" else "")
        )
        tdec = thinking_mod.resolve_orchestrator_thinking(
            cfg, prompt, spec=spec, route=decision.resolved_route,
            complexity=complexity,
            # B-07: only the user's own top-level directive words may set
            # thinking policy -- never quoted CLI examples or spec prose.
            directive=_top_level_thinking_directive(prompt),
        )
        decision = replace(
            decision,
            thinking_level=tdec.effective_level,
            thinking_requested_level=tdec.requested_level,
            thinking_clamped=tdec.clamped,
            thinking_reason=tdec.reason,
            thinking_directive=tdec.directive,
            thinking_allow_override=tdec.allow_override,
        )
        if cfg is not None:
            cfg._last_thinking_telemetry = tdec.to_dict()
    except Exception:
        pass
    try:
        from . import hybrid_routing
        cfg._last_router_telemetry = hybrid_routing.routing_snapshot(
            decision.to_dict(), route=decision.resolved_route)
    except Exception:
        pass
    return decision


def _resolve_intent(
    prompt: str,
    root: Path | None,
    cfg,
    *,
    pinned_mode: str = "auto-route",
    previous_route: str = "",
    semantic_router_enabled: bool | None = None,
    semantic_router_model: str | None = None,
    semantic_router_threshold: float | None = None,
) -> IntentRouteDecision:
    """Resolve one unified-chat prompt into an :class:`IntentRouteDecision`.

    Explicit pins are respected directly. In ``auto-route`` a deterministic,
    zero-LLM classifier combines question detection, edit-verb/file detection
    and :func:`pedacito.loop.planner.evaluate_mode_suitability`, then applies
    the band's routing strictness. Hypothetical/interrogative prompts always
    resolve to read-only ``ask``.

    The routing follows a three-tier hierarchy (WP-8302):

    * **Tier 1 (0 ms)** -- deterministic rules (explicit pins, empty prompts,
      hypothetical/interrogative read-only guards, explicit planning asks, and
      explicitly read-only wording) always win and never consult the semantic
      router.
    * **Tier 2 (~2 ms)** -- when ``semantic_router_enabled`` is true (explicit
      keyword arg, or ``cfg.semantic_router_enabled``), the optional CPU
      semantic router is consulted lazily and its confident verdict selects the
      route. The ``<=14b`` deterministic band never silently promotes an
      ambiguous prompt to ``auto`` without explicit multi-file/architecture
      intent, and the advisory mutation floor keeps read-only prompts read-only.
    * **Tier 3** -- when the router is disabled, not installed, errors, or falls
      below ``semantic_router_threshold`` (default 0.65), the existing heuristic
      classifier decides (safe read-only ``ask`` on ambiguous intents).

    The semantic router is strictly advisory: it never bypasses
    ``permission_mode`` / :meth:`PolicyEngine.evaluate_escalation` (the
    ``escalation_required`` flag and the callers' guardrails are untouched).
    """
    pinned = normalize_mode(pinned_mode)
    profile = _band_profile(cfg)
    band = str(getattr(profile, "band", "<=14b") or "<=14b")
    strictness = str(getattr(profile, "routing_strictness", "deterministic")
                     or "deterministic")

    if pinned != "auto-route":
        return _decision(
            pinned_mode=pinned,
            resolved_route=pinned,
            confidence=1.0,
            band=band,
            strictness=strictness,
            reason=f"explicit {pinned} mode",
            previous_route=previous_route,
            router_backend="deterministic",
        )

    text = " ".join(str(prompt or "").split())
    if not text:
        return _decision(
            pinned_mode=pinned,
            resolved_route="ask",
            confidence=1.0,
            band=band,
            strictness=strictness,
            reason="empty prompt",
            previous_route=previous_route,
            router_backend="deterministic",
        )
    low = text.lower()
    # U-01: the interrogative/negation guards run on sanitized text (quoted
    # test cases, inline CLI examples and fenced code are material, not
    # directives) and, on long prompts, only on the leading directive window.
    # Mutation detection, planning asks and the semantic router still see the
    # full original prompt.
    guard_low = " ".join(_sanitize_for_guards(str(prompt or "")).split()).lower()

    # 0. Explicit leading slash commands (Tier 1, 0 ms). The user already named
    # the route, so never consult the semantic router. ``/how`` is a read-only
    # side channel, not a resolved route: it maps to ``ask``.
    slash = _SLASH_COMMAND_RE.match(text)
    if slash:
        command = slash.group(1).lower()
        return _decision(
            pinned_mode=pinned,
            resolved_route="ask" if command == "how" else command,
            confidence=1.0,
            band=band,
            strictness=strictness,
            reason=f"explicit /{command} command",
            previous_route=previous_route,
            router_backend="deterministic",
            prompt=text,
        )

    # 1. Read-only hypothetical/interrogative guard: never mutate or write
    # PLAN.md on a question.
    if _question_only(guard_low):
        reason = "hypothetical/interrogative prompt resolves to read-only Q&A"
        window = _guard_window(guard_low)
        if _COULD_WE_RE.search(window):
            reason = "could-we question without an imperative edit command"
        elif _HYPOTHETICAL_RE.search(window):
            reason = "hypothetical/interrogative prompt"
        return _decision(
            pinned_mode=pinned,
            resolved_route="ask",
            confidence=0.97,
            band=band,
            strictness=strictness,
            reason=reason,
            previous_route=previous_route,
            router_backend="deterministic",
            prompt=text,
        )

    # 2. Explicit planning asks (non-interrogative) win over edit/auto heuristics.
    if _PLAN_RE.search(low):
        return _decision(
            pinned_mode=pinned,
            resolved_route="plan",
            confidence=0.9,
            band=band,
            strictness=strictness,
            reason="explicit planning request",
            previous_route=previous_route,
            router_backend="deterministic",
            prompt=text,
        )

    # 3. Explicitly read-only wording ("do not change anything, just ...").
    # A negation scoped to existing files ("do not modify any existing file;
    # create src/foo.js") must not swallow the explicit create intent: fall
    # through to the edit heuristics when the prompt names a creation target.
    # A pure read-only prompt has no create target and still resolves to ask.
    # U-01: an incidental negative constraint deep in a specification ("NEVER
    # edit game source code or README.md directly ...") never overrides a
    # dominant imperative execution directive.
    negated = _NEGATED_RE.search(_guard_window(guard_low))
    if negated and not _scoped_create_intent(low):
        dominant = _dominant_imperative(guard_low)
        incidental = dominant and (
            negated.start() >= _leading_clause_end(guard_low)
            or bool(_NEGATED_EXISTING_RE.search(guard_low)))
        if not incidental:
            return _decision(
                pinned_mode=pinned,
                resolved_route="ask",
                confidence=0.9,
                band=band,
                strictness=strictness,
                reason="explicitly read-only request",
                previous_route=previous_route,
                router_backend="deterministic",
                prompt=text,
            )

    files = _mentions_files(text)
    has_concrete_file = bool(files) or bool(_CONCRETE_FILE_RE.search(low))
    has_edit = bool(_EDIT_CMD_RE.search(low))
    has_run = bool(_RUN_CMD_RE.search(low))
    has_mutation = has_edit or has_run or has_concrete_file
    concrete_edit = bool(
        (has_edit and has_concrete_file)
        or (_dominant_imperative(guard_low) and (has_edit or has_concrete_file))
    )

    # Optional CPU semantic router (advisory, Tier 2). Consulted only after the
    # Tier-1 deterministic guards above, so pins/questions/plan/negated requests
    # never touch it. The verdict is gated by the same safety floors the
    # heuristic applies, then the existing band strictness below.
    from . import hybrid_routing

    semantic_route, telemetry = hybrid_routing.semantic_chat_route(
        text, cfg, enabled=semantic_router_enabled,
        model=semantic_router_model, threshold=semantic_router_threshold)
    if semantic_route is not None:
        resolved, adjusted = _apply_semantic_route(
            semantic_route, has_mutation=has_mutation, strictness=strictness,
            text=text, low=low, concrete_edit=concrete_edit)
        confidence = float(telemetry["router_confidence"] or 0.0)
        reason = f"semantic router route '{semantic_route}'"
        if adjusted:
            reason += f" adjusted to '{resolved}'"
        return _decision(
            pinned_mode=pinned,
            resolved_route=resolved,
            confidence=max(confidence, 0.65),
            band=band,
            strictness=strictness,
            reason=reason,
            previous_route=previous_route,
            router_backend=telemetry["router_backend"],
            router_model=telemetry["router_model"],
            router_confidence=confidence,
            router_latency_ms=telemetry["router_latency_ms"],
            router_fallback_reason="",
            prompt=text,
        )

    # Heuristic fallback (Tier 3): no confident semantic verdict (disabled,
    # missing, error, or below threshold). Keep the exact pre-WP-8302 behaviour,
    # while carrying the fallback telemetry onto every decision.
    def _fallback_decision(*, resolved_route: str, confidence: float,
                           reason: str) -> IntentRouteDecision:
        return _decision(
            pinned_mode=pinned,
            resolved_route=resolved_route,
            confidence=confidence,
            band=band,
            strictness=strictness,
            reason=reason,
            previous_route=previous_route,
            router_backend=telemetry["router_backend"],
            router_model=telemetry["router_model"],
            router_confidence=telemetry["router_confidence"],
            router_latency_ms=telemetry["router_latency_ms"],
            router_fallback_reason=telemetry["router_fallback_reason"],
            prompt=text,
        )

    if not has_mutation:
        return _fallback_decision(
            resolved_route="ask",
            confidence=0.8,
            reason="no file/shell mutation intent detected",
        )

    # 4. Deterministic Task-vs-Auto suitability (zero LLM calls).
    verdict = _planner_verdict(text, root)
    single_pass = bool(verdict.get("mismatch"))
    strong_multi = _complex_scaffold(text) or bool(_MULTI_STEP_RE.search(low))
    architecture = strong_multi or (
        has_edit and len(set(_ARCHITECTURE_RE.findall(low))) >= 2)

    if strictness == "deterministic":
        if strong_multi:
            return _fallback_decision(
                resolved_route="auto",
                confidence=0.85,
                reason="explicit multi-step/architecture request",
            )
        return _fallback_decision(
            resolved_route="task",
            confidence=0.88 if has_edit else 0.72,
            reason=("clear single-pass edit" if has_edit
                    else "single-step execution request"),
        )

    if strictness == "hybrid":
        if architecture and not single_pass:
            return _fallback_decision(
                resolved_route="auto",
                confidence=0.82,
                reason="multi-step/architecture prompt with clear edit intent",
            )
        return _fallback_decision(
            resolved_route="task",
            confidence=0.8 if has_edit else 0.7,
            reason=("localized single-pass edit" if single_pass
                    else "single-step execution request"),
        )

    # 5. Autonomous bands (40b+ / hosted): full routing while preserving the
    # planner's single-pass and read-only guards.
    if single_pass and not architecture:
        return _fallback_decision(
            resolved_route="task",
            confidence=0.82,
            reason="planner identifies a localized single-pass edit",
        )
    if architecture:
        return _fallback_decision(
            resolved_route="auto",
            confidence=0.85,
            reason="autonomous multi-step/architecture routing",
        )
    return _fallback_decision(
        resolved_route="task",
        confidence=0.7,
        reason="single-step mutation request",
    )


__all__ = [
    "IntentRouteDecision",
    "RESOLVED_ROUTES",
    "UNIFIED_MODES",
    "normalize_mode",
    "route_intent",
]
