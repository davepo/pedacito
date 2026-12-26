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
from typing import Any, Iterable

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
    r"expl[ií]ca(?:me|r)?|cu[eé]ntame\s+sobre|"
    r"mu[eé]strame\s+c[oó]mo)(?![\w-])",
    re.IGNORECASE,
)
# "could we" is weaker: an explicit imperative edit after it ("could we add a
# test for X") may proceed, while "could we refactor X?" stays read-only.
_COULD_WE_RE = re.compile(r"(?<!\w)could\s+we(?![\w-])", re.IGNORECASE)
_POLITE_REQUEST_PREFIX_RE = re.compile(
    r"^\s*(?:please[,\s]+|por\s+favor[,\s]+)*"
    r"(?:"
    r"(?:can|could|would|will)\s+you(?:\s+please)?|"
    r"[¿¡]?\s*(?:me\s+)?(?:puedes|podr[ií]as)(?:\s+por\s+favor)?"
    r")\s+",
    re.IGNORECASE,
)
_HOW_TO_LEAD_RE = re.compile(
    r"^\s*(?:please[,\s]+)?(?:show\s+me\s+)?how\s+to\b",
    re.IGNORECASE,
)
_IMPERATIVE_EDIT_RE = re.compile(
    r"^\s*(?:please\s+)?(?:add|create|implement|fix|update|edit|change|"
    r"write|remove|delete|rename|move|refactor|build|apply|patch|modify|"
    r"replace|wire|integrate|migrate|install|insert|append|prepend|"
    r"annotate|format|"
    # Spanish imperative & infinitive edit verbs (polite "¿Puedes <infinitive>?").
    r"arregla|arreglar|corrige|corregir|agrega|agregar|a[ñn]ade|a[ñn]adir|"
    r"crea|crear|implementa|implementar|actualiza|actualizar|edita|editar|"
    r"cambia|cambiar|escribe|escribir|elimina|eliminar|borra|borrar|"
    r"renombra|renombrar|mueve|mover|refactoriza|refactorizar|construye|"
    r"construir|aplica|aplicar|modifica|modificar|reemplaza|reemplazar|"
    r"integra|integrar|migra|migrar|instala|instalar|genera|generar|"
    r"inserta|insertar|formatea|formatear|"
    # BUG-001: UI/CSS polish verbs ("Mejora el estilo CSS...", "Ajusta el
    # diseño de la interfaz", "Rediseña el layout") are plain edit commands.
    r"mejora|mejorar|ajusta|ajustar|estiliza|estilizar|redise[ñn]a|"
    r"redise[ñn]ar|optimiza|optimizar|pule|pulir)\b",
    re.IGNORECASE,
)
_IMPERATIVE_RUN_RE = re.compile(
    r"^\s*(?:please\s+)?(?:run|execute|start|launch|"
    # Spanish imperative run verbs.
    r"ejecuta|ejecutar|corre|correr|inicia|iniciar|lanza|lanzar)\b",
    re.IGNORECASE,
)
_POLITE_RUN_TARGET_RE = re.compile(
    r"^\s*(?:run|execute|ejecuta|ejecutar|corre|correr)\s+"
    r"(?:the\s+)?(?:tests?|test\s+suite|pytest|npm\s+test|make\s+test|"
    r"checks?|los\s+tests?|las\s+pruebas?)\b",
    re.IGNORECASE,
)
_BUILD_CAPABILITY_QUESTION_RE = re.compile(
    r"^\s*build\s+(?:this|it|that)\s+(?:on|in|for|under|with|without)\b",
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
    # Spanish planning asks (imperative/infinitive + first-person plural).
    r"(?:haz|hacer)(?:me)?\s+un\s+plan|cr[eé]a(?:r)?\s+un\s+plan|"
    r"planea(?:r)?|planifica(?:r)?|planifiquemos|planifiquen|"
    r"dise[ñn]a(?:r)?\s+un\s+plan)(?![\w-])",
    re.IGNORECASE,
)

