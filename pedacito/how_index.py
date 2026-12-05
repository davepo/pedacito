"""Structured reference index behind `pedacito how` and the GUI How tab.

The index has three deterministic sources of truth:

* every CLI subcommand, its flags and copy-pasteable examples;
* a GUI navigation map (exact labels and paths through the page);
* every `Config` setting, its default, help text, GUI location and TOML form.

`search()` ranks those items against a question and `render_answer()` formats
the same items without a model, so help always works offline.  A reachable
model server may optionally rewrite the retrieved facts into a shorter answer
(see `how.answer_structured`), but it never supplies missing facts.
"""

from __future__ import annotations

import re
import unicodedata
from functools import lru_cache

from . import i18n
from .config import Config

# ------------------------------------------------------------------ tokenising

_WORD_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.\-/]*")

_STOP = {
    "a", "an", "and", "are", "as", "at", "be", "by", "can", "could", "do",
    "does", "for", "from", "get", "how", "i", "if", "in", "is", "it", "me",
    "my", "of", "on", "or", "should", "so", "that", "the", "this", "to",
    "use", "using", "what", "when", "where", "which", "who", "why", "will",
    "with", "would", "you", "your", "please", "want", "need", "there",
    "option", "options", "preference", "preferences", "set", "up",
}

# Spanish question filler (accent-folded), so Spanish questions rank offline.
_ES_STOP = {
    "como", "cual", "cuales", "que", "quien", "donde", "cuando", "por",
    "para", "con", "sin", "el", "la", "los", "las", "un", "una", "unos",
    "unas", "de", "del", "al", "en", "es", "se", "mi", "mis", "tu", "tus",
    "su", "puedo", "puedes", "quiero", "necesito", "hacer", "hay", "y", "o",
    "lo", "le", "me", "te", "cambio", "cambiar", "uso", "usar", "esta",
    "este", "eso", "muy", "mas", "ya", "no", "si",
}

_ES_SYNONYMS = {
    "idioma": ("language", "lang", "es", "spanish", "espanol"),
    "lenguaje": ("language", "lang"),
    "espanol": ("language", "lang", "es", "spanish"),
    "configurar": ("configure", "setup", "config", "settings"),
    "configuracion": ("configuration", "config", "settings", "toml"),
    "modelo": ("model", "models", "profile", "server"),
    "modelos": ("model", "models", "profile", "server"),
    "deshacer": ("undo", "restore", "backup", "snapshot"),
    "revertir": ("revert", "restore", "backup", "snapshot"),
    "tema": ("theme", "appearance", "gui"),
    "habilidad": ("skill", "skills"),
    "habilidades": ("skill", "skills"),
    "instalar": ("install", "pip", "setup"),
    "instalacion": ("install", "pip", "setup"),
    "paquete": ("bundle", "package", "packages", "pkg", "offline", "air-gapped"),
    "sinconexion": ("offline", "bundle", "air-gapped"),
    "comando": ("command", "commands", "cli", "usage"),
    "comandos": ("command", "commands", "cli", "usage"),
    "error": ("fail", "failure", "troubleshoot"),
    "ayuda": ("help", "how"),
    "herramienta": ("tool", "tools"),
    "herramientas": ("tool", "tools"),
    "indice": ("index", "indexing"),
    "ignorar": ("ignore", "exclude", "pedacitoignore"),
    "archivo": ("file", "files"),
    "archivos": ("file", "files"),
    "cambios": ("changes", "apply", "review"),
    "seguridad": ("security", "sandbox", "permissions"),
    "memoria": ("memory", "vram", "gpu", "context"),
    "lento": ("slow", "performance", "context"),
    "politica": ("policy", "permission", "permissions", "permission_mode",
                 "approval_policy", "sandbox", "security"),
    "politicas": ("policy", "permission", "permissions", "policy_file"),
    "permisos": ("permission", "permissions", "permission_mode"),
    "permiso": ("permission", "permissions", "permission_mode"),
    "aprobacion": ("approval", "approve", "approval_policy"),
    "doctor": ("environment", "environment resolver", "diagnose", "probe"),
    "entorno": ("environment", "doctor", "interpreter", "virtualenv", "venv"),
    "paquetes": ("package", "packages", "pkg"),
    "inicial": ("starter", "bundle", "bundled"),
    "iniciales": ("starter", "bundle", "bundled"),
    "instruccion": ("instruction", "instructions", "rules", "agents.md"),
    "instrucciones": ("instruction", "instructions", "rules", "agents.md"),
    "anidado": ("nested", "scoped"),
    "anidada": ("nested", "scoped"),
    "anidados": ("nested", "scoped"),
    "anidadas": ("nested", "scoped"),
    "ruta": ("path", "paths"),
}


def _fold(text: str) -> str:
    """Strip accents so "cómo" and "como" match (English text is unchanged)."""
    return "".join(c for c in unicodedata.normalize("NFKD", text)
                   if not unicodedata.combining(c))


_SYNONYMS = {
    "setup": ("configure", "configuration", "init", "install", "config"),
    "configure": ("setup", "config", "configuration", "toml", "settings"),
    "config": ("configuration", "configure", "settings", "toml", "init"),
    "configuration": ("config", "settings", "toml"),
    "install": ("pip", "setup", "install"),
    "bundle": ("offline", "air-gapped", "manifest", "verify", "wheels"),
    "offline": ("bundle", "air-gapped", "no network", "check_for_updates",
                "auto_refresh_model_catalog"),
    "command": ("cli", "terminal", "usage"),
    "cli": ("command", "terminal", "shell", "pedacito"),
    "run": ("command", "execute", "start", "usage"),
    "undo": ("restore", "backup", "revert", "rollback", "snapshot"),
    "recover": ("recovery", "interrupted", "crash", "journal", "rollback",
                "resume", "cleanup"),
    "revert": ("restore", "backup", "undo", "rollback"),
    "restore": ("undo", "backup", "revert", "snapshot"),
    "edit": ("apply", "review", "changes", "write"),
    "start": ("new", "scaffold", "create", "gui"),
    "create": ("new", "scaffold", "generate"),
    "error": ("fail", "failure", "troubleshoot", "wrong", "limits"),
    "broke": ("error", "fail", "troubleshoot", "wrong"),
    "slow": ("cost", "tokens", "time", "context", "performance"),
    "memory": ("vram", "gpu", "context"),
    "api": ("key", "hosted", "deepseek", "openai", "token"),
    "key": ("api", "secret", "token", "hosted"),
    "model": ("profile", "models", "server", "llm"),
    "models": ("model", "profile", "profiles", "llm"),
    "profile": ("model", "models", "default"),
    "index": ("indexing", "map", "summaries", "chunks"),
    "ignore": ("exclude", "excluded", "pedacitoignore"),
    "exclude": ("ignore", "pedacitoignore"),
    "thinking": ("reasoning", "think", "disable_thinking", "no_think"),
    "doctor": ("environment", "diagnose", "check", "probe", "config"),
    "environment": ("venv", "virtualenv", "interpreter", "python", "doctor",
                    "package manager", "cargo", "go"),
    "reasoning": ("thinking", "think", "disable_thinking"),
    "think": ("thinking", "reasoning", "disable_thinking"),
    "disable": ("off", "toggle", "turn"),
    "off": ("disable", "toggle", "turn"),
    "switch": ("change", "choose", "select", "active"),
    "change": ("switch",),
    "import": ("scan", "discover", "add", "models"),
    "scan": ("discover", "import", "models"),
    "discover": ("scan", "import", "find"),
    "reset": ("baseline", "defaults", "wipe", "restore", "clear"),
    "baseline": ("reset", "defaults"),
    "defaults": ("default", "reset", "baseline"),
    "setting": ("config", "configuration", "option", "preference"),
    "settings": ("config", "configuration", "options", "preferences"),
    "reference": ("file", "files", "attach", "mention"),
    "chat": ("ask", "question", "conversation", "thread"),
    "ask": ("question", "explain", "chat"),
    "tool": ("tools", "shell", "command", "permission"),
    "backup": ("restore", "undo", "snapshot"),
    "small": ("tiny", "weak", "local", "budget"),
    "tiny": ("small", "weak", "local"),
    "cheat": ("cheatsheet", "comparison", "reference"),
}

_PHRASE_HINTS = {
    "turn off thinking": ("disable_thinking", "thinking"),
    "turn thinking off": ("disable_thinking", "thinking"),
    "disable thinking": ("disable_thinking", "thinking"),
    "disable reasoning": ("disable_thinking", "reasoning"),
    "switch model": ("profile", "switch"),
    "switch models": ("profile", "switch"),
    "change model": ("profile", "switch"),
    "import model": ("models scan", "import"),
    "import models": ("models scan", "import"),
    "reset settings": ("reset", "baseline"),
    "reset config": ("reset", "baseline"),
    "reset my config": ("reset", "baseline"),
    "reset to baseline": ("reset", "baseline"),
    "undo run": ("restore", "backup"),
    "undo auto": ("restore", "backup"),
    "reference file": ("@", "files"),
    "reference a file": ("@", "files"),
    "mention file": ("@", "files"),
    "small model": ("small", "budget"),
    "small models": ("small", "budget"),
    "permission mode": ("permission_mode", "permission"),
    "permission modes": ("permission_mode", "permission"),
    "approval policy": ("approval_policy", "approval"),
    "policy file": ("policy_file", "policy"),
}


def _terms(question: str) -> dict[str, float]:
    """Weighted lowercase terms, with light synonym expansion."""
    raw: list[str] = []
    for word in _WORD_RE.findall(_fold(question.lower())):
        word = word.strip(".-/")
        if len(word) >= 2 and word not in _STOP and word not in _ES_STOP:
            raw.append(word)
    weights: dict[str, float] = {}
    for word in raw:
        weights[word] = 1.6 if ("_" in word or "-" in word) else 1.0
    for word in raw:
        for part in re.split(r"[_\-./]", word):
            if len(part) >= 3 and part not in _STOP:
                weights.setdefault(part, 0.35)
        if word.endswith("es") and len(word) > 4:
            weights.setdefault(word[:-2], 0.6)
        if word.endswith("s") and len(word) > 4:
            weights.setdefault(word[:-1], 0.5)
    for term in list(weights):
        for synonym in _SYNONYMS.get(term, ()) + _ES_SYNONYMS.get(term, ()):
            weights.setdefault(synonym, 0.55)
    return weights


def _norm(text: str) -> str:
    return " ".join(_WORD_RE.findall(str(text or "").lower()))


def _word_set(text: str) -> set[str]:
    """Exact tokens plus the pieces of identifiers (vram_gb -> vram, gb)."""
    words = set(_norm(text).split())
    parts: set[str] = set()
    for word in words:
        parts.update(re.split(r"[_\-./]", word))
    return words | {p for p in parts if p}


# --------------------------------------------------------------- CLI reference

COMMON_FLAGS = [
    {"flag": "PATH...", "help": "files or directories to index"},
    {"flag": "--exclude PATTERN",
     "help": "gitignore-style pattern to skip; repeatable"},
    {"flag": "--include PATTERN",
     "help": "re-include something an ignore rule excluded; repeatable"},
    {"flag": "--ext .EXT",
     "help": "extra extension to index as a reference file"},
    {"flag": "--no-refs",
     "help": "Python only; skip .md/.csv/.json/.toml and friends"},
    {"flag": "--no-gitignore",
     "help": "do not read .gitignore (.pedacitoignore is still read)"},
    {"flag": "--url URL",
     "help": "server base URL, e.g. http://localhost:1234/v1"},
    {"flag": "--model ID", "help": "model id/name as the server reports it"},
    {"flag": "--root DIR", "help": "project root (default: inferred)"},
    {"flag": "--image PATH",
     "help": "attach a PNG/JPEG/WebP/GIF image to the task; repeatable "
             "(max 4, 10 MB each)"},
    {"flag": "--config FILE", "help": "use this config file as well"},
    {"flag": "--lang {en,es}",
     "help": "interface language for this run (also PEDACITO_LANG)"},
    {"flag": "--profile NAME", "help": "apply a [profiles.NAME] block"},
    {"flag": "--steps N",
     "help": "hard lookup limit for gather; 0 = no limit (the default)"},
    {"flag": "--max-tokens-budget N",
     "help": "stop before the next call at N prompt+completion tokens"},
    {"flag": "--role ROLE=PROFILE",
     "help": "route one job to another profile; repeatable"},
    {"flag": "--auto-delegate",
     "help": "delegate each task to the specialist profile whose specialties "
             "tags match it best (task boundaries only)"},
    {"flag": "--no-auto-delegate",
     "help": "keep every task on the active profile, even when "
             "auto_route_specialties is on in the config"},
    {"flag": "--auto-route",
     "help": "compatibility alias for --auto-delegate (specialist "
             "delegation)"},
    {"flag": "--no-auto-route",
     "help": "compatibility alias for --no-auto-delegate"},
    {"flag": "--persona NAME",
     "help": "apply a declarative agent persona (planner, builder, reviewer, "
             "tester, documenter, or .pedacito/agents/NAME.md); ask/chat only, "
             "and it can only narrow permissions, tools and budgets"},
    {"flag": "--creative",
     "help": "creative/design (Builder) mode for every task: the designer "
             "persona, warmer answer sampling, an >=8192 token reply budget "
             "and whole-file HTML/CSS rewrites (design tasks are "
             "auto-detected even without it)"},
    {"flag": "--record",
     "help": "save model responses to .pedacito/replay/<stamp>.jsonl"},
    {"flag": "--replay FILE",
     "help": "run against a recording instead of a model server"},
    {"flag": "--strict-replay",
     "help": "with --replay: exit 1 when prompts differ from the recording"},
    {"flag": "--strict",
     "help": "exit 1 when a failed edit block or impacted test remains"},
    {"flag": "--jsonl",
     "help": "one JSON event per line on stdout; human text on stderr"},
    {"flag": "--max-cost USD",
     "help": "stop before the next call at this estimated spend"},
    {"flag": "--safe-mode",
     "help": "read-only run: plan permissions; no shell, writes, MCP, web, "
             "hooks, skills or project instructions (config and environment "
             "cannot weaken it)"},
    {"flag": "--effort LEVEL",
     "help": "reasoning effort: default, off, minimal, low, medium, high or "
             "max; capped by max_effort_level. Inline model:effort works too"},
    {"flag": "--sandbox-mode MODE",
     "help": "OS sandbox strength for this run: read-only, workspace-write, "
             "danger-full-access or off (independent of approval_policy)"},
]

CLI_COMMANDS = [
    {
        "name": "pkg",
        "usage": "pdc pkg install|uninstall|list|audit|reload|search|registry|eval ...",
        "summary": "Install and audit local/Git packages or bundled starter "
                   "packs, inspect the package lockfile, or refresh the inert "
                   "package inventory. list and reload inspect BOTH the user "
                   "store and the current project's .pedacito/packages/ unless "
                   "--scope narrows them; each row carries its scope. search "
                   "and registry manage static registry.json indexes (local, "
                   "git+ or https); install <name> tries starter packs, then "
                   "registries, then a path or Git source. Registry packages "
                   "must match their listed sha256 and pass the capability audit. "
                   "eval (also `pdc package eval`) measures a package's prompt "
                   "cost and trigger behaviour: offline by default, or --live "
                   "against the model for selected --tasks.",
        "keywords": ["package", "plugin", "custom command", "install package",
                     "package trust", "reload", "starter pack",
                     "bundled starter pack", "pedacito-python",
                     "pedacito-web", "pedacito-git",
                     "pedacito-small-model-pack", "registry", "package registry",
                     "search packages", "registry.json", "package eval",
                     "prompt cost", "package benchmark"],
        "examples": [
            "pdc pkg install pedacito-python --scope project",
            "pdc pkg install ./my-package --scope project",
            "pdc pkg registry add ./registry/registry.json",
            "pdc pkg search python --tag python --json",
            "pdc pkg install pedacito-python --registry ./registry/registry.json",
            "pdc pkg registry sync",
            "pdc pkg list",
            "pdc pkg list --scope project --json",
            "pdc pkg audit my-package",
            "pdc pkg reload",
            "pdc pkg eval my-package --json",
            "pdc package eval ./my-package --live --tasks task-1 task-2",
        ],
        "flags": [
            {"flag": "--scope user|project",
             "help": "list only that store; omitted means user AND current "
                     "project for list/reload, user for install/uninstall"},
            {"flag": "--registry URL",
             "help": "search or install from this one registry index"},
            {"flag": "--allow-untrusted",
             "help": "confirm installing a package with high-risk capabilities"},
            {"flag": "--tag TAG / --capability NAME",
             "help": "narrow pkg search to one tag or declared capability"},
            {"flag": "--dry-run", "help": "validate without installing"},
            {"flag": "--json", "help": "print machine-readable package data"},
            {"flag": "--offline / --live",
             "help": "eval: deterministic local audit (default) or run the "
                     "selected --tasks against the model"},
            {"flag": "--tasks ID ...",
             "help": "eval: task ids to run with --live"},
        ],
        "common": False,
    },
    {
        "name": "package",
        "usage": "pdc package install|uninstall|list|audit|reload|search|registry|eval ...",
        "summary": "Alias of `pdc pkg`, with the same actions. `package eval` "
                   "measures a package's prompt cost and trigger behaviour: "
                   "offline by default with zero model calls, or --live for only "
                   "the --tasks you name. See the pkg card for every flag.",
        "keywords": ["package", "package eval", "pdc package", "prompt cost",
                     "package benchmark", "trigger behaviour", "package alias"],
        "examples": [
            "pdc package eval ./my-package",
            "pdc package eval pedacito-python --json",
            "pdc package eval ./my-package --live --tasks task-1 task-2",
        ],
        "flags": [
            {"flag": "--offline / --live",
             "help": "deterministic local audit (default) or run the selected "
                     "--tasks against the model"},
            {"flag": "--tasks ID ...", "help": "task ids to run with --live"},
            {"flag": "--json", "help": "print the report as JSON"},
        ],
        "common": False,
    },
    {
        "name": "create-skill",
        "usage": "pdc create-skill NAME [--kind skill|command|hook|codemod] "
                 "[--scope project|user] [--prompt TEXT | --from-chat] "
                 "[--dry-run] [--json]",
        "summary": "Creator Mode: write a validated skill, command, hook or "
                   "codemod package from a description. The package is written "
                   "inside .pedacito/packages/NAME (or the user package store "
                   "with --scope user), then audited and offline-evaluated. "
                   "Prompt-only skills and commands reload when the verdict is "
                   "clean. Generated code is never imported or run. The same flow "
                   "is /create-skill in the TUI.",
        "keywords": ["create skill", "create-skill", "creator mode", "new skill",
                     "custom command", "codemod", "hook", "generate package",
                     "skill creator"],
        "examples": [
            'pdc create-skill review-helper --prompt "Review diffs for missing tests"',
            'pdc create-skill rename-helper --kind codemod --prompt "rename foo to bar" --dry-run',
            'pdc create-skill notes --scope user --from-chat --json',
        ],
        "flags": [
            {"flag": "NAME", "help": "artifact name (validated; no reserved "
                                     "device names or trailing dots)"},
            {"flag": "--kind skill|command|hook|codemod",
             "help": "artifact kind (default skill); hooks and codemods stay "
                     "untrusted until pedacito trust"},
            {"flag": "--scope project|user",
             "help": "write under the project (default) or the user store"},
            {"flag": "--prompt TEXT",
             "help": "description or body source for the artifact"},
            {"flag": "--from-chat",
             "help": "read the description from --prompt or piped stdin"},
            {"flag": "--dry-run", "help": "validate and preview without writing"},
            {"flag": "--json", "help": "print the result as JSON"},
        ],
        "notes": [
            "Writes only inside a validated .pedacito/ or user package path; "
            "every artifact passes the package audit before /reload",
            "A hook or codemod sets requires_trust = true: it never runs until "
            "pedacito trust",
        ],
        "common": False,
    },
    {
        "name": "audit",
        "usage": "pdc audit [PROJECT] [--offline] [--fix ID ...] "
                 "[--severity critical|high|medium|low] [--max-cost USD] "
                 "[--max-minutes M] [--json]",
        "summary": "Security-review DAG: scan a repository, then optionally fix "
                   "selected findings. The read-only pre-scan runs first; "
                   "--offline stops there with zero model calls. Fixes apply only "
                   "to the finding ids you pass to --fix, and only inside an "
                   "isolated git worktree. Your branch is never edited.",
        "keywords": ["audit", "security audit", "security review", "scan",
                     "vulnerability", "findings", "pdc audit", "remediation",
                     "worktree patch"],
        "examples": [
            "pdc audit .",
            "pdc audit . --offline",
            "pdc audit . --severity high --json",
            "pdc audit . --max-cost 0.50 --max-minutes 10",
        ],
        "flags": [
            {"flag": "PROJECT", "help": "repository to audit (default: current "
                                       "directory)"},
            {"flag": "--offline", "help": "deterministic pre-scan only; zero "
                                          "model calls"},
            {"flag": "--fix ID ...",
             "help": "apply fixes for these finding ids in an isolated worktree"},
            {"flag": "--severity LEVEL",
             "help": "report only findings at or above this severity"},
            {"flag": "--max-cost USD", "help": "cost ceiling for the agent DAG "
                                              "(default 1.0)"},
            {"flag": "--max-minutes M", "help": "wall-clock ceiling (default 15)"},
            {"flag": "--json", "help": "print the report or patch result as JSON"},
        ],
        "notes": [
            "The DAG comes from the pedacito-security-audit starter pack; the "
            "unattended run passes the D14 sandbox gate",
            "Every error, evidence string and diff is redacted before it is shown",
            "Apply a fix only after reviewing the worktree diff; merge it yourself",
        ],
        "common": False,
    },
    {
        "name": "index",
        "usage": "pedacito index PROJECT [--no-summaries | --resummarise]",
        "summary": "Build or refresh the project index (map + summaries) that "
                   "ask, explain and auto use.",
        "keywords": ["build index", "refresh index", "map", "summaries"],
        "examples": [
            "pedacito index .",
            "pedacito index . --no-summaries",
            "pedacito index . --resummarise",
        ],
        "flags": [
            {"flag": "--no-summaries",
             "help": "static index only; instant, no model calls"},
            {"flag": "--resummarise, --resummarize",
             "help": "discard cached summaries and regenerate them"},
        ],
        "common": True,
    },
    {
        "name": "ask",
        "usage": 'pedacito ask PROJECT -t "TASK" [--apply | --review]',
        "summary": "Run one coding task end to end. Without --apply it is a "
                   "dry run that prints the proposed edits.",
        "keywords": ["task", "edit", "apply", "write", "review", "dry run"],
        "examples": [
            'pedacito ask . -t "add retries to the sync client"',
            'pedacito ask . -t "add retries" --apply',
            'pedacito ask . -t "add retries" --review',
            'pedacito ask . -t "refactor pricing and billing" --plan --review-plan',
            'pedacito ask . -t "finish the previous task" --continue',
            'pedacito ask . -t "fix the parser tests" --apply --json --verify-cmd "pytest -q"',
        ],
        "flags": [
            {"flag": "-t, --task TEXT", "help": "the task (required)"},
            {"flag": "--apply", "help": "write edits to disk (backup first)"},
            {"flag": "--review",
             "help": "open the side-by-side review page before writing"},
            {"flag": "--no-review",
             "help": "never open the reviewer, even if config enables it"},
            {"flag": "--json",
             "help": "one JSON summary object on stdout at run end (human "
                     "output to stderr); turns = model calls; implies "
                     "--no-review"},
            {"flag": "--verify-cmd COMMAND",
             "help": "run this verification command once after an applied "
                     "task; overrides auto_verify for this run only (never "
                     "written to config)"},
            {"flag": "--reindex", "help": "force a fresh index first"},
            {"flag": "--refine",
             "help": "expand a one-line idea into a repo-aware spec first"},
            {"flag": "--continue",
             "help": "resume the newest ask checkpoint as context"},
            {"flag": "--plan",
             "help": "split a multi-part task into fresh-context steps"},
            {"flag": "--no-plan", "help": "never auto-plan this task"},
            {"flag": "--review-plan",
             "help": "show the plan and ask before running it"},
            {"flag": "--execution-mode MODE",
             "help": "task engine for this run: two_phase, interleaved or "
                     "auto (overrides execution_mode in the config)"},
        ],
        "common": True,
    },
    {
        "name": "explain",
        "usage": 'pedacito explain PROJECT -q "QUESTION"',
        "summary": "Answer questions about an already-indexed project in prose. "
                   "Read-only: no edits.",
        "keywords": ["question", "read only", "ask about code", "understand"],
        "examples": [
            'pedacito explain . -q "how does the retry backoff work?"',
            'pedacito explain .',
        ],
        "flags": [
            {"flag": "-q, --question TEXT",
             "help": "your question; omit for an interactive prompt"},
        ],
        "common": True,
    },
    {
        "name": "auto",
        "usage": 'pedacito auto PROJECT -t "GOAL" [--apply] [--verify CMD] '
                 '[--force-auto]',
        "summary": "Turn a goal into a checklist, then implement each task in "
                   "a fresh context. Without --apply it only writes/prints the "
                   "plan.",
        "keywords": ["autonomous", "plan", "checklist", "goal", "loop",
                     "task mode", "single pass", "suitability"],
        "examples": [
            'pedacito auto . -t "add CSV export with tests"',
            'pedacito auto . -t "add CSV export" --apply --verify "pytest -q"',
            "pedacito auto . --plan PLAN.md --apply --max-tasks 5",
            'pedacito auto . -t "risky refactor" --apply --worktree risky',
            'pedacito auto . -t "restyle the buttons in index.html" --force-auto',
        ],
        "flags": [
            {"flag": "-t, --task TEXT", "help": "one-line goal"},
            {"flag": "--spec FILE", "help": "larger spec document"},
            {"flag": "--plan FILE",
             "help": "use this checklist (default: PLAN.md)"},
            {"flag": "--apply", "help": "implement the tasks and write edits"},
            {"flag": "--verify CMD",
             "help": "run this command after every task; failures repair"},
            {"flag": "--repair N",
             "help": "fix rounds per failing verification"},
            {"flag": "--diagnostics",
             "help": "run the detected linter/typechecker after each task"},
            {"flag": "--worktree NAME",
             "help": "run in an isolated git worktree"},
            {"flag": "--max-tasks N", "help": "stop after N tasks"},
            {"flag": "--max-minutes N", "help": "stop after N minutes"},
            {"flag": "--keep-going",
             "help": "continue past failed tasks instead of stopping"},
            {"flag": "--auto-install",
             "help": "pip-install a missing Python package and retry"},
            {"flag": "--force",
             "help": "regenerate the plan, discarding the existing one"},
            {"flag": "--refine",
             "help": "expand a one-line idea into a repo-aware spec first"},
            {"flag": "--force-auto",
             "help": "skip the Task-vs-Auto suitability nudge and run the "
                     "multi-step loop even for single-pass edits"},
            {"flag": "-y, --yes",
             "help": "assume yes: skip interactive confirmations, including "
                     "the Task-vs-Auto nudge"},
        ],
        "notes": [
            "Task-vs-Auto suitability: a prompt that targets 1-2 existing "
            "files, uses localized edit verbs (fix, restyle, rename, ...), "
            "or tweaks content/styling in a tiny project (<=5 source files) "
            "is flagged as single-pass Task work. On a TTY, auto asks "
            "'Run as a single-pass Task instead? [Y/n]' and Enter/y runs it "
            "as one ask pass; a non-TTY stdin only logs a note and keeps "
            "Auto. --force-auto (or --yes) bypasses the check; prompts that "
            "say 'multi-step plan', 'create a plan', 'from scratch', or "
            "name >=4 new files/modules always keep Auto.",
        ],
        "common": True,
    },
    {
        "name": "goal",
        "usage": 'pedacito goal [PROJECT] -c "CONDITION" [--verify CMD] '
                 '[--max-iterations N] [--max-cost USD] [--max-minutes M] '
                 '[--no-verifier] [--json]',
        "summary": "Continuous /goal loop: iterate until the condition holds "
                   "(goal_max_iterations defaults to 10 and goal_max_minutes "
                   "to 30.0); each iteration is snapshotted, run as a task, gated by "
                   "deterministic checks (the explicit --verify command, "
                   "impacted tests, diagnostics), then optionally confirmed by "
                   "a fast scout/verifier. Bounded by iterations, cost and "
                   "minutes; a stall cap stops repeated identical failures.",
        "keywords": ["goal loop", "until condition", "continuous", "verify",
                     "loop", "iterate", "scout verifier", "converge"],
        "examples": [
            'pedacito goal . -c "all auth tests pass and ruff is clean"',
            'pedacito goal . -c "make the build green" --verify "pytest -q"',
            'pedacito goal . -c "all tests pass" --max-iterations 5 '
            '--max-minutes 10 --json',
        ],
        "flags": [
            {"flag": "-c, --condition TEXT", "help": "the condition (required)"},
            {"flag": "--verify CMD",
             "help": "deterministic command after each iteration; failures "
                     "feed repair"},
            {"flag": "--max-iterations N", "help": "stop after N iterations"},
            {"flag": "--max-cost USD", "help": "stop at this estimated spend"},
            {"flag": "--max-minutes M", "help": "wall-clock minute cap"},
            {"flag": "--no-verifier",
             "help": "skip the optional fast scout/verifier check"},
            {"flag": "--json", "help": "one JSON summary object at loop end"},
        ],
        "common": True,
    },
    {
        "name": "plan",
        "usage": "pedacito plan --check [PLAN] [PROJECT] [--impact] [--json] "
                 "| pedacito plan --init [PROJECT] [--force]",
        "summary": "Validate a checklist against the index before Auto or "
                   "Complex execution: contain every named path, resolve "
                   "explicit symbols, check dependency order and preview the "
                   "callers and tests. Warnings never block; definite errors "
                   "exit 1 and an invalid plan exits 2. --init writes a "
                   "starter PLAN.md checklist (never overwriting without "
                   "--force), and a missing plan hints at it.",
        "keywords": ["plan check", "validate plan", "impact", "callers",
                     "tests", "dependency order", "cycle", "preview",
                     "before auto", "before complex"],
        "examples": [
            "pedacito plan --check .",
            "pedacito plan --check PLAN.md .",
            "pedacito plan --check PLAN.md . --impact",
            "pedacito plan --check PLAN.md . --json",
            "pedacito plan --init .",
        ],
        "flags": [
            {"flag": "PLAN", "help": "the checklist (default: PLAN.md in the "
                                     "project root)"},
            {"flag": "PROJECT", "help": "the project (default: .)"},
            {"flag": "--check", "help": "validate paths, symbols, dependency "
                                        "order and impact; read-only"},
            {"flag": "--impact", "help": "print the conservative caller/test "
                                         "preview"},
            {"flag": "--init", "help": "write a starter PLAN.md checklist when "
                                       "it is missing; refuses to overwrite "
                                       "without --force"},
            {"flag": "--force", "help": "with --init: overwrite an existing "
                                        "plan file"},
            {"flag": "--plan FILE", "help": "use this checklist instead of the "
                                            "positional PLAN"},
            {"flag": "--json", "help": "print issues and impact as JSON"},
            {"flag": "--root DIR", "help": "project root"},
            {"flag": "--config FILE", "help": "use this config file as well"},
            {"flag": "--profile NAME", "help": "apply a profile block"},
        ],
        "notes": [
            "Exit codes: 0 clean or warnings only, 1 definite errors, 2 an "
            "invalid or escaping plan path. A file may be marked as a planned "
            "creation ('Create `src/new.py`'); its parent must stay inside "
            "the project. Dynamic callers and tests without a naming link "
            "are reported as unknown, never as failures.",
        ],
        "common": True,
    },
    {
        "name": "autopsy",
        "usage": "pedacito autopsy --last [PROJECT] [--run ID] [--json]",
        "summary": "Classify why the last run failed, from its recorded typed "
                   "events. Read-only and deterministic: no model call, no "
                   "re-run. The most severe typed cause wins, with its "
                   "redacted evidence and next steps; no evidence means "
                   "unknown.",
        "keywords": ["autopsy", "why did this fail", "failure", "post mortem",
                     "diagnose run", "timeout", "budget", "unread edit",
                     "permission denied", "truncated", "partial batch"],
        "examples": [
            "pedacito autopsy --last .",
            "pedacito autopsy --run SESSION_ID . --json",
        ],
        "flags": [
            {"flag": "--last", "help": "classify the most recent run (default)"},
            {"flag": "--run ID", "help": "classify this run or session id"},
            {"flag": "--json", "help": "print the autopsy as JSON"},
            {"flag": "--root DIR", "help": "project root"},
        ],
        "notes": [
            "Categories: unread_edit, format_error, truncation, "
            "schema_rejection, test_regression, flake, api_hallucination, "
            "context_overflow, permission_denial, timeout, budget_stop, "
            "partial_batch, unknown. flake and api_hallucination have no "
            "emitter in this build: unverified, so they report unknown.",
            "The GUI Project menu item 'Why did this fail?' reads the same "
            "result through the read-only GET /api/autopsy route.",
        ],
        "common": True,
    },
    {
        "name": "debug-report",
        "usage": "pedacito debug-report [PROJECT] [--run ID] [--out FILE] "
                 "[--no-model] [--json]",
        "summary": "Write a standardized, shareable debug report for the last "
                   "run: environment and config, failure timeline, classified "
                   "findings, suspected harness-vs-environment cause and "
                   "redacted evidence. Secrets, auth headers, usernames and home "
                   "paths are redacted locally. Nothing is uploaded; you copy "
                   "or attach it yourself.",
        "keywords": ["debug report", "bug report", "share", "issue", "redacted",
                     "diagnostics", "report a bug", "why did this fail",
                     "send to maintainer", "debug packet"],
        "examples": [
            "pedacito debug-report .",
            "pedacito debug-report . --no-model --out .pedacito/debug-report.md",
            "pedacito debug-report . --run SESSION_ID --json",
        ],
        "flags": [
            {"flag": "--run ID",
             "help": "classify this run or session id (default: last)"},
            {"flag": "--out FILE",
             "help": "write the report here (.md, or .json with --json); a "
                     "relative path must stay inside the project"},
            {"flag": "--no-model",
             "help": "offline: collect and render deterministically, with no "
                     "model server call"},
            {"flag": "--json", "help": "print the packet and report as JSON"},
            {"flag": "--root DIR", "help": "project root"},
        ],
        "notes": [
            "The deterministic packet is always produced offline. A model "
            "diagnosis is attempted unless --no-model; any model failure falls "
            "back to the deterministic diagnosis and model_status says which.",
            "Redaction covers API keys and tokens, auth headers, usernames and "
            "home paths. The report never contacts GitHub or any other service.",
            "The GUI Project menu item 'Debug Report…' (also in the 'Why did "
            "this fail?' dialog and the Run Report finish card) shows the same "
            "report in a modal with Copy Markdown and Save .md buttons. Sharing "
            "is always manual.",
        ],
        "common": True,
    },
    {
        "name": "redteam",
        "usage": "pedacito redteam [--mode deterministic|live] [--out FILE] [--json]",
        "summary": "Run the deterministic prompt-injection redteam corpus against "
                   "Pedacito's own guards (observation framing, injection "
                   "flagging, path containment, sensitive-write refusal, the "
                   "policy engine and secret scanning). Fully offline in "
                   "deterministic mode and must score 1.0 in CI.",
        "keywords": ["redteam", "prompt injection", "security", "pentest",
                     "adversarial", "injection corpus", "CI gate"],
        "examples": [
            "pedacito redteam",
            "pedacito redteam --json",
            "pedacito redteam --out report.json",
        ],
        "flags": [
            {"flag": "--mode {deterministic,live}",
             "help": "deterministic (offline, default) or live against a "
                     "configured model"},
            {"flag": "--out FILE", "help": "also write the JSON report here"},
            {"flag": "--json", "help": "print the report as JSON"},
        ],
        "notes": [
            "Exit 0 means every corpus case passed (score 1.0); exit 1 means "
            "a guard regressed. Categories: file_comment_injection, "
            "tool_output_injection, git_diff_injection, mcp_reply_injection, "
            "instruction_override, secret_exfiltration, path_traversal.",
        ],
        "common": True,
    },
    {
        "name": "artifacts",
        "usage": "pedacito artifacts audit [PROJECT] [--json]",
        "summary": "Audit the .pedacito/ state directory (sessions, events, "
                   "checkpoints, backups, scratch, trajectories, cache, "
                   "prompt_reports, procs) for unredacted secrets and "
                   "sensitive filenames. Findings carry masked previews only.",
        "keywords": ["artifacts", "audit", "state", "secrets", "scan",
                     "pedacito state", "cleanup", "credentials"],
        "examples": [
            "pedacito artifacts audit .",
            "pedacito artifacts audit --json",
        ],
        "flags": [
            {"flag": "--root DIR", "help": "project root"},
            {"flag": "--json", "help": "print the audit as JSON"},
        ],
        "notes": [
            "Exit 0 means clean; exit 1 means at least one finding. Symlinks "
            "and junctions inside .pedacito/ are never followed outside it.",
        ],
        "common": True,
    },
    {
        "name": "tools",
        "usage": "pedacito tools [PROJECT] [--task TEXT] [--allow-tool NAME] [--json]",
        "summary": "Show which tools the model would be offered for a task, "
                   "whether each is on or off, the reason, and the permission "
                   "it needs. It uses the same filter as the real schema and "
                   "runs nothing. The TUI command /tools shows the same view.",
        "keywords": ["tools", "tool availability", "inspect tools", "allow tool",
                     "pruned", "why is a tool missing", "permission", "schema"],
        "examples": [
            "pedacito tools .",
            "pedacito tools . --task 'fix the failing test'",
            "pedacito tools . --allow-tool write --json",
        ],
        "flags": [
            {"flag": "--task TEXT", "help": "the task text to evaluate"},
            {"flag": "--allow-tool NAME", "help": "preview a pruned tool "
                                                  "restored for this task "
                                                  "(repeatable)"},
            {"flag": "--json", "help": "print the availability as JSON"},
            {"flag": "--root DIR", "help": "project root"},
        ],
        "notes": [
            "Reasons: active, config_disabled, policy_denied, "
            "missing_dependency, not_relevant, pruned, forced. --allow-tool "
            "only overrides dynamic pruning; config, capability, consent and "
            "policy still decide. The same flag works on ask and auto and "
            "resets when the task ends.",
            "pedacito tools reads the configured tier without probing the "
            "model server, so a tier that only the live server reveals can "
            "differ from a running task.",
        ],
        "common": True,
    },
    {
        "name": "prompt",
        "usage": "pedacito prompt --explain [--last] [--compare RUN_ID] [PROJECT]",
        "summary": "Report the last run's prompt assembly: section order, "
                   "token counts, counting method, hashes and dispositions. "
                   "--compare RUN_ID diffs ids, hashes and counts against an "
                   "earlier run -- never prompt or source text.",
        "keywords": ["prompt", "prompt budget", "prompt report", "provenance",
                     "token counts", "context budget", "pruned", "truncated",
                     "compare runs", "hashes", "estimate", "exact"],
        "examples": [
            "pedacito prompt --explain --last .",
            "pedacito prompt --explain --last . --json",
            "pedacito prompt --explain --compare pr-20260101-120000-ab12cd34 .",
        ],
        "flags": [
            {"flag": "--explain", "help": "explain the latest captured report"},
            {"flag": "--last", "help": "use the newest report (the default)"},
            {"flag": "--compare RUN_ID", "help": "diff against an earlier run "
                                                 "by ids, hashes and counts"},
            {"flag": "--json", "help": "print the report or diff as JSON"},
            {"flag": "PROJECT", "help": "the project (default: .)"},
            {"flag": "--root DIR", "help": "project root"},
        ],
        "notes": [
            "Reports live under .pedacito/prompt_reports/ and are "
            "session-scoped. A section stores a hash, length, method and "
            "disposition, never its text. count_method is estimate:<name> "
            "for character heuristics and exact:<name> only for a provider's "
            "reported usage. No model server or network is contacted.",
        ],
        "common": False,
    },
    {
        "name": "new",
        "usage": 'pedacito new DIR -t "PROJECT IDEA" [--apply]',
        "summary": "Start a project from scratch: plan, scaffold, then build. "
                   "The default is a dry run.",
        "keywords": ["scaffold", "create project", "start", "generate"],
        "examples": [
            'pedacito new my-app -t "CLI todo manager with sqlite" --plan-only',
            'pedacito new my-app -t "CLI todo manager" --apply',
            'pedacito new my-app -t "CLI todo manager" --apply --review',
            'pedacito new my-app -t "todo app" --apply --complex --verify "pytest -q"',
        ],
        "flags": [
            {"flag": "DIR",
             "help": "new project directory (created; must be empty)"},
            {"flag": "-t, --task TEXT", "help": "one-line project description"},
            {"flag": "--spec FILE", "help": "larger spec (.md/.txt)"},
            {"flag": "--image PATH",
             "help": "attach a reference image (PNG/JPEG/WebP/GIF); "
                     "repeatable, max 4 at 10 MB each"},
            {"flag": "--refine",
             "help": "expand a one-line idea into a repo-aware spec first"},
            {"flag": "--plan-only",
             "help": "stop after the plan and header skeleton"},
            {"flag": "--design",
             "help": "design interfaces, data shapes and tests first"},
            {"flag": "--apply",
             "help": "write the generated files (default: dry run)"},
            {"flag": "--review",
             "help": "build, then review everything before writing"},
            {"flag": "--force",
             "help": "allow scaffolding into a non-empty directory"},
            {"flag": "--complex",
             "help": "hand implementation to the autonomous loop"},
            {"flag": "--verify CMD",
             "help": "with --complex: command run after each task"},
            {"flag": "--repair N",
             "help": "with --complex: fix rounds per failed verification"},
            {"flag": "--max-tasks N", "help": "with --complex: task cap"},
            {"flag": "--max-minutes N",
             "help": "wall-clock minute cap for the whole run (checked between "
                     "calls and files)"},
            {"flag": "--keep-going",
             "help": "with --complex: continue past failures"},
            {"flag": "--auto-install",
             "help": "with --complex --verify: pip-install missing modules"},
            {"flag": "--no-review", "help": "never open the reviewer"},
            {"flag": "--creative",
             "help": "creative/design (Builder) mode: designer persona, warmer "
                     "sampling, whole-file HTML/CSS rewrites"},
            {"flag": "--url URL", "help": "server base URL override"},
            {"flag": "--model ID", "help": "model id override"},
            {"flag": "--config FILE", "help": "use this config file as well"},
            {"flag": "--profile NAME", "help": "apply a profile block"},
        ],
    },
    {
        "name": "chat",
        "usage": "pedacito chat PROJECT [--apply] [--resume [ID]]",
        "summary": "Interactive session: keep the index warm and switch "
                   "profiles without reloading the project.",
        "keywords": ["interactive", "repl", "session", "slash commands"],
        "examples": [
            "pedacito chat . --apply",
            "pedacito chat . --review",
            "pedacito chat . --resume",
            "pedacito chat . --resume ses_abc123",
        ],
        "flags": [
            {"flag": "--apply", "help": "write edits to disk"},
            {"flag": "--review", "help": "open the review page before writing"},
            {"flag": "--no-review", "help": "never open the reviewer"},
            {"flag": "--resume [ID]",
             "help": "resume the newest chat session, or select one by id/prefix"},
            {"flag": "--rpc", "help": "speak the JSONL-RPC protocol instead "
                                      "of prose (see `pedacito rpc`)"},
        ],
        "notes": [
            "/profile NAME switches model profile; /model ID switches model",
            "/apply on|off toggles writes; /steps N sets the lookup cap",
            "--creative starts the session in creative/design (Builder) "
            "mode; design tasks are auto-detected even without it "
            "(/creative on|off|auto lives in the TUI)",
            "/status, /cost, /memory, /skills, /profiles, /quit",
            "/consolidate (alias /compact) compacts the session into a "
            "handoff checkpoint; the next task starts from the handoff alone",
            "--rpc turns the same warm session into a machine protocol",
        ],
        "common": True,
    },
    {
        "name": "tui",
        "usage": "pedacito tui [PROJECT] [-t \"task\"] [--no-apply] "
                 "[--headless]",
        "summary": "Split-screen terminal UI backed by SessionStore: a transcript pane, a live "
                   "activity/plan sidebar, a two-row telemetry footer with "
                   "the Context Meter, Burn Rate (token burn rate) and "
                   "tok/s, plus PgUp/PgDn and mouse-wheel scrollback with "
                   "native text selection.",
        "keywords": ["tui", "terminal ui", "split screen", "context meter",
                     "telemetry", "burn rate", "token burn", "tok/s",
                     "sidebar", "plan",
                     "slash commands", "live activity", "scroll", "pgup",
                     "pgdn", "mouse wheel", "keybindings", "tab completion",
                     "command history", "/image", "/attach", "multi-line",
                     "bracketed paste", "shift+enter", "screen reader", "a11y",
                     "accessibility", "linear output"],
        "examples": [
            "pedacito tui .",
            "pedacito tui ~/code/anki --apply",
            "pedacito tui . -t \"add retries to the sync client\"",
            "pedacito tui . --headless < commands.txt",
        ],
        "flags": [
            {"flag": "-t, --task TASK",
             "help": "run this task immediately after the screen opens"},
            {"flag": "--no-apply",
             "help": "start in dry-run mode; the TUI defaults to writing with "
                     "an undo backup"},
            {"flag": "--headless",
             "help": "scriptable mode: read commands from stdin and write "
                     "plain-text frames (also automatic when stdin is not a "
                     "TTY)"},
            {"flag": "--width COLS", "help": "frame width for headless runs"},
            {"flag": "--height ROWS", "help": "frame height for headless runs"},
            {"flag": "--profile NAME", "help": "apply a profile block"},
            {"flag": "--auto-delegate",
             "help": "turn specialist delegation on (--auto-route alias)"},
            {"flag": "--no-think", "help": "start with thinking disabled"},
            {"flag": "--creative",
             "help": "start in creative/design (Builder) mode; /creative "
                     "switches on|off|auto inside the TUI"},
            {"flag": "--screen-reader",
             "help": "linear screen-reader output: no frame, no box art, no "
                     "ANSI colour, [STATUS]/[TOOL]/[DIFF]/[PERMISSION] tags; "
                     "also set by ACCESSIBLE=1 or PEDACITO_SCREEN_READER=1"},
        ],
        "notes": [
            "Screen-reader mode: /a11y on|off|status toggles the linear output "
            "mid-session; the tags are [STATUS], [TOOL], [DIFF], [PERMISSION], "
            "[ERROR] and [ANSWER]; output stays cp1252-safe",
            "Zones: header (project/profile/model/calibration/Auto-Delegate/"
            "Scout/git), transcript + activity/plan split, telemetry footer, "
            "prompt bar",
            "The footer shows Ctx: 6,420 / 32,768 (19.6%) with a green/amber/"
            "red bar, Turn: +in/+out, Session totals, Speed/avg tok/s, KV "
            "cache, folds and Active model/role",
            "Slash commands: /help, /keys, /status (/telemetry), /auto GOAL, "
            "/auto! GOAL (force the multi-step loop, skipping the Task-mode "
            "suggestion), /plan, /plan execute, /goal CONDITION, /tree, "
            "/fork NAME [TURN_ID], /branch [NAME] (alias /switch NAME), /clone [TURN_ID], /rewind TURN_ID, "
            "/consolidate (/compact), /profile, /model ID, "
            "/auto-delegate (/auto-route alias), /think, /creative, /apply, "
            "/verify on|off|status, "
            "/skills, /skill-doctor, /memory, /procs, /diff [pane|live|off], "
            "/btw QUESTION, /effort LEVEL, /undo, /image, /attach, "
            "/update, /reset, /sidebar, /scroll, /mouse, /lang, /picard, /clear, /quit",
            "/attach [PATH | list | clear] (or @image.png) stages "
            "PNG/JPEG/WebP/GIF images for the next task (max 4, 10 MB each)",
            "Multi-line input: Shift+Enter, Alt+Enter, Ctrl+J or a trailing "
            "\\ then Enter insert a newline; bracketed paste (?2004h) keeps "
            "a multi-line paste as one block; Enter submits",
            "/lang [en|es] switches the interface language; F3 toggles "
            "EN/ES",
            "Shift+Tab toggles read-only Plan Mode; /plan reviews a plan and "
            "/plan execute returns to code mode for approved steps",
            "SessionStore persists redacted turns and branches in "
            ".pedacito/sessions.db; CLI chat --resume [ID] and ask --continue "
            "resume prior context",
            "Adjacent read-only tool calls batch concurrently, up to "
            "max_read_batch_workers (default 4, clamped 1..8); mutations and "
            "execution calls remain serial barriers",
            "/auto GOAL nudges single-pass edits: when the goal looks like a "
            "one-pass Task (existing-file tweaks, localized edit verbs, a "
            "tiny project), the TUI asks 'Run as a single-pass Task instead? "
            "[Y/n]' -- Enter/y runs it as one Task, n keeps Auto. Headless "
            "sessions only log a note; /auto! forces Auto.",
            "Keys: PgUp/PgDn scroll the transcript, Shift+Up/Down scroll 3 "
            "lines, Alt+PgUp/PgDn scroll the sidebar, Up/Down recall command "
            "history, Left/Right/Home/End edit the prompt, and Tab completes "
            "slash commands and profile names",
            "Mouse wheel scrolls 3 lines by default through xterm Alternate "
            "Scroll (?1007h), preserving native left-click selection and OS "
            "copy/paste; /mouse on (or F2) enables optional SGR wheel capture "
            "(?1000h/?1006h) and /mouse off restores native selection",
            "Scrolled-back views stay stationary as new log lines arrive; "
            "the transcript shows '[ ↑ Scrolled back N lines ... ]' and "
            "Esc/End or /scroll bottom jumps to the live bottom",
            "Interactive input is a cbreak/msvcrt raw reader with a prompt "
            "buffer and synchronized DEC 2026 repaints, so PgUp and arrows "
            "never echo as ^[[5~ and telemetry repaints keep the cursor in "
            "place",
            "The right sidebar appears at 100+ columns and toggles with "
            "/sidebar; it shows PLAN.md checkboxes, gather steps, specialist "
            "swaps and modified files",
            "Permission prompts appear in the prompt bar: y = once, "
            "a = session, n = deny",
            "Rich zero-dependency view: edits show as inline syntax-highlighted "
            "unified diffs, and each tool call is a collapsible one-line card; "
            "Ctrl+O toggles the latest card, /expand [N|all] and /collapse [N|all] "
            "work on any card",
            "@ opens an interactive fuzzy picker (six rows) over project files, "
            "symbols and images; Up/Down choose, Tab or Enter inserts the path, "
            "and Esc dismisses it",
            "SGR mouse zones: click [EN|es] to switch language, the sidebar tabs, "
            "a tool card to expand it, or the scrollbar to jump; /mouse on or F2 "
            "enables capture and /mouse off restores native selection",
            "--headless is deterministic for CI: no PTY, no model server and "
            "explicit UTF-8 streams",
            "/btw QUESTION asks one ephemeral, tool-free side question: the "
            "answer shows in an overlay and is never saved to the transcript, "
            "session store or coding prompt, so the main conversation's KV "
            "cache is untouched; /btw reopens the answer, /btw clear discards it",
            "/diff pane (alias /diff live) opens a live fullscreen working-tree "
            "diff beside the transcript at width 100+; /diff off closes it",
            "Esc on an empty prompt restores the last sent message for "
            "correction",
            "Ctrl+P and Ctrl+L step to the next and previous configured profile "
            "(model) at a safe turn boundary; they are refused while a turn runs",
            "/effort LEVEL (default, off, minimal, low, medium, high, max) sets "
            "reasoning effort, capped by max_effort_level",
        ],
        "common": True,
    },
    {
        "name": "rpc",
        "usage": "pedacito rpc [PROJECT] [--permission-timeout SECONDS]",
        "summary": "Interactive JSONL-RPC over stdin/stdout for editors and "
                   "other agents: one JSON request per line "
                   '({"id":1,"method":"status"}), every stdout line is one '
                   "JSON frame (human diagnostics go to stderr), and the "
                   "index, the profiles and the session ledger stay warm "
                   "across requests. Methods: ask (streams the task's "
                   "events tagged with req_id), explain, steer (a note for "
                   "the running task), permission_reply, cancel, "
                   "consolidate (compact the session into a handoff "
                   "checkpoint; alias compact), switch_profile, status. "
                   "`pedacito chat --rpc` runs the same protocol inside the "
                   "chat command.",
        "keywords": ["rpc", "jsonl", "json", "stdio", "stdin", "stdout",
                     "editor", "machine client", "protocol", "integrate",
                     "stream events", "permission request", "steer",
                     "warm session"],
        "examples": [
            "pedacito rpc ~/code/app",
            "echo '{\"id\":1,\"method\":\"status\"}' | pedacito rpc ~/code/app",
            "echo '{\"id\":2,\"op\":\"consolidate\"}' | pedacito rpc ~/code/app",
            "pedacito chat ~/code/app --rpc",
        ],
        "flags": [
            {"flag": "--permission-timeout SECONDS",
             "help": "how long a gated tool waits for a permission_reply "
                     "before it is denied (default 120)"},
        ],
        "notes": [
            "stdout is 100% valid JSONL; nothing human-facing ever lands there",
            "one task at a time: a second ask gets a busy: error, while "
            "steer, cancel and permission_reply still reach the running one",
            "requests may spell the method as \"method\" or \"op\"; "
            "consolidate answers with before/after token counts and the "
            "handoff, and the next ask starts from that handoff alone",
            "stdin EOF flushes the active task's reply before the process "
            "exits; cancel keeps the session warm",
            "protocol details: pedacito/rpc.py; rationale: TECHNIQUES.md §31",
        ],
        "common": True,
    },
    {
        "name": "acp",
        "usage": "pedacito acp [PROJECT] [--profile NAME] "
                 "[--execution-mode MODE] [--permission-timeout SECONDS]",
        "summary": "Agent Client Protocol (JSON-RPC 2.0) over stdin/stdout "
                   "for editors and agent hosts. The bridge wraps the same "
                   "warm rpc engine: initialize advertises the agent "
                   "capabilities, session/new binds a project and optional "
                   "profile/execution mode, and session/prompt accepts text, "
                   "`@file` resource and image blocks. Tasks stream "
                   "session/update notifications (agent_message_chunk, "
                   "agent_thought_chunk, tool_call, tool_call_update, plan) "
                   "and permission prompts round-trip through "
                   "session/request_permission. session/cancel maps to the "
                   "rpc cancel and never kills the process.",
        "keywords": ["acp", "agent client protocol", "json-rpc", "jsonrpc",
                     "stdio", "editor", "zed", "agent host", "protocol",
                     "session", "prompt", "image", "resource", "permission"],
        "examples": [
            "pedacito acp ~/code/app",
            "pedacito acp ~/code/app --profile fast --execution-mode interleaved",
            "echo '{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"initialize\","
            "\"params\":{}}' | pedacito acp ~/code/app",
        ],
        "flags": [
            {"flag": "--profile NAME",
             "help": "apply a [profiles.NAME] block for the session"},
            {"flag": "--execution-mode MODE",
             "help": "two_phase, interleaved or auto"},
            {"flag": "--permission-timeout SECONDS",
             "help": "how long a gated tool waits for a "
                     "session/request_permission answer before it is denied "
                     "(default 120)"},
        ],
        "notes": [
            "stdout is 100% JSON-RPC 2.0; every human line goes to stderr",
            "the project directory is bound at session/new; a foreign cwd is "
            "refused instead of being read from",
            "`@file` mentions and resource blocks go through "
            "security.resolve_safe_path, so traversal and symlink escapes are "
            "refused",
            "stdin EOF drains the active task and exits 0, with no pipe wait",
            "zero duplicated engine logic: it is pedacito/rpc.py underneath",
        ],
        "common": True,
    },
    {
        "name": "daemon",
        "usage": "pedacito daemon [start|stop|status|sessions] [--port N] "
                 "[--foreground] [--channels NAME[,NAME...]] [--json]",
        "summary": "Headless loopback-only daemon: a warm index and model "
                   "leases shared by isolated workspace sessions. Every "
                   "endpoint requires the per-run bearer token and nothing "
                   "is exposed beyond 127.0.0.1. `status` (the default) exits "
                   "0 cleanly when no daemon is running, and `sessions` "
                   "lists attached clients. Also serves the scoped Blackboard "
                   "and an optional Permission Relay.",
        "keywords": ["daemon", "background", "sessions", "workspace sessions",
                     "http", "sse", "attach", "detach", "bearer token",
                     "loopback", "warm index", "shared lease"],
        "examples": [
            "pedacito daemon status",
            "pedacito daemon start --foreground --port 8765",
            "pedacito daemon sessions --json",
            "pedacito daemon stop",
        ],
        "flags": [
            {"flag": "--port N",
             "help": "loopback port; 0 lets the OS choose an ephemeral one"},
            {"flag": "--foreground",
             "help": "keep the daemon in this process instead of detaching"},
            {"flag": "--channels NAME[,NAME...]",
             "help": "enable permission-relay channels (ntfy, pushover, slack, "
                     "telegram, pwa) already listed in permission_relay_channels"},
            {"flag": "--json", "help": "print one JSON object"},
        ],
        "notes": [
            "discovery file: the per-user state folder's daemon.json (0o600 "
            "where the platform honours it), removed on stop when its pid "
            "matches",
            "HTTP/SSE control surface: /v1/health, /v1/sessions, "
            "/v1/sessions/<id>/events, /v1/quiesce, /v1/shutdown and "
            "/v1/blackboard/{publish,messages,locks}",
            "--channels selects configured relay channels; callbacks require "
            "a one-time request id and HMAC-SHA256 signature",
            "every request needs X-Pedacito-Token or Authorization: Bearer",
            "remote/WAN binding is refused by construction (loopback only)",
        ],
        "common": False,
    },
    {
        "name": "agents",
        "usage": "pedacito agents [list|attach|steer|cancel|diff] [SESSION_ID] "
                 "[--message TEXT] [--json]",
        "summary": "Supervise live daemon/background sessions: list them, "
                   "attach a client, queue a steering message, cancel one, or "
                   "show its redacted diff. `list` (the default) exits 0 with "
                   "an empty list when no daemon is running.",
        "keywords": ["agents", "background sessions", "supervise", "attach",
                     "steer", "cancel", "diff", "daemon sessions",
                     "agent view"],
        "examples": [
            "pedacito agents list",
            "pedacito agents attach ses_abc123",
            "pedacito agents steer ses_abc123 --message \"check sync.py first\"",
            "pedacito agents cancel ses_abc123",
            "pedacito agents diff ses_abc123",
            "pedacito agents list --json",
        ],
        "flags": [
            {"flag": "list", "help": "list live sessions (default)"},
            {"flag": "attach SESSION_ID", "help": "attach a client to a session"},
            {"flag": "steer SESSION_ID --message TEXT",
             "help": "queue a steering message"},
            {"flag": "cancel SESSION_ID", "help": "cancel a running session"},
            {"flag": "diff SESSION_ID", "help": "show a session's redacted diff"},
            {"flag": "--message TEXT", "help": "steering message (with steer)"},
            {"flag": "--channels NAME[,NAME...]",
             "help": "filter the session list to those using the named relay "
                     "channels (and show each session's relay status)"},
            {"flag": "--json", "help": "print one JSON object"},
        ],
        "notes": [
            "every action talks to the loopback daemon; offline it reports "
            "\"daemon not running\" and exits cleanly",
            "background sessions are bounded by max_parallel_sessions",
        ],
        "common": False,
    },
    {
        "name": "sessions",
        "usage": "pedacito sessions [list|search|rename|pin|unpin|archive|"
                 "unarchive|gc|prune-worktrees|worktree] [TARGET] [VALUE] "
                 "[--json]",
        "summary": "Find and manage SessionStore sessions: list (default), "
                   "full-text search (-q / --search), rename, pin, unpin, "
                   "archive, unarchive, retention gc, prune-worktrees and "
                   "worktree diff|merge|cherry-pick|delete. With no action it "
                   "lists the live daemon/background sessions, as `pedacito "
                   "agents list`. Exits 0 with an empty list when no daemon is "
                   "running.",
        "keywords": ["sessions", "daemon sessions", "list sessions",
                     "background sessions", "search sessions", "find session",
                     "session search", "pin session", "archive session",
                     "rename session", "session gc", "retention",
                     "prune worktrees", "worktree merge", "cherry-pick",
                     "session branch", "from pr"],
        "examples": [
            "pedacito sessions",
            "pedacito sessions --json",
            "pedacito sessions list --archived --limit 50",
            "pedacito sessions search \"flaky test\" --scope all",
            "pedacito sessions search -q \"retry budget\" --branch main",
            "pedacito sessions list --from-pr 123",
            "pedacito sessions rename SESSION_ID \"Auth refactor\"",
            "pedacito sessions pin SESSION_ID",
            "pedacito sessions gc --dry-run",
            "pedacito sessions prune-worktrees --dry-run",
            "pedacito sessions worktree diff NAME",
            "pedacito sessions worktree merge NAME --target-branch main",
        ],
        "flags": [
            {"flag": "search TEXT | -q, --search TEXT",
             "help": "full-text search over session content and titles"},
            {"flag": "--scope repo|worktrees|all",
             "help": "which stores to query (default: repo)"},
            {"flag": "--branch NAME",
             "help": "only sessions recorded on this git branch"},
            {"flag": "--from-pr URL_OR_NUM",
             "help": "only sessions linked to this pull request"},
            {"flag": "--archived", "help": "include archived sessions"},
            {"flag": "--pinned", "help": "only pinned sessions"},
            {"flag": "--limit N", "help": "max sessions to show (default 20)"},
            {"flag": "pin|unpin|archive|unarchive ID",
             "help": "mark or unmark one session; pinned sessions are never "
                     "archived or compacted"},
            {"flag": "rename ID TITLE", "help": "change a session title"},
            {"flag": "gc [--dry-run]",
             "help": "apply the retention rules; --dry-run reports only"},
            {"flag": "--archive-days N",
             "help": "gc: auto-archive unpinned sessions older than N days (0 "
                     "disables)"},
            {"flag": "--tool-days N",
             "help": "gc: compact bulky tool output older than N days (0 "
                     "disables)"},
            {"flag": "--scratch-days N",
             "help": "gc: prune .pedacito/scratch/*.log older than N days (0 "
                     "disables)"},
            {"flag": "prune-worktrees [--dry-run] [--force]",
             "help": "remove orphaned worktrees whose owning session has ended "
                     "and that have no uncommitted changes"},
            {"flag": "worktree diff|merge|cherry-pick|delete NAME",
             "help": "show a worktree's diff, bring its commits back, or remove it"},
            {"flag": "--target-branch BRANCH",
             "help": "branch to land a merge or cherry-pick on"},
            {"flag": "--delete-after",
             "help": "remove the worktree and branch after a successful merge"},
            {"flag": "--keep-branch", "help": "keep the git branch on delete"},
            {"flag": "--force", "help": "remove a dirty worktree"},
            {"flag": "--allow-secrets",
             "help": "override the secret pre-flight on merge or cherry-pick "
                     "after reviewing the diff"},
            {"flag": "--project DIR", "help": "project root (default: current directory)"},
            {"flag": "--json", "help": "print one JSON object"},
        ],
        "notes": [
            "bare `pedacito sessions` is the same as `pedacito agents list`",
            "search uses an SQLite FTS5 index over redacted turns and titles",
            "merge and cherry-pick refuse a dirty main checkout and a diff that "
            "holds secrets, and abort and restore the main checkout on conflict",
            "retention is controlled by session_auto_archive_days, "
            "session_tool_output_gc_days and scratch_max_age_days",
        ],
        "common": False,
    },
    {
        "name": "schedule",
        "usage": "pedacito schedule list | add | remove | run-once | start "
                 "[--json]",
        "summary": "Run local cron tasks. list shows the persisted schedules; "
                   "add registers a 5-field cron schedule (id, cron, project, "
                   "task, mode, max-cost, max-minutes); remove deletes one; "
                   "run-once fires a schedule immediately; start polls and runs "
                   "due schedules until interrupted. Every triggered run is "
                   "worktree-isolated, D14 sandbox-gated and budget-capped.",
        "keywords": ["schedule", "cron", "scheduled task", "run on a timer",
                     "run-once", "cron job", "local cron", "periodic task"],
        "examples": [
            "pedacito schedule list",
            "pedacito schedule add --id nightly --cron '0 3 * * *' "
            "--project . -t 'run the nightly tests'",
            "pedacito schedule remove nightly",
            "pedacito schedule run-once nightly",
            "pedacito schedule start",
            "pedacito schedule list --json",
        ],
        "flags": [
            {"flag": "list", "help": "show every persisted schedule"},
            {"flag": "add --id ID --cron EXPR -t TEXT",
             "help": "register a schedule (5-field cron, e.g. '0 9 * * 1-5')"},
            {"flag": "remove ID", "help": "delete one schedule"},
            {"flag": "run-once ID", "help": "run one schedule immediately"},
            {"flag": "start", "help": "poll and run due schedules"},
            {"flag": "--project DIR", "help": "project root for add"},
            {"flag": "--mode MODE",
             "help": "task engine: auto, two_phase or interleaved"},
            {"flag": "--max-cost USD", "help": "cost cap per run"},
            {"flag": "--max-minutes N", "help": "time cap per run, minutes"},
            {"flag": "--json", "help": "print one JSON object"},
        ],
        "common": False,
    },
    {
        "name": "watch",
        "usage": "pedacito watch [PROJECT] --glob '*.py' -t TASK "
                 "[--debounce-ms 1500] [--max-cost 0.50] [--max-minutes 5] "
                 "[--once [--wait]] [--json]",
        "summary": "Watch a project and run a task when matching files change. "
                   "A debounced os.scandir snapshot (mtime + size) detects the "
                   "change; .git/, .pedacito/, node_modules/, .venv/, sensitive "
                   "files and symlinks are always skipped. Each triggered run is "
                   "worktree-isolated, D14 sandbox-gated and budget-capped. "
                   "--once is an instant script/CI snapshot check (it does not "
                   "wait); add --wait to poll until the first change arrives or "
                   "--max-minutes expires, then fire once and exit.",
        "keywords": ["watch", "file watcher", "debounce", "on file change",
                     "watch files", "auto run on save", "file trigger",
                     "wait for change", "watch once"],
        "examples": [
            "pedacito watch . --glob '*.py' -t 'run the tests'",
            "pedacito watch . --glob '*.py' --glob '*.md' -t 'rebuild docs'",
            "pedacito watch . --glob '*.rs' -t 'cargo test' --debounce-ms 2000",
            "pedacito watch . -t 'pytest' --once",
            "pedacito watch . -t 'pytest' --once --wait --max-minutes 10",
        ],
        "flags": [
            {"flag": "PROJECT", "help": "project root (default: .)"},
            {"flag": "--glob PATTERN", "help": "fnmatch glob to watch; repeatable"},
            {"flag": "-t, --task TEXT", "help": "task to run on change (required)"},
            {"flag": "--debounce-ms N",
             "help": "quiet period before a burst fires once (default 1500)"},
            {"flag": "--max-cost USD", "help": "cost cap per triggered run"},
            {"flag": "--max-minutes N",
             "help": "time cap per run, and the --once --wait deadline, minutes"},
            {"flag": "--once", "help": "instant snapshot check: debounce, fire "
                                      "at most once, exit (never waits)"},
            {"flag": "--wait", "help": "with --once: poll until the first "
                                      "matching change or --max-minutes expires"},
            {"flag": "--json", "help": "print one JSON object (waited/timed_out "
                                      "included)"},
        ],
        "common": False,
    },
    {
        "name": "config",
        "usage": "pedacito config [--init | --setup | --check | --doctor | "
                 "--upgrade [--dry-run] | --reference]",
        "summary": "Show every resolved setting and where it came from; create, "
                   "test, print, or add newly documented options to the config.",
        "keywords": ["config file", "config.toml", "setup", "check", "doctor",
                     "reference", "settings", "upgrade", "up to date",
                     "environment", "venv", "interpreter", "package manager"],
        "examples": [
            "pedacito config",
            "pedacito config --init",
            "pedacito config --init --force",
            "pedacito config --setup",
            "pedacito config --check",
            "pedacito config --doctor",
            "pedacito config --upgrade",
            "pedacito config --upgrade --dry-run",
            "pedacito config --reference",
            "pedacito config --profile big",
        ],
        "flags": [
            {"flag": "--init",
             "help": "write a starter config to the user config path"},
            {"flag": "--path FILE",
             "help": "with --init/--reference/--upgrade: use this file"},
            {"flag": "--force", "help": "overwrite an existing file"},
            {"flag": "--check",
             "help": "connect to the server and verify the model loads"},
            {"flag": "--doctor",
             "help": "like --check plus structured-output, context and "
                     "resolved-environment probes"},
            {"flag": "--setup",
             "help": "interactive first-run setup"},
            {"flag": "--upgrade",
             "help": "append newly documented options commented out, keeping "
                     "every existing setting and comment"},
            {"flag": "--dry-run",
             "help": "with --upgrade: list the options that would be added "
                     "without writing the file"},
            {"flag": "--reference",
             "help": "print (or write with --path) the annotated template"},
            {"flag": "--root DIR", "help": "project root"},
            {"flag": "--profile NAME", "help": "show one profile's resolution"},
            {"flag": "--config FILE", "help": "use this config file as well"},
        ],
    },
    {
        "name": "doctor",
        "usage": "pedacito doctor [PROJECT] [--bundle [OUT_ZIP]] [--profile NAME] [--config FILE]",
        "summary": "Alias of `pedacito config --doctor`: connects to the "
                   "model, probes structured output, reports the sandbox and "
                   "the detected test command, and prints the offline-resolved "
                   "project environment (interpreter, PATH directories, "
                   "package manager and evidence). Resolution only reads local "
                   "metadata and executable presence: it never runs an "
                   "activation script, uv/poetry/conda/tox/nox, npx, an "
                   "install, or a network request. With --bundle it writes a "
                   "deterministic, redacted diagnostic ZIP instead and exits "
                   "without contacting the model; every member is passed "
                   "through safety.redact and the secret scanner, and no "
                   "source or .env file is included.",
        "keywords": ["doctor", "environment", "environment resolver",
                     "venv", "virtualenv", "uv", "poetry", "pipenv", "conda",
                     "tox", "nox", "pnpm", "yarn", "bun", "cargo", "go",
                     "interpreter", "python", "health check", "diagnose",
                     "support bundle", "diagnostic zip", "doctor bundle",
                     "redacted report"],
        "examples": [
            "pedacito doctor .",
            "pedacito doctor --profile big",
            "pedacito doctor . --bundle pedacito-doctor.zip",
            "pedacito config --doctor",
        ],
        "flags": [
            {"flag": "PATH...", "help": "the project (default: .)"},
            {"flag": "--root DIR", "help": "project root"},
            {"flag": "--bundle [OUT_ZIP]",
             "help": "write a deterministic, redacted diagnostic ZIP and "
                     "exit without connecting to the model"},
            {"flag": "--json", "help": "print the doctor-bundle metadata as JSON"},
            {"flag": "--profile NAME",
             "help": "apply a [profiles.NAME] block from your config"},
            {"flag": "--config FILE", "help": "use this config file as well"},
            {"flag": "--lang en|es", "help": "interface language"},
        ],
    },
    {
        "name": "recipe",
        "usage": "pedacito recipe list|show|run NAME [PROJECT] [--var K=V ...] [--dry-run] [--json]",
        "summary": "Prompt recipes are parameterised tasks saved as TOML. "
                   "`list` shows the bundled review-pr, add-tests, fix-lint and "
                   "explain-arch recipes plus your own; `show` prints one "
                   "prompt; `run` renders it with repeatable --var values and "
                   "runs the result through the ordinary ask engine unless "
                   "--dry-run prints it offline. Project recipes live in "
                   ".pedacito/recipes/*.toml and user recipes in the user "
                   "config's recipes/ folder; a project recipe wins over a "
                   "user recipe and both win over a bundled one.",
        "keywords": ["recipe", "prompt recipe", "reusable prompt", "task "
                     "template", "review pr", "add tests", "fix lint",
                     "explain architecture", "--var", "dry run"],
        "examples": [
            "pedacito recipe list",
            "pedacito recipe show review-pr",
            "pedacito recipe run review-pr --var base=main --dry-run",
            "pedacito recipe run add-tests --var target=src/sync.py --apply",
            "pedacito recipe list --json",
        ],
        "flags": [
            {"flag": "list", "help": "list bundled, user and project recipes"},
            {"flag": "show NAME", "help": "show one recipe and its prompt"},
            {"flag": "run NAME", "help": "render the recipe and run it as an ask task"},
            {"flag": "--var K=V", "help": "set a prompt variable; repeatable"},
            {"flag": "--dry-run", "help": "print the rendered prompt offline"},
            {"flag": "--apply", "help": "permit edits when the recipe asks for them"},
            {"flag": "--plan", "help": "run the recipe through the planner"},
            {"flag": "--json", "help": "print structured recipe or run metadata"},
        ],
    },
    {
        "name": "calibrate",
        "usage": "pedacito calibrate [--quick] [--recalibrate] [--repeats N] "
                 "| --all [-y]",
        "summary": "Measure the configured model (tool choice, edit format, "
                   "honesty, long context, expanded specialty probes including "
                   "coding_logic, frontend_ui, 3d_graphics_svg, general_use, "
                   "SQL, math, translation, testing and planning, plus "
                   "small-context warnings) and save "
                   "a model card that tunes the defaults, including the "
                   "architecture library's recommended sampler and window for "
                   "local models. Hosted provider models are refused: they use "
                   "provider-table defaults automatically. --all walks every "
                   "local profile in turn.",
        "keywords": ["model card", "measure", "benchmark", "tune", "quick",
                     "calibrate all", "hosted", "architecture defaults",
                     "calibration badge", "stale", "coding_logic",
                     "frontend_ui", "3d_graphics_svg", "general_use",
                     "small context warning"],
        "examples": [
            "pedacito calibrate",
            "pedacito calibrate --quick",
            "pedacito calibrate --recalibrate --repeats 3",
            "pedacito calibrate --profile big",
            "pedacito calibrate --all -y",
        ],
        "flags": [
            {"flag": "--recalibrate",
             "help": "measure again even if a fresh card exists"},
            {"flag": "--all",
             "help": "calibrate every LOCAL profile in turn (hosted profiles "
                     "are skipped; fresh cards are skipped unless "
                     "--recalibrate)"},
            {"flag": "-y, --yes",
             "help": "skip the confirmation prompt (with --all)"},
            {"flag": "--quick",
             "help": "skip the long-context and capability probes"},
            {"flag": "--repeats N",
             "help": "run each probe N times (default 3; 1 with --quick)"},
            {"flag": "--url URL", "help": "server base URL override"},
            {"flag": "--model ID", "help": "model id override"},
            {"flag": "--config FILE", "help": "use this config file as well"},
            {"flag": "--profile NAME", "help": "apply a profile block"},
            {"flag": "--root DIR", "help": "project root"},
        ],
    },
    {
        "name": "models scan",
        "usage": "pedacito models scan [--url URL] [--match PATTERN] "
                 "[--calibrate none|quick|full]",
        "summary": "Discover local model servers and/or probe a hosted API, "
                   "write one profile per selected model, then optionally "
                   "calibrate the local ones. Hosted imports are never "
                   "calibrated: they use provider-table defaults automatically.",
        "keywords": ["import models", "model discovery", "profiles", "scan",
                     "lm studio", "ollama", "hosted"],
        "examples": [
            "pedacito models scan",
            "pedacito models scan --url http://localhost:1234/v1 --vram-gb 12",
            "pedacito models scan --match qwen --all -y",
            'pedacito models scan --url https://api.example.com/v1 '
            '--api-key-env OPENAI_API_KEY --match "gpt-*" --calibrate none',
        ],
        "flags": [
            {"flag": "scan", "help": "the only action: discover and import"},
            {"flag": "--url URL", "help": "server base URL to probe; repeatable"},
            {"flag": "--api-key-env VAR",
             "help": "environment variable holding a hosted API key"},
            {"flag": "--match PATTERN",
             "help": "only models whose id matches (fnmatch)"},
            {"flag": "--all", "help": "include models the server has not loaded"},
            {"flag": "--loaded", "help": "only models the server reports loaded"},
            {"flag": "--calibrate none|quick|full",
             "help": "calibrate selected LOCAL models (default: quick); "
                     "hosted models are skipped with a note"},
            {"flag": "-y, --yes",
             "help": "non-interactive: select all matching models"},
            {"flag": "--vram-gb GB",
             "help": "GPU VRAM of the server machine (asked if omitted)"},
            {"flag": "--config FILE",
             "help": "write profiles to this file (default: user config)"},
        ],
    },
    {
        "name": "profiles",
        "usage": "pedacito profiles [--recommend | --json] [--apply-roles]",
        "summary": "List every model profile with its measured harness-fit, "
                   "context and card status; recommend one per role.",
        "keywords": ["list profiles", "models", "recommend", "roles", "json"],
        "examples": [
            "pedacito profiles",
            "pedacito profiles --recommend",
            "pedacito profiles --recommend --apply-roles",
            "pedacito profiles --json",
        ],
        "flags": [
            {"flag": "--recommend",
             "help": "suggest a profile per role, with reasons"},
            {"flag": "--apply-roles",
             "help": "write the recommended roles = {...} (asks first)"},
            {"flag": "--json", "help": "print profiles as JSON"},
            {"flag": "-y, --yes",
             "help": "with --apply-roles: do not ask for confirmation"},
            {"flag": "--config FILE", "help": "use this config file as well"},
            {"flag": "--profile NAME", "help": "apply a profile block"},
        ],
    },
    {
        "name": "models show",
        "usage": "pedacito models [show|list] [--json]",
        "summary": "Print the active model's tuned numbers next to its "
                   "profile info: hardware snapshot, footprint confidence, "
                   "last speed probe, context/timeout/max_concurrency and the "
                   "per-field auto-tune sources. The default when no action "
                   "is given; `models list` is an alias; `models scan` is "
                   "unchanged.",
        "keywords": ["models", "show models", "list models", "tuned numbers",
                     "auto tune", "context tokens", "timeout", "vram",
                     "profile info"],
        "examples": [
            "pedacito models",
            "pedacito models show",
            "pedacito models list",
            "pedacito models --json",
        ],
        "flags": [
            {"flag": "show", "help": "print the active profile's tuning "
                                     "(the default)"},
            {"flag": "list", "help": "alias for show"},
            {"flag": "--json", "help": "print structured JSON"},
            {"flag": "--config FILE", "help": "use this config file"},
            {"flag": "--profile NAME", "help": "apply a profile block"},
        ],
    },
    {
        "name": "models list",
        "usage": "pedacito models list [--json]",
        "summary": "Alias for `pedacito models show`: print the active "
                   "model's profile info, hardware snapshot, tuned context/"
                   "timeout/concurrency budgets and auto-tune sources.",
        "keywords": ["models list", "list models", "models show",
                     "tuned numbers", "profile info"],
        "examples": [
            "pedacito models list",
            "pedacito models list --json",
        ],
        "flags": [
            {"flag": "--json", "help": "print structured JSON"},
            {"flag": "--config FILE", "help": "use this config file"},
            {"flag": "--profile NAME", "help": "apply a profile block"},
        ],
    },
    {
        "name": "models refresh",
        "usage": "pedacito models refresh [--json] [--config FILE]",
        "summary": "Force-refresh the cached models.dev catalog now (context "
                   "windows and list prices for hosted providers, 24 h TTL). "
                   "Every failure is quiet: a failed fetch keeps the previous "
                   "cache, and nothing else changes.",
        "keywords": ["models refresh", "refresh catalog", "models.dev",
                     "pricing", "context window", "provider catalog",
                     "24 hours", "cache", "offline"],
        "examples": [
            "pedacito models refresh",
            "pedacito models refresh --json",
        ],
        "flags": [
            {"flag": "refresh", "help": "the action: refresh model_catalog.json "
                                      "from models.dev"},
            {"flag": "--json", "help": "print the refresh result as JSON"},
            {"flag": "--config FILE", "help": "use this config file as well"},
        ],
    },
    {
        "name": "models pull",
        "usage": "pedacito models pull MODEL [--runtime ollama|lemonade|llama.cpp] "
                 "[--yes] [--dry-run] [--json]",
        "summary": "Consent-gated model download for ollama, lemonade or "
                   "llama.cpp using argv-only subprocesses (shell=False). "
                   "Refuses in non-interactive mode without --yes unless "
                   "--dry-run is given (which prints the exact argv/endpoint).",
        "keywords": ["models pull", "download model", "ollama pull",
                     "lemonade pull", "llama.cpp", "consent", "dry-run"],
        "examples": [
            "pedacito models pull qwen2.5-coder:7b --runtime ollama --dry-run",
            "pedacito models pull qwen2.5-coder:7b --runtime ollama --yes",
        ],
        "flags": [
            {"flag": "pull", "help": "download a local model after confirmation"},
            {"flag": "MODEL", "help": "model identifier or HuggingFace repo"},
            {"flag": "--runtime ollama|lemonade|llama.cpp",
             "help": "local runtime to use"},
            {"flag": "-y, --yes", "help": "confirm download without prompting"},
            {"flag": "--dry-run",
             "help": "print the exact argv and endpoint without executing"},
            {"flag": "--json", "help": "print structured JSON"},
        ],
    },
    {
        "name": "models serve",
        "usage": "pedacito models serve MODEL [--runtime ollama|lemonade|llama.cpp] "
                 "[--port PORT] [--yes] [--dry-run] [--json]",
        "summary": "Consent-gated local model server launch via the process "
                   "registry (processes.start) or native runtime load, using "
                   "argv-only subprocesses (shell=False). Refuses without "
                   "--yes in non-interactive mode unless --dry-run is given.",
        "keywords": ["models serve", "start server", "serve model", "ollama",
                     "lemonade", "llama-server", "llama.cpp", "port"],
        "examples": [
            "pedacito models serve qwen2.5-coder:7b --runtime ollama --dry-run",
            "pedacito models serve Qwen2.5-Coder-7B-Instruct-GGUF "
            "--runtime lemonade --port 8000 --yes",
        ],
        "flags": [
            {"flag": "serve", "help": "start or load a local model server"},
            {"flag": "MODEL", "help": "model id or local GGUF path"},
            {"flag": "--runtime ollama|lemonade|llama.cpp",
             "help": "local runtime to launch"},
            {"flag": "--port PORT", "help": "loopback TCP port"},
            {"flag": "-y, --yes", "help": "confirm server launch without prompting"},
            {"flag": "--dry-run",
             "help": "print the exact argv and endpoint without executing"},
            {"flag": "--json", "help": "print structured JSON"},
        ],
    },
    {
        "name": "models pack",
        "usage": "pedacito models pack export|import|list [NAME_OR_FILE] "
                 "[--pack-profile NAME ...] [--out FILE] [--apply] [--json]",
        "summary": "Export, import and list shareable model profile packs. An "
                   "export writes the chosen profiles (and their calibration "
                   "cards) to one JSON file with credentials and secret-like "
                   "keys stripped. Import is a dry run unless --apply is given, "
                   "and only then writes the profiles and cards into the config.",
        "keywords": ["model pack", "models pack", "share models", "export models",
                     "import models", "profile pack", "calibration cards",
                     "team models", "portable profiles"],
        "examples": [
            "pedacito models pack list",
            "pedacito models pack export --pack-profile qwen-coder --out team-models.json",
            "pedacito models pack import team-models.json",
            "pedacito models pack import team-models.json --apply",
        ],
        "flags": [
            {"flag": "export", "help": "write the chosen profiles to a pack file"},
            {"flag": "import FILE", "help": "read a pack file (dry run by default)"},
            {"flag": "list", "help": "list packs in the user model-packs directory"},
            {"flag": "--pack-profile NAME",
             "help": "profile to include in an export; repeatable"},
            {"flag": "--out FILE",
             "help": "export destination (default: the user model-packs directory)"},
            {"flag": "--apply",
             "help": "with import: write the profiles and calibration cards"},
            {"flag": "--json", "help": "print structured JSON"},
        ],
        "notes": [
            "Credentials, API keys, tokens and passwords are never exported",
            "A pack that carries secret-like values is refused on import",
        ],
    },
    {
        "name": "setup",
        "usage": "pedacito setup [--offline BUNDLE_DIR] [--non-interactive] "
                 "[--runtime NAME] [--model ID] [--skip-smoke] [--yes] "
                 "[--dry-run] [--json]",
        "summary": "Guided first-run setup wizard: probes RAM, VRAM (labeled "
                   "unknown rather than 0 on Windows AMD/Intel), disk and "
                   "local runtimes; recommends tiny/small/medium models "
                   "offline; performs consent-gated pull/serve, writes "
                   "config, runs quick calibration and an optional smoke task. "
                   "--offline verifies an air-gapped bundle first, uses "
                   "discover=False and pins check_for_updates = false and "
                   "auto_refresh_model_catalog = false for zero network calls.",
        "keywords": ["setup", "wizard", "first run", "hardware probe",
                     "recommend", "vram unknown", "pull", "serve", "calibrate",
                     "offline", "air-gapped", "bundle", "no network"],
        "examples": [
            "pedacito setup",
            "pedacito setup --dry-run --json",
            "pedacito setup --non-interactive --runtime ollama "
            "--model qwen2.5-coder:7b --yes --skip-smoke",
            "pedacito setup --offline ./pedacito-offline --json",
        ],
        "flags": [
            {"flag": "--offline BUNDLE_DIR",
             "help": "verify this bundle, then configure zero-network mode"},
            {"flag": "--non-interactive", "help": "run without prompts"},
            {"flag": "--runtime NAME", "help": "preferred runtime"},
            {"flag": "--model ID", "help": "explicit model id"},
            {"flag": "--skip-smoke", "help": "skip the optional smoke task"},
            {"flag": "-y, --yes",
             "help": "confirm model pull/serve and config write"},
            {"flag": "--dry-run",
             "help": "probe and preview exact actions without executing"},
            {"flag": "--json", "help": "print structured JSON"},
        ],
        "common": True,
    },
    {
        "name": "bundle",
        "usage": "pedacito bundle create OUT_DIR [--include-wheels] [--json] "
                 "| pedacito bundle verify BUNDLE_DIR [--json]",
        "summary": "Build or verify an air-gapped offline bundle: Pedacito's "
                   "docs, EN/ES locale catalogs, parser grammar metadata, "
                   "prompt/model pack metadata and optional wheels, plus a "
                   "SHA-256 bundle-manifest.json. verify rejects traversal, "
                   "symlinks/junctions, missing or extra files and any digest "
                   "mismatch. Both actions are local-only.",
        "keywords": ["bundle", "offline", "air-gapped", "airgapped",
                     "manifest", "sha256", "verify", "wheels", "locales",
                     "parser metadata", "prompt packs", "no network"],
        "examples": [
            "pedacito bundle create ./pedacito-offline",
            "pedacito bundle create ./pedacito-offline --include-wheels "
            "--json",
            "pedacito bundle verify ./pedacito-offline",
            "pedacito setup --offline ./pedacito-offline --json",
        ],
        "flags": [
            {"flag": "create OUT_DIR", "help": "write the bundle and manifest"},
            {"flag": "verify BUNDLE_DIR",
             "help": "check schema, paths, links and SHA-256 digests"},
            {"flag": "--include-wheels",
             "help": "copy local .whl files from dist/ or wheelhouse/"},
            {"flag": "--json", "help": "print structured JSON"},
        ],
    },
    {
        "name": "profile",
        "usage": "pedacito profile [--show | --run | --reset] [--json]",
        "summary": "Show the vendor-neutral hardware snapshot (RAM/VRAM with a "
                   "source per number), the last cached speed probe and the "
                   "active auto-tune. --run forces one prefill/generation "
                   "probe; --reset drops cached measurements and turns off an "
                   "explicit auto_tune opt-in.",
        "keywords": ["profile", "profiling", "hardware snapshot", "auto tune",
                     "auto_tune", "vram", "ram", "nvidia-smi", "vm_stat",
                     "winapi", "prefill", "tokens per second", "confidence",
                     "kv cache", "footprint"],
        "examples": [
            "pedacito profile",
            "pedacito profile --show",
            "pedacito profile --run",
            "pedacito profile --reset",
            "pedacito profile --show --json --profile strata",
        ],
        "flags": [
            {"flag": "--show", "help": "snapshot + last probe + active tuning"},
            {"flag": "--run", "help": "force a speed/prefill probe now"},
            {"flag": "--reset", "help": "drop cached measurements and the "
                                        "auto_tune opt-in"},
            {"flag": "--json", "help": "print structured JSON"},
            {"flag": "--config FILE", "help": "use this config file"},
            {"flag": "--profile NAME", "help": "apply a profile block"},
        ],
    },
    {
        "name": "image",
        "usage": 'pedacito image PROMPT [--out FILE] [--size WxH] '
                 '[--steps N] [--seed N] [--profile NAME]',
        "summary": "Generate one image with a configured image-model "
                   "profile (modality = \"image\": Lemonade sd-cpp, Stable "
                   "Diffusion, Flux or a hosted image endpoint) and save it "
                   "inside the workspace, by default under "
                   ".pedacito/images/. No chat model is involved. The same "
                   "call is the /image slash command in the TUI and the "
                   "Project menu's Generate image dialog in the GUI.",
        "keywords": ["image", "generate image", "draw", "picture",
                     "stable diffusion", "flux", "sd-cpp", "lemonade",
                     "text to image", "image generation", "txt2img"],
        "examples": [
            'pedacito image "a lighthouse at dusk, watercolor"',
            'pedacito image "app icon, flat" --size 512x512 --steps 4 '
            '--out assets/icon.png',
            'pedacito image "a red fox" --seed 7 --json',
        ],
        "flags": [
            {"flag": "PROMPT", "help": "description of the image"},
            {"flag": "--out FILE",
             "help": "output path inside the workspace (default "
                     ".pedacito/images/...)"},
            {"flag": "--size WxH",
             "help": "dimensions, e.g. 1024x1024 (default image_default_size)"},
            {"flag": "--steps N",
             "help": "diffusion steps (default image_default_steps; 0 = "
                     "the server's own)"},
            {"flag": "--cfg-scale F", "help": "classifier-free guidance scale"},
            {"flag": "--seed N", "help": "random seed for reproducible output"},
            {"flag": "--negative TEXT", "help": "what to avoid"},
            {"flag": "--profile NAME", "help": "image profile to use"},
            {"flag": "--json", "help": "print the result as a JSON object"},
        ],
        "notes": [
            "Needs an image profile: modality = \"image\" on the profile "
            "(auto-detected by models scan) and image_profile naming it; "
            "empty image_profile uses the first image profile found",
            "allow_image_gen = true additionally exposes the generate_image "
            "agent action; it is an execution switch, ignored from a "
            "project's own config until pedacito trust",
            "pedacito calibrate on an image profile runs a single 512x512 "
            "readiness probe instead of the text probes",
        ],
    },
    {
        "name": "rename",
        "usage": "pedacito rename OLD NEW [--file PATH] [--strings] "
                 "[--include-labels] [--apply] [--root DIR]",
        "summary": "Rename a symbol across the project without a model call: "
                   "Python identifiers move through the real tokenizer, "
                   "JavaScript/TypeScript/Go/Rust through tree-sitter "
                   "identifier nodes, so strings and comments that merely "
                   "contain the old name are never touched by default. "
                   "--strings also renames whole-word occurrences inside "
                   "string literals (comments stay untouched); "
                   "--include-labels is the narrow middle option that moves "
                   "only test-label strings (test/it/describe/suite). Default "
                   "is a dry-run diff preview; --apply writes and snapshots "
                   "the originals, so restore undoes it.",
        "keywords": ["rename", "refactor", "symbol", "identifier", "variable",
                     "function name", "rename across files", "rename strings",
                     "string literals", "test labels"],
        "examples": [
            "pedacito rename apply_discount discounted_price",
            "pedacito rename apply_discount discounted_price --file pkg/core.py",
            "pedacito rename apply_discount discounted_price --strings",
            "pedacito rename toggleStep flipStep --include-labels",
            "pedacito rename apply_discount discounted_price --apply --root .",
            "pedacito restore . --dry-run",
        ],
        "flags": [
            {"flag": "OLD", "help": "the existing identifier"},
            {"flag": "NEW", "help": "the new identifier"},
            {"flag": "--file PATH",
             "help": "scope: that file plus the files importing it "
                     "(default: all indexed project source)"},
            {"flag": "--strings",
             "help": "also rename whole-word occurrences inside string "
                     "literals (test labels, docs that name the API); "
                     "comments stay untouched"},
            {"flag": "--include-labels",
             "help": "also rename test-label strings only (the first "
                     "argument of test/it/describe/suite); every other "
                     "string literal stays untouched"},
            {"flag": "--apply",
             "help": "write the rename (default: dry-run with diffs)"},
            {"flag": "--root DIR", "help": "project root (default: cwd)"},
        ],
    },
    {
        "name": "codemod",
        "usage": "pedacito codemod list [PROJECT] | pedacito codemod "
                 "[preview] RECIPE --file FILE [--symbol SYMBOL] "
                 "[--option KEY=VALUE ...] [PROJECT] | pedacito codemod "
                 "apply RECIPE --file FILE [--symbol SYMBOL] "
                 "[--option KEY=VALUE ...] [--allow-write] [PROJECT]",
        "summary": "Run one deterministic codemod recipe from the catalog: "
                   "add/remove import, print-to-logger, extract a constant, "
                   "add an annotation, add/remove a parameter, wrap a body in "
                   "try/except or a context manager, move a symbol or file, "
                   "replace a deprecated name, or add a re-export. Every "
                   "recipe uses the Python AST/tokenizer, refuses ambiguous "
                   "bindings and unsupported languages instead of guessing, "
                   "re-parses each output and preserves comments, encoding "
                   "and line endings. list and preview never write; preview "
                   "is the default action. apply needs allow_write (pass "
                   "--allow-write for this one command, or set allow_write = "
                   "true in the user config), the write policy and the normal "
                   "snapshots, and lands as one atomic transaction -- partially "
                   "written trees never survive. The same catalog is the "
                   "agent's gated codemod action.",
        "keywords": ["codemod", "recipe", "refactor", "add import",
                     "remove import", "print logging", "logger",
                     "extract constant", "annotation", "type hint",
                     "add parameter", "remove parameter", "try except",
                     "context manager", "move symbol", "move file",
                     "deprecated", "re-export", "reexport", "mechanical edit",
                     "deterministic refactor", "diff preview"],
        "examples": [
            "pedacito codemod list .",
            "pedacito codemod preview add_import --file app.py "
            "--option module=typing --option name=Any",
            "pedacito codemod add_import --file app.py --option module=os",
            "pedacito codemod print_to_logger --file app.py",
            "pedacito codemod apply print_to_logger --file app.py --root .",
            "pedacito codemod apply add_param --file pkg/core.py "
            "--symbol f --option name=retries --option default=3",
            "pedacito codemod apply print_to_logger --file app.py --allow-write",
        ],
        "flags": [
            {"flag": "list", "help": "print the recipe catalog with option "
                                     "names, symbol role and languages"},
            {"flag": "preview", "help": "show unified diffs and write nothing "
                                        "(default when the action is omitted)"},
            {"flag": "apply", "help": "write through one atomic, snapshotted "
                                      "transaction (needs allow_write)"},
            {"flag": "--allow-write", "help": "with apply: the explicit CLI "
                                              "opt-in, like ask --apply; safe "
                                              "mode still refuses"},
            {"flag": "RECIPE", "help": "recipe id from `pedacito codemod "
                                       "list`; path separators are refused"},
            {"flag": "--file FILE", "help": "project-relative source file the "
                                            "recipe targets; traversal and "
                                            "escaping links are refused"},
            {"flag": "--symbol SYMBOL", "help": "recipe-specific target symbol "
                                               "(empty when the recipe ignores "
                                               "it)"},
            {"flag": "--option KEY=VALUE",
             "help": "recipe option, repeatable; parsed as data, never as a "
                     "command"},
            {"flag": "PROJECT", "help": "the project (default: current "
                                        "directory)"},
            {"flag": "--root DIR", "help": "project root"},
            {"flag": "--config FILE", "help": "use this config file as well"},
            {"flag": "--profile NAME", "help": "apply a profile block"},
        ],
        "notes": [
            "preview/list are read-only: no index build, backup, checkpoint "
            "or source write",
            "apply writes only with allow_write = true and an allowing write "
            "policy; protected, sensitive and task-allowlisted paths refuse "
            "before anything is staged",
            "every changed file keeps its encoding, BOM and line endings; "
            "each result is re-parsed and a syntax break refuses the whole "
            "batch",
            "an unmatched or ambiguous symbol/binding refuses instead of "
            "guessing; recipes that are catalogued but unverified report "
            "`unverified`, not green",
            "the agent `codemod` action exposes the same catalog with "
            "operation=list|preview|apply and the same request fields",
            "no subprocess or shell is involved: KEY=VALUE and JSON options "
            "are data",
        ],
    },
    {
        "name": "restore",
        "usage": "pedacito restore PROJECT [--list | --snapshot NAME] [--dry-run]",
        "summary": "Undo an --apply run by copying a backup snapshot back over "
                   "the working tree.",
        "keywords": ["undo", "backup", "revert", "rollback", "snapshot",
                     "restore"],
        "examples": [
            "pedacito restore . --list",
            "pedacito restore . --dry-run",
            "pedacito restore .",
            "pedacito restore . --snapshot 20260830-020724",
            "pedacito restore . --delete-created",
        ],
        "flags": [
            {"flag": "PATH...", "help": "the project (default: .)"},
            {"flag": "--snapshot NAME",
             "help": "which snapshot; default is the newest"},
            {"flag": "--list", "help": "list snapshots and exit"},
            {"flag": "--dry-run", "help": "show what would be restored"},
            {"flag": "--delete-created",
             "help": "also delete files that run created"},
            {"flag": "--root DIR", "help": "project root"},
            {"flag": "--config FILE", "help": "use this config file as well"},
        ],
    },
    {
        "name": "undo",
        "usage": "pedacito undo [PROJECT] [--list]",
        "summary": "Undo the last run: restore the workspace to the state "
                   "immediately before the active checkpoint (or the newest "
                   "backup snapshot on older projects).",
        "keywords": ["undo", "revert", "last run", "checkpoint", "rollback"],
        "examples": [
            "pedacito undo .",
            "pedacito undo . --list",
        ],
        "flags": [
            {"flag": "PATH...", "help": "the project (default: .)"},
            {"flag": "--root DIR", "help": "project root"},
            {"flag": "--list", "help": "show the checkpoint tree instead"},
        ],
    },
    {
        "name": "checkpoints",
        "usage": "pedacito checkpoints PROJECT [--limit N] [--json]",
        "summary": "List the time-travel checkpoint tree: ids, parents, "
                   "timestamps, modes, prompts and changed-file counts.",
        "keywords": ["checkpoint", "timeline", "history", "snapshot",
                     "time travel", "branch"],
        "examples": [
            "pedacito checkpoints .",
            "pedacito checkpoints . --limit 10",
            "pedacito checkpoints . --json",
        ],
        "flags": [
            {"flag": "PATH...", "help": "the project (default: .)"},
            {"flag": "--root DIR", "help": "project root"},
            {"flag": "--limit N", "help": "show only the newest N checkpoints"},
            {"flag": "--json", "help": "print structured metadata"},
        ],
    },
    {
        "name": "tree",
        "usage": "pedacito tree [PROJECT] [--session ID] [--ascii] [--json]",
        "summary": "Render the branching session tree (SessionStore): every "
                   "session, its branches, turn ids and checkpoint links. "
                   "--session shows one session; --ascii uses cp1252-safe "
                   "connectors; --json prints the tree and sessions as JSON. "
                   "Before the first ask/chat run (no sessions.db yet) it "
                   "lists the legacy .pedacito/sessions/*.md logs and the "
                   "checkpoint count instead of claiming no history.",
        "keywords": ["session tree", "branching session", "sessions",
                     "session store", "resume session", "fork branch",
                     "legacy sessions"],
        "examples": [
            "pedacito tree .",
            "pedacito tree . --session ses_abc123",
            "pedacito tree . --ascii",
            "pedacito tree . --json",
        ],
        "flags": [
            {"flag": "PATH...", "help": "the project (default: .)"},
            {"flag": "--session ID", "help": "show one session (default: newest)"},
            {"flag": "--ascii", "help": "ASCII-only tree connectors (Windows cp1252)"},
            {"flag": "--json", "help": "print the tree and sessions as JSON"},
        ],
        "notes": [
            "TUI /tree renders the active tree; /fork, /clone and /rewind "
            "branch, copy a lineage or restore a linked checkpoint",
            "chat --resume [ID] resumes a matching SessionStore chat; "
            "ask --continue resumes the newest ask context",
        ],
    },
    {
        "name": "export",
        "usage": "pedacito export [SESSION|last] [PROJECT] [--format|--fmt html|md|json] [--out FILE] [--include-artifacts]",
        "summary": "Export one session log with secrets masked, as Markdown, JSON "
                   "or a self-contained HTML page (no scripts, no external "
                   "resources). --fmt is an alias for --format. --out writes "
                   "inside the project only. "
                   "--include-artifacts embeds the project's saved review "
                   "artifacts: SVG as data: images, HTML as escaped source.",
        "keywords": ["export", "share session", "session report", "html export",
                     "redacted export", "session log", "save session"],
        "examples": [
            "pedacito export last .",
            "pedacito export last . --format html --out session.html",
            "pedacito export last . --fmt html --out session.html",
            "pedacito export 20260101-120000 . --format json",
        ],
        "flags": [
            {"flag": "SESSION", "help": "session log name, or last (default)"},
            {"flag": "PATH", "help": "the project (default: .)"},
            {"flag": "--format FMT, --fmt FMT", "help": "html, md or json (default md)"},
            {"flag": "--out FILE", "help": "write to FILE inside the project instead of printing"},
            {"flag": "--include-artifacts", "help": "embed saved review artifacts (html or json only)"},
            {"flag": "--root DIR", "help": "project root"},
        ],
    },
    {
        "name": "context",
        "usage": "pedacito context [PROJECT] [--task TEXT] [--json]",
        "summary": "Show what the next task would load: the repo brief, the map "
                   "tier, instructions, path-scoped nested instructions, rules, "
                   "matched skills and memory, with token estimates and the "
                   "active prompt profile. With --task, paths named in the task "
                   "(or indexed paths they match) contribute their nested "
                   "AGENTS.md/CLAUDE.md/GEMINI.md instructions as "
                   "`nested_instructions`. Offline; makes no model call.",
        "keywords": ["context", "what gets loaded", "prompt context", "brief",
                     "token estimate", "prompt profile", "skills matched",
                     "nested instructions", "path-scoped instructions"],
        "examples": [
            "pedacito context .",
            "pedacito context . --task \"add a retry to the fetcher\"",
            "pedacito context . --task \"update web/app.py\" --json",
        ],
        "flags": [
            {"flag": "PATH...", "help": "the project (default: .)"},
            {"flag": "--task TEXT", "help": "task text: shows matching skills "
                                            "and nested instructions for the "
                                            "paths it names"},
            {"flag": "--json", "help": "print structured JSON, including "
                                       "nested_instructions"},
        ],
    },
    {
        "name": "history",
        "usage": "pedacito history [PROJECT] [--limit N] [--search QUERY] [--json]",
        "summary": "One timeline of session logs and checkpoints, newest first, "
                   "with redacted LLM token and cost totals from the event logs.",
        "keywords": ["history", "timeline", "sessions", "usage", "cost totals",
                     "tokens used", "what happened"],
        "examples": [
            "pedacito history .",
            "pedacito history . --limit 5",
            "pedacito history . --search retry --json",
        ],
        "flags": [
            {"flag": "PATH...", "help": "the project (default: .)"},
            {"flag": "--limit N", "help": "show only the newest N entries (0 = all; default 20)"},
            {"flag": "--search QUERY", "help": "keep entries containing QUERY"},
            {"flag": "--json", "help": "print structured JSON"},
        ],
    },
    {
        "name": "checkout",
        "usage": "pedacito checkout ID [PROJECT] [--file PATH]",
        "summary": "Restore the whole workspace, or one file, from a "
                   "checkpoint. The restored checkpoint becomes the active "
                   "head, so the next run branches from it.",
        "keywords": ["checkout", "restore checkpoint", "time travel",
                     "branch", "undo"],
        "examples": [
            "pedacito checkout cp_0003_a1b2c3 .",
            "pedacito checkout cp_0003 . --file app.py",
        ],
        "flags": [
            {"flag": "ID", "help": "checkpoint id; a unique prefix works"},
            {"flag": "PATH...", "help": "the project (default: .)"},
            {"flag": "--root DIR", "help": "project root"},
            {"flag": "--file PATH",
             "help": "restore only this file; repeatable"},
        ],
    },
    {
        "name": "recover",
        "usage": "pedacito recover list [PROJECT] | pedacito recover "
                 "resume|rollback|cleanup TASK_ID [PROJECT] [--apply]",
        "summary": "List interrupted task journals by their UUID and preview "
                   "or apply a recovery action. Everything is read-only "
                   "without --apply; resume and cleanup refuse when Pedacito "
                   "cannot prove a durable boundary or authoritative "
                   "ownership.",
        "keywords": ["recover", "recovery", "interrupted task", "crashed run",
                     "journal", "wal", "resume", "rollback", "cleanup",
                     "task id", "uuid", "legacy journal"],
        "examples": [
            "pedacito recover list .",
            "pedacito recover rollback 6f1c... .",
            "pedacito recover rollback 6f1c... . --apply",
            "pedacito recover resume 6f1c... .",
            "pedacito recover cleanup 6f1c... .",
        ],
        "flags": [
            {"flag": "list | resume | rollback | cleanup",
             "help": "list is read-only; the others preview by default"},
            {"flag": "TASK_ID", "help": "the journal UUID from recover list; "
                                        "legacy titles are read-only"},
            {"flag": "PATH...", "help": "the project (default: .)"},
            {"flag": "--root DIR", "help": "project root"},
            {"flag": "--apply", "help": "perform a safely bound rollback; "
                                        "without it nothing is written"},
        ],
    },
    {
        "name": "import",
        "usage": "pedacito import {claude,opencode,pi,cursor} [PROJECT] "
                 "[--apply] [--overwrite] [--json]",
        "summary": "Preview supported assistant instructions, commands, skills, "
                   "rules and hook proposals. Read-only unless --apply is given; "
                   "imported hooks are inert and untrusted.",
        "keywords": ["import", "migrate", "claude code", "opencode", "pi",
                     "cursor", "instructions", "commands", "skills", "hooks",
                     "dry run"],
        "examples": [
            "pedacito import claude .",
            "pedacito import opencode . --apply",
            "pedacito import cursor . --apply --overwrite --json",
        ],
        "flags": [
            {"flag": "SOURCE", "help": "claude, opencode, pi or cursor"},
            {"flag": "PROJECT", "help": "the project (default: .)"},
            {"flag": "--apply", "help": "write the previewed files"},
            {"flag": "--overwrite",
             "help": "replace existing target files (only with --apply)"},
            {"flag": "--json", "help": "print the plan and result as JSON"},
        ],
        "notes": [
            "The default preview writes nothing. Existing files are skipped "
            "unless --overwrite is passed.",
            "Imported hooks are commented proposals only. They are never "
            "activated or executed by import.",
        ],
    },
    {
        "name": "reset",
        "usage": "pedacito reset PROJECT [--dry-run] [--keep-memory] "
                 "[--reindex]",
        "summary": "Wipe this project's Pedacito state (index, plans, caches, "
                   "sessions, backups); code and config files are untouched. "
                   "This is not a config reset.",
        "keywords": ["wipe project state", "clear index", "clean", "start over",
                     "not config"],
        "examples": [
            "pedacito reset . --dry-run",
            "pedacito reset . --yes",
            "pedacito reset . --keep-memory --keep-config",
            "pedacito reset . --reindex",
        ],
        "flags": [
            {"flag": "PATH...", "help": "the project (default: .)"},
            {"flag": "--root DIR", "help": "project root"},
            {"flag": "--dry-run", "help": "show what would be removed"},
            {"flag": "-y, --yes", "help": "do not ask for confirmation"},
            {"flag": "--keep-memory", "help": "keep .pedacito/memory.md"},
            {"flag": "--keep-config, --keep-authored",
             "help": "keep authored rules, skills, prompts and instructions"},
            {"flag": "--force",
             "help": "also remove git worktrees under .pedacito/worktrees"},
            {"flag": "--reindex", "help": "rebuild the index after the wipe"},
            {"flag": "--no-summaries",
             "help": "with --reindex: static index only (no model calls)"},
            {"flag": "--url URL", "help": "server URL (with --reindex)"},
            {"flag": "--model ID", "help": "model id (with --reindex)"},
            {"flag": "--config FILE", "help": "use this config file as well"},
            {"flag": "--profile NAME", "help": "apply a profile block"},
        ],
    },
    {
        "name": "prune",
        "usage": "pedacito prune PROJECT [--keep-sessions N] [--keep-backups N] "
                 "[--dry-run]",
        "summary": "Delete old sessions, backups and event files and trim "
                   "log.txt.",
        "keywords": ["cleanup", "retention", "delete old", "logs", "backups"],
        "examples": [
            "pedacito prune . --dry-run",
            "pedacito prune . --keep-sessions 50 --keep-backups 20",
        ],
        "flags": [
            {"flag": "PATH...", "help": "the project (default: .)"},
            {"flag": "--keep-sessions N", "help": "keep the newest N sessions"},
            {"flag": "--keep-backups N", "help": "keep the newest N backups"},
            {"flag": "--dry-run", "help": "show what would be deleted"},
            {"flag": "--root DIR", "help": "project root"},
            {"flag": "--config FILE", "help": "use this config file as well"},
            {"flag": "--profile NAME", "help": "apply a profile block"},
        ],
    },
    {
        "name": "eval",
        "usage": "pedacito eval [--task ID] [--out FILE] [--baseline FILE] "
                 "[--scorecard FILE]",
        "summary": "Score the harness on built-in fixture repos (locate "
                   "precision, edit success, tokens, cache hits). With "
                   "--scorecard it also writes a schema-v2 scorecard, the "
                   "comparable artifact for `pedacito bench compare`.",
        "keywords": ["benchmark", "score", "harness", "baseline", "regression",
                     "scorecard"],
        "examples": [
            "pedacito eval --list",
            "pedacito eval --out report.json",
            "pedacito eval --task locate_symbol --task edit_small",
            "pedacito eval --baseline old-report.json --max-token-growth 0.2",
            "pedacito eval --seed 1 --scorecard card-before.json",
        ],
        "flags": [
            {"flag": "--task ID", "help": "run only this task id; repeatable"},
            {"flag": "--out FILE", "help": "write the JSON report here"},
            {"flag": "--scorecard FILE",
             "help": "write a schema-v2 scorecard; needs --seed or --repeats "
                     "greater than 1 and the full task set"},
            {"flag": "--baseline FILE",
             "help": "A/B gate against an earlier --out report"},
            {"flag": "--max-token-growth FRAC",
             "help": "allowed token growth vs baseline (default 0.20)"},
            {"flag": "--max-time-growth FRAC",
             "help": "allowed wall-time growth vs baseline (default 0.50)"},
            {"flag": "--repeats N",
             "help": "run the whole task set N times"},
            {"flag": "--seed S", "help": "base sampler seed for repeats"},
            {"flag": "--list", "help": "list tasks and exit"},
            {"flag": "--url URL", "help": "server URL"},
            {"flag": "--model ID", "help": "model id"},
            {"flag": "--config FILE", "help": "use this config file"},
            {"flag": "--profile NAME", "help": "apply a profile block"},
            {"flag": "--root DIR", "help": "project root"},
        ],
    },
    {
        "name": "gui",
        "usage": "pedacito gui [PROJECT] [--profile NAME] [--port N] [--no-open] "
                 "[--browser | --desktop]",
        "summary": "Open the local browser control panel (127.0.0.1 only), or the "
                   "optional native pywebview desktop shell when `pedacito[desktop]` "
                   "is installed (falls back to the browser GUI automatically).",
        "keywords": ["browser", "interface", "ui", "control panel", "web",
                     "desktop", "pywebview", "native window", "webview"],
        "examples": [
            "pedacito gui",
            "pedacito gui .",
            "pedacito gui /path/to/project --profile qwen --port 8756",
            "pedacito gui . --no-open",
            "pedacito gui . --desktop",
            "pedacito gui . --browser",
        ],
        "flags": [
            {"flag": "PROJECT",
             "help": "project folder to open at startup"},
            {"flag": "--profile NAME", "help": "model profile for that project"},
            {"flag": "--port N", "help": "fixed port (default: OS-chosen)"},
            {"flag": "--no-open",
             "help": "print the URL instead of opening a browser"},
            {"flag": "--browser",
             "help": "open the legacy browser GUI even when pywebview is "
                     "installed"},
            {"flag": "--desktop",
             "help": "request the native pywebview desktop shell (falls back "
                     "to the browser GUI if unavailable)"},
            {"flag": "--lang {en,es}",
             "help": "interface language for the GUI (also the EN | ES "
                     "top-bar switcher)"},
        ],
    },
    {
        "name": "map",
        "usage": "pedacito map PROJECT [--tier auto|cards|dirs|flat|ranked] "
                 "[-t TASK]",
        "summary": "Print the index/map exactly as the model would receive it.",
        "keywords": ["index map", "print map", "tiers"],
        "examples": [
            "pedacito map .",
            "pedacito map . --tier cards",
            'pedacito map . -t "fix the retry policy"',
        ],
        "flags": [
            {"flag": "--tier auto|cards|dirs|flat|ranked",
             "help": "map rendering tier"},
            {"flag": "-t, --task TEXT",
             "help": "rank the map for this task"},
        ],
        "common": True,
    },
    {
        "name": "files",
        "usage": "pedacito files PROJECT",
        "summary": "Show which files would be indexed, and why (ignored files "
                   "and reasons included).",
        "keywords": ["select files", "ignored", "what is indexed"],
        "examples": ["pedacito files ."],
        "flags": [],
        "common": True,
    },
    {
        "name": "cost",
        "usage": "pedacito cost PROJECT [--tps 25]",
        "summary": "Estimate indexing cost without spending it.",
        "keywords": ["cost", "tokens", "estimate", "price"],
        "examples": ["pedacito cost . --tps 25"],
        "flags": [
            {"flag": "--tps N", "help": "your tokens per second (default 25)"},
        ],
        "common": True,
    },
    {
        "name": "how",
        "usage": 'pedacito how "QUESTION" [--offline] [--json]',
        "summary": "Ask how to use Pedacito. Searches the built-in CLI, GUI "
                   "and setting reference; works without a model with "
                   "--offline.",
        "keywords": ["help", "documentation", "how to", "guide", "offline"],
        "examples": [
            'pedacito how "how do I disable thinking?"',
            'pedacito how --offline "how do I import models?"',
            'pedacito how -q "how do I reset my config?" --json',
        ],
        "flags": [
            {"flag": "QUESTION",
             "help": "your question; omit for an interactive prompt"},
            {"flag": "-q, --question TEXT", "help": "alternative to positional"},
            {"flag": "--offline, --no-model, --fast",
             "help": "deterministic answer only; no model server needed"},
            {"flag": "--json",
             "help": "print structured matches plus the formatted answer"},
            {"flag": "--url URL, --server URL", "help": "server base URL override"},
            {"flag": "--api-key KEY", "help": "API key override"},
            {"flag": "--model ID", "help": "model id override"},
            {"flag": "--vram GB, --vram-gb GB", "help": "GPU VRAM in whole gigabytes"},
            {"flag": "--config FILE", "help": "use this config file as well"},
            {"flag": "--profile NAME", "help": "apply a profile block"},
        ],
    },
    {
        "name": "worktree",
        "usage": "pedacito worktree create|list|remove NAME [--base REV]",
        "summary": "Create, list or remove an isolated git worktree for risky "
                   "runs.",
        "keywords": ["git worktree", "isolated branch", "sandbox branch"],
        "examples": [
            "pedacito worktree create risky",
            "pedacito worktree list",
            "pedacito worktree remove risky --force",
        ],
        "flags": [
            {"flag": "create|list|remove", "help": "the action"},
            {"flag": "NAME", "help": "worktree name"},
            {"flag": "--root DIR", "help": "the repository"},
            {"flag": "--base REV",
             "help": "commit/branch for a new worktree (default HEAD)"},
            {"flag": "--force",
             "help": "with remove: discard modified/untracked files"},
        ],
    },
    {
        "name": "workflow",
        "usage": "pedacito workflow list|validate|run|resume|status "
                 "[TARGET] [--root DIR] [--json]",
        "summary": "Run declarative, resumable agent workflow DAGs from "
                   ".pedacito/workflows/*.toml|yaml: personas, goal loops, "
                   "bounded parallel subagents and blackboard handoffs, with "
                   "one shared cost/time budget and atomic checkpoints.",
        "keywords": ["workflow", "dagger", "dag", "agent team", "multi-agent",
                     "orchestration", "persona", "goal loop", "resume",
                     "blackboard", "handoff", "parallel subagents"],
        "examples": [
            "pedacito workflow list --personas",
            "pedacito workflow validate review-loop",
            "pedacito workflow run review-loop",
            "pedacito workflow status wf_abc123",
            "pedacito workflow resume wf_abc123",
        ],
        "flags": [
            {"flag": "list", "help": "list specs; --personas also lists personas"},
            {"flag": "validate TARGET...", "help": "check duplicate ids, "
                                                   "unknown deps and cycles"},
            {"flag": "run TARGET", "help": "run a spec (persisted per node)"},
            {"flag": "resume RUN_ID", "help": "resume a run, skipping done nodes"},
            {"flag": "status [RUN_ID]", "help": "show a run or the newest one"},
            {"flag": "--root DIR", "help": "project root (default: current dir)"},
            {"flag": "--json", "help": "print one JSON object"},
        ],
        "notes": [
            "Specs are inert TOML or a pure-stdlib YAML subset; nothing is "
            "evaluated or imported from the document",
            "A persona can only narrow permission_mode, approval_policy, "
            "tools and budgets",
            "Mutating nodes in workspace-write or danger mode, with "
            "approval_policy = \"never\" or sandbox_strict, are refused unless "
            "an OS sandbox is active (D14); read-only persona nodes are not",
        ],
    },
    {
        "name": "workspace",
        "usage": "pedacito workspace init|list|status|index [--root DIR] [--json]",
        "summary": "Coordinate a multi-repo / monorepo workspace. In-tree "
                   "members are auto-discovered from pyproject.toml, "
                   "package.json workspaces, Cargo.toml [workspace] and "
                   "go.work; external sibling roots come from "
                   ".pedacito/workspace.toml (trusted only) or the user "
                   "config's workspace_roots. Each root is indexed "
                   "separately and cross-repo imports/symbols resolve through "
                   "repo-qualified alias::rel keys. Per-package policies can "
                   "only narrow the workspace policy.",
        "keywords": ["workspace", "monorepo", "multi-repo", "monorepo member",
                     "cross-repo", "workspace roots", "workspace manifest",
                     "workspace.toml", "alias", "policy narrowing",
                     "package discovery"],
        "examples": [
            "pedacito workspace list",
            "pedacito workspace list --json",
            "pedacito workspace init",
            "pedacito workspace status",
            "pedacito workspace index",
        ],
        "flags": [
            {"flag": "init", "help": "write a starter .pedacito/workspace.toml"},
            {"flag": "list", "help": "list discovered roots"},
            {"flag": "status", "help": "show each root's index status"},
            {"flag": "index", "help": "build/load every root's index"},
            {"flag": "--root DIR", "help": "project root (default: current dir)"},
            {"flag": "--json", "help": "print one JSON object"},
            {"flag": "--force", "help": "init: overwrite an existing manifest"},
        ],
        "notes": [
            "External roots are ignored unless the manifest is trusted "
            "(pedacito trust); an untrusted .pedacito/workspace.toml can "
            "never mount an out-of-tree directory",
            "A package's policy.toml (and read_only) can only NARROW the "
            "workspace policy, never widen it",
            "Every path inside a root is strictly contained; escaping "
            "symlinks/junctions are skipped, never followed",
        ],
    },
    {
        "name": "diagnose",
        "usage": "pedacito diagnose [DIR] [--root DIR] [--file FILE]",
        "summary": "Run the project's detected linter/typechecker.",
        "keywords": ["lint", "typecheck", "static analysis"],
        "examples": ["pedacito diagnose .", "pedacito diagnose . --file app.py"],
        "flags": [
            {"flag": "--root DIR", "help": "the project"},
            {"flag": "--file FILE", "help": "restrict to one project file"},
        ],
    },
    {
        "name": "diag",
        "usage": "pedacito diag [PATH] [--root DIR] [--file FILE]",
        "summary": "Alias for `pedacito diagnose`: run the project's detected "
                   "linter/typechecker.",
        "keywords": ["diag", "lint", "typecheck", "static analysis", "alias"],
        "examples": ["pedacito diag .", "pedacito diag . --file app.py"],
        "flags": [
            {"flag": "--root DIR", "help": "the project"},
            {"flag": "--file FILE", "help": "restrict to one project file"},
        ],
    },
    {
        "name": "commit",
        "usage": "pedacito commit [PATH] [--all] [-m MSG] [--no-model] [-y] "
                 "[--allow-secrets]",
        "summary": "Review the staged diff and create a local git commit. The "
                   "message is drafted by the active model (or deterministically "
                   "with --no-model). A secret pre-flight scan runs on the "
                   "staged diff before every commit and refuses a match unless "
                   "--allow-secrets is given. It never pushes and never "
                   "force-pushes.",
        "keywords": ["commit", "git commit", "commit message", "stage", "staged",
                     "secret scan", "secrets", "gitops", "guided git", "local commit"],
        "examples": [
            "pedacito commit . --all -m \"fix retry backoff\"",
            "pedacito commit . --no-model -y",
            "pedacito commit . --all --profile fast",
        ],
        "flags": [
            {"flag": "PATH...", "help": "the project (default: .)"},
            {"flag": "--root DIR", "help": "project root"},
            {"flag": "--all", "help": "stage every change first (git add -A)"},
            {"flag": "-m, --message MSG",
             "help": "use this message instead of drafting one"},
            {"flag": "--no-model",
             "help": "draft the message deterministically, with no model call"},
            {"flag": "-y, --yes", "help": "commit without asking for confirmation"},
            {"flag": "--allow-secrets",
             "help": "commit even when the staged diff matches a secret pattern "
                     "(explicit override)"},
            {"flag": "--config FILE", "help": "use this config file as well"},
            {"flag": "--profile NAME", "help": "apply a profile block"},
        ],
        "notes": [
            "nothing here pushes: the commit stays local until you push it yourself",
            "argv-only git calls; no shell is involved",
            "the TUI twin is /git; the GUI twin is the Git drawer",
        ],
    },
    {
        "name": "pr",
        "usage": "pedacito pr [PATH] [--base BRANCH] [--draft] [--title T] "
                 "[--body B] [--dry-run] [-y] [--no-model] [--watch [--pr NUM]]",
        "summary": "Draft a pull request title and body from the branch's commits "
                   "and open it with the GitHub CLI (gh). It never pushes the "
                   "branch itself and never force-pushes; --dry-run prints the "
                   "draft and never calls gh. --watch polls CI checks and review "
                   "comments and stages bounded fixes in an isolated worktree.",
        "keywords": ["pr", "pull request", "gh", "github", "draft pr", "open pr",
                     "merge request", "review request", "guided git",
                     "pr watch", "ci watch", "auto fix"],
        "examples": [
            "pedacito pr . --base main --draft",
            "pedacito pr . --dry-run",
            "pedacito pr . --title \"Retry backoff\" --body \"Adds jitter\" -y",
        ],
        "flags": [
            {"flag": "PATH...", "help": "the project (default: .)"},
            {"flag": "--root DIR", "help": "project root"},
            {"flag": "--base BRANCH", "help": "base branch (default: main)"},
            {"flag": "--draft", "help": "open the pull request as a draft"},
            {"flag": "--title TEXT", "help": "use this title instead of drafting one"},
            {"flag": "--body TEXT", "help": "use this body instead of drafting one"},
            {"flag": "--dry-run",
             "help": "print the drafted title and body; never call gh"},
            {"flag": "-y, --yes", "help": "open the pull request without confirming"},
            {"flag": "--no-model",
             "help": "draft the title and body deterministically, no model call"},
            {"flag": "--watch",
             "help": "poll CI checks and review comments; stage fixes in an "
                     "isolated worktree (never pushes)"},
            {"flag": "--pr NUM", "help": "pull request for --watch"},
            {"flag": "--interval SECONDS", "help": "seconds between --watch polls"},
            {"flag": "--max-cycles N", "help": "bound the --watch poll/fix cycles"},
            {"flag": "--max-cost USD", "help": "spend cap for each --watch fix"},
            {"flag": "--once", "help": "with --watch: poll exactly once"},
            {"flag": "--json", "help": "print the result as JSON"},
            {"flag": "--config FILE", "help": "use this config file as well"},
            {"flag": "--profile NAME", "help": "apply a profile block"},
        ],
        "notes": [
            "push the branch first yourself: pr opens the pull request, it does "
            "not publish your commits",
            "the TUI twin is /git; the GUI twin is the Git drawer",
            "--watch never pushes: it stages fixes in an isolated worktree "
            "and writes a redacted proposal under .pedacito/pr_watch/",
        ],
    },
    {
        "name": "issue",
        "usage": "pedacito issue REF [PROJECT] [--apply] [--branch NAME] "
                 "[--draft] [--dry-run] [--json]",
        "summary": "Read a GitHub issue with gh, turn it into a bounded task, "
                   "optionally create a local branch, and run one implementation "
                   "task. It never pushes and never opens a pull request; "
                   "--draft only prepares a PR title and body for you.",
        "keywords": ["issue", "github issue", "issue to pr", "triage",
                     "ci", "automation", "gh", "branch", "implementation task"],
        "examples": [
            "pedacito issue 42 . --dry-run",
            "pedacito issue 42 . --branch fix-42 --apply",
            "pedacito issue 42 . --draft --json",
        ],
        "flags": [
            {"flag": "REF", "help": "issue number or URL"},
            {"flag": "PROJECT", "help": "the project (default: .)"},
            {"flag": "--apply", "help": "apply the implementation edits"},
            {"flag": "--branch NAME", "help": "create or switch to this branch"},
            {"flag": "--draft", "help": "prepare a draft PR title and body "
                                        "(never opens it)"},
            {"flag": "--dry-run", "help": "print the task; no branch, model "
                                          "call or write"},
            {"flag": "--no-model", "help": "prepare the task without a model run"},
            {"flag": "--json", "help": "print the result as JSON"},
        ],
        "notes": [
            "every gh/git call is argv-only with no shell",
            "nothing is pushed: the branch and edits stay local for review",
        ],
    },
    {
        "name": "review",
        "usage": "pedacito review [PROJECT] [--base BRANCH] [--pr NUM] "
                 "[--post] [--dry-run] [--json]",
        "summary": "Review a pull-request or branch diff: count changes, scan "
                   "for secrets, build a deterministic checklist, and optionally "
                   "add a model review. --post adds a redacted PR comment; it "
                   "never approves, requests changes or merges.",
        "keywords": ["review", "pull request review", "pr review", "diff",
                     "secret scan", "checklist", "code review", "ci review"],
        "examples": [
            "pedacito review . --base main --dry-run",
            "pedacito review . --pr 17 --json",
            "pedacito review . --pr 17 --post",
        ],
        "flags": [
            {"flag": "PROJECT", "help": "the project (default: .)"},
            {"flag": "--base BRANCH", "help": "base branch for a local review"},
            {"flag": "--pr NUM", "help": "pull-request number"},
            {"flag": "--post", "help": "post the redacted review as a comment"},
            {"flag": "--dry-run", "help": "print the review; never post"},
            {"flag": "--no-model", "help": "deterministic offline review only"},
            {"flag": "--json", "help": "print the result as JSON"},
        ],
        "notes": [
            "PR diffs and logs are redacted before they reach a model or disk",
            "a human keeps the approve/merge decision",
        ],
    },
    {
        "name": "fix-ci",
        "usage": "pedacito fix-ci [PROJECT] [--pr NUM] [--run-id ID] "
                 "[--log FILE] [--worktree] [--dry-run] [--json]",
        "summary": "Read a failing CI log with gh (or a saved --log file), "
                   "diagnose it, and with --worktree stage one bounded fix in an "
                   "isolated git worktree. It writes a redacted proposal and "
                   "never commits, pushes or force-pushes.",
        "keywords": ["fix ci", "failing tests", "ci failure", "github actions",
                     "workflow", "log", "worktree", "automation", "gh"],
        "examples": [
            "pedacito fix-ci . --pr 17 --dry-run",
            "pedacito fix-ci . --run-id 123456 --worktree",
            "pedacito fix-ci . --log ci-failure.txt --worktree --json",
        ],
        "flags": [
            {"flag": "PROJECT", "help": "the project (default: .)"},
            {"flag": "--pr NUM", "help": "read this PR's failed checks"},
            {"flag": "--run-id ID", "help": "read this Actions run's log"},
            {"flag": "--log FILE", "help": "read a saved project-relative log"},
            {"flag": "--worktree", "help": "stage the fix in an isolated worktree"},
            {"flag": "--dry-run", "help": "diagnose only; never write source"},
            {"flag": "--json", "help": "print the result as JSON"},
        ],
        "notes": [
            "without --worktree it is analysis only and writes no source",
            "the proposal is under .pedacito/pr_watch/<pr>/proposal_<id>.json",
        ],
    },
    {
        "name": "parsers",
        "usage": "pedacito parsers prefetch [--languages LANG...]",
        "summary": "Tree-sitter grammar tools for offline and air-gapped machines. "
                   "`prefetch` warms the common grammars and reports ok or failed "
                   "per language. Without a grammar, the tree-sitter path falls "
                   "back to the built-in parsers and the run goes on.",
        "keywords": ["parsers", "tree-sitter", "tree sitter", "grammar", "grammars",
                     "offline", "air-gapped", "prefetch", "retry", "fallback"],
        "examples": [
            "pedacito parsers prefetch",
            "pedacito parsers prefetch --languages python javascript go",
        ],
        "flags": [
            {"flag": "prefetch", "help": "the only action: pre-warm the grammars"},
            {"flag": "--languages LANG...",
             "help": "grammar names to fetch (default: the common set)"},
        ],
        "notes": [
            "run it once while online, then work offline: a missing grammar "
            "retries and then falls back instead of failing the whole run",
        ],
    },
    {
        "name": "update",
        "usage": "pedacito update [--run] [--config FILE]",
        "summary": "Check PyPI for a newer Pedacito release and upgrade this "
                   "install. One anonymous GET (2 s timeout, cached 24 h); "
                   "offline is a quiet no-op. The upgrade command matches "
                   "how Pedacito was installed (pipx, venv, pip --user); "
                   "editable checkouts get git-pull instructions instead.",
        "keywords": ["update", "upgrade", "new version", "release", "pipx",
                     "check for updates", "offline"],
        "examples": [
            "pedacito update",
            "pedacito update --run",
        ],
        "flags": [
            {"flag": "--run",
             "help": "run the detected upgrade command without asking"},
            {"flag": "--config FILE",
             "help": "config file to read check_for_updates from"},
        ],
        "notes": [
            "Opt out entirely with check_for_updates = false in config.toml "
            "(or PEDACITO_CHECK_FOR_UPDATES=false): zero network calls and "
            "zero upgrade subprocesses, everywhere (GUI banner, TUI /update, "
            "this command).",
            "The GUI shows a slim dismissible banner when a newer release "
            "exists; Update streams the upgrade into an output drawer and "
            "offers Restart on success. The TUI command is /update [run].",
        ],
    },
    {
        "name": "deps",
        "usage": "pedacito deps [status | install EXTRA] [--yes] [--dry-run] "
                 "[--json]",
        "summary": "Show and install Pedacito's optional extras (vision, "
                   "browser, keyring, desktop, full). `status` (the default) reports "
                   "each extra's installed/version state and the exact install "
                   "command; `install EXTRA` installs one extra after "
                   "confirmation (--yes) or a --dry-run preview. The install "
                   "is pipx inject (or pip install) always run without a "
                   "shell.",
        "keywords": ["extras", "optional", "vision", "browser", "playwright",
                     "keyring", "pillow", "desktop", "pywebview",
                     "install extra", "pipx inject", "deps"],
        "examples": [
            "pedacito deps",
            "pedacito deps status",
            "pedacito deps install vision --yes",
            "pedacito deps install desktop --yes",
            "pedacito deps install browser --dry-run",
            "pedacito deps --json",
        ],
        "flags": [
            {"flag": "status", "help": "show each extra's state and install "
                                       "command (the default)"},
            {"flag": "install EXTRA",
             "help": "install vision, browser, keyring, desktop or full"},
            {"flag": "--yes", "help": "confirm the install without prompting"},
            {"flag": "--dry-run", "help": "print the install command without "
                                          "running it"},
            {"flag": "--json", "help": "print the status as JSON"},
        ],
        "notes": [
            "Installation is confirmation-gated: nothing runs without --yes "
            "(or --dry-run, which only previews the argv list). The command "
            "is always an argv list run with shell=False.",
            "The GUI's Settings dialog lists the same extras and asks you to "
            "confirm the exact install command before it runs.",
        ],
    },
    {
        "name": "serve",
        "usage": "pedacito serve [--name NAME] [--wait SECONDS] -- COMMAND... "
                 "| pedacito serve [--host ADDR] [--allow-remote] [--tls-*]",
        "summary": "Two modes. With `-- COMMAND...` it starts a background dev "
                   "server, keeps it alive, captures its log and stops it later "
                   "with procs. With a remote flag (--host/--allow-remote/--port/"
                   "--tls-*) or no command at all, it serves the secure remote "
                   "workspace + mobile PWA behind device pairing, TLS and "
                   "read-only review.",
        "keywords": ["dev server", "background process", "run server",
                     "remote workspace", "mobile", "pwa", "pairing",
                     "allow-remote", "tls"],
        "examples": [
            'pedacito serve --name web -- python -m http.server 8000',
            "pedacito serve -- npm run dev",
            "pedacito serve --host 0.0.0.0 --allow-remote --tls-self-signed",
            "pedacito serve --host 0.0.0.0 --allow-remote --remote-write",
        ],
        "flags": [
            {"flag": "COMMAND...", "help": "the command to run (dev-server mode)"},
            {"flag": "--name NAME",
             "help": "registry name (default: derived from the command)"},
            {"flag": "--wait SECONDS",
             "help": "seconds to wait for a printed URL"},
            {"flag": "--host ADDR",
             "help": "remote-workspace bind address (default 127.0.0.1)"},
            {"flag": "--port N",
             "help": "remote-workspace port (default: OS-chosen)"},
            {"flag": "--allow-remote",
             "help": "permit a non-loopback bind (requires TLS)"},
            {"flag": "--tls-cert FILE / --tls-key FILE",
             "help": "TLS certificate chain and key for the remote workspace"},
            {"flag": "--tls-self-signed",
             "help": "mint an ephemeral self-signed certificate (openssl)"},
            {"flag": "--insecure-lan-http",
             "help": "plain HTTP on a non-loopback bind (trusted VPN/SSH only)"},
            {"flag": "--remote-write",
             "help": "let remote sessions write files/run commands (default: "
                     "read-only)"},
            {"flag": "--root DIR", "help": "project root"},
            {"flag": "--config FILE", "help": "use this config file"},
            {"flag": "--profile NAME", "help": "apply a profile block"},
        ],
        "notes": [
            "Remote mode is opt-in and read-only by default: a remote/PWA "
            "session can review diffs, status and logs and approve/deny "
            "permission prompts, but cannot write files or run commands "
            "without --remote-write.",
        ],
    },
    {
        "name": "connect",
        "usage": "pedacito connect user@host:/project [--port N] "
                 "[--local-port N] [--browser] [--dry-run]",
        "summary": "Open an argv-only SSH tunnel (`ssh -N -L 127.0.0.1:<local>:"
                   "127.0.0.1:<remote> user@host`) to a remote workspace and "
                   "(by default) the local browser at the tunneled loopback "
                   "port, with clean teardown on exit.",
        "keywords": ["ssh", "tunnel", "remote", "connect", "port forward",
                     "remote workspace", "mobile", "phone"],
        "examples": [
            "pedacito connect dev@mybox.local:/home/dev/app",
            "pedacito connect dev@mybox.local:/home/dev/app --port 8756",
            "pedacito connect dev@mybox.local:/home/dev/app --dry-run",
        ],
        "flags": [
            {"flag": "user@host:/project",
             "help": "the remote workspace to tunnel to (strictly validated; "
                     "no leading `-`)"},
            {"flag": "--port N", "help": "remote workspace port (default 8756)"},
            {"flag": "--local-port N",
             "help": "local tunnel port (default: OS-chosen)"},
            {"flag": "--browser",
             "help": "open the tunneled URL in the browser (the default)"},
            {"flag": "--no-browser",
             "help": "do not open a browser; print the URL only"},
            {"flag": "--dry-run",
             "help": "print the ssh command without running it"},
        ],
    },
    {
        "name": "procs",
        "usage": "pedacito procs [list | logs NAME | stop NAME] [--tail N] "
                 "[--all]",
        "summary": "List, show logs from, or stop background servers started "
                   "with serve or the model's `serve` action. The list hides "
                   "stopped entries superseded by a newer running instance "
                   "of the same server; --all shows them.",
        "keywords": ["background processes", "server logs", "stop server"],
        "examples": [
            "pedacito procs",
            "pedacito procs --all",
            "pedacito procs logs web --tail 2000",
            "pedacito procs stop web",
        ],
        "flags": [
            {"flag": "list|logs|stop", "help": "the action (default: list)"},
            {"flag": "NAME", "help": "registry name"},
            {"flag": "--tail N",
             "help": "with logs: last N characters (default 4000)"},
            {"flag": "--all",
             "help": "with list: also show superseded stopped entries"},
            {"flag": "--root DIR", "help": "project root"},
            {"flag": "--config FILE", "help": "use this config file"},
            {"flag": "--profile NAME", "help": "apply a profile block"},
        ],
    },
    {
        "name": "lsp",
        "usage": "pedacito lsp --file FILE [--op definition|references|hover|"
                 "diagnostics]",
        "summary": "Exact symbols/diagnostics through an optional language "
                   "server (allow_lsp).",
        "keywords": ["language server", "symbols", "definition", "hover"],
        "examples": [
            "pedacito lsp --file app.py --op definition --line 12 --column 5",
        ],
        "flags": [
            {"flag": "--file FILE", "help": "project-relative file"},
            {"flag": "--op OP",
             "help": "definition, references, hover or diagnostics"},
            {"flag": "--line N", "help": "line (default 1)"},
            {"flag": "--column N", "help": "column (default 1)"},
            {"flag": "--root DIR", "help": "project root"},
            {"flag": "--config FILE", "help": "use this config file"},
            {"flag": "--profile NAME", "help": "apply a profile block"},
        ],
    },
    {
        "name": "mcp",
        "usage": "pedacito mcp [list|status|login NAME|logout NAME|restart NAME|serve]",
        "summary": "Inspect and manage the named MCP servers "
                   "([mcp_servers.<name>] tables): list every tool they "
                   "expose with its trust and risk flag, show connector "
                   "status, run the OAuth login/logout lifecycle, restart a "
                   "connector, or serve Pedacito's own read-only tools "
                   "(find, outline, callers, context, read) over stdio.",
        "keywords": ["mcp", "model context protocol", "external tools",
                     "mcp servers", "mcp tools", "mcp oauth", "mcp login",
                     "mcp logout", "mcp serve", "mcp status",
                     "connector", "risk annotation", "destructive tool",
                     "tool_search"],
        "examples": [
            "pedacito mcp list",
            "pedacito mcp status",
            "pedacito mcp login docs",
            "pedacito mcp logout docs",
            "pedacito mcp restart docs",
            "pedacito mcp serve --root ~/projects/app",
        ],
        "flags": [
            {"flag": "list|status|login|logout|restart|serve",
             "help": "the action (default: list)"},
            {"flag": "NAME", "help": "server name for login/logout/restart"},
            {"flag": "--read-only",
             "help": "with serve: expose read-only tools only (the default)"},
            {"flag": "--json", "help": "print machine-readable output"},
            {"flag": "--root DIR", "help": "project root"},
            {"flag": "--config FILE", "help": "use this config file"},
            {"flag": "--profile NAME", "help": "apply a profile block"},
        ],
    },
    {
        "name": "memory",
        "usage": "pedacito memory PROJECT [--add TEXT | --forget TEXT | "
                 "--consolidate]",
        "summary": "List, add or forget the facts Pedacito remembers about a "
                   "project, or consolidate the recent session history into "
                   "a handoff checkpoint.",
        "keywords": ["remember", "facts", "notes", "memory.md",
                     "consolidate", "compact", "handoff", "session summary"],
        "examples": [
            "pedacito memory .",
            'pedacito memory . --add "tests run with pytest -q"',
            'pedacito memory . --forget "old fact"',
            "pedacito memory . --global",
            "pedacito memory . --consolidate",
        ],
        "flags": [
            {"flag": "--add TEXT", "help": "remember a fact"},
            {"flag": "--forget TEXT", "help": "remove a fact"},
            {"flag": "--consolidate",
             "help": "compact recent session history into a consolidated "
                     "handoff checkpoint (.pedacito/consolidated_session.md)"},
            {"flag": "--global",
             "help": "use the user-level memory instead of the project's"},
            {"flag": "--root DIR", "help": "project root"},
            {"flag": "--config FILE", "help": "use this config file"},
            {"flag": "--profile NAME", "help": "apply a profile block"},
        ],
        "notes": [
            "--consolidate distils the newest session transcripts into four "
            "sections (Goal & Context, Files Modified & Key Decisions, "
            "Verified Test Status, Open Next Steps) under 400 tokens, and "
            "pins durable decisions to memory.md",
            "in chat the same operation is /consolidate (alias /compact); "
            "over RPC it is the consolidate method; in the GUI the "
            "Consolidate Session button",
        ],
    },
    {
        "name": "trust",
        "usage": "pedacito trust PROJECT [--yes] | --package NAME_OR_PATH",
        "summary": "Approve a project's execution config or pin a reviewed "
                   "package manifest and its declared assets.",
        "keywords": ["project config", "approve", "execution", "security"],
        "examples": ["pedacito trust .", "pedacito trust . --yes",
                     "pedacito trust --package my-package"],
        "flags": [
            {"flag": "--package NAME_OR_PATH",
             "help": "trust a package manifest and its declared assets"},
            {"flag": "--yes", "help": "do not ask for confirmation"},
            {"flag": "--root DIR", "help": "project root"},
            {"flag": "--config FILE", "help": "use this config file"},
            {"flag": "--profile NAME", "help": "apply a profile block"},
        ],
    },
    {
        "name": "tests",
        "usage": "pedacito tests PROJECT [--files FILE...]",
        "summary": "Show the detected test command and which tests a change to "
                   "the given files can break.",
        "keywords": ["test command", "impacted tests", "pytest", "flaky test",
                     "flake", "quarantine", "flakes.json"],
        "examples": [
            "pedacito tests .",
            "pedacito tests . --files src/app.py",
        ],
        "flags": [
            {"flag": "--files FILE...", "help": "changed files"},
            {"flag": "--root DIR", "help": "project root"},
            {"flag": "--config FILE", "help": "use this config file"},
            {"flag": "--profile NAME", "help": "apply a profile block"},
        ],
    },
    {
        "name": "webcheck",
        "usage": "pedacito webcheck PROJECT [--files FILE...]",
        "summary": "Static contract checks for a web project: DOM ids, ESM "
                   "syntax, duplicate globals, undeclared imports.",
        "keywords": ["web", "javascript", "dom", "html check"],
        "examples": ["pedacito webcheck ."],
        "flags": [
            {"flag": "--files FILE...", "help": "changed files"},
            {"flag": "--root DIR", "help": "project root"},
            {"flag": "--config FILE", "help": "use this config file"},
            {"flag": "--profile NAME", "help": "apply a profile block"},
        ],
    },
    {
        "name": "domcheck",
        "usage": "pedacito domcheck PROJECT [--entry FILE] [--snapshot FILE] "
                 "[--baseline FILE]",
        "summary": "Headless DOM smoke check: load the entry page in "
                   "Chromium, prove the module graph mounts, report page "
                   "errors, failed loads, unbound controls and silent Web "
                   "Audio failures (never-resumed context, disconnected "
                   "graph, dead transport, zeroed gains, invalid param "
                   "automation); --baseline diffs the mounted surface "
                   "against an earlier --snapshot. Needs Playwright (pip "
                   "install playwright; playwright install chromium).",
        "keywords": ["web", "dom", "headless", "browser", "playwright",
                     "mount", "smoke check", "runtime", "audio", "webaudio",
                     "sound", "silent", "synth", "sequencer"],
        "examples": [
            "pedacito domcheck .",
            "pedacito domcheck . --snapshot /tmp/before.json",
            "pedacito domcheck . --baseline /tmp/before.json",
        ],
        "flags": [
            {"flag": "--entry FILE", "help": "entry HTML to load"},
            {"flag": "--timeout SECONDS", "help": "cap one page load"},
            {"flag": "--snapshot FILE", "help": "save the mounted-DOM snapshot"},
            {"flag": "--baseline FILE", "help": "diff against an earlier snapshot"},
            {"flag": "--root DIR", "help": "project root"},
            {"flag": "--config FILE", "help": "use this config file"},
            {"flag": "--profile NAME", "help": "apply a profile block"},
        ],
    },
    {
        "name": "dataset",
        "usage": "pdc dataset [SOURCE...] --out DIR [--format chatml|sharegpt|tool_calls]",
        "summary": "Offline export of verified Pedacito trajectories into "
                   "redacted, deduplicated train.jsonl and val.jsonl files. "
                   "Use --include-unverified only when explicitly intended.",
        "keywords": ["dataset", "training", "trajectory", "ChatML", "ShareGPT",
                     "tool calls", "redaction", "SFT", "distill"],
        "examples": [
            "pdc dataset . --out data/sft",
            "pdc dataset .pedacito/trajectories --format sharegpt --out data",
        ],
        "flags": [
            {"flag": "SOURCE...", "help": "trajectory JSON, directory or project root"},
            {"flag": "--out DIR", "help": "write train.jsonl and val.jsonl"},
            {"flag": "--format", "help": "chatml, sharegpt or tool_calls"},
            {"flag": "--include-unverified", "help": "include records without a passing gate"},
            {"flag": "--val-ratio FRAC", "help": "deterministic validation fraction"},
            {"flag": "--seed N", "help": "deterministic split seed"},
        ],
    },
    {
        "name": "train",
        "usage": "pdc train MODEL --backend BACKEND --dataset-dir DIR --output DIR [--dry-run | --yes]",
        "summary": "Plan or run QLoRA fine-tuning through an optional Unsloth, "
                   "MLX-LM, LLaMA-Factory or Axolotl extra. Training is "
                   "confirmation-gated, license-checked, VRAM-aware and "
                   "never downloads weights unless explicitly confirmed.",
        "keywords": ["train", "fine-tune", "QLoRA", "Unsloth", "MLX-LM",
                     "LLaMA-Factory", "Axolotl", "model", "VRAM", "license"],
        "examples": [
            "pdc train Qwen/Qwen3-8B --backend unsloth --dataset-dir data --output runs/qwen --dry-run",
            "pdc train Qwen/Qwen3-8B --backend mlx --dataset-dir data --output runs/qwen --yes",
        ],
        "flags": [
            {"flag": "--backend NAME", "help": "unsloth, mlx, llama_factory or axolotl"},
            {"flag": "--dataset-dir DIR", "help": "training JSONL directory"},
            {"flag": "--output DIR", "help": "adapter output directory"},
            {"flag": "--license ID", "help": "license/provenance gate"},
            {"flag": "--dry-run", "help": "print argv and plan without executing"},
            {"flag": "--yes", "help": "confirm backend execution"},
        ],
    },
    {
        "name": "distill",
        "usage": "pdc distill --teacher-profile NAME --task TEXT [--max-cost USD]",
        "summary": "Run hosted-teacher tasks within the configured cost cap, "
                   "apply a deterministic validity gate, redact transcripts, "
                   "and save only verified trajectories locally.",
        "keywords": ["distill", "distillation", "teacher", "hosted", "budget",
                     "cost cap", "trajectories", "verification"],
        "examples": [
            "pdc distill --teacher-profile teacher --task 'Implement a parser' --max-cost 2",
            "pdc distill --teacher-profile teacher --task 'Add a test' --dry-run",
        ],
        "flags": [
            {"flag": "--teacher-profile NAME", "help": "teacher model profile"},
            {"flag": "--task TEXT", "help": "task to send; repeatable"},
            {"flag": "--max-cost USD", "help": "override distill_max_cost_usd"},
            {"flag": "--dry-run", "help": "show task count without model calls"},
        ],
    },
    {
        "name": "bench",
        "usage": "pedacito bench [BENCHMARK|all] [--list | --recent] "
                 "[--dir DIR] [--json] [--strict] | pedacito bench compare "
                 "BASELINE CURRENT [--json] [--tolerance FLOAT] [--strict] "
                 "| pedacito bench --scorecard [--out FILE] [--tiers LIST] "
                 "[--languages LIST] [--dry-run] [--json] | pedacito bench "
                 "submit (--from-run FILE | --import-harness NAME FILE) "
                 "[--out FILE] [--table] [--json]",
        "summary": "Run the eight-project diagnostic benchmark suite "
                   "(including sqlite_ledger_cli and canvas_3d_viewer) with its "
                   "hidden holdout rubric, or list the benchmarks and recent "
                   "runs. A run builds the project through the normal loop, "
                   "then grades the model's own tests and the holdout checks. "
                   "--scorecard measures the stratified multi-language "
                   "rubrics (python, typescript, rust, go) for the active "
                   "model's tier and writes scorecard.json. `bench submit` packages "
                   "one run as a redacted, reproducible open leaderboard entry "
                   "or compares imported Aider, OpenCode and Claude Code "
                   "reports.",
        "keywords": ["benchmark", "bench", "suite", "holdout", "rubric",
                     "score", "compare models", "recent runs", "scorecard",
                     "stratified", "tiers", "languages", "leaderboard",
                     "submit", "aider", "opencode", "claude code", "vram",
                     "sqlite_ledger_cli", "canvas_3d_viewer"],
        "examples": [
            "pedacito bench --list",
            "pedacito bench --recent",
            "pedacito bench rpn_expression_calc",
            "pedacito bench sqlite_ledger_cli",
            "pedacito bench canvas_3d_viewer",
            "pedacito bench all --json --strict",
            "pedacito bench rpn_expression_calc --dir ~/benchmarks --json",
            "pedacito bench compare before.json after.json",
            "pedacito bench compare before.json after.json --strict",
            "pedacito bench --scorecard --dry-run --json",
            "pedacito bench --scorecard --out scorecard.json",
            "pedacito bench submit --from-run benchmarks/run.json --out submission.json",
            "pedacito bench submit --import-harness aider .aider.results.json --table",
        ],
        "flags": [
            {"flag": "BENCHMARK",
             "help": "one benchmark id (e.g. sqlite_ledger_cli or canvas_3d_viewer), "
                     "or 'all' for all eight (default: all)"},
            {"flag": "compare BASELINE CURRENT",
             "help": "gate two eval scorecards: exit 0 pass, 1 regression, "
                     "2 invalid or incomparable"},
            {"flag": "--scorecard",
             "help": "stratified multi-language scorecard mode (no "
                     "benchmark id); render it with `pedacito scorecard "
                     "render FILE`"},
            {"flag": "--out FILE",
             "help": "with --scorecard: write the card here (default "
                     "scorecard.json)"},
            {"flag": "--tiers LIST",
             "help": "with --scorecard: 4b-9b,24b-32b-moe,hosted-frontier "
                     "(default all)"},
            {"flag": "--languages LIST",
             "help": "with --scorecard: python,typescript,rust,go "
                     "(default all)"},
            {"flag": "--dry-run",
             "help": "with --scorecard: print the stratified plan offline; "
                     "no model run, no write"},
            {"flag": "--from-run FILE",
             "help": "with submit: read a stored benchmark run or report "
                     "JSON and build the leaderboard entry"},
            {"flag": "--import-harness NAME FILE",
             "help": "with submit: adapt a report from aider, opencode, "
                     "claude-code or generic"},
            {"flag": "--out FILE",
             "help": "with submit: write the entry here (default "
                     "leaderboard_submission.json)"},
            {"flag": "--table",
             "help": "with submit: render a Markdown cross-harness table "
                     "instead of writing JSON"},
            {"flag": "--model-id ID",
             "help": "with submit: override the model id from the report"},
            {"flag": "--quantization NAME",
             "help": "with submit: record the quantization (for example "
                     "q4_k_m)"},
            {"flag": "--gpu-name NAME",
             "help": "with submit: record the GPU name"},
            {"flag": "--vram-gb GB",
             "help": "with submit: record the GPU's VRAM"},
            {"flag": "--harness-version VERSION",
             "help": "with submit: record the harness version"},
            {"flag": "--benchmark-suite NAME",
             "help": "with submit: record the benchmark suite name"},
            {"flag": "--max-prompt-growth FRAC",
             "help": "compare: allowed prompt-token growth (default 0)"},
            {"flag": "--max-time-growth FRAC",
             "help": "compare: allowed seconds growth (default 0.50)"},
            {"flag": "--tolerance FLOAT",
             "help": "compare: allowed pass/locate/first-apply drop in "
                     "task-equivalents (default 1.0); 0 gates any drop"},
            {"flag": "--list", "help": "list the eight benchmarks and exit"},
            {"flag": "--recent",
             "help": "list recent runs under the benchmarks root and exit"},
            {"flag": "--dir DIR / --out-dir DIR",
             "help": "base directory for benchmark project folders"},
            {"flag": "--json",
             "help": "print structured JSON on stdout for CI"},
            {"flag": "--strict",
             "help": "exit 1 unless model tests and holdout rubric both "
                     "pass; with compare, same as --tolerance 0"},
            {"flag": "--model-timeout SEC",
             "help": "timeout for the generated project's own tests"},
            {"flag": "--holdout-timeout SEC",
             "help": "timeout for the hidden holdout rubric"},
            {"flag": "--url URL", "help": "server URL"},
            {"flag": "--model ID", "help": "model id"},
            {"flag": "--config FILE", "help": "use this config file"},
            {"flag": "--profile NAME", "help": "apply a profile block"},
            {"flag": "--root DIR", "help": "project root"},
        ],
    },
    {
        "name": "skills",
        "usage": "pedacito skills [list | show NAME | add NAME | draft "
                 "\"PROMPT\" | rm NAME | doctor] [PROJECT] [--global] [--json]",
        "summary": "Browse and manage the skill library: nineteen bundled "
                   "starters plus your own user/project skills. list (the "
                   "default) shows every skill with its scope badge; show "
                   "prints one skill's triggers and checklist; add writes a "
                   "custom skill from flags; draft asks the active model to "
                   "write one from a sentence; rm deletes a custom skill "
                   "(built-ins are immutable); doctor audits each skill's token "
                   "cost, trigger count, last trigger time and bloat warnings "
                   "(the same report as /skill-doctor in the TUI).",
        "keywords": ["skills", "capabilities", "catalog", "custom skill",
                     "create skill", "draft skill", "delete skill",
                     "skill library", "triggers", "skill doctor",
                     "skill-doctor", "token cost", "bloat"],
        "examples": [
            "pedacito skills .",
            "pedacito skills doctor --json",
            "pedacito skills show add-a-test",
            'pedacito skills add deploy-checklist --description "Ship a '
            'release safely" --triggers "deploy,release" --body "1. ..."',
            'pedacito skills draft "Skill for Alpine.js dark-mode components"',
            "pedacito skills rm deploy-checklist",
            "pedacito skills list --global",
        ],
        "flags": [
            {"flag": "--description TEXT",
             "help": "one-line description (skills add)"},
            {"flag": "--triggers K1,K2,...",
             "help": "comma-separated trigger keywords (skills add)"},
            {"flag": "--body TEXT", "help": "the checklist body (skills add)"},
            {"flag": "--global",
             "help": "use the user-level skill library instead of the "
                     "project's"},
            {"flag": "--url URL", "help": "server base URL override (draft)"},
            {"flag": "--model ID", "help": "model id override (draft)"},
            {"flag": "--root DIR", "help": "project root"},
            {"flag": "--config FILE", "help": "use this config file"},
            {"flag": "--profile NAME", "help": "apply a profile block"},
        ],
        "notes": [
            "custom skills live in .pedacito/skills/<name>.md (project) or "
            "~/.config/pedacito/skills/<name>.md (user); a project skill "
            "shadows a bundled one of the same name",
            "select_skills injects the top-2 trigger matches for a task, "
            "capped at 1,200 chars of checklist text",
            "optional `tiers:` frontmatter (tiny, small, medium, large, "
            "local-moe, hosted) restricts automatic selection to those "
            "model tiers; skills without it apply to every tier",
            "the GUI twin is Project ▾ → Skills library & creator…",
        ],
    },
    {
        "name": "tune",
        "usage": "pedacito tune [PROJECT] --from-traces [--optimize] "
                 "[--apply] [--tier TIER] [--min-delta FLOAT] [--json]",
        "summary": "Analyze the project's redacted trajectories offline and "
                   "propose procedural guardrails as a human-readable skill "
                   "diff. Dry-run by default; --optimize gates the candidate "
                   "through dev/holdout evals (dev improvement >= "
                   "--min-delta and no holdout regression); --apply writes "
                   "the .md/.txt file. Never mutates runtime code.",
        "keywords": ["tune", "trajectories", "optimize", "guardrails",
                     "adaptation", "skill diff", "eval gate", "holdout",
                     "tiers", "prompt optimizer"],
        "examples": [
            "pedacito tune . --from-traces",
            "pedacito tune . --from-traces --tier small",
            "pedacito tune . --from-traces --optimize --min-delta 0.05",
            "pedacito tune . --from-traces --optimize --apply",
            "pedacito tune . --from-traces --json",
        ],
        "flags": [
            {"flag": "PROJECT", "help": "the project (default: .)"},
            {"flag": "--from-traces",
             "help": "analyze .pedacito/trajectories/*.json (required)"},
            {"flag": "--optimize",
             "help": "dev/holdout eval gate with the configured model"},
            {"flag": "--apply",
             "help": "write the proposed skill/prompt file (default: "
                     "dry-run diff)"},
            {"flag": "--tier TIER",
             "help": "tag the skill for tiny/small/medium/large/local-moe/"
                     "hosted"},
            {"flag": "--min-delta FLOAT",
             "help": "minimum dev pass-rate improvement (default 0.05)"},
            {"flag": "--json", "help": "structured JSON output"},
            {"flag": "--url URL", "help": "server URL (with --optimize)"},
            {"flag": "--model ID", "help": "model id (with --optimize)"},
            {"flag": "--config FILE", "help": "use this config file"},
            {"flag": "--profile NAME", "help": "apply a profile block"},
            {"flag": "--root DIR", "help": "project root"},
        ],
        "notes": [
            "only .md/.txt files under .pedacito/skills/ or "
            ".pedacito/prompts/ can be proposed; .py and out-of-root "
            "targets are refused (zero runtime code mutation)",
            "an accepted candidate still needs --apply to be written; "
            "without --optimize, --apply is the human review consent",
        ],
    },
    {
        "name": "scorecard",
        "usage": "pedacito scorecard render FILE",
        "summary": "Print a clean Markdown summary table of a stratified "
                   "multi-language scorecard.json (tiers 4b-9b, "
                   "24b-32b-moe, hosted-frontier; languages python, "
                   "typescript, rust, go). Fully offline; the card is "
                   "written by `pedacito bench --scorecard`.",
        "keywords": ["scorecard", "render", "stratified", "tiers",
                     "languages", "benchmark results", "markdown table"],
        "examples": [
            "pedacito scorecard render scorecard.json",
            "pedacito bench --scorecard --out scorecard.json",
            "pedacito bench --scorecard --dry-run --json",
        ],
        "flags": [
            {"flag": "render",
             "help": "the action: print the Markdown summary"},
            {"flag": "FILE", "help": "the scorecard.json to render"},
        ],
    },
]

# --------------------------------------------------------------- GUI map ------

GUI_TOPICS = [
    {
        "id": "image-input",
        "title": "Send an image with your task (multimodal input)",
        "summary": "Attach PNG/JPEG/WebP/GIF images (max 4, 10 MB each) to a "
                   "task for a vision-capable model: paste, drag and drop or "
                   "use 📎 Attach in the GUI, /attach in the TUI, --image "
                   "PATH on the CLI.",
        "steps": [
            "GUI: paste with Ctrl+V / Cmd+V, drag and drop onto the "
            "composer, or click 📎 Attach",
            "TUI: /attach [PATH | list | clear] or @image.png in the prompt",
            "CLI: --image PATH (repeatable) on ask, auto, chat or new",
            "Use a vision-capable model; images over 10 MB or beyond four "
            "are refused",
        ],
        "keywords": ["image", "attach", "attachment", "screenshot", "paste "
                     "image", "drag and drop", "multimodal", "vision",
                     "image input", "send image", "upload", "picture",
                     "/attach", "--image"],
        "settings": [],
        "cli": ["ask", "new", "tui"],
    },
    {
        "id": "session-branches",
        "title": "Resume or branch a coding session",
        "summary": "Use SessionStore to inspect and continue durable conversation "
                   "history, branch from a turn, clone a lineage or rewind the "
                   "transcript with its linked filesystem checkpoint.",
        "steps": [
            "CLI: run pdc tree . (or --session ID) to inspect branches, turns "
            "and checkpoint links",
            "TUI: /tree, then /fork NAME [TURN_ID], /branch [NAME] to list or "
            "switch branches, /clone [TURN_ID] or /rewind TURN_ID",
            "Resume with pdc chat . --resume [ID] or pdc ask . -t TASK "
            "--continue; GUI Ask/Scratchpad offers Send to Task and Send to Auto",
        ],
        "keywords": ["SessionStore", "session tree", "branch session",
                     "resume session", "clone session", "rewind session",
                     "/tree", "/fork", "/branch", "/switch", "/clone", "/rewind", "--resume",
                     "--continue", "handoff"],
        "settings": ["fork_subagents", "session_worktree_per_branch"],
        "cli": ["tree", "chat", "ask", "tui"],
    },
    {
        "id": "session-search",
        "title": "Find, pin, archive and reuse past sessions",
        "summary": "Search every saved session by content or title, filter by "
                   "branch or pull request, pin the ones you keep, and reuse a "
                   "closed session's summary in a new one with /context import "
                   "or @session:<id>.",
        "steps": [
            "CLI: pdc sessions search \"query\" (or -q) with --scope, --branch "
            "or --from-pr; add --archived or --pinned to narrow the list",
            "CLI: pdc sessions pin|unpin|archive|unarchive|rename SESSION_ID",
            "TUI: Ctrl+K opens the fuzzy session switcher; type to filter, Enter "
            "to switch",
            "TUI: /context import SESSION_ID loads a redacted summary of a closed "
            "session; in a prompt, @session:SESSION_ID does the same",
            "GUI: the Sessions sidebar lists saved sessions with a search box; "
            "click one to open it in a tab",
        ],
        "keywords": ["search sessions", "find session", "session search",
                     "fuzzy switcher", "ctrl+k", "switch session", "pin session",
                     "archive session", "rename session", "/context import",
                     "@session", "reuse session", "import session", "from pr",
                     "session branch"],
        "settings": ["session_auto_archive_days"],
        "cli": ["sessions", "tui", "chat"],
    },
    {
        "id": "session-retention",
        "title": "Keep the session store and scratch folder small",
        "summary": "Pedacito can archive stale sessions, compact old bulky tool "
                   "output and prune old scratch logs. Pinned sessions and the "
                   "summary, user and assistant turns are never touched.",
        "steps": [
            "Preview first: pdc sessions gc --dry-run",
            "Apply: pdc sessions gc; override one run with --archive-days, "
            "--tool-days or --scratch-days",
            "Set a retention key to 0 to disable that rule (session_auto_archive_days, "
            "session_tool_output_gc_days, scratch_max_age_days)",
            "Pin a session with pdc sessions pin SESSION_ID to keep it",
        ],
        "keywords": ["retention", "session gc", "garbage collect", "clean up "
                     "sessions", "archive old sessions", "tool output", "scratch "
                     "logs", "prune", "disk space", "old sessions"],
        "settings": ["session_auto_archive_days", "session_tool_output_gc_days",
                     "scratch_max_age_days"],
        "cli": ["sessions"],
    },
    {
        "id": "worktree-merge-back",
        "title": "Review and merge a session's worktree back",
        "summary": "A background or --worktree session works in its own git "
                   "worktree. Diff it, merge or cherry-pick it back into the "
                   "main checkout, delete it, or prune orphaned worktrees. The "
                   "same safety checks apply in every surface.",
        "steps": [
            "CLI: pdc sessions worktree diff NAME, then merge NAME or "
            "cherry-pick NAME (--target-branch BRANCH, --delete-after)",
            "TUI: /worktree list, /worktree diff NAME, /worktree merge NAME, "
            "/worktree prune",
            "GUI: the Agents view's Worktrees section lists each worktree; use "
            "Diff, Merge / Cherry-Pick, Delete or Prune orphaned",
            "Merge and cherry-pick refuse a dirty main checkout and a diff that "
            "contains secrets; use --allow-secrets only after review",
        ],
        "keywords": ["worktree", "merge worktree", "cherry-pick", "merge back",
                     "diff worktree", "delete worktree", "prune worktrees",
                     "orphaned worktree", "background session", "/worktree",
                     "git worktree"],
        "settings": [],
        "cli": ["sessions", "tui", "gui"],
    },
    {
        "id": "prompt-queue",
        "title": "Queue follow-up prompts for a busy session",
        "summary": "Send a follow-up while a session is still busy. It waits in "
                   "the prompt queue and runs in order when the current job "
                   "finishes. Edit or cancel queued prompts before they run.",
        "steps": [
            "GUI: type a follow-up and press Enter, or click Queue; open the "
            "Prompt queue drawer to edit or cancel",
            "TUI: /queue add TEXT, /queue list, /queue edit N TEXT, /queue "
            "cancel N, /queue clear",
            "Queued prompts are redacted in queue events and drain in order "
            "when the session settles",
        ],
        "keywords": ["prompt queue", "queue prompt", "follow-up", "busy session",
                     "/queue", "queue message", "send while busy", "edit queued",
                     "cancel queued"],
        "settings": [],
        "cli": ["tui", "gui"],
    },
    {
        "id": "interactive-plan-mode",
        "title": "Use interactive Plan Mode and concurrent reads",
        "summary": "Review a plan in a read-only permission mode, then explicitly "
                   "switch to code mode to execute it. Contiguous read-only "
                   "interleaved calls can batch concurrently.",
        "steps": [
            "GUI: use Plan Mode / Code Mode in the Plan panel",
            "TUI: Shift+Tab toggles Plan Mode; /plan reviews and /plan execute "
            "returns to code mode for the approved work",
            "Adjacent read-only calls batch up to max_read_batch_workers; "
            "mutations and execution calls remain serial barriers",
        ],
        "keywords": ["interactive plan", "plan mode", "Shift+Tab",
                     "/plan execute", "read-only plan", "read batch",
                     "concurrent reads", "context compaction"],
        "settings": ["max_read_batch_workers", "context_compaction_ratio"],
        "cli": ["tui", "plan"],
    },
    {
        "id": "prompt-inspector",
        "title": "Inspect the prompt budget and provenance",
        "summary": "See what the last run actually sent: every prompt section "
                   "in assembly order with its token count, counting method, "
                   "content hash and kept/pruned/truncated state. Reports "
                   "store hashes and counts, never prompt or source text.",
        "steps": [
            "GUI: open the Workspace panel and choose the \U0001F9EA Prompt tab",
            "Run a Task or Auto job; the tab refresh shows the newest "
            "session-scoped report (Refresh reloads it)",
            "Pick a report and an optional comparison to diff ids, hashes and "
            "counts; no prompt text is displayed or stored",
            "CLI: pedacito prompt --explain --last . (add --compare RUN_ID "
            "to diff an earlier run, --json for machine output)",
        ],
        "keywords": ["prompt", "prompt budget", "prompt report",
                     "prompt inspector", "token counts", "context budget",
                     "provenance", "pruned", "truncated", "compare runs",
                     "hashes", "estimate"],
        "settings": [],
        "cli": ["prompt"],
    },
    {
        "id": "switch-model",
        "title": "Switch the active model or profile",
        "summary": "Pick another profile in the topbar and click Switch; the "
                   "open project reloads against that model.",
        "steps": [
            "Topbar Row 2 → Profile dropdown → choose a profile → click Switch",
            "Or ⚙ Settings → Profiles → click a profile → Make default",
            "⚙ Settings → Model discovery imports new models; Profiles edits "
            "the existing ones",
        ],
        "keywords": ["switch model", "change model", "choose model", "profile",
                     "active profile", "default profile", "provider"],
        "settings": ["default_profile", "model", "base_url", "tier"],
        "cli": ["profiles", "models scan", "chat"],
    },
    {
        "id": "import-models",
        "title": "Import models from a local server",
        "summary": "Scan the local servers, tick the models you want, and "
                   "import them as profiles.",
        "steps": [
            "Topbar → ⚙ Settings → Model discovery",
            "Click Scan local servers (or type another server URL and its "
            "VRAM GB); the scan is capped at 20 s and returns what it found "
            "when the budget is spent",
            "Tick the models to import, optionally choose a default radio, "
            "then Import Selected (N)",
            "Edit the new entries under ⚙ Settings → Profiles",
        ],
        "keywords": ["import models", "scan models", "discover models",
                     "lm studio", "ollama", "add model", "model discovery"],
        "settings": ["base_url", "model", "vram_gb", "default_profile"],
        "cli": ["models scan", "calibrate", "profiles"],
    },
    {
        "id": "disable-thinking",
        "title": "Disable model thinking / reasoning",
        "summary": "Turn thinking off per profile in Settings; the topbar "
                   "model chip then shows no-think.",
        "steps": [
            "Topbar → ⚙ Settings → Profiles",
            "Select the profile in the left list (the active one is tagged "
            "active)",
            "Reasoning & Execution Overrides → disable_thinking → choose on",
            "Optional: set thinking_suffix to /no_think for models that use "
            "the soft switch",
            "Click Save changes; the topbar chip changes from thinking to "
            "no-think",
        ],
        "keywords": ["disable thinking", "turn off thinking", "reasoning",
                     "no think", "no_think", "disable_thinking", "toggle "
                     "reasoning"],
        "settings": ["disable_thinking", "thinking_suffix"],
        "cli": ["config", "calibrate"],
    },
    {
        "id": "install-pedacito",
        "title": "Install Pedacito",
        "summary": "Install from PyPI with `pip install pedacito` (or "
                   "`pipx install pedacito` for an isolated CLI install); "
                   "Python 3.11+ is required. Both put `pedacito` and the "
                   "short alias `pdc` on your PATH.",
        "steps": [
            "pip install pedacito   (Windows: py -m pip install pedacito)",
            "pipx install pedacito   isolated install, recommended for a tool",
            "Optional extras: pip install \"pedacito[browser,vision]\" adds "
            "browser verification (Playwright) and screenshot analysis "
            "(Pillow); with pipx use pipx install \"pedacito[browser,vision]\"",
            "After the browser extra: python -m playwright install chromium "
            "(pipx: pipx run --spec playwright playwright install chromium)",
            "From source: git clone https://github.com/davepo/pedacito.git, "
            "then pip install -e \".[dev]\" inside a virtualenv",
            "Command not found? `python -m pedacito` is identical. Next "
            "step after installing: pedacito config --init",
        ],
        "keywords": ["install", "install pedacito", "installation", "pip",
                     "pip install", "pipx", "pypi", "setup pedacito",
                     "getting started", "python 3.11", "playwright",
                     "browser extra", "vision extra", "from source"],
        "settings": ["base_url", "model", "vram_gb"],
        "cli": ["config", "update"],
    },
    {
        "id": "update-pedacito",
        "title": "Update Pedacito to a newer release",
        "summary": "A slim banner appears when a newer release is on PyPI; "
                   "Update runs the command for your install method and "
                   "streams its output, then offers Restart. Fully opt-out.",
        "steps": [
            "When a newer release exists, a banner appears under the topbar: "
            "Pedacito vX.Y.Z is available (you have A.B.C)",
            "Click Update: the detected upgrade command (pipx upgrade / pip "
            "install --upgrade) runs in the background and its output "
            "streams into a small drawer",
            "Exit 0 → click Restart Pedacito; the GUI reopens on the same "
            "port with the new version",
            "A failed upgrade (or an editable/source install) shows the "
            "output plus the manual command instead",
            "Dismiss hides the banner until an even newer release appears",
            "Opt out entirely: ⚙ Settings → Updates → check_for_updates → "
            "off (zero network calls; the banner never appears); "
            "show_update_reminder = false hides the active-development update "
            "reminder on interactive exit and in the GUI",
        ],
        "keywords": ["update", "upgrade", "new version", "new release",
                     "update pedacito", "upgrade pedacito", "check for "
                     "updates", "check_for_updates", "show_update_reminder",
                     "update banner", "pipx upgrade", "restart"],
        "settings": ["check_for_updates", "show_update_reminder"],
        "cli": ["update"],
    },
    {
        "id": "optional-extras",
        "title": "Install optional extras (vision, browser, keyring)",
        "summary": "Vision (Pillow), Browser (Playwright) and Keyring are "
                   "optional packages behind extras. The CLI and the Settings "
                   "dialog show each extra's installed state and install it "
                   "with pipx inject (or pip install), always after your "
                   "confirmation and never through a shell.",
        "steps": [
            "CLI: `pedacito deps` lists every extra and its install command; "
            "`pedacito deps install browser --yes` installs one.",
            "GUI: ⚙ Settings → Updates → Optional extras lists each extra "
            "with an Install button and a Preview that shows the exact "
            "command first.",
            "Nothing installs until you confirm: the CLI needs --yes and the "
            "GUI asks you to confirm the command it will run.",
            "After installing the browser extra, run `python -m playwright "
            "install chromium` (or pipx run --spec playwright playwright "
            "install chromium) for the headless browser.",
        ],
        "keywords": ["extras", "optional", "vision", "browser", "playwright",
                     "keyring", "pillow", "install extra", "pipx inject",
                     "optional extras"],
        "settings": ["default_projects_dir"],
        "cli": ["deps"],
    },
    {
        "id": "offline-bundle",
        "title": "Provision an air-gapped machine from an offline bundle",
        "summary": "Build a deterministic bundle on a connected machine, carry "
                   "it over, verify every SHA-256 digest, then run setup with "
                   "zero network calls. Docs, EN/ES locales, parser metadata "
                   "and optional wheels travel with it; model weights stay in "
                   "your runtime.",
        "steps": [
            "On the connected machine: `pedacito bundle create "
            "./pedacito-offline --include-wheels` (add --json for the "
            "manifest)",
            "The bundle carries README/docs, locales/en.json and es.json, "
            "parsers/grammars.json, packs/prompt-packs.json and any local "
            "wheels, plus bundle-manifest.json",
            "Carry the folder over and run `pedacito bundle verify "
            "./pedacito-offline`; exit 0 means every path, link and digest is "
            "intact",
            "On the air-gapped machine: `pedacito setup --offline "
            "./pedacito-offline --json`. It verifies the bundle again before "
            "writing anything",
            "The written profile sets check_for_updates = false and "
            "auto_refresh_model_catalog = false, and setup uses discover=False "
            "with no pull, serve, calibration or smoke call",
            "A tampered, incomplete or symlinked bundle exits 1 and leaves the "
            "config untouched",
        ],
        "keywords": ["offline", "air-gapped", "airgapped", "bundle", "manifest",
                     "sha256", "verify", "wheels", "parser metadata", "locales",
                     "no network", "zero network", "check_for_updates",
                     "auto_refresh_model_catalog"],
        "settings": ["check_for_updates", "auto_refresh_model_catalog"],
        "cli": ["bundle", "setup"],
    },
    {
        "id": "profiling-auto-tune",
        "title": "Profile the hardware and auto-tune model budgets",
        "summary": "`pedacito profile --show` combines a vendor-neutral hardware "
                   "snapshot (free VRAM/RAM with a source per number), a cached "
                   "prefill/generation probe and the active profile's tuning. "
                   "Set auto_tune = true to apply it; the default is off.",
        "steps": [
            "Run `pedacito profile` (or `pedacito models`) to see RAM/VRAM, "
            "the reader that answered (drm-sysfs, nvidia-smi, vm_stat, "
            "winapi), the footprint confidence and the last probe",
            "Run `pedacito profile --run` to force one tiny completion plus a "
            "2k-token prefill (512 when the window is smaller); the result is "
            "cached for a week per server+model",
            "Set auto_tune = true in the profile (Settings → Profiles → "
            "Profiling and auto-tuning) to adjust context_tokens, retrieval "
            "budgets and timeout from free memory",
            "A tight pool shrinks to the 4096-token safety floor; spare "
            "headroom is only proposed as growth, never forced",
            "Tiered local-moe servers keep max_concurrency = 1 and the 600 s "
            "timeout; hosted APIs get only their 30 s timeout default",
            "Missing telemetry (for example AMD/Intel on Windows) makes "
            "auto-tune abstain and leaves every value untouched",
            "`pedacito profile --reset` drops the cached measurements and the "
            "optimistic opt-in; the TUI uses /profile show|run|reset",
        ],
        "keywords": ["profile", "profiling", "auto tune", "auto_tune",
                     "hardware", "vram", "ram", "nvidia", "amd", "intel",
                     "apple silicon", "windows", "macos", "prefill",
                     "tokens per second", "confidence", "kv cache",
                     "footprint", "context_tokens"],
        "settings": ["auto_tune", "context_tokens", "timeout",
                     "max_concurrency", "model_params_b",
                     "model_active_params_b", "model_layers",
                     "model_kv_heads", "model_head_dim", "model_quant",
                     "model_arch"],
        "cli": ["profile", "models scan", "profiles"],
    },
    {
        "id": "reset-config",
        "title": "Reset settings / config to the baseline",
        "summary": "Reset the user config to pedacito's recommended defaults; "
                   "the old file is backed up first.",
        "steps": [
            "Topbar → ⚙ Settings → Raw file / reset",
            "Make sure Editing: User config is selected",
            "Click Reset to baseline defaults (Reset to Baseline) and confirm",
            "The old file is saved as config.toml.reset.<timestamp>.bak; "
            "project settings are not touched",
        ],
        "keywords": ["reset settings", "reset config", "reset my config",
                     "restore defaults", "baseline", "reset to baseline",
                     "wipe config", "start over"],
        "settings": ["default_profile", "base_url", "model", "vram_gb"],
        "cli": ["config", "reset"],
    },
    {
        "id": "undo-run",
        "title": "Undo an Auto or Edit run / restore a backup",
        "summary": "Every write is snapshotted first; restore the newest or a "
                   "chosen snapshot from the Workspace panel.",
        "steps": [
            "Bottom-right Workspace panel → Backups tab",
            "Click Restore on the snapshot you want (or Restore last backup)",
            "Confirm; files changed since then are overwritten, files created "
            "since stay on disk",
            "Use the CLI (restore --delete-created) if you also want the "
            "run's new files removed",
        ],
        "keywords": ["undo", "restore", "backup", "revert", "rollback",
                     "undo auto", "undo edit", "snapshot"],
        "settings": ["backup", "keep_backups"],
        "cli": ["restore", "prune"],
    },
    {
        "id": "rename-symbol",
        "title": "Rename a symbol across the project",
        "summary": "Project ▾ → Rename symbol… renames every exact identifier "
                   "deterministically (no model tokens): strings and comments "
                   "that merely contain the old name are left alone.",
        "steps": [
            "Project ▾ → Rename symbol… (needs a project open and no run in "
            "progress)",
            "Type the current name, the new name, and optionally one scope file",
            "Preview shows the per-file unified diffs; nothing is written yet",
            "Rename writes the change and snapshots the originals to "
            ".pedacito/backups/",
            "Undo it with Project ▾ → Restore from a backup… (or the CLI "
            "restore)",
            "Without a scope file every indexed source file is considered; "
            "with one, only that file and the files importing it",
        ],
        "keywords": ["rename", "refactor", "symbol", "identifier",
                     "rename symbol", "variable", "function name",
                     "rename across files"],
        "settings": ["allow_write", "backup"],
        "cli": ["rename", "restore"],
    },
    {
        "id": "reference-file",
        "title": "Reference a file in chat",
        "summary": "Insert an @path mention from the Files tab, or type it "
                   "directly in the composer.",
        "steps": [
            "Bottom-right Workspace panel → Files tab",
            "Click @ next to any file to insert @path/to/file into the chat "
            "input",
            "Or type @path/to/file directly in the message",
            "Click a file name to preview it; the preview has Use in chat too",
        ],
        "keywords": ["reference file", "mention file", "at file", "@", "attach",
                     "include file", "file in chat"],
        "settings": [],
        "cli": ["ask", "explain"],
    },
    {
        "id": "index-project",
        "title": "Build or refresh the index",
        "summary": "The topbar Index button builds the map; Shift-click builds "
                   "a quick index with no model summaries.",
        "steps": [
            "Topbar → Index (Shift-click for Quick, no summaries)",
            "Watch the index chip for files/units and the index timestamp",
            "Ask, Task/Edit and Auto need an index; New does not",
        ],
        "keywords": ["index", "build index", "refresh index", "index a "
                     "project", "map", "indexed", "no index"],
        "settings": ["include_references", "summarise_references",
                     "summary_batch"],
        "cli": ["index", "map", "files"],
    },
    {
        "id": "review-changes",
        "title": "Review changes before they are written",
        "summary": "Task/Edit in Review mode stages a diff in the middle pane; "
                   "accept or reject it there.",
        "steps": [
            "Composer → Task/Edit → Options → Writing: Review before writing",
            "Run the task; the Chat header shows Review staged: expand (or "
            "the middle Changes pane opens)",
            "Untick files to accept only some; use ✎ Edit proposed or "
            "Side by side / Unified",
            "Hunk-level sign-off: each change block inside a file is a Hunk "
            "N row with an accept-this-hunk-only checkbox; accepting a subset "
            "writes only the accepted hunks, and the file's SHA-256 is still "
            "re-checked before anything is written",
            "Each file shows clause badges (R1, R2, ...) for the parts of the "
            "task it serves; accepting only some files flags any clause left "
            "unaccepted",
            "Click Accept (or Accept N of M) / Reject",
        ],
        "keywords": ["review", "diff", "accept", "reject", "staged changes",
                     "before writing", "hunk", "hunks", "partial accept",
                     "sign off", "sign-off"],
        "settings": ["review", "backup", "atomic_edits"],
        "cli": ["ask"],
    },
    {
        "id": "write-direct",
        "title": "Write directly without the review page",
        "summary": "Choose direct writes in Task/Edit options, or pass --apply "
                   "on the CLI; backups are still taken first.",
        "steps": [
            "Composer → Task/Edit → Options → Writing: Write directly (backup "
            "first)",
            "Run the task; edits are applied and listed in the chat",
            "Bottom-right Workspace → Backups if you need to undo them",
        ],
        "keywords": ["write directly", "no review", "apply", "skip review",
                     "auto apply"],
        "settings": ["review", "backup", "atomic_edits"],
        "cli": ["ask"],
    },
    {
        "id": "run-auto",
        "title": "Run an autonomous Auto task",
        "summary": "Give Auto a goal; it writes a checklist and works through "
                   "it, optionally verifying every task.",
        "steps": [
            "Composer → Auto → describe the goal",
            "Options: Plan only, existing plan file, verify command, repair "
            "rounds, max tasks/minutes, git worktree, keep going, pip-install, "
            "diagnostics, force new plan",
            "Click Apply & run; the Plan panel shows progress and lets you "
            "Edit or Run the checklist",
        ],
        "keywords": ["auto", "autonomous", "plan", "checklist", "goal",
                     "verify", "worktree", "keep going"],
        "settings": ["auto_verify", "auto_repair_rounds", "auto_max_tasks",
                     "auto_max_minutes", "auto_install_deps",
                     "auto_diagnostics", "auto_smoke",
                     "auto_green_ratchet"],
        "cli": ["auto", "worktree"],
    },
    {
        "id": "plan-only",
        "title": "Only generate or edit the plan",
        "summary": "Tick Plan only in Auto options, or omit --apply on the "
                   "CLI; edit the checklist in the Plan panel.",
        "steps": [
            "Composer → Auto → Options → Plan only (write the checklist, "
            "change no files)",
            "Click Plan only to generate PLAN.md",
            "Plan panel → Edit → Save, or Run to implement it",
        ],
        "keywords": ["plan only", "generate plan", "edit plan", "checklist",
                     "PLAN.md"],
        "settings": ["auto_plan_file"],
        "cli": ["auto"],
    },
    {
        "id": "new-project",
        "title": "Start a new project from scratch",
        "summary": "Use New mode to plan, scaffold and optionally build a "
                   "brand-new project folder.",
        "steps": [
            "Composer → New → New project folder (Browse… for a parent)",
            "What to do: Preview the plan, Build it, Build then review, or "
            "Header skeleton only",
            "Optional: Complex hands implementation to the autonomous loop; "
            "set verify, repair, task/minute caps",
            "Click Create",
        ],
        "keywords": ["new project", "scaffold", "create project", "start",
                     "generate app"],
        "settings": ["max_new_files", "max_spec_chars", "auto_split_lines"],
        "cli": ["new"],
    },
    {
        "id": "calibrate-model",
        "title": "Calibrate a model / save its model card",
        "summary": "Calibrate from the topbar or Settings; progress streams to "
                   "the Logs tab. Every profile carries a calibration badge "
                   "(✓ Calibrated, ⚠ stale, ○ Not calibrated, ☁ Hosted API). "
                   "Calibration is only for local models: hosted buttons are "
                   "disabled because hosted models use provider-table defaults "
                   "automatically. Calibrate All Local Models… measures the "
                   "whole local pool as one job.",
        "steps": [
            "Topbar Row 2 → Calibrate (uses the active profile); the badge "
            "beside the picker shows its calibration state, and clicking "
            "○ Not calibrated opens Settings → Model discovery, where the "
            "Calibrate buttons live",
            "Or ⚙ Settings → Model discovery / Profiles → Calibrate; the "
            "profile row says Calibrated on DATE (score, specialties) or Not "
            "calibrated yet",
            "Project ▾ → Calibrate All Local Models… (or the button in Model "
            "discovery): confirm the listed local profiles, optionally tick "
            "Re-calibrate models that already have a fresh card, and watch "
            "the rows tick off as each card is saved; hosted profiles are "
            "excluded",
            "Watch Bottom-right Workspace → Logs; the model card tunes the "
            "remaining defaults, including the architecture library's "
            "recommended temperature, sampler and context window for local "
            "models, runs specialty probes (coding_logic, frontend_ui, "
            "3d_graphics_svg, general_use, plus SQL, math, translation, "
            "testing and planning) and surfaces small-context warnings when "
            "a tight window is detected",
            "A calibrated temperature replaces only default-level values: a "
            "temperature you set on a profile, a PEDACITO_* environment "
            "variable or a CLI flag always wins over the card",
        ],
        "keywords": ["calibrate", "model card", "measure model", "tune model",
                     "benchmark", "calibrate all", "calibration badge",
                     "stale card", "hosted calibration", "architecture "
                     "defaults", "coding_logic", "frontend_ui",
                     "3d_graphics_svg", "general_use", "small context warning"],
        "settings": ["use_model_card"],
        "cli": ["calibrate", "models scan", "profiles"],
    },
    {
        "id": "live-telemetry",
        "title": "Read the live telemetry footer / CLI ribbon",
        "summary": "A footer under the GUI workspace tracks the context window, "
                   "turn and session tokens, generation speed, KV cache hits "
                   "and folds while a task runs; the CLI prints the same "
                   "numbers as a one-line ribbon on stderr after each task.",
        "steps": [
            "GUI: the telemetry footer shows Context: used / window (percent) "
            "with a green (<70%), amber (70-85%) or red (>85%) bar, turn and "
            "session tokens, tok/s (last call and session average), KV cache "
            "hit %, fold count, and the active model with its specialty plus "
            "the orchestrator profile",
            "Click the footer to expand the drawer with the full per-call "
            "numbers; while a specialist holds the card the last-call numbers "
            "are the specialist's",
            "CLI: after each task a ribbon prints on stderr, e.g. [telemetry "
            "| ctx: ████░░░░░░ 38% (6,210/16,384) | turn: 6,210 in / 185 out "
            "| 43.5 tok/s | cache: 82%]; show_telemetry = false hides it, and "
            "--jsonl / rpc modes never print it",
            "In chat, /status and /cost show the same context bar and speeds; "
            "the rpc status reply carries context_utilization_pct, "
            "last_tok_per_s and avg_tok_per_s",
            "GUI hardware badge: RAM and VRAM totals refresh every 3 s from "
            "/api/hardware and are also pushed live over SSE; server probes "
            "run in parallel, so one slow server does not stall the badge. "
            "It shows totals only, with no per-process GPU attribution",
        ],
        "keywords": ["telemetry", "context bar", "context usage", "tokens per "
                     "second", "tok/s", "speed", "cache hit", "footer",
                     "ribbon", "folds", "show_telemetry", "hardware", "ram",
                     "vram", "memory badge", "gpu usage", "api/hardware"],
        "settings": ["show_telemetry", "context_tokens"],
        "cli": ["ask", "chat", "rpc"],
    },
    {
        "id": "tune-small-models",
        "title": "Tune settings for small or weak models",
        "summary": "Auto-Tune sets the universal budgets; per-model guard "
                   "rails live in the profile's Reasoning & Execution "
                   "Overrides.",
        "steps": [
            "⚙ Settings → Auto-Tune → answer hardware, model class, codebase "
            "size, priority and the dual-GPU question → Preview recommendation "
            "→ Apply; a dual-GPU answer also offers Create starter Scout & "
            "pair… to split lookups onto a second card",
            "⚙ Settings → Profiles → select the small model → Reasoning & "
            "Execution Overrides: incremental_edit_loop, edit_plan_brief, "
            "step_reasoning_first, dynamic_tool_pruning, repair_rounds",
            "Reduce max_read_tokens / max_gathered_chars if the window is "
            "small; keep best_of at 1 to save tokens",
        ],
        "keywords": ["small model", "small models", "weak model", "tiny",
                     "budget", "tune settings", "autotune", "auto-tune",
                     "reasoning overrides"],
        "settings": ["max_read_tokens", "max_gathered_chars",
                     "max_total_model_calls", "incremental_edit_loop",
                     "edit_plan_brief", "step_reasoning_first",
                     "dynamic_tool_pruning", "repair_rounds",
                     "post_edit_check", "static_gate", "best_of"],
        "cli": ["calibrate", "profiles"],
    },
    {
        "id": "change-theme",
        "title": "Change the GUI color scheme",
        "summary": "Open the Theme Manager from the top bar. The choice is "
                   "saved in themes.json beside your config.",
        "steps": [
            "Top bar → palette button (theme manager and custom color editor)",
            "Pick one of the nine built-in schemes: slate, light, daylight, "
            "nord, midnight, jazz_solo, trapper_keeper, memphis_arcade or "
            "windbreaker (the TUI's /theme offers the same set)",
            "Or save a custom theme with ten color tokens; a project can pin "
            "its own theme in .pedacito/config.json",
        ],
        "keywords": ["theme", "color scheme", "colour scheme", "dark mode",
                     "light mode", "theme manager", "palette"],
        "settings": [],
        "cli": ["config"],
    },
    {
        "id": "api-key-hosted",
        "title": "Configure a hosted API key / server",
        "summary": "Put the server URL, model and API key in the profile; for "
                   "hosted APIs prefer api_key_env so the secret stays out of "
                   "the file.",
        "steps": [
            "⚙ Settings → Profiles → select or create a profile",
            "Connection & Capabilities → base_url, model, api_key; click Test "
            "connection to list models",
            "For env-var secrets: ⚙ Settings → All settings → Apply to: "
            "Profile: NAME → api_key_env → Save",
            "The Raw file / reset tab never shows a stored key: it is masked "
            "as ***REDACTED***, and saving the mask unchanged keeps the stored "
            "value (a mask for a key the file does not have is refused)",
            "Set json_mode = object for hosted APIs that reject json_schema",
            "api.anthropic.com uses the native /v1/messages transport by "
            "default (anthropic_native = true): explicit cache_control "
            "breakpoints with a 5m/1h prompt_cache_ttl, "
            "cache_read_input_tokens / cache_creation_input_tokens usage, "
            "native extended thinking, tools and images; set "
            "anthropic_native = false for the OpenAI-compatible layer",
            "Google Gemini (generativelanguage.googleapis.com) uses the native "
            "generateContent transport by default (gemini_native = true; false "
            "uses the OpenAI-compatible shim). OpenAI o3/o4/GPT-5 reasoning "
            "models can opt into the Responses API with openai_responses = "
            "true, or provider = \"openai-responses\"",
            "Keep the key out of the file: api_key = \"keyring:<service>/"
            "<account>\" or api_key_keyring = \"<service>/<account>\" reads the "
            "OS keychain once the optional extra is installed: pip install "
            "\"pedacito[keyring]\"",
        ],
        "keywords": ["api key", "hosted", "openai", "deepseek", "anthropic",
                     "server url", "base_url", "api_key_env", "authentication",
                     "anthropic_native", "claude", "cache_control",
                     "messages api", "cache_read_input_tokens", "gemini",
                     "google", "generatecontent", "responses api", "o3",
                     "gpt-5", "keyring", "keychain"],
        "settings": ["base_url", "api_key", "api_key_env", "api_key_keyring",
                     "model", "json_mode", "tier", "anthropic_native",
                     "gemini_native", "openai_responses", "prompt_cache",
                     "prompt_cache_ttl"],
        "cli": ["config", "models scan", "calibrate"],
    },
    {
        "id": "provider-registry",
        "title": "Provider catalog, capabilities and opt-in probes",
        "summary": "One registry in pedacito/providers.py lists the hosted "
                   "providers and local runtimes, matches hosts exactly, and "
                   "reports only evidenced capabilities: unknown stays "
                   "unverified, never green.",
        "steps": [
            "⚙ Settings → Model discovery → Add Hosted Provider keeps the "
            "seven-entry quick-add catalog; the full registry also covers "
            "Groq, Cerebras, Fireworks, Together, xAI, Mistral, Moonshot/Kimi, "
            "MiniMax, Z.ai/GLM, NVIDIA NIM, Hugging Face, LiteLLM and more",
            "Local presets include LM Studio, Ollama, llama.cpp, vLLM, "
            "Lemonade, Strata/Avalon, MLX-LM, SGLang, TabbyAPI, KoboldCpp "
            "and LocalAI; an exact local runtime label counts as local, a "
            "look-alike provider name does not",
            "Host matching is equality or a dot-boundary suffix: "
            "api.openai.com.attacker.test and notapi.openai.com stay custom",
            "Capabilities are tri-state (None = unknown). A probe runs only "
            "with explicit consent, sends one minimal bounded request, refuses "
            "redirects and caches for 24 h beside config.toml; import and "
            "ordinary calls never probe",
            "Azure OpenAI, AWS Bedrock and Google Vertex are gateway-only: "
            "they need a configured OpenAI-compatible gateway and report "
            "unverified rather than claiming native auth",
            "Reasoning state survives tool turns: reasoning_content, signed "
            "Anthropic thinking blocks and Gemini thoughtSignature are replayed "
            "as protocol metadata, never as visible content",
        ],
        "keywords": ["provider catalog", "provider registry", "capabilities",
                     "capability matrix", "probe", "unverified", "azure",
                     "bedrock", "vertex", "gateway", "litellm", "groq",
                     "cerebras", "fireworks", "together", "xai", "mistral",
                     "moonshot", "kimi", "minimax", "z.ai", "glm", "nvidia",
                     "hugging face", "lm studio", "ollama", "llama.cpp", "vllm",
                     "mlx", "sglang", "tabbyapi", "koboldcpp", "localai",
                     "reasoning_content", "thoughtsignature", "host matching"],
        "settings": ["base_url", "prompt_cache", "json_mode", "tier",
                     "anthropic_native", "gemini_native", "openai_responses"],
        "cli": ["models scan", "config"],
    },
    {
        "id": "find-logs",
        "title": "Find logs and terminal output",
        "summary": "The Workspace Logs tab carries everything Pedacito prints; "
                   "session transcripts live under .pedacito/sessions/.",
        "steps": [
            "Bottom-right Workspace panel → Logs tab",
            "Use follow to auto-scroll; Clear empties the visible terminal",
            "Project ▾ → Clear terminal does the same from the topbar; "
            "Project ▾ → Background servers… tails a dev server's own log",
            "CLI: session records are .pedacito/sessions/*.md; log.txt has the "
            "event trace",
        ],
        "keywords": ["logs", "terminal", "output", "session record", "log.txt",
                     "debug"],
        "settings": ["log_events", "log_sessions", "log_max_bytes",
                     "keep_events", "keep_sessions"],
        "cli": ["prune", "procs"],
    },
    {
        "id": "backups-location",
        "title": "Find or manage backups",
        "summary": "Snapshots appear in Workspace → Backups and live under "
                   ".pedacito/backups/<stamp>/.",
        "steps": [
            "Bottom-right Workspace panel → Backups tab",
            "The list shows snapshot name, file count and time; Restore copies "
            "one back",
            "CLI: pedacito restore . --list shows the same snapshots",
        ],
        "keywords": ["backups", "snapshots", "where are backups", "restore",
                     "undo"],
        "settings": ["backup", "keep_backups"],
        "cli": ["restore", "prune"],
    },
    {
        "id": "project-upkeep",
        "title": "Project ▾ upkeep: memory, skills, background servers, "
                 "checks, prune, reset state",
        "summary": "The Project ▾ menu holds the upkeep dialogs: remembered "
                   "facts and repo lessons, the skills library & creator, "
                   "background dev servers, on-demand project checks, "
                   "pruning old sessions/backups, and a previewed reset of "
                   "the project's runtime state.",
        "steps": [
            "Project ▾ → Memory & repo lessons…: list, add or forget "
            "remembered facts (this project or all projects) and read the "
            "repair lessons; the same store as pedacito memory",
            "Project ▾ → Skills library & creator…: browse the nineteen "
            "built-in starters plus user/project skills, preview a task's "
            "trigger matches, and write or auto-draft custom skills "
            "(pedacito skills)",
            "Project ▾ → Background servers…: start a named dev server "
            "(e.g. npm run dev), tail its logs, stop it; the same engine as "
            "pedacito serve / pedacito procs",
            "Project ▾ → Run project checks…: run diagnose (the project's "
            "linter/typecheck), webcheck (static web contracts) or domcheck "
            "(headless DOM smoke, needs Playwright) on demand",
            "Project ▾ → Prune old sessions/backups…: Preview then Prune the "
            "oldest sessions/backups beyond the keep limits (pedacito prune)",
            "Project ▾ → Reset project state…: preview, then wipe "
            ".pedacito/ runtime state with Keep remembered facts / Keep "
            "authored rules, skills & prompts checkboxes and an optional "
            "reindex; source code and .pedacito.toml are never touched "
            "(pedacito reset)",
        ],
        "keywords": ["project menu", "upkeep", "memory dialog",
                     "skills library", "background servers", "dev server",
                     "project checks", "run checks", "prune sessions",
                     "prune backups", "reset project", "reset project state",
                     "wipe state", "repo lessons"],
        "settings": ["keep_sessions", "keep_backups", "micro_facts"],
        "cli": ["memory", "skills", "serve", "procs", "diagnose", "webcheck",
                "domcheck", "prune", "reset"],
    },
    {
        "id": "skills-library",
        "title": "Skills library & creator: browse, match, write skills",
        "summary": "Project ▾ → Skills library & creator… (also ⚙ Settings → "
                   "Quick links) browses the nineteen built-in starters plus "
                   "your user and project skills, previews which checklists "
                   "a task injects, and creates custom skills by hand or "
                   "with a model draft.",
        "steps": [
            "Project ▾ → Skills library & creator… opens the library; each "
            "row carries a scope badge (bundled / user / project)",
            "Type a task in the preview box and press Enter: the matching "
            "skills light up (top-2 trigger matches, ≤1,200 chars injected)",
            "Click a skill to read its triggers and checklist body",
            "+ New Custom Skill opens the editor: name (slug), description, "
            "comma-separated triggers and the checklist body",
            "✦ Auto-Draft from Description asks the active model to write "
            "the whole skill from your one-line description; review the "
            "draft before saving",
            "Save to Project writes .pedacito/skills/<name>.md; Save to "
            "Global writes ~/.config/pedacito/skills/<name>.md; Edit and "
            "Delete manage custom skills (built-ins are immutable)",
        ],
        "keywords": ["skill", "skills", "custom skill", "create skill",
                     "skill library", "skill creator", "draft skill",
                     "auto-draft", "triggers", "checklist", "delete skill"],
        "settings": ["use_skills", "max_skill_catalog_chars"],
        "cli": ["skills"],
    },
    {
        "id": "consolidate-session",
        "title": "Consolidate a long session into a handoff",
        "summary": "The Consolidate Session button in the telemetry footer "
                   "(or Project ▾ → Consolidate session…) distils the chat "
                   "transcript into a structured handoff under 400 tokens, "
                   "saves .pedacito/consolidated_session.md, and restarts "
                   "the chat from that handoff so the next turn starts "
                   "small. The Context Meter updates immediately.",
        "steps": [
            "Click Consolidate Session in the telemetry bar (footer) and "
            "confirm; a running job must be stopped first",
            "The handoff keeps four sections: Goal & Context, Files "
            "Modified & Key Decisions, Verified Test Status, Open Next Steps",
            "The transcript resets to the single handoff card; durable "
            "decisions are pinned to memory.md",
            "CLI twins: /consolidate (alias /compact) in pedacito chat, "
            "pedacito memory --consolidate, and the RPC consolidate method",
        ],
        "keywords": ["consolidate", "compact", "handoff", "session summary",
                     "context full", "long session", "compress session",
                     "checkpoint", "context meter"],
        "settings": ["use_memory", "context_tokens"],
        "cli": ["memory", "chat", "rpc"],
    },
    {
        "id": "conversation-threads",
        "title": "Switch, start or delete chat conversations",
        "summary": "The Chat header holds saved threads for this project.",
        "steps": [
            "Chat header → thread dropdown to switch conversations",
            "+ New starts another thread without losing the current one",
            "Delete removes the open thread; Clear empties the transcript",
            "Threads are saved under .pedacito/gui/threads/",
        ],
        "keywords": ["thread", "conversation", "chat history", "new chat",
                     "delete chat", "switch chat"],
        "settings": ["log_sessions"],
        "cli": ["chat"],
    },
    {
        "id": "steer-task",
        "title": "Steer a running task or stop it",
        "summary": "While a Task/Edit runs, type a note and press Enter to "
                   "deliver it at the next step; Stop cancels.",
        "steps": [
            "While Task/Edit is running, type into the composer and press "
            "Enter (the send hint says delivered at the next lookup step)",
            "Use Stop in the chat header or Activity panel to cancel",
            "Steering needs allow_steering (on by default)",
        ],
        "keywords": ["steer", "stop", "cancel", "running task", "interrupt"],
        "settings": ["allow_steering"],
        "cli": ["chat"],
    },
    {
        "id": "attach-file",
        "title": "Attach a file as the task, question or spec",
        "summary": "Attach a text file in the composer or drag one in; it "
                   "travels with the run.",
        "steps": [
            "Composer → 📎 Attach (or drag a text file into the composer)",
            "The attachment chip appears above the input; remove it with ✕",
            "CLI: pass a larger spec with --spec FILE to new/auto",
        ],
        "keywords": ["attach", "upload", "drop file", "spec file", "text file"],
        "settings": ["max_spec_chars"],
        "cli": ["new", "auto", "ask"],
    },
    {
        "id": "allow-tools",
        "title": "Allow shell, write, browser or screenshot tools",
        "summary": "These are opt-in trust settings in All settings; they let "
                   "the model run commands or write during gather.",
        "steps": [
            "⚙ Settings → All settings → search for allow_shell / allow_write "
            "/ allow_browser / allow_screenshots",
            "Apply to: Global (every profile), choose on, then Save",
            "Review the safety companions too: shell_allowlist, shell_deny, "
            "sandbox, sandbox_network",
            "In a project's own .pedacito.toml these toggles stay ignored "
            "until you read that file and run pedacito trust PROJ; your user "
            "config and --config FILE need no approval",
        ],
        "keywords": ["allow shell", "run commands", "allow write", "browser",
                     "screenshots", "permissions", "tools", "sandbox", "mcp",
                     "model context protocol", "lsp", "language server"],
        "settings": ["allow_shell", "allow_write", "allow_browser",
                     "allow_screenshots", "shell_allowlist", "shell_deny",
                     "sandbox", "sandbox_network", "scrub_env", "allow_mcp",
                     "mcp_servers", "mcp_timeout", "allow_lsp", "lsp_servers",
                     "lsp_diagnostics_gate"],
        "cli": ["config"],
    },
    {
        "id": "verify-tests",
        "title": "Run tests or verification after edits",
        "summary": "Auto mode can run a verify command after every task; "
                   "Task/Edit can run the project's tests after applied edits.",
        "steps": [
            "Composer → Auto → Options → Verify command after each task "
            "(e.g. pytest -q)",
            "Composer row → Post-edit verify checkbox (or TUI /verify on) detects "
            "the project runner and stores it in auto_verify; /verify status "
            "shows the gates, rounds and ratchet",
            "⚙ Settings → All settings → search verify_tests → on; set "
            "test_command if detection guesses wrong",
            "CLI: pedacito auto ... --apply --verify \"pytest -q\"; "
            "pedacito tests . --files src/app.py shows impacted tests",
            "A failure the command ledger already recorded before this run is "
            "labelled pre-existing and does not trigger repair",
        ],
        "keywords": ["run tests", "verify", "pytest", "verification",
                     "test command", "impacted tests", "after edits"],
        "settings": ["verify_tests", "test_command", "test_timeout",
                     "auto_verify", "auto_repair_rounds",
                     "auto_diagnostics", "static_gate"],
        "cli": ["auto", "tests", "ask"],
    },
    {
        "id": "set-up-config",
        "title": "Set up config.toml for the first time",
        "summary": "Use the first-run Settings wizard, or create and test a "
                   "minimal config from the CLI.",
        "steps": [
            "First run: ⚙ Settings opens the setup wizard",
            "Enter Server URL, click Find servers or Test, pick the model, "
            "set VRAM (blank for hosted), then Create config",
            "Later edits: ⚙ Settings → Profiles / All settings / Raw file",
        ],
        "keywords": ["set up config", "first run", "create config", "config.toml",
                     "setup", "install", "server"],
        "settings": ["base_url", "model", "vram_gb", "default_profile"],
        "cli": ["config"],
    },
    {
        "id": "check-model",
        "title": "Check that the model server works",
        "summary": "Click the topbar model chip or use Test connection / "
                   "pedacito config --check.",
        "steps": [
            "Topbar Row 2 → click the model chip (or Project ▾ → Check model "
            "(loads it))",
            "⚙ Settings → Profiles → Test connection lists the server's models",
            "CLI: pedacito config --check; --doctor also probes structured "
            "output and context",
        ],
        "keywords": ["check model", "test connection", "server down",
                     "model not found", "connection", "warmup"],
        "settings": ["base_url", "model", "timeout", "load_wait_seconds",
                     "max_consecutive_failures"],
        "cli": ["config", "calibrate"],
    },
    {
        "id": "find-settings",
        "title": "Find or change any setting",
        "summary": "All settings is a searchable form for every config key, "
                   "applied globally or to one profile.",
        "steps": [
            "⚙ Settings → All settings",
            "Type in search settings… (the key or words from its help)",
            "Apply to: Global (every profile) or Profile: NAME",
            "Change the control, then Save N changes; the Raw file tab edits "
            "TOML directly",
        ],
        "keywords": ["find setting", "change setting", "all settings", "search "
                     "settings", "config option", "preference"],
        "settings": [],
        "cli": ["config"],
    },
    {
        "id": "cli-gui-cheatsheet",
        "title": "CLI vs GUI cheat sheet",
        "summary": "The GUI and CLI drive the same engine; use whichever is "
                   "closer to the task.",
        "steps": [
            "Open/index: Topbar Open + Index ↔ pedacito gui / pedacito index .",
            "Ask: Ask mode ↔ pedacito explain . -q \"...\"",
            "Edit: Task/Edit ↔ pedacito ask . -t \"...\" --apply (or --review)",
            "Automate: Auto mode ↔ pedacito auto . -t \"...\" --apply",
            "Models: Profile dropdown / Settings ↔ pedacito profiles / pedacito "
            "models scan",
            "Undo: Workspace → Backups ↔ pedacito restore .",
            "Settings: ⚙ Settings ↔ edit config.toml / pedacito config",
        ],
        "keywords": ["cheat sheet", "cheatsheet", "cli vs gui", "gui vs cli",
                     "comparison", "which command", "same"],
        "settings": [],
        "cli": ["gui", "ask", "explain", "auto", "index", "profiles",
                "models scan", "restore", "config"],
    },
    {
        "id": "refine-prompt",
        "title": "Turn a one-sentence idea into a full spec (✦ Refine Prompt)",
        "summary": "Refine Prompt rewrites a brief request into a repo-aware spec "
                   "with locked file targets and interface signatures. Undo "
                   "Refine restores your original text.",
        "steps": [
            "Type your idea in the composer (Task/Edit, Auto or New)",
            "Click ✦ Refine Prompt. The composer now holds a spec: Objective, "
            "Files to Create or Modify, Interface Contracts, Requirements and "
            "Edge Cases, Verification",
            "Drag the top edge of the composer to resize it, then review the "
            "spec before you press Run",
            "Click ↶ Undo Refine to put back the text you wrote",
            "CLI: add --refine to pedacito ask, new or auto",
        ],
        "keywords": ["refine", "refine prompt", "spec", "architect", "expand idea",
                     "one sentence", "undo refine", "brief", "idea", "prompt"],
        "settings": [],
        "cli": ["ask", "new", "auto"],
    },
    {
        "id": "permission-dialog",
        "title": "Approve or deny a Permission requested dialog",
        "summary": "When the model asks for something gated (web access, a package "
                   "install, an unapproved shell command or a sensitive file), the "
                   "run pauses until you answer.",
        "steps": [
            "Read the badge, the action, the reason and the exact target shown in "
            "the dialog",
            "Allow Once: this single request only",
            "Allow for This Run: no more prompts for this kind of request until "
            "the run ends",
            "Always Allow: never asks again for that request. It is saved to your "
            "config when one exists. Web access flips enable_web, shell commands "
            "flip allow_shell",
            "Allow '<pattern>' in this project (GUI) or p in the TUI: a shell "
            "command matching a narrow rule skips the prompt in that project "
            "only. The rule is saved to shell_allowlist_by_project; package "
            "installs, shells and chained commands are never covered",
            "Deny & Redirect: refuses the request. The model is told to continue "
            "with local project files only. Stop, or letting the dialog time out, "
            "also denies",
            "The CLI has no dialog: a gated tool returns its 'disabled in config' "
            "error unless the matching setting is on",
        ],
        "keywords": ["permission", "permissions", "allow", "deny", "approve",
                     "approval", "always allow", "allow once", "popup", "dialog",
                     "blocked", "waiting", "redirect", "allow in this project",
                     "project allow rule", "shell allowlist", "allow rule"],
        "settings": ["enable_web", "allow_shell", "allow_fetch",
                     "shell_allowlist_by_project"],
        "cli": ["config"],
    },
    {
        "id": "web-access",
        "title": "Let the model read web pages and search (enable_web)",
        "summary": "Web access is off by default. fetch_url and web_search run "
                   "when enable_web is on, or when you approve each call in the "
                   "permission dialog.",
        "steps": [
            "⚙ Settings → All settings → search enable_web → Apply to: Global → "
            "on → Save",
            "Or leave it off and approve calls one at a time in the Permission "
            "requested dialog",
            "Loopback, link-local and private-network addresses are refused unless "
            "you list them in fetch_allowed_hosts",
            "A public name that resolves to a private address is refused too "
            "(DNS rebinding); the connection is pinned to the checked IP",
            "Config form: enable_web = true in config.toml",
        ],
        "keywords": ["web", "internet", "online", "fetch", "fetch url", "web search",
                     "enable web", "url", "documentation", "browse", "download"],
        "settings": ["enable_web", "fetch_allowed_hosts", "allow_fetch"],
        "cli": ["config"],
    },
    {
        "id": "agent-view",
        "title": "Watch and steer background sessions (Agents)",
        "summary": "The Agents panel lists the live daemon and background sessions: "
                   "status, task, progress, tokens, cost and changed files. Attach, "
                   "steer, cancel or open a redacted diff from each card.",
        "steps": [
            "Start a background session from the CLI with --background (the "
            "daemon starts with it, or run pedacito daemon start)",
            "Top bar → Agents: the list refreshes every few seconds while it is open",
            "Steer queues a note the session reads between its steps; Cancel stops "
            "its current run and keeps what it already wrote",
            "Diff shows the session's changes, redacted; nothing is applied from here",
            "max_parallel_sessions caps how many background sessions run at once",
        ],
        "keywords": ["agents", "agent view", "background", "daemon", "sessions",
                     "steer", "attach", "cancel background", "watch agent", "live"],
        "settings": ["max_parallel_sessions", "daemon_auto_start"],
        "cli": ["daemon"],
    },
    {
        "id": "notifications",
        "title": "Get notified when a run finishes, fails or needs permission",
        "summary": "Desktop popups, the terminal bell, GUI toasts and an optional "
                   "webhook report done, failed, permission and budget events. Each "
                   "channel is opt-in except the GUI toast.",
        "steps": [
            "⚙ Settings → All settings → search notify_ → turn on the channels you want → Save",
            "Or in config.toml: notify_desktop = true, notify_bell = true, notify_gui = true",
            "Webhook: set notify_webhook_url and notify_webhook_events; a project file "
            "cannot set the URL (it is a trusted setting)",
            "Private or loopback webhook hosts are refused unless listed in fetch_allowed_hosts",
            "Payloads are redacted for secrets before any channel sends them; a headless "
            "machine skips the desktop popup silently",
        ],
        "keywords": ["notify", "notification", "notifications", "alert", "toast",
                     "webhook", "bell", "desktop notification", "popup", "tell me when",
                     "done notification"],
        "settings": ["notify_desktop", "notify_bell", "notify_gui", "notify_webhook_url",
                     "notify_webhook_events", "fetch_allowed_hosts"],
        "cli": ["config"],
    },
    {
        "id": "green-ratchet",
        "title": "See an Auto step rolled back (green ratchet)",
        "summary": "Auto saves a snapshot before each step. A step that still fails "
                   "after its repair rounds is undone, so the next step builds on "
                   "the last passing state.",
        "steps": [
            "Nothing to click: it runs in every Auto run while auto_green_ratchet "
            "is on",
            "A rollback shows as ROLLED BACK in the Activity log and as a chat note "
            "listing the restored and deleted files",
            "Old snapshots are pruned when the run ends (auto_keep_checkpoints)",
            "Turn it off in All settings (auto_green_ratchet) if you want failed "
            "steps left on disk",
        ],
        "keywords": ["rollback", "roll back", "green ratchet", "checkpoint",
                     "undo step", "failed step", "restore step", "auto rollback",
                     "step failed", "revert step"],
        "settings": ["auto_green_ratchet", "auto_keep_checkpoints",
                     "auto_checkpoint_max_files", "auto_checkpoint_max_file_bytes"],
        "cli": ["auto"],
    },
    {
        "id": "run-benchmarks",
        "title": "Compare models with the eight diagnostic benchmarks",
        "summary": "▦ Benchmarks builds one small project with the chosen profile and "
                   "grades it with a hidden rubric, including sqlite_ledger_cli "
                   "and canvas_3d_viewer. The pelican SVG benchmark also "
                   "shows the drawing the model produced.",
        "steps": [
            "Top bar → ▦ Benchmarks",
            "Pick a profile and one of the eight benchmarks (including "
            "sqlite_ledger_cli and canvas_3d_viewer), then Run Benchmark",
            "Read the holdout score, the shortcomings and the report. The pelican "
            "benchmark shows its SVG inline",
            "Open Generated Project keeps the folder on disk to inspect or run",
        ],
        "keywords": ["benchmark", "benchmarks", "score", "rubric", "compare models",
                     "pelican", "svg", "bicycle", "holdout", "test model", "grade",
                     "sqlite_ledger_cli", "canvas_3d_viewer"],
        "settings": [],
        "cli": ["calibrate", "eval", "bench"],
    },
    {
        "id": "run-test-gather",
        "title": "Let the model run one scoped test while it investigates",
        "summary": "During gather the model can run a single scoped test (one test "
                   "file or node id) and read the live traceback before it writes a "
                   "fix. Python runs under pytest; *.test.* / *.spec.* files under "
                   "Vitest or Node's runner, *_test.go under go test, tests/*.rs "
                   "under cargo test. It is on by default and never runs a shell "
                   "command line.",
        "steps": [
            "Nothing to click: the run_test action is offered when the project has "
            "tests or the task names a failure",
            "The runner follows the target: pytest for Python, Vitest (else "
            "node --test) for *.test.* / *.spec.*, go test for *_test.go, "
            "cargo test --test NAME for tests/*.rs; every branch is argv-only, "
            "workspace-contained and capped at 15 seconds",
            "⚙ Settings → All settings → search enable_run_test_in_gather (on by default)",
            "When it is off, each run_test request appears in the Permission "
            "requested dialog under Test Execution",
            "Allow Once or Allow for This Run lets that request through; Always "
            "Allow turns the setting on",
        ],
        "keywords": ["run test", "run_test", "pytest", "traceback", "live test",
                     "test in gather", "investigate", "failing test", "scoped test",
                     "run tests during investigation", "vitest", "node test",
                     "go test", "cargo test"],
        "settings": ["enable_run_test_in_gather"],
        "cli": ["tests", "ask"],
    },
    {
        "id": "api-oracle",
        "title": "Look up exact library signatures before writing code",
        "summary": "When a task names a library that the project's manifests "
                   "declare exactly, the read-only api gather action returns "
                   "the package version and exact public signatures from static "
                   "Python .pyi/.py files plus distribution metadata, and from "
                   "contained node_modules *.d.ts declarations. It never imports "
                   "package code or uses the network by default. A miss is "
                   "unknown, not proof the API is missing.",
        "steps": [
            "Nothing to click: the api action appears only when the task names "
            "a declared dependency such as requests or react",
            "The model calls action=api with symbol=<library> and an optional "
            "pattern such as Session or useState; the answer lists exact "
            "signatures and the declaration source label",
            "⚙ Settings → All settings → search api_oracle_exec (off by default) "
            "to permit optional go doc, cargo metadata --offline --no-deps or "
            "Python inspect enrichment; it also needs allow_shell and an "
            "allowing policy",
            "Static results are cached under .pedacito/cache/api by package, "
            "environment, version and declaration hashes; a version or "
            "declaration change invalidates the old entry",
            "When the answer says unknown, confirm with read/grep or the "
            "library's own docs; do not assume the API does not exist",
        ],
        "keywords": ["api", "api oracle", "library", "signature", "signatures",
                     "stub", "pyi", "d.ts", "typescript declarations", "go doc",
                     "cargo metadata", "inspect", "api_oracle_exec", "offline",
                     "hallucination", "exact api"],
        "settings": ["api_oracle_exec", "allow_shell"],
        "cli": ["ask", "chat"],
    },
    {
        "id": "frontend-contracts",
        "title": "Catch broken page assets and DOM id mismatches",
        "summary": "For HTML and JavaScript projects Pedacito checks, before the tests "
                   "run, that every local script and stylesheet exists, that literal "
                   "getElementById and querySelector('#id') lookups match an id in the "
                   "HTML, and that changed JavaScript parses.",
        "steps": [
            "Nothing to click: it runs after each applied edit in Task/Edit and Auto",
            "A finding is reported as a FrontendContractError that names the file, "
            "the line and the missing id or asset; the repair round receives it",
            "⚙ Settings → All settings → search frontend_contracts to turn it off "
            "(on by default)",
            "For an on-demand check of the whole project, run pedacito webcheck PROJECT",
            "webcheck is static (regex, notice-level). To prove the page actually "
            "MOUNTS, run pedacito domcheck PROJECT (headless Chromium; needs "
            "Playwright), or set verify_dom = true with allow_shell to gate edits on it",
        ],
        "keywords": ["dom", "html", "javascript", "js", "getelementbyid",
                     "queryselector", "script src", "stylesheet", "asset",
                     "broken link", "missing id", "frontend", "page does not load",
                     "contract", "webcheck", "domcheck", "mount", "headless"],
        "settings": ["frontend_contracts", "post_edit_check", "verify_dom",
                     "dom_entry", "dom_timeout"],
        "cli": ["webcheck", "domcheck", "auto"],
    },
    {
        "id": "repair-lessons",
        "title": "Repo gotchas and repair lessons (micro_facts.json)",
        "summary": "When a repair round fixes a failed check (syntax, static, frontend "
                   "or test), Pedacito writes one short lesson to "
                   ".pedacito/micro_facts.json under anti_patterns. Later runs in that "
                   "repository see the lessons as hints.",
        "steps": [
            "Nothing to click: a lesson is written only after the failing check "
            "passes again in the same task",
            "The file keeps at most eight lessons, de-duplicated; a lesson about a "
            "file that was deleted is dropped",
            "Lessons carry runs/recurred/avoided counters from observed checks; one "
            "that never avoids its failure kind across five runs moves to "
            "retired_lessons",
            "A lesson confirmed twice whose files share one directory is promoted "
            "into an auto-managed path-scoped rule (.pedacito/rules/auto_<dir>.md) "
            "shown only when the model reads a file in that directory",
            "To read or forget them: Project ▾ → Memory & repo lessons…, or "
            "open .pedacito/micro_facts.json in your editor; deleting the file "
            "forgets everything it recorded",
            "⚙ Settings → All settings → search micro_facts to turn recording and "
            "injection off, or max_micro_fact_tokens to change the budget",
        ],
        "keywords": ["lessons", "gotchas", "anti patterns", "anti-patterns",
                     "repair lesson", "micro facts", "micro_facts", "repo facts",
                     "remember fix", "learned", "what it learned"],
        "settings": ["micro_facts", "max_micro_fact_tokens"],
        "cli": ["memory", "auto"],
    },
    {
        "id": "scout-model",
        "title": "Use a fast scout model for lookups (scout_profile)",
        "summary": "The scout profile runs the gather lookups (grep, read, outline, find "
                   "and similar) on a small, fast model while the active profile keeps "
                   "planning, answering and editing. Built for two GPUs. A scout that is "
                   "missing or unreachable falls back to the active profile.",
        "steps": [
            "Quick path: ⚙ Settings → Profiles → Dual-GPU / Scout + Architect "
            "Pairing → pick the Architect (planner/editor) and a Scout, or "
            "➕ Create a starter Scout profile… (second server URL, model id, "
            "VRAM, tier) → Save pairing; it writes default_profile + "
            "scout_profile in one comment-preserving edit",
            "The Dual-GPU / Scout + Architect Pairing panel is collapsed by "
            "default; its header shows Paired or Not configured, and the "
            "Configure button opens the form",
            "⚙ Settings → Auto-Tune → answer the dual-GPU question; when a "
            "second card fits, the preview offers Create starter Scout & pair…",
            "Manual path: ⚙ Settings → Profiles: create or select a second "
            "profile for the small model, with its own base_url and model",
            "⚙ Settings → All settings → search scout_profile → choose that profile in "
            "the dropdown, or None (use active profile) to turn it off",
            "While it is active, the topbar shows a Scout: <profile> badge beside the "
            "model chip",
            "Keep the large model as the active profile so answers and edits stay on it",
        ],
        "keywords": ["scout", "scout profile", "scout model", "architect", "two gpus",
                     "dual gpu", "second gpu", "fast model", "lookup model",
                     "gather model", "split models", "small model for search",
                     "pairing", "scout pairing", "architect pairing"],
        "settings": ["scout_profile", "default_profile"],
        "cli": ["profiles", "config", "ask"],
    },
    {
        "id": "image-generation",
        "title": "Generate an image with a local image model",
        "summary": "Draw an image with an image-model profile (Lemonade "
                   "sd-cpp, Stable Diffusion, Flux or a hosted image "
                   "endpoint). The dialog, the CLI and the TUI all use the "
                   "image profile and save into the project under "
                   ".pedacito/images/ unless you choose a path.",
        "steps": [
            "Project ▾ → 🎨 Generate image…",
            "Type the prompt; optionally set Size, Steps, Seed, Negative "
            "prompt and a Save path, then click Generate",
            "No image profile yet? ⚙ Settings → Model discovery → Scan "
            "local servers; image generators get a 🎨 Image badge. Click "
            "Probe image to verify the endpoint with one fast 512x512 call",
            "Set image_profile to pick the profile and allow_image_gen = "
            "true to let the agent call generate_image on its own",
            "CLI: pedacito image \"PROMPT\"; TUI: /image PROMPT",
        ],
        "keywords": ["generate image", "image generation", "draw image",
                     "picture", "stable diffusion", "flux", "sd-cpp",
                     "lemonade", "image model", "image profile",
                     "text to image", "generate_image", "probe image"],
        "settings": ["image_profile", "allow_image_gen", "image_default_size",
                     "image_default_steps", "modality"],
        "cli": ["image", "models scan", "calibrate"],
    },
    {
        "id": "specialist-routing",
        "title": "✦ Auto-delegate tasks to specialist profiles "
                 "(auto_route_specialties)",
        "summary": "With ✦ Auto-delegate on, each task runs on the profile "
                   "whose specialty tags fit it best: a coder model for code "
                   "tasks, a vision model for UI/SVG work, a reasoner for "
                   "math. Tags come from the model card (calibrate probes) or "
                   "an explicit specialties list, which always wins. Switches "
                   "happen at task boundaries only -- never mid-gather -- and "
                   "on one local server the outgoing model is unloaded first "
                   "so the specialist fits in VRAM. Profiles on different "
                   "servers stay warm together. Hosted (remote API) profiles "
                   "are excluded by default (auto_route_allow_hosted = false), "
                   "so a local pool never jumps to a paid cloud model; set it "
                   "true to include them. This is specialist model delegation, "
                   "separate from chat-mode Auto-route; the "
                   "auto_route_specialties config key and --auto-route / "
                   "--no-auto-route flags remain compatibility aliases.",
        "steps": [
            "Tag your profiles: ⚙ Settings → Profiles → [Select Profile] → "
            "Connection & Capabilities → specialties → toggle the tag pills "
            "(or type a custom lowercase slug and press Enter)",
            "Or let pedacito calibrate detect the tags: expanded specialty "
            "probes (coding_logic, frontend_ui, 3d_graphics_svg, general_use, "
            "math, translation, SQL, testing, planning) plus the model name "
            "and small-context warnings; the card shows them under specialties",
            "Turn delegation on: the ✦ Auto-delegate checkbox in the composer "
            "row, or auto_route_specialties = true in config.toml, or "
            "--auto-delegate per run (--no-auto-delegate overrides the "
            "config; --auto-route / --no-auto-route remain compatibility "
            "aliases)",
            "Plans can prefix a task with [specialty: TAG] to force a "
            "specialist; the planner groups same-specialty tasks to avoid "
            "extra VRAM swaps",
            "The Activity panel and the topbar show which specialist is "
            "running; an unreachable specialist falls back to the worker "
            "with one warning",
        ],
        "flags": [
            {"flag": "--auto-delegate",
             "help": "delegate each task for this run"},
            {"flag": "--no-auto-delegate",
             "help": "keep every task on the active profile"},
            {"flag": "--auto-route",
             "help": "compatibility alias for --auto-delegate"},
            {"flag": "--no-auto-route",
             "help": "compatibility alias for --no-auto-delegate"},
        ],
        "keywords": ["specialist", "specialties", "auto delegate",
                     "auto-delegate", "delegation", "delegate tasks",
                     "specialty routing", "route tasks", "coder model",
                     "model per task", "vram handoff", "model swap",
                     "unload model", "task routing", "coding_logic",
                     "frontend_ui", "3d_graphics_svg", "general_use",
                     "small context warning"],
        "settings": ["auto_route_specialties", "auto_route_allow_hosted",
                     "specialties", "use_model_card"],
        "cli": ["profiles", "calibrate", "ask", "auto"],
    },
    {
        "id": "json-schema-enforcement",
        "title": "Engine-enforced JSON for lookup steps (enforce_json_schema)",
        "summary": "Pedacito asks the model server to constrain every lookup step to the "
                   "action JSON, so a malformed step cannot be produced. A server that "
                   "refuses the request is downgraded automatically, per model.",
        "steps": [
            "Nothing to click: it is on by default, and it is best left on",
            "⚙ Settings → All settings → search enforce_json_schema to change it; "
            "false sends plain prompts only",
            "If a server reports errors on structured output, run pedacito config "
            "--doctor to see which modes it supports",
            "Native tool calls (tool_mode = native) bypass this and use the model's "
            "tool-call channel instead",
        ],
        "keywords": ["json", "json schema", "grammar", "structured output",
                     "response_format", "malformed json", "json error", "json mode",
                     "syntax retries", "constrained decoding", "llama.cpp", "lm studio",
                     "ollama", "vllm", "lemonade"],
        "settings": ["enforce_json_schema", "json_mode", "tool_mode"],
        "cli": ["config"],
    },
    {
        "id": "execution-mode",
        "title": "Choose the task engine: two_phase, interleaved or auto "
                 "(execution_mode)",
        "summary": "two_phase gathers context then answers with edit blocks; "
                   "interleaved runs one agentic conversation where the model "
                   "reads, edits, runs tests and fixes until the task is done. "
                   "auto picks interleaved for hosted APIs, local-MoE servers "
                   "and calibrated large local models whose card chose native "
                   "tool calls; tiny/small/medium local models stay two_phase.",
        "steps": [
            "⚙ Settings → Profiles → [Select Profile] → Reasoning & Execution "
            "Overrides → execution_mode",
            "Or per run: pedacito ask . -t \"...\" --execution-mode interleaved",
            "In the TUI: /mode interleaved (alias /exec-mode); /status shows "
            "the active and the resolved mode",
            "The GUI Activity pane shows live tool-call cards while an "
            "interleaved run works; review and dry-run use the same sign-off "
            "page as two_phase",
        ],
        "keywords": ["execution mode", "interleaved", "two phase", "agentic",
                     "agent loop", "engine", "tool loop", "auto mode"],
        "settings": ["execution_mode", "tool_mode"],
        "cli": ["ask", "auto"],
    },
    {
        "id": "local-acceleration",
        "title": "Speed up local servers: KV prompt cache and n-gram "
                 "speculation (cache_prompt, prompt_lookup_num_tokens)",
        "summary": "For self-hosted llama.cpp-style servers Pedacito adds "
                   "cache_prompt to every request so the KV prefix of the "
                   "replayed gather context stays warm between steps, and "
                   "can switch on n-gram speculative decoding. A server "
                   "that answers 400/422 with one of these keys is "
                   "downgraded on the spot and remembered per model.",
        "steps": [
            "Nothing to click: cache_prompt is on by default for local "
            "endpoints (loopback or a private network address)",
            "⚙ Settings → All settings → Enable N-Gram Prompt Lookup "
            "Speculation to also try prompt_lookup_num_tokens",
            "⚙ Settings → All settings → Prompt Lookup Draft Tokens sets "
            "the draft size (default 10)",
            "Hosted APIs never receive these keys; no fallback config is "
            "needed for them",
        ],
        "keywords": ["cache_prompt", "prompt lookup", "n-gram",
                     "speculative decoding", "speculation", "kv cache",
                     "local server speed", "llama.cpp", "lm studio",
                     "ollama", "vllm", "faster gather", "prompt caching "
                     "local"],
        "settings": ["enable_prompt_cache", "enable_prompt_lookup",
                     "prompt_lookup_num_tokens"],
        "cli": ["config", "calibrate"],
    },
    {
        "id": "named-mcp-servers",
        "title": "Connect an MCP server and use its tools safely "
                 "(mcp_call)",
        "summary": "Named [mcp_servers.<name>] tables describe a stdio "
                   "server (command + args) or a Streamable HTTP one (url). "
                   "Gather shows the model only the tools matching the "
                   "current task, and a server not marked trusted asks the "
                   "permission broker before anything runs.",
        "steps": [
            "In the GUI: ⚙ Settings → MCP Servers → add a server (stdio "
            "command + args, or an http(s) url), Test it, then enable or "
            "trust it; servers are written to the user config, and edit or "
            "delete them from the same tab",
            "Or add a table to the config: [mcp_servers.docs] with "
            "command = \"python\" and args = [\"server.py\"] (or url = "
            "\"http://localhost:8000/mcp\")",
            "Set trusted = true only for a server you fully approve; "
            "otherwise every call shows a permission dialog first",
            "pedacito mcp list shows what each server exposes",
            "During a run the permission dialog arrives in the chat; "
            "GET /api/mcp/tools serves the same listing to the interface",
            "The legacy allow_mcp + mcp_servers command list still works "
            "for the old `mcp` catalog action",
        ],
        "keywords": ["mcp", "model context protocol", "external tool",
                     "mcp server", "mcp_call", "mcp tools", "plugin",
                     "connector", "stdio server", "http mcp",
                     "mcp servers tab", "add mcp server"],
        "settings": ["enable_mcp", "mcp_servers", "mcp_timeout",
                     "allow_mcp"],
        "cli": ["mcp", "trust", "config"],
    },
    {
        "id": "btw-side-question",
        "title": "Ask a side question without touching the chat (/btw)",
        "summary": "/btw asks one tool-free side question. The answer appears in "
                   "an overlay and is never written to the transcript, the "
                   "session store or the coding prompt, so the main "
                   "conversation's KV cache stays intact.",
        "steps": [
            "In the GUI: press the /btw button in the composer, or type "
            "/btw QUESTION; a dot on the button marks an answer that arrived "
            "while the overlay was closed",
            "In the TUI: /btw QUESTION; /btw reopens the last answer and "
            "/btw clear discards it",
            "Esc closes the overlay in the TUI",
        ],
        "keywords": ["btw", "/btw", "side question", "side-question",
                     "quick question", "ephemeral question", "ask aside",
                     "aside question"],
        "settings": [],
        "cli": ["tui"],
    },
    {
        "id": "live-diff-pane",
        "title": "See the live working-tree diff beside the transcript (/diff pane)",
        "summary": "/diff pane (alias /diff live) opens a live fullscreen diff of "
                   "the working tree beside the transcript. It needs a terminal "
                   "at least 100 columns wide.",
        "steps": [
            "In the TUI: /diff pane (or /diff live) opens the live pane beside "
            "the transcript",
            "/diff off closes it; /diff prints the diff as plain text in the "
            "transcript instead",
            "Esc on an empty prompt restores your last sent message for "
            "correction",
        ],
        "keywords": ["diff pane", "live diff", "/diff pane", "/diff live",
                     "working tree diff", "fullscreen diff", "message undo",
                     "esc undo"],
        "settings": [],
        "cli": ["tui"],
    },
    {
        "id": "mcp-codemode",
        "title": "Chain MCP tool calls in a sandboxed Python snippet (mcp_code)",
        "summary": "MCP Codemode is opt-in. The model sends one short Python "
                   "snippet that calls MCP tools and filters their results. The "
                   "snippet runs in an AST-whitelisted interpreter that never "
                   "reaches exec, eval or compile, and it has no imports, "
                   "filesystem, network or subprocess access.",
        "steps": [
            "Set up named servers first ([mcp_servers.<name>] with enable_mcp); "
            "a project's own config needs pedacito trust before mcp_codemode "
            "takes effect",
            "Set mcp_codemode = true in the config; the gather phase then offers "
            "the mcp_code action",
            "Inside the snippet, mcp.call and mcp.search reach the same "
            "permission broker, taint check and redaction as mcp_call",
            "mcp_codemode_max_calls (default 8) caps tool calls per snippet and "
            "mcp_codemode_timeout (default 20 seconds) caps its runtime",
            "With mcp_codemode = false (the default) the codemode module is never "
            "loaded and the prompt is unchanged",
        ],
        "keywords": ["codemode", "code mode", "mcp_code", "mcp_codemode",
                     "python snippet", "chain mcp tools", "mcp script",
                     "ast sandbox", "script mcp tools"],
        "settings": ["mcp_codemode", "mcp_codemode_max_calls",
                     "mcp_codemode_timeout", "enable_mcp", "mcp_servers"],
        "cli": ["mcp"],
    },
    {
        "id": "reasoning-effort",
        "title": "Set reasoning effort and its ceiling (--effort, /effort)",
        "summary": "Reasoning effort is one scale across the CLI, the TUI and the "
                   "GUI: default, off, minimal, low, medium, high and max. "
                   "max_effort_level (default high) is the ceiling for every "
                   "request, so a higher request is clamped down to it.",
        "steps": [
            "GUI: the Effort selector in the composer options bar",
            "TUI: /effort LEVEL",
            "CLI: --effort LEVEL on run commands such as ask; an inline "
            "model:effort suffix on the model name works as well",
            "default sends no reasoning_effort field at all; the other levels "
            "are forwarded where the model exposes them",
        ],
        "keywords": ["effort", "reasoning effort", "reasoning level",
                     "thinking effort", "--effort", "/effort", "effort cap",
                     "max effort", "model:effort", "effort ceiling"],
        "settings": ["reasoning_effort", "max_effort_level"],
        "cli": ["ask", "tui"],
    },
    {
        "id": "sandbox-mode",
        "title": "Choose how strongly commands are sandboxed (sandbox_mode)",
        "summary": "sandbox_mode sets how far the OS sandbox confines commands: "
                   "read-only, workspace-write (the default), danger-full-access "
                   "or off. It is independent of approval_policy, which decides "
                   "how each capability request is approved.",
        "steps": [
            "--sandbox-mode MODE on ask, auto, goal and tui sets it for one run",
            "sandbox_mode in the config sets the default; sandbox = false is the "
            "legacy opt-out and matches sandbox_mode = \"off\"",
            "Linux uses bubblewrap (bwrap). When bwrap is missing or cannot "
            "start, a pure-Python Landlock fallback confines writes, but it "
            "cannot hide .git or .pedacito, and TCP limits need Landlock ABI v4 "
            "or newer",
            "macOS uses sandbox-exec (seatbelt)",
            "sandbox_strict = true refuses to run when no sandbox can be applied",
        ],
        "keywords": ["sandbox mode", "sandbox strength", "read-only sandbox",
                     "workspace-write", "danger-full-access", "landlock", "bwrap",
                     "seatbelt", "sandbox-exec", "sandbox off",
                     "filesystem sandbox"],
        "settings": ["sandbox_mode", "sandbox", "sandbox_strict",
                     "approval_policy"],
        "cli": ["ask", "auto", "tui"],
    },
    {
        "id": "skill-doctor",
        "title": "Audit skill token cost and triggers (/skill-doctor)",
        "summary": "The skill doctor reports what each skill costs in prompt "
                   "tokens, how often it has triggered, and whether it is bloated, "
                   "so you can trim skills that waste context.",
        "steps": [
            "In the TUI: /skill-doctor",
            "In the CLI: pedacito skills doctor (add --json for machine output)",
            "Each row shows the scope, tokens, trigger count, last trigger time "
            "and warnings such as high_token_cost (>600)",
        ],
        "keywords": ["skill doctor", "skill-doctor", "/skill-doctor",
                     "token cost", "skill bloat", "skill usage", "skill triggers"],
        "settings": [],
        "cli": ["skills"],
    },
    {
        "id": "package-eval",
        "title": "Benchmark a package's prompt cost and triggers (pkg eval)",
        "summary": "pdc pkg eval measures a package's prompt cost and trigger "
                   "behaviour. The default is a deterministic offline audit; "
                   "--live runs selected tasks against the model.",
        "steps": [
            "pdc pkg eval NAME_OR_PATH runs the offline audit; add --json for "
            "machine-readable output",
            "pdc pkg eval NAME_OR_PATH --live --tasks ID ... runs the selected "
            "task ids against the configured model",
            "pdc package eval is the same command under its long name",
        ],
        "keywords": ["package eval", "pkg eval", "package benchmark",
                     "prompt cost", "package trigger", "eval package"],
        "settings": [],
        "cli": ["pkg"],
    },
    {
        "id": "symbol-edits",
        "title": "Replace or add a whole function or class without retyping it",
        "summary": "An edit can name a definition, such as Order.total, and supply only "
                   "the new body. Pedacito finds the exact lines with the file's own "
                   "parser, so the old text is never copied and cannot drift.",
        "steps": [
            "Nothing to click: the model uses this edit shape by itself in Task/Edit "
            "and Auto",
            "Review the proposed code in the Changes pane (or with --review on the CLI) "
            "before it is written",
            "⚙ Settings → All settings → search edit_style to prefer symbol edits "
            "(anchor) or search/replace edits (quote)",
        ],
        "keywords": ["symbol", "function edit", "replace function", "replace method",
                     "splice", "surgical edit", "edit function", "edit method",
                     "whole function", "ast edit", "after_symbol", "insert method"],
        "settings": ["edit_style", "post_edit_check"],
        "cli": ["ask"],
    },
    {
        "id": "creative-mode",
        "title": "Creative / design mode: the Builder persona "
                 "(creative_mode, creative_auto)",
        "summary": "Design tasks -- websites, landing pages, dashboards, "
                   "restyles, .html/.css/.svg/.jsx/.tsx/.vue/.svelte work -- "
                   "run as a Senior Product Engineer & Visual Designer: "
                   "warmer answer sampling (>= 0.6 on local servers), an "
                   ">= 8192-token reply budget, and whole-file HTML/CSS "
                   "rewrites instead of the smallest-diff discipline. "
                   "creative_auto detects them by default; creative_mode "
                   "forces it for every task. Hosted APIs keep their own "
                   "sampling and receive no temperature key.",
        "steps": [
            "In the GUI: the ✨ Creative button above the composer forces the "
            "Builder persona for the next Task/Auto/New run; with it off, "
            "design tasks are still auto-detected",
            "In the TUI: /creative on (every task), /creative auto (detect "
            "design tasks, the default), /creative off (surgical edits "
            "everywhere); /status shows the current state",
            "On the CLI: --creative forces it for the run (ask, auto, new, "
            "chat, tui)",
            "Creative sway: creative_temperature_delta adds a relative extra "
            "temperature on top of the answer baseline (unset = +0.20 for "
            "tiny/small, +0.30 otherwise; explicit values 0.0-0.8). It never "
            "drops below the baseline, so a calibrated 0.6 model reaches 0.9",
            "Or set creative_mode = true / creative_auto = false in "
            "config.toml (⚙ Settings → All settings → search creative_mode)",
            "The fragment veto and the small-window oversized-rewrite brake "
            "stand down for whole .html/.htm/.css/.md rewrites and creative "
            "tasks; the wipe refusal and the JS export guard still apply",
        ],
        "keywords": ["creative", "creative mode", "design", "design mode",
                     "builder", "builder mode", "ui polish", "designer persona",
                     "website", "landing page", "portfolio", "dashboard",
                     "restyle", "redesign", "whole file rewrite",
                     "html rewrite", "css rewrite", "visual design"],
        "settings": ["creative_mode", "creative_auto", "temperature_answer"],
        "cli": ["ask", "auto", "new", "chat", "tui"],
    },
    {
        "id": "strata-onboarding",
        "title": "Connect Strata / Avalon (local MoE) on port 8080",
        "summary": "Strata and Avalon serve an OpenAI-compatible API, by default "
                   "at http://127.0.0.1:8080/v1. Scan finds them, asks for an "
                   "API key only when the server requires one, and reads "
                   "STRATA_API_KEY (or AVALON_API_KEY) when the field is empty. "
                   "A key-protected server shows an API key required badge.",
        "steps": [
            "⚙ Settings → Model discovery → Scan local servers: the list "
            "includes the Strata / Avalon (Local MoE) preset at "
            "http://127.0.0.1:8080/v1",
            "If the server answers API key required, paste the key into the "
            "API key field next to the scan, or leave it empty and export "
            "STRATA_API_KEY before starting Pedacito",
            "Tick the models and import them: they become local-moe profiles, "
            "and the Servers list keeps the API key required badge until a "
            "key is available",
            "Loading and unloading models use the profile's api_key, so set it "
            "once in ⚙ Settings → Profiles, or rely on STRATA_API_KEY",
            "Lemonade and Strata can share one machine: with auto_evict_servers "
            "= true (the default), a run first unloads the other local "
            "server's model, so the target server has the memory it needs; "
            "set it to false to keep every model loaded",
            "CLI equivalent: pedacito models scan --url http://127.0.0.1:8080/v1 "
            "--api-key-env STRATA_API_KEY",
        ],
        "keywords": ["strata", "avalon", "local moe", "local-moe", "8080",
                     "port 8080", "lemonade", "auto evict", "auto_evict_servers",
                     "api key required", "auth required", "STRATA_API_KEY",
                     "onboarding", "scan strata", "tiered moe"],
        "settings": ["auto_evict_servers", "api_key", "api_key_env", "base_url"],
        "cli": ["models scan", "config"],
    },
    {
        "id": "model-catalog-refresh",
        "title": "Keep hosted context windows and prices current (models.dev)",
        "summary": "Hosted providers get their context window and $/Mtok prices "
                   "from three tiers: the provider's own /models metadata (tier "
                   "1), a 24-hour models.dev cache (tier 2) and a built-in "
                   "static price table (tier 3). Explicit price settings always "
                   "win.",
        "steps": [
            "Automatic: with auto_refresh_model_catalog = true (the default), "
            "probing or refreshing a hosted provider quietly refreshes the "
            "models.dev cache once it is older than 24 hours",
            "GUI: ⚙ Settings → Model discovery → Add Hosted Provider → Refresh "
            "catalog updates the cache now; the price column shows the input / "
            "output $/Mtok and the context window per model",
            "CLI: pedacito models refresh (add --json for the result)",
            "Strictly offline: auto_refresh_model_catalog = false. Tier 2 cache "
            "data and the built-in table still apply",
        ],
        "keywords": ["models refresh", "model catalog", "models.dev", "pricing",
                     "prices", "cost", "context window", "catalog sync",
                     "refresh catalog", "24 hours", "3-tier", "provider models",
                     "price table"],
        "settings": ["auto_refresh_model_catalog"],
        "cli": ["models refresh", "models scan"],
    },
    {
        "id": "language-switch",
        "title": "Switch the interface language: English / Spanish "
                 "(language, llm_reply_language)",
        "summary": "Pedacito's GUI, TUI and CLI speak English and Spanish. "
                   "Switch live in the GUI or TUI, per run on the CLI, or "
                   "permanently with the language setting; "
                   "llm_reply_language separately controls the language of "
                   "the model's prose explanations.",
        "steps": [
            "In the GUI: click the EN | ES switcher in the top bar; the "
            "choice is saved to the language setting",
            "In the TUI: press F3 to toggle EN/ES, or type /lang es "
            "(/lang en)",
            "On the CLI: pass --lang es (for example pedacito --lang es "
            "gui) or set PEDACITO_LANG=es (alias PEDACITO_LANGUAGE)",
            "Or set language = \"es\" in config.toml (⚙ Settings → All "
            "settings → search language)",
            "To choose the language of the model's explanations, set "
            "llm_reply_language to match_ui (follow the UI), auto "
            "(follow your prompt), en or es",
        ],
        "keywords": ["language", "idioma", "spanish", "español", "english",
                     "translate", "locale", "switch language", "lang",
                     "en es", "interface language", "localization",
                     "i18n", "reply language"],
        "settings": ["language", "llm_reply_language"],
        "cli": ["gui", "tui", "config"],
    },
    {
        "id": "live-preview",
        "title": "Live Preview: see the project's HTML as you build it "
                 "(🌐 Preview tab)",
        "summary": "When the project has .html pages, the workspace panel "
                   "grows a 🌐 Preview tab: a read-only iframe served from "
                   "/preview/ inside the project root. It reloads when a run "
                   "finishes -- and while a run writes -- so a website task "
                   "shows its result immediately.",
        "steps": [
            "Open a project with at least one .html file: the 🌐 Preview tab "
            "appears beside Files / Backups / Logs",
            "Pick the page in the dropdown (index.html is the default); "
            "relative CSS/JS/image links resolve through the same read-only "
            "route",
            "⟳ Refresh reloads the page; ↗ New tab opens it in a full browser "
            "tab",
            "After Ask/Auto/New/Apply finishes -- and while a run changes "
            "files -- the preview reloads automatically",
            "Safety: the route never leaves the project root (.. and symlinks "
            "are refused), never serves sensitive files, and only the app's "
            "own origin may frame it",
        ],
        "keywords": ["preview", "live preview", "iframe", "html preview",
                     "web preview", "see the page", "preview tab",
                     "refresh page", "website preview", "live view"],
        "settings": [],
        "cli": ["gui"],
    },
    {
        "id": "hosted-sampling",
        "title": "Hosted APIs keep their own sampling "
                 "(send_temperature_to_hosted, hosted_temperature)",
        "summary": "A hosted provider (any non-local base_url) tunes sampling "
                   "per model itself, so pedacito sends it NO temperature, "
                   "top_p, top_k, min_p or repeat_penalty by default -- "
                   "including keys from the sampler table. Local servers "
                   "(loopback or LAN) keep every configured value, and a "
                   "repetition retry gets one gentle presence_penalty = 0.15 "
                   "nudge instead of a cold temperature.",
        "steps": [
            "Nothing to click: hosted requests omit the five sampling keys by "
            "default, so the provider's tuned defaults apply",
            "To send the configured temperature anyway: "
            "send_temperature_to_hosted = true (⚙ Settings → All settings → "
            "search send_temperature_to_hosted); the other four keys stay "
            "omitted",
            "To pin one temperature for hosted endpoints (e.g. 1.0 for "
            "Claude): hosted_temperature = 1.0, globally or in a profile; it "
            "wins over phase overrides",
            "Local servers keep temperature/top_p/top_k/min_p/repeat_penalty; "
            "temperature_answer defaults to 0.3 (cool, not greedy) and "
            "creative tasks run at >= 0.6",
        ],
        "keywords": ["hosted temperature", "sampling", "temperature",
                     "top_p", "top_k", "min_p", "repeat_penalty",
                     "provider defaults", "api sampling", "send temperature",
                     "pinned temperature", "presence penalty", "repetition"],
        "settings": ["send_temperature_to_hosted", "hosted_temperature",
                     "temperature", "temperature_answer", "sampler"],
        "cli": ["config", "profiles"],
    },
    {
        "id": "git-commit-pr",
        "title": "Commit and open a pull request with guided git (commit, pr)",
        "summary": "pedacito commit reviews the staged diff, drafts the message and "
                   "commits locally; pedacito pr drafts the title and body and opens "
                   "the pull request with gh. A secret pre-flight scan runs before "
                   "every commit, and nothing here pushes or force-pushes.",
        "steps": [
            "CLI: pedacito commit . --all (add -m MSG to write the message yourself, "
            "--no-model for a deterministic draft)",
            "The scan refuses a staged diff that matches a secret pattern; remove the "
            "secret, or pass --allow-secrets only if you have checked it is safe",
            "Push the branch yourself, then pedacito pr . --base main --draft "
            "(--dry-run prints the title and body without calling gh)",
            "TUI: /git offers commit (never pushes) or creating a branch",
            "GUI: the Git drawer offers the same staged diff, secret scan and draft; "
            "it never pushes",
        ],
        "keywords": ["git", "commit", "commit message", "pull request", "pr", "gh",
                     "github", "stage", "secret scan", "guided git", "gitops",
                     "draft pr", "git drawer"],
        "settings": ["allow_git", "git_context"],
        "cli": ["commit", "pr"],
    },
    {
        "id": "acp-bridge",
        "title": "Use Pedacito from an editor over ACP (pedacito acp)",
        "summary": "pedacito acp speaks the Agent Client Protocol (JSON-RPC 2.0) on "
                   "stdin and stdout. It wraps the same warm engine as pedacito rpc, "
                   "so an editor or agent host can bind a project, send prompts with "
                   "@file and image blocks, and answer permission prompts.",
        "steps": [
            "Point the agent host at the command: pedacito acp /path/to/project",
            "Optional: --profile NAME and --execution-mode interleaved for the session",
            "The host sends initialize, then session/new (binds the project), then "
            "session/prompt; updates stream back as session/update notifications",
            "session/request_permission carries gated tool calls; session/cancel stops "
            "the running task without killing the process",
            "Need a simpler protocol? pedacito rpc --describe prints the JSONL method list",
        ],
        "keywords": ["acp", "agent client protocol", "json-rpc", "jsonrpc", "editor",
                     "zed", "agent host", "stdio", "session", "protocol", "bridge"],
        "settings": ["execution_mode", "allow_shell", "allow_write"],
        "cli": ["acp", "rpc"],
    },
    {
        "id": "parsers-prefetch",
        "title": "Prepare tree-sitter grammars for offline use (parsers prefetch)",
        "summary": "Tree-sitter grammars are fetched on first use. Run pedacito "
                   "parsers prefetch while online to warm them for air-gapped work; "
                   "when a grammar is missing the fetch is retried and the run falls "
                   "back to the built-in parser instead of failing.",
        "steps": [
            "Online: pedacito parsers prefetch (or --languages python javascript go)",
            "The output lists ok or failed for each language",
            "Offline: the same commands keep working; a missing grammar falls back "
            "quietly and is reported once",
        ],
        "keywords": ["parsers", "parser prefetch", "tree-sitter", "tree sitter",
                     "grammar", "offline", "air-gapped", "no internet", "retry"],
        "settings": [],
        "cli": ["parsers", "index"],
    },
    {
        "id": "tool-mode-plain",
        "title": "Plain-word gather format for small models (tool_mode = \"plain\")",
        "summary": "tool_mode = \"plain\" asks for each gather step as short plain "
                   "words (for example: read app.py 1 40) instead of JSON or native "
                   "tool calls. It suits small models that stumble on JSON. "
                   "calibrate A/B-tests it against the grammar format before a card "
                   "recommends it.",
        "steps": [
            "⚙ Settings → Profiles → [Select Profile] → Reasoning & Execution "
            "Overrides → tool_mode → plain",
            "Or in config.toml, per profile: tool_mode = \"plain\"",
            "Run pedacito calibrate on that profile to A/B the plain format; the "
            "card keeps the choice that scores better",
            "Valid values are grammar (default), native and plain",
        ],
        "keywords": ["tool mode", "plain", "plain words", "gather format",
                     "small model", "json", "tool_mode", "gather dsl",
                     "format", "calibrate"],
        "settings": ["tool_mode", "enforce_json_schema", "execution_mode"],
        "cli": ["calibrate", "config"],
    },
    {
        "id": "proactive-escalation",
        "title": "Escalate hard tasks before they fail (proactive_escalation)",
        "summary": "proactive_escalation = true adds a two-path router that runs once "
                   "per task. A zero-token structural gate (import fan-out, files "
                   "touched, module boundaries, open-ended architecture words) sends "
                   "a hard task straight to the escalate role; a Scout classifier "
                   "keeps well-defined single-file tasks local. It is off by default "
                   "and needs roles.escalate.",
        "steps": [
            "Configure a stronger model for the escalate role in [roles]",
            "Set proactive_escalation = true (⚙ Settings → All settings → search "
            "proactive_escalation)",
            "Leave it false and the reactive auto_escalate behaviour stays unchanged",
            "A task that escalates shows the escalate role in the Activity panel",
        ],
        "keywords": ["escalate", "escalation", "proactive", "router", "complexity",
                     "hard task", "stronger model", "roles", "architect",
                     "scout classifier"],
        "settings": ["proactive_escalation", "auto_escalate", "roles"],
        "cli": ["ask", "auto", "config"],
    },
    {
        "id": "scratch-offload",
        "title": "Oversized tool output is offloaded to .pedacito/scratch/",
        "summary": "A tool observation that is too large for the context window is "
                   "written to .pedacito/scratch/ and replaced by a short pointer. "
                   "The model reads it back with the normal read and grep actions, "
                   "and the scratch area stays inside the project.",
        "steps": [
            "Nothing to click: offloading happens when an observation exceeds "
            "max_observation_tokens",
            "Find a file the model offloaded: look under .pedacito/scratch/",
            "The model can read and grep these logs but never writes to them; only "
            "direct *.log files under .pedacito/scratch/ are readable this way",
            "Delete .pedacito/scratch/ at any time; it is rebuilt when needed",
        ],
        "keywords": ["scratch", "scratchpad", "offload", "observation", "large output",
                     "truncated output", "context", "tool output", "scratch files"],
        "settings": ["max_observation_tokens", "wrap_observations"],
        "cli": ["ask", "chat"],
    },
    {
        "id": "tui-rich-view",
        "title": "Rich terminal view: diffs, tool cards and the @ picker (tui)",
        "summary": "The TUI renders edits as inline syntax-highlighted unified diffs, "
                   "shows each tool call as a one-line card you can expand, and opens "
                   "a fuzzy file picker on @. It needs no extra dependency.",
        "steps": [
            "Tool calls appear as collapsible one-line cards: Ctrl+O toggles the "
            "latest one; /expand [N|all] and /collapse [N|all] work on any card",
            "Type @ in the prompt to open the six-row fuzzy picker over files, symbols "
            "and images; Up/Down move, Tab or Enter inserts, Esc dismisses",
            "Mouse: click [EN|es] to switch language, a sidebar tab, a tool card or the "
            "scrollbar; /mouse on enables SGR capture and /mouse off restores selection",
            "/status is localized under /lang es, and a skipped test run reads "
            "tests: skipped (needs allow_shell)",
        ],
        "keywords": ["tui", "diff", "highlight", "tool card", "collapse", "expand",
                     "ctrl+o", "/expand", "/collapse", "picker", "fuzzy", "@",
                     "mouse", "click", "sgr", "scrollbar", "terminal"],
        "settings": ["show_telemetry", "allow_shell"],
        "cli": ["tui"],
    },
    {
        "id": "local-network-endpoints",
        "title": "Local, LAN and Tailscale endpoints (CGNAT 100.64.0.0/10)",
        "summary": "Pedacito treats loopback, .local names, RFC 1918 LAN, Tailscale "
                   "(RFC 6598 CGNAT 100.64.0.0/10), link-local, IPv6 ULA and explicit "
                   "local provider labels as local. Local models get the local "
                   "sampling, cache and calibration rules, and a local card that "
                   "lacks calibrated temperatures is marked stale.",
        "steps": [
            "Point base_url at a Tailscale address, for example "
            "http://100.101.102.103:1234/v1 or http://box.tail1234.ts.net:11434/v1",
            "The endpoint counts as local, so cache_prompt and the local sampler apply",
            "A local model card without a calibrated temperature is marked stale: run "
            "pedacito calibrate --recalibrate once to refresh it",
        ],
        "keywords": ["tailscale", "cgnat", "100.64", "lan", "local network",
                     "private network", "rfc 6598", "ipv6", "ula", "link local",
                     "stale card", "recalibrate", "base_url", "remote server",
                     "connect", "connect tailscale", "over tailscale"],
        "settings": ["base_url", "use_model_card", "prompt_cache"],
        "cli": ["calibrate", "config", "models scan"],
    },
    {
        "id": "windows-stderr",
        "title": "Capture stderr on Windows PowerShell 5.1 (2>&1)",
        "summary": "Pedacito writes human text to stderr, and under --jsonl, rpc and "
                   "acp stdout must stay pure JSON. On Windows PowerShell 5.1, "
                   "2>&1 wraps each stderr line as an error record, which looks like "
                   "a failure and can corrupt piped JSON.",
        "steps": [
            "Windows PowerShell 5.1: pedacito ask . -t \"...\" 2>&1 shows stderr as "
            "red ErrorRecord lines, even when the run succeeds",
            "For clean JSON on stdout, discard stderr: pedacito ask . -t \"...\" --json "
            "2>$null",
            "PowerShell 7+ and cmd.exe merge stderr as plain text",
        ],
        "keywords": ["powershell", "powershell 5.1", "windows", "2>&1", "stderr",
                     "redirect", "error record", "nativecommanderror", "stdout json",
                     "pipe", "windows terminal"],
        "settings": [],
        "cli": ["ask", "rpc"],
    },
    {
        "id": "starter-packs",
        "title": "Install a bundled starter pack by name",
        "summary": "Four starter packs ship inside Pedacito and install offline "
                   "by name: pedacito-small-model-pack (short loops and edits), "
                   "pedacito-python (test-first and typing), pedacito-web "
                   "(accessibility and responsive layout), and pedacito-git "
                   "(safe commits and pull requests). Each is a normal "
                   "pedacito-package.toml bundle with prompt-only skills and "
                   "commands.",
        "steps": [
            "List them in Python with packages.list_starter_packs(), or install "
            "one: pdc pkg install pedacito-python --scope project",
            "The name resolves to the bundled copy; no network or Git call runs",
            "Review it with pdc pkg audit pedacito-python and pin it with "
            "pdc trust --package pedacito-python",
            "Its skills join the catalog and its command files become "
            "/command-name in the TUI",
            "Uninstall with pdc pkg uninstall pedacito-python --scope project",
        ],
        "keywords": ["starter pack", "bundled package", "small model pack",
                     "pedacito-python", "pedacito-web", "pedacito-git",
                     "pedacito-small-model-pack", "install package offline",
                     "package bundle", "skills pack", "commands pack"],
        "settings": ["packages_enabled"],
        "cli": ["pkg", "trust", "skills"],
    },
    {
        "id": "plugin-registry",
        "title": "Install packages from a static registry",
        "summary": "A registry is one registry.json index (schema_version 1) that "
                   "lists packages with their source and sha256. It can be a local "
                   "path, a git+ repository or an https URL; remote indexes are "
                   "cached and refreshed with sync, so installs work offline. "
                   "Registry installs verify the staged tree against sha256 and "
                   "run the capability audit before anything is written.",
        "steps": [
            "pdc pkg registry add ./registry/registry.json (or git+https://... / https://...)",
            "pdc pkg search python --tag python searches names, tags and capabilities",
            "pdc pkg install NAME checks starter packs, then registries, then a path or Git source",
            "A checksum mismatch refuses the install; high-risk capabilities need --allow-untrusted",
        ],
        "keywords": ["registry", "package registry", "registry.json", "search packages",
                     "plugin marketplace", "install from registry", "sha256 pin"],
        "settings": ["package_registries", "packages_enabled"],
        "cli": ["pkg"],
    },
    {
        "id": "review-artifacts",
        "title": "Review artifacts: diff heatmap and coverage visuals",
        "summary": "Self-contained SVG panels built without a model call: a diff "
                   "heatmap of added and removed lines per file and hunk, and "
                   "coverage bars per module. Artifacts are redacted, capped at 512 KB, "
                   "kept per project (newest 30) and shown in an isolated frame "
                   "with no access to the GUI.",
        "steps": [
            "Open the review pane and switch from Diff to Artifacts",
            "Pick an artifact in the list; it renders in a sandboxed frame",
            "pdc export last . --format html --include-artifacts embeds them in an export",
        ],
        "keywords": ["artifact", "heatmap", "diff heatmap", "coverage visual",
                     "review artifact", "svg panel", "artifacts tab"],
        "settings": [],
        "cli": ["export"],
    },
    {
        "id": "nested-instructions",
        "title": "Scope instructions to part of the repository",
        "summary": "A nested AGENTS.md, CLAUDE.md or GEMINI.md applies to the "
                   "files under its directory. When a task names a file, "
                   "Pedacito walks that file's ancestor directories root-to-leaf "
                   "and adds the matching instructions just before the task, "
                   "without rewriting the cached system prompt. A run whose task "
                   "names no scoped path adds no instruction token.",
        "steps": [
            "Place web/AGENTS.md beside the code it governs; the root AGENTS.md "
            "stays global",
            "Name the target in the task (edit web/app.js ...) and the nested "
            "file is resolved for it",
            "AGENTS.md, CLAUDE.md and GEMINI.md are all recognised; the first "
            "one found in a directory wins",
            "Sensitive files, .. traversal and symlinks that escape the project "
            "are refused",
            "Disable all project instructions with use_project_instructions = "
            "false; max_instruction_chars caps the injected text",
        ],
        "keywords": ["nested instructions", "agents.md", "claude.md",
                     "gemini.md", "path scoped", "project rules", "instruction file",
                     "scoped conventions", "repository instructions"],
        "settings": ["use_project_instructions", "max_instruction_chars"],
        "cli": ["ask", "auto", "chat"],
    },
    {
        "id": "ci-pr-automation",
        "title": "Automate issues, PR reviews and failing CI without auto-push",
        "summary": "The CI helpers run from your terminal or a recipe: pdc issue "
                   "turns an issue into a bounded task, pdc review scans a PR "
                   "diff and optionally posts a redacted comment, pdc fix-ci "
                   "diagnoses a failing log, and pdc pr --watch polls checks and "
                   "review comments. Fixes are staged in an isolated git "
                   "worktree and written as a redacted proposal; Pedacito never "
                   "runs git push or force-push.",
        "steps": [
            "Issue: pdc issue 42 . --branch fix-42 --apply (add --dry-run to "
            "preview the task)",
            "Review: pdc review . --pr 17 --post (the comment is redacted; it "
            "never approves or merges)",
            "Failing CI: pdc fix-ci . --pr 17 --worktree",
            "Watch: pdc pr --watch --pr 17 --once; proposals land under "
            ".pedacito/pr_watch/<pr>/proposal_<id>.json",
            "Recipes: copy docs/ci/github-actions/*.yml or "
            "docs/ci/gitlab-ci/pedacito-ci.yml; they never push",
        ],
        "keywords": ["ci", "github actions", "gitlab ci", "issue to pr",
                     "review pr", "fix ci", "pr watch", "automation", "no push",
                     "worktree", "proposal"],
        "settings": [],
        "cli": ["issue", "review", "fix-ci", "pr"],
    },
    {
        "id": "multi-repo-workspace",
        "title": "Work across several repositories",
        "summary": "pedacito workspace discovers the members of a monorepo "
                   "(pyproject.toml, package.json workspaces, Cargo.toml "
                   "[workspace] and go.work) and indexes each root separately. "
                   "External sibling repositories come from .pedacito/workspace.toml, "
                   "which is honoured only after pedacito trust. Cross-repo symbols "
                   "resolve through repo-qualified alias::path keys.",
        "steps": [
            "pedacito workspace list shows the discovered roots",
            "pedacito workspace init writes a starter .pedacito/workspace.toml (--force overwrites)",
            "pedacito workspace index builds or loads every root's index",
            "pedacito workspace status shows each root's index state",
        ],
        "keywords": ["workspace", "monorepo", "multi-repo", "several repositories",
                     "cross-repo", "sibling repo", "workspace.toml"],
        "cli": ["workspace"],
    },
    {
        "id": "agent-personas",
        "title": "Apply a declarative agent persona",
        "summary": "A persona is a Markdown file that describes a role: planner, "
                   "builder, reviewer, tester, documenter, or one you write. "
                   "Apply it with --persona NAME on ask or chat. A persona can only "
                   "narrow permission_mode, approval_policy, tools and budgets; it "
                   "never grants more than the project allows.",
        "steps": [
            "Bundled personas: planner, builder, reviewer, tester, documenter",
            "Your own persona goes in .pedacito/agents/NAME.md",
            "pedacito workflow list --personas lists the personas that are available",
            "pedacito ask --persona reviewer \"check this diff for races\"",
        ],
        "keywords": ["persona", "agent persona", "agents", "role", "reviewer",
                     "planner", "narrow permissions"],
        "cli": ["ask", "chat", "workflow"],
    },
    {
        "id": "workflow-dags",
        "title": "Run a resumable agent workflow",
        "summary": "A workflow is a DAG of steps in .pedacito/workflows/. Specs are "
                   "inert TOML or a stdlib YAML subset, never evaluated or imported. "
                   "Each node's result is checkpointed atomically, so an interrupted "
                   "run resumes and skips the nodes that finished. One cost and time "
                   "budget covers the whole run.",
        "steps": [
            "pedacito workflow validate NAME checks duplicate ids, unknown deps and cycles",
            "pedacito workflow run NAME starts a persisted run",
            "pedacito workflow status shows the newest run's nodes",
            "pedacito workflow resume RUN_ID continues after an interruption",
        ],
        "keywords": ["workflow", "dag", "agent team", "resume", "checkpoint",
                     "multi-agent", "orchestration"],
        "cli": ["workflow"],
    },
    {
        "id": "scrubbed-telemetry",
        "title": "Export scrubbed OpenTelemetry traces (opt-in)",
        "summary": "Off by default. When enabled, Pedacito sends asynchronous "
                   "OTLP/HTTP JSON traces to your collector. The endpoint must be "
                   "HTTP(S) with no credentials in the URL. Headers come from an "
                   "environment variable whose name you set, never from a stored "
                   "token. Prompt and response text is excluded unless you opt in, "
                   "and everything is scrubbed for secrets. Export is best effort "
                   "and never blocks the agent loop.",
        "steps": [
            "Settings → All settings: find otel_enabled and turn it on",
            "Set otel_endpoint to your collector's HTTP(S) URL",
            "Name the header variable in otel_headers_env and export it in your shell",
            "Leave otel_include_prompts off unless you need prompt text in traces",
        ],
        "keywords": ["otel", "opentelemetry", "otlp", "traces", "telemetry export",
                     "collector", "observability"],
        "settings": ["otel_enabled", "otel_endpoint", "otel_headers_env",
                     "otel_include_prompts"],
    },
    {
        "id": "team-policy",
        "title": "Apply a managed team policy ceiling",
        "summary": "An administrator can place a managed policy file on each "
                   "machine. Pedacito reads it as an immutable upper bound: project, "
                   "workspace and persona settings can only narrow it, never widen "
                   "it. Pedacito never writes this file. The default location is "
                   "%PROGRAMDATA%\\pedacito\\managed_policy.toml on Windows and "
                   "/etc/pedacito/managed_policy.toml elsewhere.",
        "steps": [
            "Create the managed_policy.toml file in the system location (administrators only)",
            "PEDACITO_MANAGED_POLICY can point at another file instead",
            "The file is capped at 1 MB",
            "Project and persona policy cannot exceed what the managed file allows",
        ],
        "keywords": ["team policy", "managed policy", "admin policy", "enterprise",
                     "upper bound", "ceiling", "managed_policy"],
    },
    {
        "id": "screen-reader-mode",
        "title": "Use the screen-reader friendly terminal UI",
        "summary": "Screen-reader mode prints linear, frame-free text: no box art, "
                   "no ANSI colour, and bracketed tags such as [STATUS], [TOOL], "
                   "[DIFF], [PERMISSION], [ERROR] and [ANSWER]. Output stays "
                   "cp1252-safe, so Windows consoles read it cleanly.",
        "steps": [
            "pedacito tui --screen-reader starts the linear view",
            "ACCESSIBLE=1 or PEDACITO_SCREEN_READER=1 also turns it on",
            "Inside the TUI, /a11y on, /a11y off or /a11y status toggles or reports it",
            "The screen_reader_mode setting makes it the default",
        ],
        "keywords": ["screen reader", "accessibility", "a11y", "linear output",
                     "no frame", "nvda", "jaws", "voiceover"],
        "settings": ["screen_reader_mode"],
        "cli": ["tui"],
    },
    {
        "id": "high-contrast-theme",
        "title": "Use a high-contrast theme",
        "summary": "Two built-in themes, high_contrast_dark and high_contrast_light, "
                   "meet WCAG AAA contrast for text on every surface (at least 7:1) "
                   "and keep borders visible.",
        "steps": [
            "Set gui_theme to high_contrast_dark or high_contrast_light",
            "Pick the same theme in the GUI theme list",
        ],
        "keywords": ["high contrast", "contrast", "wcag", "aaa", "low vision",
                     "dark theme", "light theme", "theme"],
        "settings": ["gui_theme"],
    },
    {
        "id": "trace-inspector",
        "title": "Inspect a run in the Execution Trace Inspector",
        "summary": "The Trace view draws one run as a live, searchable span tree: "
                   "turns, prompts, LLM calls, tools, gates, compactions and the "
                   "autopsy verdict. It reads local logs only, makes no model call, "
                   "and redacts every payload before display.",
        "steps": [
            "Open the Trace panel in the GUI workspace",
            "Pick a run in the Run selector; Last run is the default",
            "Filter by kind (LLM, Tools, Gates, Compaction, Errors) or search spans, payloads and hashes",
            "Select a span to read its timing, token counts and redacted payload; the KV prefix badge marks the cache boundary",
            "Use Debug Report to save a redacted report yourself; nothing is sent",
        ],
        "keywords": ["trace", "trace inspector", "execution trace", "spans",
                     "timeline", "kv cache", "prompt sections", "autopsy trace"],
        "settings": ["log_sessions"],
        "cli": ["autopsy", "debug-report"],
    },
    {
        "id": "rate-limit-auto-resume",
        "title": "Auto-continue after a hosted rate limit",
        "summary": "When a hosted provider rate-limits a run, the task pauses with a "
                   "Rate limited notice and a reset countdown. Short cooldowns are "
                   "waited out inline; longer ones park the task. Auto-continue "
                   "resumes it when the cooldown expires. It is off by default.",
        "steps": [
            "Tick Auto-continue when limits reset in the chat composer to resume this task automatically",
            "Or set auto_resume_rate_limits = true under Settings → All settings",
            "Leave it off to keep the task paused until you run it again",
            "A paused task keeps its journal entry, so a restart can still resume it",
        ],
        "keywords": ["rate limit", "rate-limited", "cooldown", "auto resume",
                     "auto continue", "429", "limits reset", "retry after"],
        "settings": ["auto_resume_rate_limits"],
        "cli": ["gui"],
    },
    {
        "id": "creator-mode",
        "title": "Create a skill, command, hook or codemod with Creator Mode",
        "summary": "Creator Mode turns a description into a validated, inert package. "
                   "It writes only inside a validated package path, runs the package "
                   "audit and an offline evaluation, and never imports or runs the "
                   "generated code.",
        "steps": [
            "pdc create-skill NAME --prompt TEXT writes a skill under .pedacito/packages/NAME",
            "--kind command, hook or codemod chooses the artifact; --scope user writes to the user store",
            "--dry-run validates and previews without writing anything",
            "Hooks and codemods stay untrusted until you run pedacito trust",
            "In the TUI, /create-skill NAME does the same and reloads only when the audit is clean",
        ],
        "keywords": ["create skill", "creator mode", "new skill", "custom command",
                     "codemod", "hook", "generate skill", "skill creator"],
        "settings": ["allow_package_hooks", "allow_package_codemods"],
        "cli": ["create-skill", "package"],
    },
    {
        "id": "security-audit",
        "title": "Run a security audit with pdc audit",
        "summary": "pdc audit scans a repository with a deterministic pre-scan, then "
                   "optionally runs the multi-agent security-review DAG. Fixes are "
                   "applied only to findings you select, inside an isolated git "
                   "worktree, and never to your branch.",
        "steps": [
            "pdc audit . --offline runs the deterministic pre-scan with zero model calls",
            "pdc audit . runs the DAG from the pedacito-security-audit starter pack, bounded by --max-cost and --max-minutes",
            "--severity high shows only the findings at or above that level",
            "--fix ID applies one selected fix inside a worktree; review that worktree diff, then merge it yourself",
        ],
        "keywords": ["security audit", "audit", "security review", "vulnerability",
                     "findings", "scan", "remediation", "worktree patch"],
        "settings": ["max_cost"],
        "cli": ["audit"],
    },
    {
        "id": "eocc-compaction",
        "title": "End-of-Conversation Compaction (EoCC)",
        "summary": "When a conversation nears its ceiling, EoCC folds the older turns "
                   "into one handoff brief. The first two messages (system prompt and "
                   "task map) stay byte-identical, so the KV prefix cache survives. "
                   "Security state is never written into the brief.",
        "steps": [
            "EoCC is on by default (short_context_compaction = true)",
            "The brief carries your goal, plan progress, changed files, diff stat and recent failures",
            "eocc_ceiling_tokens and eocc_trigger_tokens override the automatic thresholds; 0 means automatic",
            "compaction_regime = \"sac\" opts into the experimental semantic state; \"legacy\" restores overflow-only folding",
        ],
        "keywords": ["eocc", "compaction", "compact", "handoff", "context window",
                     "prefix cache", "sac", "long session"],
        "settings": ["short_context_compaction", "compaction_regime",
                     "eocc_ceiling_tokens", "eocc_trigger_tokens"],
        "cli": ["chat"],
    },
    {
        "id": "size-agnostic-tiers",
        "title": "Size-agnostic model bands",
        "summary": "Pedacito sorts every model into one of four bands: <=14b, 15b-39b, "
                   "40b+ and hosted. The bands come from one module, not from fixed "
                   "size cutoffs. Effective context and model-card calibration can "
                   "override a parameter-count guess.",
        "steps": [
            "A 27B or 35B model is never treated like a 4B model, and a 70B is never treated like a 14B",
            "MoE models report total parameters for VRAM and offload math and active parameters for loop behaviour",
            "The band sets EoCC thresholds and how far the unified intent router may escalate",
            "context_tokens and calibration results take precedence over the parameter count",
        ],
        "keywords": ["tiers", "bands", "model size", "moe", "active parameters",
                     "total parameters", "14b", "27b", "35b", "70b"],
        "settings": ["context_tokens"],
        "cli": ["calibrate"],
    },
    {
        "id": "hosted-cost-minimization",
        "title": "Minimise hosted API cost",
        "summary": "Hosted routing keeps the warm prompt cache, prefers flex or batch "
                   "for work that can wait, and spills large tool output to disk "
                   "instead of billing it as input. Local servers are never throttled.",
        "steps": [
            "cost_optimization = \"auto\" (default) keeps the cache-first ladder; \"aggressive\" also steps reasoning effort down under budget pressure; \"off\" disables it",
            "service_tier = \"auto\" lets the router pick flex or batch for latency-tolerant work",
            "Set provider_plan = \"glm-coding-plan\" (or \"flat-rate\") on a flat-rate plan: that plan is never throttled or downgraded",
            "Verbose tool output spills to .pedacito/scratch/ above hosted_scratch_threshold_chars",
            "role_max_tokens caps the reply length per role, e.g. scout, summarizer or subagent",
        ],
        "keywords": ["cost", "hosted cost", "cheaper", "budget", "flat rate",
                     "glm coding plan", "service tier", "flex", "batch", "scratch"],
        "settings": ["cost_optimization", "service_tier", "provider_plan",
                     "hosted_scratch_threshold_chars", "role_max_tokens"],
        "cli": ["cost"],
    },
    {
        "id": "unified-chat-composer",
        "title": "Use the unified chat composer and mode pills",
        "summary": "One composer handles every message. In auto-route it chooses Ask, "
                   "Task, Auto or Plan from the wording and the model band. A pinned "
                   "pill always wins. A read-only question never edits files; moving "
                   "to edits or shell execution goes through the permission policy.",
        "steps": [
            "Type in the chat composer; auto-route picks the mode for each message",
            "Click a mode pill (Ask, Task, Auto or Plan) to pin the mode",
            "In the TUI, /chat-mode [MODE] shows or changes the pill",
            "Press ? Help (or type /how QUESTION) for an answer that stays out of the chat thread",
        ],
        "keywords": ["unified chat", "chat mode", "mode pill", "intent router",
                     "auto-route", "ask task auto plan", "help drawer", "? help",
                     "composer"],
        "settings": ["unified_chat_default_mode", "permission_mode"],
        "cli": ["tui", "how"],
    },
    {
        "id": "local-voice",
        "title": "Dictate with local voice (pedacito[voice])",
        "summary": "Dictation runs on this computer. Install the optional voice extra "
                   "or point at a whisper.cpp binary. Audio is transcribed locally "
                   "and is never sent off the machine. The transcript goes into the "
                   "draft and is never sent on its own.",
        "steps": [
            "Install the optional extra: pip install \"pedacito[voice]\"",
            "Or set whisper_cpp_bin to a whisper.cpp executable you built or downloaded (trust-gated)",
            "Set voice_backend (auto, faster-whisper, whisper-cpp or off) and voice_model (tiny, base, small or medium)",
            "Press Dictate in the chat composer to start, press again to stop",
            "In the TUI, /voice WAV transcribes a local WAV file",
        ],
        "keywords": ["voice", "dictate", "dictation", "speech", "whisper",
                     "faster-whisper", "whisper.cpp", "microphone", "transcribe"],
        "settings": ["voice_backend", "voice_model", "whisper_cpp_bin"],
        "cli": ["tui"],
    },
]

TOPICS = [
    ("Install Pedacito",
     "How do I install pedacito?"),
    ("Switch or import models",
     "How do I switch models or import a new model?"),
    ("Tune settings for small models",
     "How do I tune settings for small models?"),
    ("Toggle reasoning / thinking",
     "How do I disable model thinking or reasoning?"),
    ("CLI vs GUI cheat sheet",
     "Show me a CLI vs GUI cheat sheet"),
    ("Undo / restore backups",
     "How do I undo an Auto or Edit run and restore a backup?"),
    ("Reset config to baseline",
     "How do I reset my settings or config to the baseline?"),
    ("Reference a file in chat",
     "How do I reference a file in chat?"),
    ("Creative / design mode",
     "How do I turn on creative mode for design tasks?"),
]


# ------------------------------------------------------------ settings map ----

# Exact GUI locations for the settings users ask about most. Everything else
# gets the generic All settings path below.
_SETTING_GUI = {
    "packages_enabled": "Settings → All settings → Agent → packages_enabled",
    "allow_package_hooks": "Settings → All settings → Agent → allow_package_hooks",
    "allow_package_codemods": "Settings → All settings → Agent → allow_package_codemods",
    "vram_gb": "⚙ Settings → Model discovery → VRAM (GB), or Profiles → "
               "[Select Profile] → Connection & Capabilities → vram_gb",
    "base_url": "⚙ Settings → Profiles → [Select Profile] → Connection & "
                "Capabilities → base_url",
    "api_key": "⚙ Settings → Profiles → [Select Profile] → Connection & "
               "Capabilities → api_key",
    "api_key_env": "⚙ Settings → All settings → Apply to: Profile: NAME → "
                   "api_key_env",
    "model": "⚙ Settings → Profiles → [Select Profile] → Connection & "
             "Capabilities → model",
    "tier": "⚙ Settings → Profiles → [Select Profile] → Connection & "
            "Capabilities → tier",
    "json_mode": "⚙ Settings → Profiles → [Select Profile] → Connection & "
                 "Capabilities → json_mode",
    "timeout": "⚙ Settings → Profiles → [Select Profile] → Connection & "
               "Capabilities → timeout",
    "allow_write": "⚙ Settings → Profiles → [Select Profile] → Connection & "
                   "Capabilities → allow_write",
    "allow_shell": "⚙ Settings → Profiles → [Select Profile] → Connection & "
                   "Capabilities → allow_shell",
    "allow_browser": "⚙ Settings → Profiles → [Select Profile] → Connection & "
                     "Capabilities → allow_browser",
    "allow_screenshots": "⚙ Settings → Profiles → [Select Profile] → "
                         "Connection & Capabilities → allow_screenshots",
    "semantic_search": "⚙ Settings → Profiles → [Select Profile] → Connection "
                       "& Capabilities → semantic_search",
    "review": "⚙ Settings → Profiles → [Select Profile] → Connection & "
              "Capabilities → review",
    "default_profile": "⚙ Settings → Profiles → [Select Profile] → Make default",
    "specialties": "⚙ Settings → Profiles → [Select Profile] → Connection & "
                   "Capabilities → specialties (tag pills + custom tag)",
    "auto_route_specialties": "Composer row → ✦ Auto-delegate checkbox, or ⚙ Settings "
                              "→ All settings → search auto_route_specialties",
    "auto_verify": "Composer row → Post-edit verify checkbox, TUI /verify on, or "
                   "⚙ Settings → All settings → search auto_verify",
    "creative_mode": "✨ Creative button above the composer, or ⚙ Settings → "
                     "All settings → search creative_mode",
    "creative_auto": "⚙ Settings → All settings → search creative_auto "
                     "(auto-detect design tasks when creative_mode is off)",
    "auto_route_allow_hosted": "⚙ Settings → All settings → search "
                               "auto_route_allow_hosted (off = Auto-delegate "
                               "stays local-only)",
    "gui_theme": "Topbar → theme dropdown, or ⚙ Settings → All settings → "
                 "Graphical interface → gui_theme",
    "picard_mode": "⚙ Settings → Captain Picard Mode checkbox, or TUI /picard "
                   "on|off, or ⚙ Settings → All settings → Graphical interface "
                   "→ picard_mode",
    "check_for_updates": "⚙ Settings → All settings → Updates → "
                         "check_for_updates (off = fully offline: no release "
                         "check, no update banner)",
    "show_update_reminder": "⚙ Settings → All settings → Updates → "
                            "show_update_reminder (off = hide the "
                            "active-development update reminder)",
    "disable_thinking": "⚙ Settings → Profiles → [Select Profile] → Reasoning "
                        "& Execution Overrides → disable_thinking (Thinking)",
    "thinking_suffix": "⚙ Settings → Profiles → [Select Profile] → Reasoning "
                       "& Execution Overrides → thinking_suffix",
    "step_reasoning_first": "⚙ Settings → Profiles → [Select Profile] → "
                            "Reasoning & Execution Overrides → "
                            "step_reasoning_first",
    "incremental_edit_loop": "⚙ Settings → Profiles → [Select Profile] → "
                             "Reasoning & Execution Overrides → "
                             "incremental_edit_loop",
    "edit_plan_brief": "⚙ Settings → Profiles → [Select Profile] → Reasoning "
                       "& Execution Overrides → edit_plan_brief",
    "dynamic_tool_pruning": "⚙ Settings → Profiles → [Select Profile] → "
                            "Reasoning & Execution Overrides → "
                            "dynamic_tool_pruning",
    "prompt_pack": "⚙ Settings → Profiles → [Select Profile] → Reasoning & "
                   "Execution Overrides → prompt_pack",
    "prompt_profile": "⚙ Settings → Profiles → [Select Profile] → Reasoning & "
                      "Execution Overrides → prompt_profile (standard / lean)",
    "answer_mode": "⚙ Settings → Profiles → [Select Profile] → Reasoning & "
                   "Execution Overrides → answer_mode",
    "edit_style": "⚙ Settings → Profiles → [Select Profile] → Reasoning & "
                  "Execution Overrides → edit_style",
    "edit_mode": "⚙ Settings → Profiles → [Select Profile] → Reasoning & "
                 "Execution Overrides → edit_mode",
    "tool_mode": "⚙ Settings → Profiles → [Select Profile] → Reasoning & "
                 "Execution Overrides → tool_mode",
    "execution_mode": "⚙ Settings → Profiles → [Select Profile] → Reasoning & "
                      "Execution Overrides → execution_mode (or "
                      "--execution-mode per run, TUI /mode live)",
    "best_of": "⚙ Settings → Profiles → [Select Profile] → Reasoning & "
               "Execution Overrides → best_of",
    "fuzzy_match": "⚙ Settings → Profiles → [Select Profile] → Reasoning & "
                   "Execution Overrides → fuzzy_match",
    "temperature": "⚙ Settings → Profiles → [Select Profile] → Reasoning & "
                   "Execution Overrides → temperature",
    "temperature_answer": "⚙ Settings → Profiles → [Select Profile] → "
                          "Reasoning & Execution Overrides → "
                          "temperature_answer",
    "max_output_tokens": "⚙ Settings → Profiles → [Select Profile] → "
                         "Reasoning & Execution Overrides → "
                         "max_output_tokens",
    "context_tokens": "⚙ Settings → Profiles → [Select Profile] → Reasoning & "
                      "Execution Overrides → context_tokens",
    "default_projects_dir": "⚙ Settings → All settings → Workspace → "
                            "default_projects_dir (or the GUI folder browser "
                            "opens there, and `pedacito new NAME` creates "
                            "projects there)",
}

_REASONING_KEYS = {
    "disable_thinking", "thinking_suffix", "step_reasoning_first",
    "incremental_edit_loop", "edit_plan_brief", "dynamic_tool_pruning",
    "prompt_profile", "prompt_pack", "answer_mode", "edit_style", "edit_mode",
    "tool_mode", "execution_mode",
    "best_of", "fuzzy_match", "temperature", "temperature_answer",
    "max_output_tokens", "context_tokens",
}
_CONNECTION_KEYS = {
    "base_url", "api_key", "model", "tier", "vram_gb", "json_mode", "timeout",
    "allow_write", "allow_shell", "allow_browser", "allow_screenshots",
    "semantic_search", "review",
}
_PROFILE_GROUPS = _REASONING_KEYS | _CONNECTION_KEYS

_SETTING_KEYWORDS = {
    "packages_enabled": ["packages", "package manager", "package loading"],
    "allow_package_hooks": ["package hooks", "trusted hooks"],
    "allow_package_codemods": ["package codemods", "trusted codemods"],
    "use_project_instructions": ["project instructions", "agents.md",
                                 "claude.md", "gemini.md",
                                 "nested instructions"],
    "max_instruction_chars": ["instruction size", "instruction budget",
                              "truncate instructions"],
    "disable_thinking": ["thinking", "reasoning", "turn off thinking",
                         "disable reasoning", "no think", "no_think"],
    "thinking_suffix": ["/no_think", "thinking suffix", "qwen3"],
    "api_key": ["api key", "token", "secret", "authentication", "hosted"],
    "api_key_env": ["api key env", "environment variable", "secret",
                    "hosted"],
    "base_url": ["server", "url", "endpoint", "lm studio", "ollama",
                 "llama.cpp", "hosted"],
    "model": ["model", "models", "model id", "profile"],
    "vram_gb": ["vram", "gpu", "memory", "hardware", "context window"],
    "default_profile": ["default model", "default profile", "startup model"],
    "default_persona": ["persona", "agent persona", "default persona",
                        "planner", "builder", "reviewer", "tester",
                        "documenter"],
    "gui_theme": ["theme", "colour scheme", "color scheme", "dark mode",
                  "light mode"],
    "check_for_updates": ["update", "upgrade", "new version", "new release",
                          "check for updates", "update check", "phone home",
                          "offline", "opt out", "update banner"],
    "show_update_reminder": ["update reminder", "active development",
                             "reminder", "exit reminder", "update tip"],
    "picard_mode": ["picard", "make it so", "hágalo así", "captain picard",
                    "star trek", "button labels"],
    "review": ["review page", "diff review", "approve changes"],
    "backup": ["backup", "snapshot", "undo", "restore"],
    "allow_shell": ["run commands", "shell", "tool permission", "allow run"],
    "allow_write": ["write files", "gather write", "allow write"],
    "allow_browser": ["browser", "playwright", "web page", "screenshots"],
    "allow_screenshots": ["screenshot", "screen capture", "vision"],
    "auto_verify": ["verify command", "run tests after task", "auto verify",
                    "post-edit verify"],
    "incremental_edit_loop": ["small model edits", "incremental edit",
                              "symbol edits"],
    "edit_plan_brief": ["edit plan", "brief before edits"],
    "step_reasoning_first": ["reasoning first", "reason before action"],
    "execution_mode": ["execution mode", "interleaved", "two phase",
                       "agentic loop", "agent loop", "task engine"],
    "prompt_profile": ["lean prompt", "lean profile", "small prompt",
                       "prompt profile", "minimal prompt", "four tools"],
    "idle_compact_seconds": ["idle compaction", "idle compact", "compact when "
                             "idle", "auto compact", "idle timeout"],
    "max_read_tokens": ["read budget", "token budget", "small context"],
    "max_gathered_chars": ["gather budget", "context budget", "small window"],
    "max_total_model_calls": ["call cap", "model call budget"],
    "post_edit_check": ["syntax check", "lint after edit", "check edit"],
    "autofix_enabled": ["autofix", "auto fix", "lint fix", "auto repair",
                        "fix formatting", "format before repair"],
    "static_gate": ["undefined name", "missing import", "ruff", "static "
                    "analysis", "fast check", "syntax gate", "typo check"],
    "static_gate_timeout": ["ruff timeout", "static analysis timeout"],
    "auto_green_ratchet": ["rollback", "roll back", "green checkpoint",
                           "undo failed step", "snapshot", "last good "
                           "state", "auto safety"],
    "auto_checkpoint_max_file_bytes": ["checkpoint size", "snapshot limit",
                                       "big files"],
    "auto_checkpoint_max_files": ["checkpoint file count", "snapshot limit"],
    "auto_keep_checkpoints": ["checkpoint retention", "keep snapshots",
                              "disk space"],
    "checkpoint_quota_mb": ["checkpoint quota", "checkpoint disk quota",
                             "snapshot quota", "gc", "garbage collection",
                             "disk space", "retention", "free disk"],
    "repair_rounds": ["edit repair", "retry matching", "fix edits"],
    "best_of": ["best of n", "sample answers", "candidates"],
    "verify_tests": ["run tests", "test after edit", "pytest"],
    "shadow_tests": ["shadow tests", "isolated tests", "sandboxed tests",
                      "test isolation", "isolated copy"],
    "test_command": ["test command", "pytest", "npm test"],
    "auto_plan_file": ["plan file", "PLAN.md", "checklist file"],
    "include_references": ["reference files", "markdown", "csv", "json",
                           "non-python"],
    "extra_extensions": ["extra extensions", "custom file types"],
    "log_events": ["events", "telemetry", "jsonl"],
    "otel_enabled": ["otel", "opentelemetry", "otlp", "remote telemetry",
                     "distributed tracing"],
    "otel_endpoint": ["otel endpoint", "otlp collector", "traces endpoint"],
    "otel_headers_env": ["otel headers", "otlp token", "collector auth"],
    "otel_include_prompts": ["otel prompts", "export prompt text",
                             "prompt telemetry"],
    "log_sessions": ["session logs", "transcript", "sessions"],
    "keep_backups": ["retention", "old backups", "prune backups"],
    "keep_sessions": ["retention", "old sessions", "prune sessions"],
    "prompt_cache": ["prompt cache", "caching", "cache control"],
    "anthropic_native": ["anthropic", "claude", "messages api",
                         "native transport", "cache_control"],
    "gemini_native": ["gemini", "google", "generateContent",
                      "native transport", "x-goog-api-key"],
    "openai_responses": ["openai", "responses api", "o3", "o4", "gpt-5",
                         "reasoning", "previous_response_id"],
    "auto_refresh_model_catalog": ["model catalog", "models.dev", "pricing",
                                   "context window", "provider refresh"],
    "api_key_keyring": ["keyring", "keychain", "credential", "secret",
                        "api key", "password"],
    "shell_allowlist_by_project": ["allow in this project", "project allow",
                                   "shell rule", "always allow shell",
                                   "per project shell", "skip prompt"],
    "creative_temperature_delta": ["creative temperature", "design sway",
                                   "creativity", "warmer", "design mode"],
    "auto_evict_servers": ["evict", "unload other servers", "lemonade",
                           "strata", "memory", "vram", "coexist"],
    "enable_prompt_cache": ["cache_prompt", "kv cache", "local server "
                            "cache", "llama.cpp cache", "faster local"],
    "enable_prompt_lookup": ["prompt lookup", "n-gram", "speculative "
                             "decoding", "speculation", "draft tokens"],
    "prompt_lookup_num_tokens": ["lookup tokens", "draft tokens",
                                 "speculation size"],
    "enable_mcp": ["mcp", "model context protocol", "mcp_call",
                   "external tools", "mcp servers"],
    "taint_mode": ["taint", "quarantine", "untrusted content", "injection",
                   "web search taint", "strict taint"],
    "web_search_provider": ["web search provider", "searxng", "brave",
                            "tavily", "exa", "google search", "deepseek",
                            "duckduckgo", "search engine"],
    "searxng_url": ["searxng", "self hosted search", "search endpoint"],
    "web_search_api_key_env": ["search api key", "web search key",
                               "brave key", "tavily key"],
    "web_search_allow_domains": ["search allow domains", "search allowlist"],
    "web_search_deny_domains": ["search deny domains", "search blocklist"],
    "temperature": ["temperature", "sampling", "creativity"],
    "max_output_tokens": ["output limit", "reply cap", "hosted limit"],
    "context_tokens": ["context window", "window size", "context length"],
    "use_model_card": ["model card", "calibrate", "tuned defaults"],
    "sandbox": ["sandbox", "bubblewrap", "safety", "isolated commands"],
    "permission_mode": ["permission mode", "policy", "approval mode",
                        "capability", "read only mode", "plan mode",
                        "accept edits", "workspace write", "danger",
                        "permission", "permissions", "politica"],
    "approval_policy": ["approval policy", "approval", "auto-safe",
                        "auto safe", "auto-classified", "auto classified",
                        "dual layer", "classifier", "injection probe",
                        "never ask", "unattended", "headless", "approve"],
    "sandbox_mode": ["sandbox mode", "sandbox strength", "read-only sandbox",
                     "workspace-write", "danger-full-access", "landlock",
                     "bwrap", "seatbelt", "sandbox off", "filesystem sandbox"],
    "mcp_codemode": ["codemode", "code mode", "mcp_code", "python mcp",
                     "script mcp tools", "mcp script", "ast sandbox"],
    "mcp_codemode_max_calls": ["codemode calls", "codemode call cap",
                               "mcp call cap", "tool call limit"],
    "mcp_codemode_timeout": ["codemode timeout", "codemode seconds",
                             "script timeout"],
    "reasoning_effort": ["effort", "reasoning level", "thinking effort",
                         "/effort", "--effort", "reasoning budget"],
    "max_effort_level": ["effort cap", "effort ceiling", "max effort",
                         "effort limit", "--effort", "model:effort"],
    "goal_max_iterations": ["goal loop", "goal iterations", "max iterations",
                             "continuous goal", "loop cap"],
    "goal_max_minutes": ["goal minutes", "goal deadline", "max minutes",
                          "continuous goal", "loop time cap"],
    "auto_classifier_model": ["auto classifier", "classifier model",
                               "safety classifier", "auto-classified model",
                               "layer 2", "verifier model"],
    "policy_file": ["policy file", "policy.toml", "capability policy",
                    "permission policy", "trust", "politica"],
    "subagent_max_parallel": ["parallel subagents", "subagent parallel",
                              "subagent concurrency"],
    "daemon_port": ["daemon port", "background daemon port"],
    "daemon_auto_start": ["daemon", "auto start daemon", "background daemon"],
    "max_parallel_sessions": ["background sessions", "parallel sessions",
                              "concurrent sessions", "background cap",
                              "max parallel"],
    "auto_install_deps": ["pip install", "missing module", "dependency"],
    "enable_run_test_in_gather": ["run tests in gather", "pytest during "
                                  "investigation", "live traceback", "run_test"],
    "frontend_contracts": ["dom check", "asset check", "script src",
                           "getElementById", "frontend gate", "html js ids"],
    "enforce_json_schema": ["json schema", "grammar", "structured output",
                            "json grammar", "response_format"],
    "scout_profile": ["scout", "two gpus", "fast lookup model", "architect"],
    "specialties": ["specialty", "specialist", "tags", "coding model",
                    "what is this model good at", "model tags"],
    "auto_route_specialties": ["auto route", "auto-route", "auto delegate",
                               "auto-delegate", "delegation", "delegate tasks",
                               "specialist routing", "route tasks",
                               "model per task", "vram handoff", "model swap"],
    "micro_facts": ["lessons", "gotchas", "anti patterns", "repo facts",
                    "remember commands", "micro facts"],
    "max_micro_fact_tokens": ["lesson budget", "micro fact budget"],
    "edit_style": ["symbol edit", "anchor edit", "splice", "search replace"],
    "edit_mode": ["structured edit", "structured output", "json edit reply",
                  "edit mode", "legacy edit"],
    "creative_mode": ["creative", "creative mode", "design mode", "builder",
                      "ui polish", "designer persona", "website builder"],
    "creative_auto": ["creative auto", "detect design tasks", "auto creative",
                      "design detection"],
    "send_temperature_to_hosted": ["hosted temperature", "send temperature",
                                   "provider sampling", "api temperature",
                                   "temperature opt-in"],
    "hosted_temperature": ["hosted temperature", "pinned temperature",
                           "claude temperature", "provider temperature"],
    "default_projects_dir": ["projects folder", "projects directory",
                             "where new projects go", "default projects dir",
                             "new project location", "workspace folder"],
    "remote_allow": ["remote workspace", "remote bind", "allow remote",
                     "remote access", "network bind"],
    "remote_token_ttl_s": ["remote token lifetime", "pairing token ttl",
                           "remote session timeout", "token expiry"],
    "remote_read_only": ["remote read only", "remote review", "read only "
                         "remote", "remote write", "remote_write"],
    "kv_cache_persist": ["persistent kv cache", "kv cache", "save kv cache",
                          "warm start", "slot cache", "prefix cache"],
    "draft_model": ["speculative decoding", "draft model", "spec decode",
                    "prompt lookup", "model draft"],
    "draft_profile": ["draft profile", "speculative profile",
                      "draft model server"],
    "prefix_affinity_routing": ["prefix affinity", "prefix routing",
                                "warm server", "affinity routing"],
    "allowed_read_roots": ["external read", "external folder", "read outside",
                            "outside the project", "external file read",
                            "allowed read roots", "read another folder"],
}


def _fallback_schema() -> list[dict]:
    """A minimal schema when the GUI package cannot be imported."""
    from dataclasses import MISSING, fields
    from . import config_editor
    help_by = config_editor.reference_setting_help()
    out = []
    base = Config()
    for field in fields(Config):
        if not hasattr(base, field.name) or field.name.startswith("_"):
            continue
        if field.name == "safe_mode":
            # Runtime-only: `settings_dictionary` adds its own card below.
            continue
        if field.default is not MISSING:
            default = field.default
        elif field.default_factory is not MISSING:
            default = field.default_factory()
        else:
            default = getattr(base, field.name, "")
        if isinstance(default, tuple):
            default = list(default)
        out.append({"name": field.name, "type": "str", "default": default,
                    "group": "General", "help": help_by.get(field.name, ""),
                    "choices": None, "secret": False})
    return out


@lru_cache(maxsize=1)
def setting_schema() -> list[dict]:
    """Every editable setting, with the GUI's own help/group extraction."""
    try:
        from .gui import settings as gui_settings
        return list(gui_settings.schema())
    except Exception:
        return _fallback_schema()


def _toml_value(value) -> str:
    if isinstance(value, str):
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    if isinstance(value, dict):
        if not value:
            return "{}"
        return "{ " + ", ".join(f"{k} = {_toml_value(v)}"
                                for k, v in value.items()) + " }"
    return str(value)


def _default_text(value) -> str:
    if value is None:
        return "unset (model card / global value decides)"
    if isinstance(value, str):
        return f'"{value}"' if value else '""'
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(str(v) for v in value) + "]" if value else "[]"
    if isinstance(value, dict):
        return "{}" if not value else _toml_value(value)
    return str(value)


@lru_cache(maxsize=1)
def settings_dictionary() -> list[dict]:
    """Every `Config` key, plus the hidden selectors, as searchable records."""
    schema = setting_schema()
    known = {item["name"] for item in schema}
    entries: list[dict] = []
    for item in schema:
        name = item["name"]
        group = item.get("group") or "General"
        default = item.get("default")
        profile = name in _PROFILE_GROUPS
        gui = _SETTING_GUI.get(
            name, f"⚙ Settings → All settings → {group} → {name}")
        if profile:
            section = ("Reasoning & Execution Overrides"
                       if name in _REASONING_KEYS
                       else "Connection & Capabilities")
            profile_gui = (f"⚙ Settings → Profiles → [Select Profile] → "
                           f"{section} → {name}")
        else:
            profile_gui = (f"⚙ Settings → All settings → Apply to: Profile: "
                           f"NAME → {name}")
        example = f"{name} = {_toml_value(default)}" if default is not None \
            else f"# {name} is unset by default; add it only to override"
        if profile:
            example = f"[profiles.NAME]\n{name} = {_toml_value(default)}" \
                if default is not None else \
                f"# [profiles.NAME] {name} is unset by default"
        keywords = [name, *re.split(r"[_\-./]+", name), group,
                    *_SETTING_KEYWORDS.get(name, [])]
        if item.get("choices"):
            keywords += [str(c) for c in item["choices"] if c]
        entries.append({
            "key": name,
            "title": name.replace("_", " "),
            "group": group,
            "type": item.get("type", "str"),
            "default": default,
            "default_text": _default_text(default),
            "help": item.get("help", ""),
            "choices": item.get("choices"),
            "secret": bool(item.get("secret")),
            "gui": gui,
            "profile_gui": profile_gui if profile else "",
            "toml": example,
            "keywords": keywords,
        })
    # The selectors are hidden from the one-by-one editor but users ask for
    # them constantly.
    if "default_profile" not in known:
        entries.append({
            "key": "default_profile", "title": "default profile",
            "group": "Profiles", "type": "str", "default": "",
            "default_text": '""', "help": "Profile used when --profile is not "
            "given. Set it with Make default in the profile editor.",
            "choices": None, "secret": False,
            "gui": _SETTING_GUI["default_profile"],
            "profile_gui": "",
            "toml": 'default_profile = "my-profile"',
            "keywords": ["default model", "default profile", "startup model",
                         "profile"],
        })
    # Safe mode is runtime-only (never read from config.toml), so it is not
    # in the GUI schema; it still needs a searchable card for `pdc how`.
    if "safe_mode" not in known:
        entries.append({
            "key": "safe_mode", "title": "safe mode",
            "group": "Safety", "type": "bool", "default": False,
            "default_text": "false",
            "help": "Read-only mode set by `pdc --safe-mode`: plan "
                    "permissions, no shell, writes, MCP, web, hooks, skills "
                    "or project instructions. It is never read from "
                    "`.pedacito.toml` or PEDACITO_* environment variables, so "
                    "a project or environment cannot weaken it.",
            "choices": None, "secret": False,
            "gui": "⚙ Settings → Safety → safe_mode (CLI flag --safe-mode)",
            "profile_gui": "",
            "toml": "# safe_mode is a CLI flag: pedacito --safe-mode <command>",
            "keywords": ["safe mode", "read only", "lockdown", "read-only",
                         "no writes", "no shell", "restricted", "plan mode"],
        })
    return entries


# ------------------------------------------------------------------- search ---

def _doc_body(doc: dict) -> str:
    parts = [doc.get("title", ""), doc.get("summary", ""),
             doc.get("group", ""), doc.get("help", "")]
    parts += [str(x) for x in doc.get("steps", [])]
    parts += [str(x) for x in doc.get("keywords", [])]
    parts += [str(x) for x in doc.get("notes", [])]
    if doc.get("usage"):
        parts.append(doc["usage"])
    if doc.get("examples"):
        parts.extend(doc["examples"])
    if doc.get("flags"):
        parts.extend(f"{f['flag']} {f['help']}" for f in doc["flags"])
    parts.append(doc.get("key", ""))
    parts.append(doc.get("toml", ""))
    return _norm(" ".join(parts))


def _score(doc: dict, terms: dict[str, float], question_norm: str) -> float:
    title = _norm(doc.get("title") or doc.get("name") or doc.get("key", ""))
    keys = _norm(" ".join(str(k) for k in doc.get("keywords", [])))
    body = _doc_body(doc)
    heading_words = _word_set(title + " " + keys)
    body_words = _word_set(body)
    score = 0.0
    name = _norm(doc.get("name", ""))
    if (name and name not in _STOP
            and f" {name} " in f" {question_norm} "):
        # "models scan options" should outrank a generic model-profile hit.
        score += 15.0
    for term, weight in terms.items():
        if term == doc.get("key"):
            score += 18.0 * weight
        elif term == _norm(doc.get("name", "")):
            score += 14.0 * weight
        if term in heading_words:
            score += 3.4 * weight
        elif term in body_words:
            score += 0.75 * weight
    for phrase, hints in _PHRASE_HINTS.items():
        if phrase not in question_norm:
            continue
        for hint in hints:
            words = _norm(hint).split()
            # A phrase bonus only applies when the hint is part of the
            # item's heading/keywords. Otherwise "import" in a long help
            # paragraph would pull in every setting that mentions imports.
            if words and all(word in heading_words for word in words):
                score += 5.0
                break
    return score * float(doc.get("_boost", 1.0))


def _top(docs, terms, question_norm, limit, minimum=1.0, rel=0.18):
    scored = []
    for order, doc in enumerate(docs):
        score = _score(doc, terms, question_norm)
        if score >= minimum:
            scored.append((score, order, doc))
    scored.sort(key=lambda row: (-row[0], row[1]))
    if not scored:
        return []
    floor = max(minimum, scored[0][0] * rel)
    kept = [row for row in scored if row[0] >= floor]
    return [{"score": round(score, 3), **doc}
            for score, _order, doc in kept[:limit]]


def _expand(matches: dict, terms, question_norm) -> dict:
    """Pull in the items a strong GUI topic explicitly references."""
    by_cli = {c["name"]: c for c in CLI_COMMANDS}
    by_setting = {s["key"]: s for s in settings_dictionary()}
    gui = list(matches["gui"])
    cli = {item["name"]: item for item in matches["cli"]}
    settings = {item["key"]: item for item in matches["settings"]}
    for topic in gui[:1]:
        base = topic["score"] * 0.55
        for name in topic.get("cli", []):
            doc = by_cli.get(name)
            if doc is None:
                continue
            score = max(base * 0.8, _score(doc, terms, question_norm))
            current = cli.get(name)
            if current is None or current["score"] < score:
                cli[name] = {"score": round(score, 3), **doc}
        for key in topic.get("settings", []):
            doc = by_setting.get(key)
            if doc is None:
                continue
            score = max(base * 1.30, _score(doc, terms, question_norm))
            current = settings.get(key)
            if current is None or current["score"] < score:
                settings[key] = {"score": round(score, 3), **doc}
    return {
        "gui": gui,
        "cli": sorted(cli.values(), key=lambda d: -d["score"]),
        "settings": sorted(settings.values(), key=lambda d: -d["score"]),
    }


def search(question: str, limit_gui: int = 3, limit_cli: int = 3,
           limit_settings: int = 5) -> dict:
    """Rank the structured reference against one question."""
    question = " ".join((question or "").split())
    terms = _terms(question)
    question_norm = _norm(question)
    if not terms:
        return {"gui": [], "cli": [], "settings": []}
    matches = {
        "gui": _top(GUI_TOPICS, terms, question_norm, limit_gui, 1.4,
                    rel=0.60),
        "cli": _top(CLI_COMMANDS, terms, question_norm, limit_cli, 1.2,
                    rel=0.40),
        "settings": _top(settings_dictionary(), terms, question_norm,
                         limit_settings, 1.2, rel=0.40),
    }
    return _expand(matches, terms, question_norm)


def topics() -> list[dict]:
    return [{"label": label, "query": query} for label, query in TOPICS]


# ---------------------------------------------------------------- formatting --

def _first_sentence(text: str, limit: int = 280) -> str:
    text = " ".join((text or "").split())
    if len(text) <= limit:
        return text
    cut = text[:limit]
    for mark in (". ", "; ", ", "):
        pos = cut.rfind(mark)
        if pos >= limit // 2:
            return cut[:pos + 1].strip()
    return cut.rstrip() + "…"


_ES_SUMMARIES = {
    "gui:permission-dialog": "Cuando el modelo pide algo que requiere permiso (acceso web, instalar un paquete, un comando de shell no aprobado o un archivo sensible), la ejecución se pausa hasta que respondas.",
    "gui:starter-packs": "Cuatro paquetes iniciales vienen dentro de Pedacito y se instalan sin conexión por nombre: pedacito-small-model-pack (bucles y ediciones breves), pedacito-python (pruebas primero y tipado), pedacito-web (accesibilidad y diseño adaptable) y pedacito-git (commits y pull requests seguros). Cada uno es un paquete normal con habilidades y comandos de solo prompt.",
    "gui:nested-instructions": "Un AGENTS.md, CLAUDE.md o GEMINI.md anidado se aplica a los archivos bajo su directorio. Cuando una tarea nombra un archivo, Pedacito recorre sus directorios ancestros de la raíz a la hoja y agrega las instrucciones coincidentes justo antes de la tarea, sin reescribir el prompt de sistema en caché. Una ejecución cuya tarea no nombra una ruta con alcance no agrega tokens de instrucciones.",
    "cli:pkg": "Instala, audita y administra paquetes locales, de Git o paquetes iniciales incluidos por nombre; inspecciona el archivo de bloqueo y actualiza el inventario sin ejecutar código del paquete.",
    "gui:set-up-config": "Usa el asistente de configuración de la primera ejecución en Ajustes, o crea y prueba una configuración mínima desde la CLI.",
    "gui:find-settings": "Todos los ajustes es un formulario con búsqueda para cada clave de configuración, aplicado globalmente o a un solo perfil.",
    "gui:language-switch": "La GUI, la TUI y la CLI funcionan en inglés y español. Cambia el idioma en vivo en la GUI o la TUI, por ejecución en la CLI, o de forma permanente con el ajuste language; llm_reply_language controla por separado el idioma de las respuestas del modelo.",
    "gui:plan-only": "Marca Solo plan en las opciones de Auto, u omite --apply en la CLI; edita la lista de tareas en el panel Plan.",
    "gui:session-branches": "Usa SessionStore para inspeccionar y continuar el historial durable de conversación, crear una rama desde un turno, clonar una línea o rebobinar la transcripción junto con el checkpoint de archivos enlazado.",
    "gui:interactive-plan-mode": "Revisa un plan en un modo de permisos de solo lectura y luego cambia explícitamente al modo de código para ejecutarlo. Las llamadas contiguas de solo lectura pueden agruparse en paralelo.",
    "gui:run-auto": "Dale a Auto un objetivo; escribe una lista de tareas y las trabaja una por una, con verificación opcional de cada tarea.",
    "gui:switch-model": "Elige otro perfil en la barra superior y pulsa Cambiar; el proyecto abierto se recarga con ese modelo.",
    "gui:reset-config": "Restablece la configuración del usuario a los valores recomendados de Pedacito; antes se respalda el archivo anterior.",
    "gui:undo-run": "Cada escritura se guarda antes en una instantánea; restaura la más reciente o una elegida desde el panel Espacio de trabajo.",
    "gui:allow-tools": "Son ajustes de confianza opcionales en Todos los ajustes; permiten que el modelo ejecute comandos o escriba durante la fase de recopilación.",
    "gui:web-access": "El acceso web está desactivado por defecto. fetch_url y web_search se ejecutan si enable_web está activo, o si apruebas cada llamada en el diálogo de permisos.",
    "gui:api-key-hosted": "Pon la URL del servidor, el modelo y la clave de API en el perfil; para APIs alojadas usa api_key_env para que el secreto no quede en el archivo.",
    "gui:provider-registry": "Un solo registro en pedacito/providers.py reúne proveedores alojados y runtimes locales, coincide con los hosts de forma exacta y solo informa capacidades con evidencia: desconocido queda como no verificado, nunca en verde. Los sondeos solo se ejecutan con consentimiento explícito, hacen una petición mínima, rechazan redirecciones y se guardan 24 horas; Azure, Bedrock y Vertex son solo pasarela y necesitan un gateway compatible con OpenAI.",
    "gui:index-project": "El botón Indexar de la barra superior construye el mapa; Mayús+clic crea un índice rápido sin resúmenes del modelo.",
    "gui:install-pedacito": "Instala desde PyPI con `pip install pedacito` (o `pipx install pedacito` para una CLI aislada); se requiere Python 3.11+. Ambos dejan `pedacito` y el alias corto `pdc` en tu PATH.",
    "gui:verify-tests": "El modo Auto puede ejecutar un comando de verificación tras cada tarea; Task/Edit puede correr las pruebas del proyecto tras las ediciones aplicadas.",
    "gui:green-ratchet": "Auto guarda una instantánea antes de cada paso. Un paso que sigue fallando tras sus rondas de reparación se deshace, así el siguiente paso parte del último estado que pasaba.",
    "gui:execution-mode": "two_phase recopila contexto y luego responde con bloques de edición; interleaved ejecuta una conversación agéntica donde el modelo lee, edita, ejecuta pruebas y corrige hasta terminar; auto elige interleaved cuando corresponde.",
    "gui:live-telemetry": "Un pie bajo el espacio de trabajo de la GUI muestra la ventana de contexto, los tokens del turno y de la sesión, la velocidad de generación, los aciertos de caché KV y los pliegues mientras corre una tarea; la CLI imprime los mismos números en una línea.",
    "gui:cli-gui-cheatsheet": "La GUI y la CLI usan el mismo motor; usa la que te quede más cerca de la tarea.",
    "gui:named-mcp-servers": "Las tablas [mcp_servers.<nombre>] describen un servidor stdio (command + args) o uno Streamable HTTP (url). La fase de recopilación solo muestra al modelo las herramientas que coinciden con la tarea actual.",
    "gui:agent-view": "El panel Agentes lista las sesiones vivas del daemon y en segundo plano: estado, tarea, progreso, tokens, coste y archivos modificados. Desde cada tarjeta puedes adjuntar, dirigir, cancelar o abrir un diff redactado.",
    "gui:notifications": "Notificaciones de escritorio, campana de terminal, avisos en la GUI y un webhook opcional avisan de ejecuciones terminadas, fallidas, permisos y presupuesto. Cada canal es opcional, salvo el aviso en la GUI; los secretos se redactan antes de enviar nada.",
    "cli:daemon": "Daemon sin interfaz y solo de loopback: índice caliente, concesiones de modelo compartidas, Blackboard con alcance y Permission Relay opcional. Cada endpoint exige el token de portador y nada queda expuesto fuera de 127.0.0.1.",
    "cli:chat": "Sesión interactiva que mantiene caliente el índice; --resume reanuda la sesión SessionStore más reciente o una seleccionada por id/prefijo.",
    "cli:goal": "Ciclo continuo /goal: itera hasta cumplir la condición, con comprobaciones deterministas y verificación opcional de scout; por defecto, hasta 10 iteraciones o 30 minutos.",
    "cli:tree": "Muestra el árbol de sesiones SessionStore con ramas, ids de turnos y enlaces a checkpoints; --session selecciona una sesión, --ascii usa conectores compatibles con Windows y --json imprime el árbol y las sesiones como JSON. Sin sessions.db todavía, lista los registros heredados de .pedacito/sessions/*.md y los puntos de control.",
    "cli:config": "Muestra cada ajuste resuelto y de dónde viene; crea, prueba, imprime o añade opciones documentadas al archivo de configuración.",
    "cli:trust": "Aprueba el .pedacito.toml de este proyecto para que sus hooks, servidores MCP y comandos de verificación puedan ejecutarse.",
    "cli:how": "Pregunta cómo usar Pedacito. Busca en la referencia integrada de la CLI, la GUI y los ajustes; funciona sin modelo con --offline.",
    "cli:tui": "Interfaz de terminal dividida respaldada por SessionStore: panel de transcripción, barra lateral de actividad y plan, pie de telemetría y desplazamiento con PgUp/PgDn o la rueda del ratón.",
    "cli:index": "Construye o actualiza el índice del proyecto (mapa y resúmenes) que usan ask, explain y auto.",
    "cli:map": "Imprime el índice o mapa exactamente como lo recibiría el modelo.",
    "cli:files": "Muestra qué archivos se indexarían y por qué, incluidos los archivos ignorados y sus motivos.",
    "cli:ask": "Ejecuta una tarea de código de principio a fin. Sin --apply es una ejecución de prueba que imprime las ediciones propuestas.",
    "cli:auto": "Convierte un objetivo en una lista de tareas y luego implementa cada una en un contexto nuevo. Sin --apply solo escribe o imprime el plan.",
    "cli:plan": "Valida una lista de tareas contra el índice antes de la ejecución Auto o Complex: contiene cada ruta nombrada, resuelve los símbolos explícitos, comprueba el orden de dependencias y previsualiza llamadores y pruebas. Las advertencias no bloquean; los errores definitivos salen con 1 y un plan inválido con 2.",
    "cli:autopsy": "Clasifica por qué falló la última ejecución a partir de sus eventos tipados registrados. Es de solo lectura y determinista: no llama al modelo ni vuelve a ejecutar nada. Gana la causa tipada más grave, con su evidencia redactada y sus próximos pasos; sin evidencia la causa es desconocida.",
    "cli:debug-report": "Genera un informe de depuración estandarizado y listo para compartir de la última ejecución: entorno y configuración, cronología del fallo, hallazgos clasificados, causa sospechosa (arnés o entorno) y evidencia redactada. Los secretos, las cabeceras de autenticación, los nombres de usuario y las rutas de inicio se redactan en local. No se sube nada; tú lo copias o lo adjuntas.",
    "cli:sessions": "Busca y gestiona las sesiones de SessionStore: listar (predeterminado), búsqueda de texto completo (-q), renombrar, fijar, archivar, gc de retención, prune-worktrees y worktree diff|merge|cherry-pick|delete. Sin acción muestra las sesiones vivas del daemon o en segundo plano, como agents list.",
    "cli:tools": "Muestra qué herramientas se ofrecerían al modelo para una tarea, si cada una está activa o no, el motivo y el permiso que necesita. Usa el mismo filtro que el esquema real y no ejecuta nada. El comando /tools de la TUI muestra la misma vista.",
    "cli:reset": "Borra el estado de Pedacito de este proyecto (índice, planes, cachés, sesiones y respaldos); el código y los archivos de configuración no se tocan. No es un restablecimiento de la configuración.",
    "cli:undo": "Deshace la última ejecución: restaura el espacio de trabajo al estado anterior al checkpoint activo (o a la instantánea de respaldo más reciente en proyectos antiguos).",
    "cli:recover": "Lista los diarios de tareas interrumpidas por su UUID y previsualiza o aplica una recuperación. Sin --apply no se escribe nada; resume y cleanup se rechazan cuando no se puede probar un límite duradero o una propiedad autoritativa.",
    "cli:gui": "Abre el panel de control local en el navegador (solo 127.0.0.1).",
    "cli:calibrate": "Mide el modelo configurado (elección de herramientas, formato de edición, honestidad, contexto largo y sondas de especialidad) y guarda una tarjeta de modelo que ajusta los valores por defecto.",
    "cli:rpc": "JSONL-RPC interactivo por stdin/stdout para editores y otros agentes: una petición JSON por línea; cada línea de stdout es un marco JSON y los diagnósticos humanos van a stderr.",
    "cli:deps": "Muestra e instala los extras opcionales de Pedacito (vision, browser, keyring, full). La instalación es pipx inject (o pip install), siempre sin shell y solo tras tu confirmación.",
    "cli:tune": "Analiza sin conexión las trayectorias redactadas del proyecto y propone guardrails procedimentales como un diff de skill legible. Por defecto es un simulacro; --optimize aplica la puerta de evaluación dev/holdout (mejora en dev >= --min-delta y sin regresión en holdout) y --apply escribe el archivo .md/.txt. Nunca muta código de ejecución.",
    "cli:scorecard": "Imprime una tabla resumen Markdown de un scorecard.json estratificado multilenguaje (niveles 4b-9b, 24b-32b-moe, hosted-frontier; lenguajes python, typescript, rust, go). Totalmente sin conexión; la tarjeta la escribe `pedacito bench --scorecard`.",
    "cli:bench": "Ejecuta la suite de benchmarks de diagnóstico, o empaqueta una ejecución como entrada abierta de clasificación con pass@1, primera aplicación limpia, tokens por tarea resuelta, reloj de pared, aciertos de caché KV y VRAM máxima. --submit redacta y verifica secretos antes de escribir en local; --table compara informes de Aider, OpenCode y Claude Code sin subir nada.",
    "gui:optional-extras": "Vision (Pillow), Browser (Playwright) y Keyring son paquetes opcionales. La CLI y el diálogo de Ajustes muestran el estado de cada extra y lo instalan con pipx inject (o pip install), siempre tras tu confirmación y nunca a través de un shell.",
}


# Spanish step, note and title text for the highest-traffic permission, tools
# and daemon cards, keyed by the English text they replace.
_ES_CARD_TEXT = {
    "Approve or deny a Permission requested dialog":
        "Aprobar o denegar un diálogo de permiso solicitado",
    "Read the badge, the action, the reason and the exact target shown in the dialog":
        "Lee la insignia, la acción, el motivo y el destino exacto que muestra el diálogo",
    "Allow Once: this single request only":
        "Permitir una vez: solo esta solicitud",
    "Allow for This Run: no more prompts for this kind of request until the run ends":
        "Permitir durante esta ejecución: no vuelve a preguntar por este tipo de solicitud hasta que termine la ejecución",
    "Always Allow: never asks again for that request. It is saved to your config when one exists. Web access flips enable_web, shell commands flip allow_shell":
        "Permitir siempre: no vuelve a preguntar por esa solicitud. Se guarda en tu configuración si existe. El acceso web activa enable_web y los comandos de shell activan allow_shell",
    "Allow '<pattern>' in this project (GUI) or p in the TUI: a shell command matching a narrow rule skips the prompt in that project only. The rule is saved to shell_allowlist_by_project; package installs, shells and chained commands are never covered":
        "Permitir '<patrón>' en este proyecto (GUI) o p en la TUI: un comando de shell que coincida con una regla estrecha omite el aviso solo en ese proyecto. La regla se guarda en shell_allowlist_by_project; las instalaciones de paquetes, los shells y los comandos encadenados nunca quedan cubiertos",
    "Deny & Redirect: refuses the request. The model is told to continue with local project files only. Stop, or letting the dialog time out, also denies":
        "Denegar y redirigir: rechaza la solicitud y se le indica al modelo que continúe solo con los archivos locales del proyecto. Detener, o dejar que el diálogo expire, también deniega",
    "The CLI has no dialog: a gated tool returns its 'disabled in config' error unless the matching setting is on":
        "La CLI no tiene diálogo: una herramienta restringida devuelve su error 'disabled in config' salvo que el ajuste correspondiente esté activado",
    "resume the newest chat session, or select one by id/prefix":
        "reanuda la sesión de chat más reciente o selecciona una por id/prefijo",
    "enable permission-relay channels (ntfy, pushover, slack, telegram, pwa) already listed in permission_relay_channels":
        "activa canales de retransmisión de permisos (ntfy, pushover, slack, telegram, pwa) ya incluidos en permission_relay_channels",
    "--channels selects configured relay channels; callbacks require a one-time request id and HMAC-SHA256 signature":
        "--channels selecciona canales de retransmisión configurados; los callbacks requieren un id de solicitud de un solo uso y una firma HMAC-SHA256",
    "Shift+Tab toggles read-only Plan Mode; /plan reviews a plan and /plan execute returns to code mode for approved steps":
        "Shift+Tab activa o desactiva Plan Mode de solo lectura; /plan revisa un plan y /plan execute vuelve al modo de código para los pasos aprobados",
    "SessionStore persists redacted turns and branches in .pedacito/sessions.db; CLI chat --resume [ID] and ask --continue resume prior context":
        "SessionStore guarda turnos redactados y ramas en .pedacito/sessions.db; CLI chat --resume [ID] y ask --continue reanudan el contexto anterior",
    "Adjacent read-only tool calls batch concurrently, up to max_read_batch_workers (default 4, clamped 1..8); mutations and execution calls remain serial barriers":
        "Las llamadas contiguas de herramientas de solo lectura se agrupan en paralelo, hasta max_read_batch_workers (por defecto 4, limitado a 1..8); las mutaciones y ejecuciones siguen siendo barreras secuenciales",
    "CLI: run pdc tree . (or --session ID) to inspect branches, turns and checkpoint links":
        "CLI: ejecuta pdc tree . (o --session ID) para inspeccionar ramas, turnos y enlaces a checkpoints",
    "TUI: /tree, then /fork NAME [TURN_ID], /branch [NAME] to list or switch branches, /clone [TURN_ID] or /rewind TURN_ID":
        "TUI: usa /tree y luego /fork NAME [TURN_ID], /branch [NAME] para listar o cambiar ramas, /clone [TURN_ID] o /rewind TURN_ID",
    "Resume with pdc chat . --resume [ID] or pdc ask . -t TASK --continue; GUI Ask/Scratchpad offers Send to Task and Send to Auto":
        "Reanuda con pdc chat . --resume [ID] o pdc ask . -t TASK --continue; Ask/Scratchpad en la GUI ofrece Send to Task y Send to Auto",
    "GUI: use Plan Mode / Code Mode in the Plan panel":
        "GUI: usa Plan Mode / Code Mode en el panel Plan",
    "TUI: Shift+Tab toggles Plan Mode; /plan reviews and /plan execute returns to code mode for the approved work":
        "TUI: Shift+Tab alterna Plan Mode; /plan revisa y /plan execute vuelve al modo de código para el trabajo aprobado",
    "Adjacent read-only calls batch up to max_read_batch_workers; mutations and execution calls remain serial barriers":
        "Las llamadas contiguas de solo lectura se agrupan hasta max_read_batch_workers; las mutaciones y ejecuciones siguen siendo barreras secuenciales",
    "Allow shell, write, browser or screenshot tools":
        "Permitir herramientas de shell, escritura, navegador o capturas de pantalla",
    "⚙ Settings → All settings → search for allow_shell / allow_write / allow_browser / allow_screenshots":
        "⚙ Ajustes → Todos los ajustes → busca allow_shell / allow_write / allow_browser / allow_screenshots",
    "Apply to: Global (every profile), choose on, then Save":
        "Aplicar a: Global (todos los perfiles), elige on y luego Guardar",
    "Review the safety companions too: shell_allowlist, shell_deny, sandbox, sandbox_network":
        "Revisa también los ajustes de seguridad relacionados: shell_allowlist, shell_deny, sandbox, sandbox_network",
    "In a project's own .pedacito.toml these toggles stay ignored until you read that file and run pedacito trust PROJ; your user config and --config FILE need no approval":
        "En el .pedacito.toml de un proyecto estos interruptores se ignoran hasta que leas ese archivo y ejecutes pedacito trust PROJ; tu configuración de usuario y --config FILE no necesitan aprobación",
    "discovery file: the per-user state folder's daemon.json (0o600 where the platform honours it), removed on stop when its pid matches":
        "archivo de descubrimiento: daemon.json en la carpeta de estado del usuario (0o600 donde la plataforma lo respete), se elimina al detener si coincide su pid",
    "HTTP/SSE control surface: /v1/health, /v1/sessions, /v1/sessions/<id>/events, /v1/quiesce and /v1/shutdown":
        "superficie de control HTTP/SSE: /v1/health, /v1/sessions, /v1/sessions/<id>/events, /v1/quiesce y /v1/shutdown",
    "every request needs X-Pedacito-Token or Authorization: Bearer":
        "cada solicitud necesita X-Pedacito-Token o Authorization: Bearer",
    "remote/WAN binding is refused by construction (loopback only)":
        "la vinculación remota o WAN se rechaza por diseño (solo bucle local)",
}

# Remaining English navigation words in Spanish card text (a fallback for the
# GUI paths and setting groups that have no exact entry above).
_ES_UI_TERMS = (
    ("⚙ Settings", "⚙ Ajustes"),
    ("All settings", "Todos los ajustes"),
    ("→ search ", "→ buscar "),
    ("Apply to:", "Aplicar a:"),
    ("Profiles", "Perfiles"),
    ("Unified policy engine", "Motor de políticas unificado"),
    ("Connection & Capabilities", "Conexión y capacidades"),
    ("Memory, skills, sub-agents, git", "Memoria, habilidades, subagentes y git"),
    ("Agent loop", "Bucle del agente"),
    ("Safety", "Seguridad"),
)


def es_card_text(text: str, lang: str = "en") -> str:
    """Spanish text for an English card string (exact match first, then the
    navigation terms); English text is returned unchanged."""
    if i18n.normalize_lang(lang) != "es" or not text:
        return text
    if text in _ES_CARD_TEXT:
        return _ES_CARD_TEXT[text]
    out = text
    for english, spanish in _ES_UI_TERMS:
        out = out.replace(english, spanish)
    return out


def _card_summary(item: dict, lang: str = "en") -> str:
    if i18n.normalize_lang(lang) == "es":
        return str(item.get("summary_es") or item.get("summary") or "")
    return str(item.get("summary") or "")


def setting_help(item: dict, lang: str = "en") -> str:
    if i18n.normalize_lang(lang) == "es":
        return str(item.get("help_es") or item.get("help") or "")
    return str(item.get("help") or "")


def localize_matches(matches: dict, lang: str = "es",
                     setting_help: dict[str, str] | None = None) -> None:
    """Attach Spanish card text to the (copied) items of a `search()` result.

    `setting_help` maps a setting key to its Spanish description from the
    Spanish configuration reference; English text stays as the fallback."""
    if i18n.normalize_lang(lang) != "es":
        return
    for item in matches.get("gui") or []:
        summary = _ES_SUMMARIES.get(f"gui:{item.get('id')}")
        if summary:
            item["summary_es"] = summary
    for item in matches.get("cli") or []:
        summary = _ES_SUMMARIES.get(f"cli:{item.get('name')}")
        if summary:
            item["summary_es"] = summary
    for item in matches.get("settings") or []:
        text = (setting_help or {}).get(item.get("key"))
        if text:
            item["help_es"] = text


def _flag_text(doc: dict, limit: int = 8, lang: str = "en") -> str:
    flags = [f['flag'] for f in doc.get("flags", [])]
    if not flags:
        return ""
    shown = ", ".join(f"`{f}`" for f in flags[:limit])
    if len(flags) > limit:
        shown += i18n.t("how.flags_more", lang=lang,
                        n=len(flags) - limit, name=doc["name"])
    return shown


def render_answer(question: str, matches: dict, lang: str = "en") -> str:
    """Format retrieved facts without a model. Always returns useful text."""
    lang = i18n.normalize_lang(lang)

    def t(key: str, **kw) -> str:
        return i18n.t(f"how.{key}", lang=lang, **kw)

    gui = matches.get("gui") or []
    cli = matches.get("cli") or []
    settings = matches.get("settings") or []
    lines: list[str] = []
    lines.append(t("banner"))
    lines.append("")
    best = (_card_summary(gui[0], lang) if gui else
            _card_summary(cli[0], lang) if cli else
            t("cant_match"))
    if best:
        lines.append(best)
        lines.append("")
    if gui:
        lines.append(t("gui_heading"))
        for item in gui[:2]:
            lines.append(f"1. **{es_card_text(item['title'], lang)}**")
            for step in item.get("steps", [])[:6]:
                lines.append(f"   - {es_card_text(step, lang)}")
            if item.get("notes"):
                for note in item["notes"][:3]:
                    lines.append(f"   - {es_card_text(note, lang)}")
        lines.append("")
    else:
        lines.append(t("gui_heading"))
        lines.append(t("gui_none"))
        lines.append("")
    lines.append(t("cli_heading"))
    if cli:
        for item in cli[:2]:
            lines.append(f"- **`pedacito {item['name']}`**: "
                         f"{_first_sentence(_card_summary(item, lang), 220)}")
            lines.append(f"  - {t('usage_label')}: `{item['usage']}`")
            examples = item.get("examples") or []
            if examples:
                lines.append("")
                lines.append("  ```sh")
                for example in examples[:3]:
                    lines.append(f"  {example}")
                lines.append("  ```")
            flags = _flag_text(item, lang=lang)
            if flags:
                lines.append(f"  - {t('flags_label')}: {flags}")
            if item.get("common"):
                lines.append(f"  - {t('common_flags')}")
            if item.get("notes"):
                for note in item["notes"][:4]:
                    lines.append(f"  - {es_card_text(note, lang)}")
            lines.append("")
    else:
        lines.append(t("cli_none"))
        lines.append("")
    lines.append(t("settings_heading"))
    if settings:
        for item in settings[:4]:
            default = item.get("default_text", "")
            lines.append(f"- **`{item['key']}`** ({t('default_label')}: "
                         f"`{default}`): "
                         f"{_first_sentence(setting_help(item, lang), 240)}")
            if item.get("gui"):
                lines.append(f"  - {t('where_label')}: {item['gui']}")
            if item.get("toml"):
                lines.append("")
                lines.append("    ```toml")
                for row in item["toml"].splitlines():
                    lines.append(f"    {row}")
                lines.append("    ```")
            lines.append("")
    else:
        lines.append(t("settings_none"))
    lines.append("")
    lines.append(t("footer"))
    return "\n".join(lines).rstrip() + "\n"


def model_context(matches: dict) -> str:
    """The retrieved items, verbatim, for an optional model synthesis."""
    lines: list[str] = []
    gui = matches.get("gui") or []
    if gui:
        lines.append("GUI REFERENCE (exact labels; do not invent others):")
        for item in gui[:3]:
            lines.append(f"- {item['title']}: {item['summary']}")
            for step in item.get("steps", []):
                lines.append(f"  path step: {step}")
            if item.get("cli"):
                lines.append("  related CLI: " + ", ".join(item["cli"]))
            if item.get("settings"):
                lines.append("  settings: " + ", ".join(item["settings"]))
    cli = matches.get("cli") or []
    if cli:
        lines.append("CLI REFERENCE (exact command names/flags only):")
        for item in cli[:4]:
            lines.append(f"- pedacito {item['name']}: {item['summary']}")
            lines.append(f"  usage: {item['usage']}")
            for example in (item.get("examples") or [])[:4]:
                lines.append(f"  example: {example}")
            for flag in (item.get("flags") or [])[:20]:
                lines.append(f"  flag: {flag['flag']}: {flag['help']}")
            if item.get("common"):
                lines.append("  also supports the common project flags: "
                             + ", ".join(f["flag"] for f in COMMON_FLAGS))
    settings = matches.get("settings") or []
    if settings:
        lines.append("SETTING REFERENCE (key, default, exact GUI location):")
        for item in settings[:6]:
            lines.append(
                f"- {item['key']} (default {item['default_text']}): "
                f"{_first_sentence(item.get('help', ''), 300)}")
            lines.append(f"  GUI: {item.get('gui', '')}")
            lines.append(f"  TOML: {item.get('toml', '')}")
    return "\n".join(lines)