# Unambiguous workspace-editing verbs (path-safe boundaries: never match inside
# filenames/paths like `build.py` or `src/fix/a.py` or hyphenated nouns).
_EDIT_CMD_RE = re.compile(
    r"(?<![\w./-])(?:add|create|implement|fix|update|edit|change|write|remove|"
    r"delete|rename|move|refactor|apply|patch|modify|replace|wire|"
    r"integrate|migrate|install|scaffold|restyle|tweak|convert|organize|"
    r"improve|enhance|optimize|adjust|enable|disable|"
    r"insert|append|prepend|annotate|format|"
    r"set\s+up|clean\s+up|"
    # Spanish edit verbs (imperative + infinitive).
    r"arregla|arreglar|corrige|corregir|agrega|agregar|a[ñn]ade|a[ñn]adir|"
    r"crea|crear|implementa|implementar|actualiza|actualizar|edita|editar|"
    r"cambia|cambiar|escribe|escribir|elimina|eliminar|borra|borrar|"
    r"renombra|renombrar|mueve|mover|refactoriza|refactorizar|construye|"
    r"construir|aplica|aplicar|modifica|modificar|reemplaza|reemplazar|"
    r"integra|integrar|migra|migrar|instala|instalar|genera|generar|"
    r"inserta|insertar|formatea|formatear|"
    # BUG-001: Spanish polish/optimise verbs were missing from the mutation
    # vocabulary, so "Mejora el estilo CSS..." fell through to read-only ask.
    r"mejora|mejorar|ajusta|ajustar|estiliza|estilizar|redise[ñn]a|"
    r"redise[ñn]ar|optimiza|optimizar|pule|pulir)(?![\w/-])(?!\.\w)",
    re.IGNORECASE,
)
# Contextual edit tokens: only mutating when used as directives, never as nouns
# or inquiries ("where we handle timeouts", "summarize build failures").
_CONTEXTUAL_HANDLE_RE = re.compile(
    r"(?:^|[.;:!?\n]\s*)(?:please\s+)?handle(?![\w/-])(?!\.\w)"
    r"(?!\s+(?:leaks?|counts?|tables?|limits?|ids?|types?)\b)",
    re.IGNORECASE,
)
_CONTEXTUAL_STYLE_RE = re.compile(
    r"(?:(?:^|[.;:!?\n]\s*)(?:please\s+)?|"
    r"(?:can|could|would|will)\s+you(?:\s+please)?\s+)"
    r"style\s+(?:the|this|that|our|my|a|an|all|each|every)\b"
    r"(?![\w/-])(?!\.\w)",
    re.IGNORECASE,
)
_CONTEXTUAL_SUPPORT_RE = re.compile(
    r"(?:^|[.;:!?\n]\s*)(?:please\s+)?support(?![\w/-])(?!\.\w)"
    r"(?!\s+(?:for|tickets?|matrix|matrices|polic(?:y|ies)|status|bundles?|"
    r"docs?|pages?|channels?|hours?|teams?|emails?|tiers?|levels?|"
    r"is|was|are|were|has|have|exists?)\b)",
    re.IGNORECASE,
)
_BUILD_TOKEN_RE = re.compile(r"(?<![\w./-])build(?![\w/-])(?!\.\w)", re.IGNORECASE)
_BUILD_NOUN_BEFORE = frozenset({
    "the", "a", "an", "this", "that", "my", "our", "your", "its", "each",
    "every", "last", "latest", "previous", "prior", "current", "next",
    "failed", "failing", "broken", "green", "red", "clean", "full",
    "incremental", "local", "ci", "docker", "release", "debug", "nightly",
    "slow", "fast", "summarize", "explain", "describe", "review", "inspect",
    "read", "check", "list", "show", "diagnose", "investigate", "analyze",
    "analyse", "on", "in", "during", "after", "before", "from", "for", "of",
    "about",
    # Spanish noun/inquiry modifiers before `build`.
    "el", "la", "los", "las", "un", "una", "este", "esta", "ese", "esa",
    "de", "del", "en", "sobre", "para", "por", "con", "resume", "resumir",
    "explica", "explicar", "revisa", "revisar", "lee", "leer", "analiza",
    "analizar", "muestra", "mostrar", "consulta", "consultar",
})
_BUILD_NOUN_AFTER_RE = re.compile(
    r"^(?:failures?|errors?|logs?|outputs?|status(?:es)?|steps?|scripts?|"
    r"systems?|tools?|pipelines?|configs?|configurations?|times?|durations?|"
    r"artifacts?|caches?|dirs?|directories|folders?|targets?|matrix|matrices|"
    r"jobs?|warnings?|issues?|reports?|files?|process(?:es)?|orders?|"
    r"pass(?:es)?|numbers?|versions?|ids?|envs?|environments?|breakages?|"
    r"breaks?|results?|checks?|commands?|flags?|options?|settings?|modes?|"
    r"paths?|roots?|helpers?|rules?|specs?)\b",
    re.IGNORECASE,
)

# Shell/execution asks mutate runtime state even without an edit verb.
_RUN_CMD_RE = re.compile(
    r"(?<![\w./-])(?:execute|start|launch|"
    # Spanish run verbs.
    r"ejecuta|ejecutar|corre|correr|inicia|iniciar|lanza|lanzar)"
    r"(?![\w/-])(?!\.\w)",
    re.IGNORECASE,
)
_RUN_TOKEN_RE = re.compile(r"(?<![\w./-])run(?![\w/-])(?!\.\w)", re.IGNORECASE)
_RUN_TEST_CMD_RE = re.compile(
    r"(?<![\w./-])(?:pytest|npm\s+test|make\s+test)(?![\w/-])(?!\.\w)",
    re.IGNORECASE,
)
_RUN_NOUN_BEFORE = frozenset({
    "the", "a", "an", "this", "that", "my", "our", "your", "its", "each",
    "every", "one", "two", "last", "latest", "previous", "prior", "next",
    "first", "second", "third", "final", "dry", "test", "smoke", "long",
    "short", "failed", "failing", "cancelled", "canceled", "single", "full",
    "initial", "warm", "cold", "concurrent", "parallel", "background",
    "overnight", "scheduled", "summarize", "explain", "describe", "review",
    "inspect", "read", "check", "list", "show", "diagnose", "investigate",
    "analyze", "analyse", "about", "during", "after", "before", "from",
    "for", "of",
    # Spanish noun/inquiry modifiers before `run`.
    "el", "la", "los", "las", "un", "una", "este", "esta", "ese", "esa",
    "de", "del", "en", "sobre", "para", "por", "con", "resume", "resumir",
    "explica", "explicar", "revisa", "revisar", "lee", "leer", "analiza",
    "analizar", "muestra", "mostrar", "consulta", "consultar",
})
_RUN_INQUIRY_BEFORE_RE = re.compile(
    r"(?:where|when|while|before|after|if|whether|how|why|that|which|"
    r"what\s+happens\s+when)\s+(?:we|you|they|it|i|one|pedacito|"
    r"the\s+\w+)\s*$",
    re.IGNORECASE,
)
_RUN_NOUN_AFTER_RE = re.compile(
    r"^(?:logs?|locks?|ids?|histor(?:y|ies)|status(?:es)?|summar(?:y|ies)|"
    r"reports?|outputs?|times?|durations?|counts?|loops?|modes?|configs?|"
    r"configurations?|budgets?|deadlines?|records?|metrics?|results?|files?|"
    r"dirs?|directories|folders?|steps?|states?|events?|queues?|through|"
    r"into|across|against|without|"
    r"on\s+(?:windows|linux|macos|arm64|x86|cpu|gpu|offline|local|mobile))\b",
    re.IGNORECASE,
)
_TEST_CMD_NOUN_BEFORE = frozenset({
    "summarize", "explain", "describe", "review", "inspect", "read", "check",
    "list", "show", "diagnose", "investigate", "analyze", "analyse", "about",
    "for", "of", "from", "in", "why", "on",
    "de", "del", "en", "sobre", "para", "por", "resume", "resumir",
    "explica", "explicar", "revisa", "revisar", "lee", "leer", "analiza",
    "analizar", "muestra", "mostrar",
})
_TEST_CMD_NOUN_AFTER_RE = re.compile(
    r"^(?:failures?|errors?|output|logs?|results?|summar(?:y|ies)|reports?|"
    r"warnings?|configs?|fixtures?|flags?|options?)\b",
    re.IGNORECASE,
)
_START_NOUN_BEFORE = frozenset({"the", "a", "an", "at", "from"})
_START_NOUN_AFTER_RE = re.compile(
    r"^(?:time|line|date|page|menu|screen|position|index)\b",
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
    r"(?<!\w)(?:multi[-\s]?step|multi[-\s]?file|multi[-\s]?stage|"
    r"multi[-\s]?phase|across\s+(?:several|multiple|many)\s+"
    r"(?:files|modules)|(?:several|multiple|many)\s+(?:files|modules)|"
    r"(?:in|by|across)\s+(?:stages|phases)|"
    r"step\s+by\s+step|from\s+scratch|end[-\s]to[-\s]end|"
    r"(?:whole|entire)\s+(?:project|codebase|repo|repository)|"
    # Spanish multi-step / multi-stage / whole-project phrasing.
    r"multietapa|multifase|(?:en|por)\s+(?:etapas|fases)|paso\s+a\s+paso|"
    r"desde\s+cero|(?:varios|m[uú]ltiples)\s+(?:archivos|ficheros|m[oó]dulos)|"
    r"todo\s+el\s+(?:proyecto|c[oó]digo|repositorio))(?![\w-])",
    re.IGNORECASE,
)
_DELEGATION_DIRECTIVE_RE = re.compile(
    r"(?<!\w)(?:(?:have|let|make)\s+.{1,80}?\b(?:orchestrate|delegate)\b|"
    r"(?:^|[.;:!?\n]\s*)(?:please\s+)?(?:orchestrate|delegate)\b|"
    r"haz\s+que\s+.{1,80}?\b(?:orqueste|delegue)\b|"
    r"(?:^|[.;:!?\n]\s*)(?:por\s+favor[,\s]+)?(?:orquesta|orquestar|"
    r"delega|delegar)\b)(?![\w/-])",
    re.IGNORECASE,
)
_DELEGATION_SIGNAL_RE = re.compile(
    r"(?<!\w)(?:orchestrate|orchestrating|delegate|delegating|"
    r"sub[-\s]?agents?|orquesta(?:r|ndo)?|orqueste|delega(?:r|ndo)?|"
    r"delegue|subagentes?)(?![\w-])",
    re.IGNORECASE,
)
_ROADMAP_OUTLINE_RE = re.compile(
    r"(?<!\w)(?:roadmap|outline|proposal|hoja\s+de\s+ruta)(?![\w-])",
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


def _polite_tail(low: str) -> str:
    match = _POLITE_REQUEST_PREFIX_RE.match(low)
    return low[match.end():].strip() if match else ""


def _is_polite_edit_or_run(low: str) -> bool:
    tail = _polite_tail(low)
    if not tail or _BUILD_CAPABILITY_QUESTION_RE.match(tail):
        return False
    return bool(_IMPERATIVE_EDIT_RE.match(tail)
                or _POLITE_RUN_TARGET_RE.match(tail))


def _last_word(text: str) -> str:
    m = re.search(r"([a-z0-9_'-]+)\s*$", text, re.IGNORECASE)
    return m.group(1).lower() if m else ""


def _has_edit_directive(low: str) -> bool:
    if _EDIT_CMD_RE.search(low):
        return True
    if (_CONTEXTUAL_HANDLE_RE.search(low)
            or _CONTEXTUAL_STYLE_RE.search(low)
            or _CONTEXTUAL_SUPPORT_RE.search(low)
            or _DELEGATION_DIRECTIVE_RE.search(low)):
        return True
    for m in _BUILD_TOKEN_RE.finditer(low):
        before = low[:m.start()].rstrip()
        after = low[m.end():].lstrip()
        if _last_word(before) in _BUILD_NOUN_BEFORE:
            continue
        if _BUILD_NOUN_AFTER_RE.match(after):
            continue
        if re.match(r"^(?:this|it|that)\s+(?:on|in|for|under|with|without)\b",
                    after, re.IGNORECASE):
            continue
        return True
    return False


def _has_run_directive(low: str) -> bool:
    for m in _RUN_CMD_RE.finditer(low):
        word = m.group(0).lower()
        if word in ("start", "launch"):
            before = low[:m.start()].rstrip()
            after = low[m.end():].lstrip()
            if (_last_word(before) in _START_NOUN_BEFORE
                    or _START_NOUN_AFTER_RE.match(after)):
                continue
        return True
    for m in _RUN_TOKEN_RE.finditer(low):
        before = low[:m.start()].rstrip()
        after = low[m.end():].lstrip()
        if _last_word(before) in _RUN_NOUN_BEFORE:
            continue
        if _RUN_INQUIRY_BEFORE_RE.search(before):
            continue
        if _RUN_NOUN_AFTER_RE.match(after):
            continue
        return True
    for m in _RUN_TEST_CMD_RE.finditer(low):
        before = low[:m.start()].rstrip()
        after = low[m.end():].lstrip()
        if _last_word(before) in _TEST_CMD_NOUN_BEFORE:
            continue
        if _TEST_CMD_NOUN_AFTER_RE.match(after):
            continue
        return True
    return False


def _dominant_imperative(low: str) -> bool:
    """A concrete leading edit/run command is the prompt's primary directive.

    Incidental interrogatives or scoped negative constraints in later clauses
    ("Fix the bug in auth.py and explain what caused it", "Execute phase 0 ...
    NEVER edit game source code directly") must not downgrade it to read-only
    ``ask`` (U-01). A leading imperative whose own clause is negated ("Update
    nothing; just explain the config") is NOT dominant.
    """
    head = low
    if not (_IMPERATIVE_EDIT_RE.match(low) or _IMPERATIVE_RUN_RE.match(low)):
        tail = _polite_tail(low)
        if not tail or not _is_polite_edit_or_run(low):
            return False
        head = tail
    clause = head[:_leading_clause_end(head)]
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
    if (hyp or _HOW_TO_LEAD_RE.match(window)) and not (
        dominant and hyp and (
            hyp.start() >= clause_end
            or (hyp.start() > 0
                and not low.rstrip().endswith("?")
                and bool(_CONCRETE_FILE_RE.search(low)))
        )
    ):
        return True
    # A prompt that ends in "?" and does not START with an imperative
    # edit/run command or a polite edit/run request — or is a question-form
    # planning request — is a question, never a silent mutation or plan write.
    # On long prompts a trailing "?" alone is not evidence (the leading window
    # decides).
    if not long_prompt and low.rstrip().endswith("?"):
        if _PLAN_RE.search(low):
            return True
        if not (_IMPERATIVE_EDIT_RE.match(low)
                or _IMPERATIVE_RUN_RE.match(low)
                or _is_polite_edit_or_run(low)):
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
                          concrete_edit: bool = False,
                          has_edit: bool | None = None,
                          strong_multi: bool | None = None,
                          has_delegation: bool = False) -> tuple[str, bool]:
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
    * Explicit multi-stage refactor / orchestration-delegation prompts promote
      to ``auto`` (never downgraded to ``ask``/``plan``/``task``).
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
    edit_flag = _has_edit_directive(low) if has_edit is None else has_edit
    multi_flag = (
        (_complex_scaffold(text) or bool(_MULTI_STEP_RE.search(low))
         or has_delegation)
        if strong_multi is None else strong_multi
    )
    if route == "how":
        route, adjusted = "ask", True
    if (route in ("ask", "task", "plan")
            and multi_flag and has_delegation and has_mutation
            and not _ROADMAP_OUTLINE_RE.search(low)):
        route, adjusted = "auto", True
    elif route == "ask" and concrete_edit:
        route, adjusted = "task", True
    if route == "auto" and strictness == "deterministic":
        architecture = multi_flag or (
            edit_flag and len(set(_ARCHITECTURE_RE.findall(low))) >= 2)
        if not (multi_flag or architecture):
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

    text = " ".join(str(prompt or "").split())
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
            prompt=text,
        )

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
    has_edit = _has_edit_directive(guard_low)
    has_run = _has_run_directive(guard_low)
    has_delegation = bool(
        _DELEGATION_DIRECTIVE_RE.search(guard_low)
        or (has_edit and _DELEGATION_SIGNAL_RE.search(guard_low))
    )
    has_mutation = has_edit or has_run
    concrete_edit = bool(
        (has_edit and has_concrete_file)
        or (_dominant_imperative(guard_low) and (has_edit or has_concrete_file))
    )
    strong_multi = (
        _complex_scaffold(text)
        or bool(_MULTI_STEP_RE.search(guard_low))
        or has_delegation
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
            text=text, low=guard_low, concrete_edit=concrete_edit,
            has_edit=has_edit, strong_multi=strong_multi,
            has_delegation=has_delegation)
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
    architecture = strong_multi or (
        has_edit and len(set(_ARCHITECTURE_RE.findall(guard_low))) >= 2)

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
        if strong_multi or (architecture and not single_pass):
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


# ---------------------------------------------------------------------------
# WP-9310: Task profile classification & adaptive execution strategy
# ---------------------------------------------------------------------------

TASK_SCOPES = ("single_file", "multi_file", "repo_wide")
TASK_RISKS = ("low", "medium", "high")
ACCEPTANCE_KINDS = ("tests", "grounding", "edit_only", "clarify")
EXECUTION_STRATEGIES = ("deterministic_first", "two_phase", "interleaved", "clarify")

_MECHANICAL_RE = re.compile(
    r"(?<!\w)(?:rename|renombrar?|simple\s+replace|symbol\s+replace|"
    r"find\s+and\s+replace|format|formatea(?:r)?|reformat|lint|"
    r"ruff|black|isort|prettier|eslint|gofmt|rustfmt|cargo\s+fmt|"
    r"sort\s+imports?|remove\s+unused\s+imports?|unused\s+imports?|"
    r"fix\s+(?:typos?|whitespace|formatting|lint(?:ing)?)|"
    r"add\s+(?:a\s+)?(?:docstring|type\s+hints?)|"
    r"annotate|clean\s+up\s+imports?)(?![\w-])",
    re.IGNORECASE,
)

_NON_MECHANICAL_RE = re.compile(
    r"(?<!\w)(?:architect(?:ure)?|redesign|rework|overhaul|migrate|"
    r"migration|authentication|authorization|security|vulnerability|"
    r"concurrency|race\s+condition|deadlock|algorithm|implement\s+(?:a\s+)?new|"
    r"new\s+feature|from\s+scratch|debug|investigate|root\s+cause)(?![\w-])",
    re.IGNORECASE,
)

_REPO_WIDE_RE = re.compile(
    r"(?<!\w)(?:(?:whole|entire)\s+(?:project|codebase|repo|repository)|"
    r"repo[-\s]?wide|codebase[-\s]?wide|project[-\s]?wide|"
    r"across\s+(?:the\s+)?(?:whole\s+|entire\s+)?(?:codebase|project|repo|repository)|"
    r"across\s+all\s+(?:files|modules)|(?:all|every)\s+(?:python\s+|source\s+)?files|"
    r"from\s+scratch|multi[-\s]?stage|multi[-\s]?phase|"
    r"todo\s+el\s+(?:proyecto|c[oó]digo|repositorio)|"
    r"todos\s+los\s+archivos)(?![\w-])",
    re.IGNORECASE,
)

_MULTI_FILE_RE = re.compile(
    r"(?<!\w)(?:multi[-\s]?file|across\s+(?:several|multiple|many|both)\s+"
    r"(?:files|modules)|(?:several|multiple|many|both)\s+(?:files|modules)|"
    r"all\s+callers|callers\s+and\s+tests|"
    r"(?:varios|m[uú]ltiples|ambos)\s+(?:archivos|ficheros|m[oó]dulos))(?![\w-])",
    re.IGNORECASE,
)

_HIGH_RISK_RE = re.compile(
    r"(?<!\w)(?:security|auth(?:entication|orization)?|permissions?|"
    r"sandbox|credentials?|secrets?|tokens?|passwords?|crypto|encrypt(?:ion)?|"
    r"sql|migration|schema|drop\s+table|rm\s+-rf|concurrency|thread(?:ing)?|"
    r"deadlock|race\s+condition|payment|billing|deploy(?:ment)?|"
    r"production)(?![\w-])",
    re.IGNORECASE,
)

_TEST_ACCEPTANCE_RE = re.compile(
    r"(?<!\w)(?:tests?|pytest|unittest|vitest|jest|cargo\s+test|go\s+test|"
    r"npm\s+test|make\s+test|coverage|regression|verify|verif(?:y|ication)|"
    r"spec|bug|broken|failing|failure|error|exception|traceback|"
    r"pruebas?)(?![\w-])",
    re.IGNORECASE,
)

_CONCRETE_SYMBOL_RE = re.compile(
    r"(?:`[^`\n]{2,80}`|"
    r"@[A-Za-z0-9_./-]+|"
    r"\b[A-Za-z_][A-Za-z0-9_]*\.[A-Za-z_][A-Za-z0-9_]*\b|"
    r"\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b|"
    r"\b[A-Z][a-z0-9]+(?:[A-Z][a-z0-9]+)+\b|"
    r"\b(?:function|class|method|symbol|def|module|endpoint|route)\s+[A-Za-z_]\w*\b)",
)

_VAGUE_PROMPT_RE = re.compile(
    r"^\s*(?:help|fix(?:\s+it|\s+this|\s+that|\s+the\s+(?:bug|issue|problem|code))?|"
    r"update(?:\s+it|\s+this|\s+that|\s+something)?|"
    r"improve(?:\s+it|\s+this|\s+that|\s+the\s+code)?|"
    r"clean(?:\s+it|\s+this|\s+that)?\s+up|"
    r"refactor(?:\s+it|\s+this|\s+that)?|"
    r"make\s+(?:it|this)\s+(?:work|better|faster)|"
    r"check(?:\s+it|\s+this)?|broken|why\??|what'?s\s+wrong\??|"
    r"arregla(?:lo|r)?|mejora(?:lo|r)?|ayuda)\s*[.!?]*\s*$",
    re.IGNORECASE,
)

_DOC_STYLE_EXTS = frozenset({".md", ".txt", ".rst", ".css", ".json", ".toml", ".yaml", ".yml"})


@dataclass(frozen=True)
class TaskProfile:
    """Deterministic task & acceptance profile (WP-9310)."""

    scope: str
    risk: str
    mechanical: bool
    ambiguous: bool
    acceptance_kind: str
    target_paths: tuple[str, ...] = ()
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "scope": self.scope,
            "risk": self.risk,
            "mechanical": self.mechanical,
            "ambiguous": self.ambiguous,
            "acceptance_kind": self.acceptance_kind,
            "target_paths": list(self.target_paths),
            "reason": self.reason,
        }


@dataclass(frozen=True)
class StrategyDecision:
    """Resolved execution strategy and telemetry reason (WP-9310)."""

    strategy: str
    execution_mode: str
    reason: str
    strategy_reason: str
    model: str = ""
    allow_hosted: bool = False
    local_only: bool = False
    budget_constrained: bool = False
    explicit_override: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "strategy": self.strategy,
            "execution_mode": self.execution_mode,
            "reason": self.reason,
            "strategy_reason": self.strategy_reason,
            "model": self.model,
            "allow_hosted": self.allow_hosted,
            "local_only": self.local_only,
            "budget_constrained": self.budget_constrained,
            "explicit_override": self.explicit_override,
        }


def _collect_target_paths(prompt: str, paths: Iterable[str] | None) -> tuple[str, ...]:
    seen_lower: set[str] = set()
    ordered: list[str] = []

    def _add(raw: str) -> None:
        item = str(raw or "").strip().strip("`'\"").lstrip("@")
        if not item:
            return
        norm = item.replace("\\", "/").lstrip("./")
        key = norm.lower()
        if key and key not in seen_lower:
            seen_lower.add(key)
            ordered.append(norm)

    for p in (paths or ()):
        _add(p)
    for p in _mentions_files(prompt):
        _add(p)
    for m in _CONCRETE_FILE_RE.finditer(prompt.lower()):
        _add(m.group(0))
    return tuple(ordered)


def classify_task_profile(
    prompt: str,
    paths: Iterable[str] | None = None,
    cfg=None,
) -> TaskProfile:
    """Classify task scope, risk, mechanical nature, ambiguity, and acceptance bar.

    Purely deterministic, zero LLM calls, offline-only.
    """
    text = " ".join(str(prompt or "").split())
    low = text.lower()
    guard_low = " ".join(_sanitize_for_guards(str(prompt or "")).split()).lower()
    targets = _collect_target_paths(text, paths)

    if not text:
        return TaskProfile(
            scope="single_file",
            risk="low",
            mechanical=False,
            ambiguous=True,
            acceptance_kind="clarify",
            target_paths=targets,
            reason="empty prompt",
        )

    is_ro_question = _question_only(guard_low) or (
        bool(_NEGATED_RE.search(_guard_window(guard_low)))
        and not _scoped_create_intent(low)
        and not _dominant_imperative(guard_low)
    )
    has_edit = _has_edit_directive(guard_low)
    has_run = _has_run_directive(guard_low)
    has_mutation = (has_edit or has_run) and not is_ro_question

    has_symbol = bool(_CONCRETE_SYMBOL_RE.search(text))
    has_tool_or_test = bool(_TEST_ACCEPTANCE_RE.search(low) and (
        "pytest" in low or "unittest" in low or "vitest" in low or "jest" in low
        or "cargo test" in low or "go test" in low or "npm test" in low
        or "make test" in low or bool(_RUN_TEST_CMD_RE.search(low))
    ))
    has_mech_marker = bool(_MECHANICAL_RE.search(low))
    has_repo_phrase = bool(_REPO_WIDE_RE.search(low))
    has_arch_domain = bool(_ARCHITECTURE_RE.search(guard_low))

    has_concrete_target = bool(
        targets
        or has_symbol
        or has_tool_or_test
        or (has_arch_domain and not _VAGUE_PROMPT_RE.match(low))
        or (has_mech_marker and (has_repo_phrase or "import" in low or "typo" in low or "lint" in low or "format" in low))
    )
    if _VAGUE_PROMPT_RE.match(low) and not targets and not has_symbol:
        ambiguous = True
    elif not has_concrete_target and not (
        is_ro_question and len(text.split()) >= 4
    ):
        ambiguous = True
    else:
        ambiguous = False

    mechanical = bool(
        has_mech_marker
        and not _NON_MECHANICAL_RE.search(low)
        and not is_ro_question
        and not ambiguous
    )

    if (
        has_repo_phrase
        or _complex_scaffold(text)
        or len(targets) >= 4
        or (len(set(_ARCHITECTURE_RE.findall(guard_low))) >= 2
            and bool(_MULTI_STEP_RE.search(guard_low)))
    ):
        scope = "repo_wide"
    elif len(targets) >= 2 or bool(_MULTI_FILE_RE.search(low)):
        scope = "multi_file"
    else:
        scope = "single_file"

    docs_only_targets = bool(targets) and all(
        "." in t and ("." + t.rsplit(".", 1)[-1].lower()) in _DOC_STYLE_EXTS
        for t in targets
    )
    high_risk_hit = bool(_HIGH_RISK_RE.search(low))
    if high_risk_hit or (scope == "repo_wide" and not mechanical):
        risk = "high"
    elif (
        not has_mutation
        or (mechanical and scope in ("single_file", "multi_file"))
        or (scope == "single_file" and docs_only_targets and not _TEST_ACCEPTANCE_RE.search(low))
    ):
        risk = "low"
    else:
        risk = "medium"

    if ambiguous:
        acceptance_kind = "clarify"
    elif not has_mutation or _PLAN_RE.search(low):
        acceptance_kind = "grounding"
    elif (
        bool(_TEST_ACCEPTANCE_RE.search(low))
        or bool(getattr(cfg, "verify_tests", False))
        or (not mechanical and risk in ("medium", "high"))
    ):
        acceptance_kind = "tests"
    else:
        acceptance_kind = "edit_only"

    reason = (
        f"scope={scope},risk={risk},mechanical={mechanical},"
        f"ambiguous={ambiguous},acceptance={acceptance_kind}"
    )
    return TaskProfile(
        scope=scope,
        risk=risk,
        mechanical=mechanical,
        ambiguous=ambiguous,
        acceptance_kind=acceptance_kind,
        target_paths=targets,
        reason=reason,
    )


def select_execution_strategy(
    profile: TaskProfile,
    *,
    cfg=None,
    explicit_mode: str | None = None,
    explicit_model: str | None = None,
) -> StrategyDecision:
    """Select an execution strategy for `profile` respecting pins, local-only, and budgets.

    When ``cfg.adaptive_execution`` is False (the v0.9.2 default), returns the
    fixed v0.9.2 strategy with ``reason="adaptive_disabled"``.
    """
    from . import config as config_mod

    if cfg is None:
        cfg = config_mod.Config()

    local_only = bool(getattr(cfg, "local_only", False))
    allow_hosted = bool(getattr(cfg, "auto_route_allow_hosted", False)) and not local_only
    safe_mode = bool(getattr(cfg, "safe_mode", False))
    chosen_model = str(
        explicit_model if explicit_model is not None else (getattr(cfg, "model", "") or "")
    ).strip()

    exp_mode = str(explicit_mode or "").strip().lower()
    cfg_mode = str(getattr(cfg, "execution_mode", "auto") or "auto").strip().lower()
    _pinnable = ("two_phase", "interleaved", "direct", "micro_step",
                 "deep_refactor")
    pinned_exec_mode = (
        exp_mode if exp_mode in _pinnable
        else (cfg_mode if cfg_mode in _pinnable else "")
    )
    explicit_override = bool(pinned_exec_mode or (explicit_model is not None and str(explicit_model).strip()))

    if pinned_exec_mode:
        legacy_mode = pinned_exec_mode
    else:
        try:
            legacy_mode = config_mod.resolve_execution_mode(cfg)
        except Exception:
            legacy_mode = "two_phase"

    try:
        cfg_is_hosted = bool(config_mod.is_hosted(cfg))
    except Exception:
        cfg_is_hosted = False

    if local_only and not pinned_exec_mode and cfg_is_hosted:
        legacy_mode = "two_phase"

    if not bool(getattr(cfg, "adaptive_execution", False)):
        # Invariant 2 parity: the non-adaptive intent router keeps its
        # historical two_phase/interleaved vocabulary. The extended loops are
        # selected by budgets.select_execution_loop at dispatch time.
        if legacy_mode in ("direct", "micro_step", "deep_refactor") \
                and not explicit_override:
            legacy_mode = "interleaved" if cfg_is_hosted else "two_phase"
        return StrategyDecision(
            strategy=legacy_mode,
            execution_mode=legacy_mode,
            reason="adaptive_disabled",
            strategy_reason="adaptive_disabled",
            model=chosen_model,
            allow_hosted=allow_hosted,
            local_only=local_only,
            budget_constrained=False,
            explicit_override=explicit_override,
        )

    max_sec = float(getattr(cfg, "max_task_seconds", 0) or 0)
    max_tok = int(getattr(cfg, "max_task_completion_tokens", 0) or 0)
    max_calls = int(getattr(cfg, "max_total_model_calls", 0) or 0)
    max_total_tok = int(getattr(cfg, "max_total_tokens", 0) or 0)
    max_cost = float(getattr(cfg, "max_cost", 0) or 0)
    budget_constrained = (
        (0 < max_sec <= 120)
        or (0 < max_tok <= 4000)
        or (0 < max_calls <= 6)
        or (0 < max_total_tok <= 8000)
        or (0 < max_cost <= 0.05)
    )

    if pinned_exec_mode:
        strategy = pinned_exec_mode
        execution_mode = pinned_exec_mode
        reason = f"explicit_mode:{pinned_exec_mode}"
        strategy_reason = f"explicit execution_mode={pinned_exec_mode} preserved"
    elif profile.ambiguous or profile.acceptance_kind == "clarify":
        strategy = "clarify"
        execution_mode = legacy_mode
        reason = "ambiguous_target"
        strategy_reason = "underspecified target; clarify before editing"
    elif profile.mechanical and profile.risk == "low" and not safe_mode:
        strategy = "deterministic_first"
        execution_mode = "two_phase"
        reason = "mechanical_low_risk"
        strategy_reason = f"mechanical {profile.scope} low-risk task -> deterministic_first"
    elif safe_mode:
        strategy = "two_phase"
        execution_mode = "two_phase"
        reason = "safe_mode_guard"
        strategy_reason = "safe_mode active -> two_phase"
    elif budget_constrained:
        strategy = "two_phase"
        execution_mode = "two_phase"
        reason = "hard_budget_constraint"
        strategy_reason = "tight hard budget -> bounded two_phase"
    elif local_only and not allow_hosted and cfg_is_hosted:
        strategy = "two_phase"
        execution_mode = "two_phase"
        reason = "local_only_boundary"
        strategy_reason = "local_only boundary enforced -> two_phase"
    elif legacy_mode == "interleaved" and (
        profile.scope in ("multi_file", "repo_wide")
        or profile.risk in ("medium", "high")
        or profile.acceptance_kind == "tests"
    ):
        strategy = "interleaved"
        execution_mode = "interleaved"
        reason = f"{profile.scope}_{profile.risk}_interleaved"
        strategy_reason = (
            f"{profile.scope} {profile.risk}-risk ({profile.acceptance_kind}) -> interleaved"
        )
    else:
        strategy = "two_phase"
        execution_mode = "two_phase"
        reason = f"{profile.scope}_{profile.risk}_two_phase"
        strategy_reason = (
            f"{profile.scope} {profile.risk}-risk ({profile.acceptance_kind}) -> two_phase"
        )

    return StrategyDecision(
        strategy=strategy,
        execution_mode=execution_mode,
        reason=reason,
        strategy_reason=strategy_reason[:200],
        model=chosen_model,
        allow_hosted=allow_hosted,
        local_only=local_only,
        budget_constrained=budget_constrained,
        explicit_override=explicit_override,
    )


__all__ = [
    "ACCEPTANCE_KINDS",
    "EXECUTION_STRATEGIES",
    "IntentRouteDecision",
    "RESOLVED_ROUTES",
    "StrategyDecision",
    "TASK_RISKS",
    "TASK_SCOPES",
    "TaskProfile",
    "UNIFIED_MODES",
    "classify_task_profile",
    "normalize_mode",
    "route_intent",
    "select_execution_strategy",
]
