"""Optional CPU semantic routing backend (WP-8301).

``pedacito[router]`` pulls in ``model2vec`` + ``numpy`` so Pedacito can route
an incoming prompt to a chat-type route, a specialist delegation tag and a
complexity label entirely on CPU, with zero GPU VRAM and no cloud round-trip.

Design goals, enforced here:

* **Strict lazy-loading** -- ``model2vec`` and ``numpy`` are never imported at
  module top level. ``import pedacito`` and even
  ``import pedacito.semantic_router`` leave ``sys.modules`` untouched; the
  heavy packages are imported only inside the loader on the first routed turn
  (or when the caller asks to pre-cache weights via ``pedacito.deps``).
* **Backend pluggability** -- :class:`SemanticRouter` is a tiny ABC so future
  backends (e.g. an ONNX INT8 build with 256--512 token truncation) can plug
  in through ``register_router_backend`` / ``get_semantic_router`` without
  touching the core routing logic.
* **Graceful degradation** -- a missing package, an unknown backend, or a
  model-load failure never surfaces as an unhandled exception in a normal
  routing call; callers get a structured fallback result (``fallback_reason``
  set, confidence ``0.0``), or a :class:`RouterUnavailableError` from the
  factory when a backend cannot be constructed at all.
"""

from __future__ import annotations

import importlib.util
import inspect
import math
import os
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Callable

# Canonical model ids. The default is bilingual (English/Spanish); the 8M
# options are ultra-light English-only models for CPU hosts.
DEFAULT_ROUTER_MODEL = "minishlab/potion-multilingual-128M"
SUPPORTED_ROUTER_MODELS: tuple[str, ...] = (
    "minishlab/potion-multilingual-128M",
    "minishlab/potion-base-8M",
    "minishlab/blink-8M",
)
ROUTER_MODEL_ALIASES: dict[str, str] = {
    "blink-8M": "minishlab/blink-8M",
    "potion-base-8M": "minishlab/potion-base-8M",
    "potion-multilingual-128M": "minishlab/potion-multilingual-128M",
}


@dataclass(frozen=True)
class SemanticRouteResult:
    """One chat-type route decision (``ask``/``task``/``auto``/``plan``/``how``)."""

    route: str
    confidence: float
    latency_ms: float
    backend: str
    model: str
    scores: dict[str, float]
    fallback_reason: str = ""


@dataclass(frozen=True)
class SpecialtyRouteResult:
    """One specialist delegation decision plus its complexity label."""

    specialty: str
    complexity: str
    confidence: float
    latency_ms: float
    backend: str
    model: str
    scores: dict[str, float]
    fallback_reason: str = ""


class RouterUnavailableError(RuntimeError):
    """A router backend cannot be constructed (missing deps, unknown backend,
    or an unloadable model)."""


class SemanticRouter(ABC):
    """Adapter interface every CPU semantic-routing backend implements.

    A backend must expose ``backend`` and ``model`` and answer the two routing
    questions below. Scoring details (embeddings, similarity, calibration) are
    entirely the backend's own; core routing logic depends only on this shape.
    """

    backend: str
    model: str

    @abstractmethod
    def route_chat(self, prompt: str) -> SemanticRouteResult:
        """Classify ``prompt`` into ``ask``/``task``/``auto``/``plan``/``how``."""

    @abstractmethod
    def route_specialty(self, prompt: str) -> SpecialtyRouteResult:
        """Classify ``prompt`` into a specialty tag and a complexity label."""


# --------------------------------------------------------------------------- #
# Prototype phrases (English + Spanish) used to build normalized centroids.
# --------------------------------------------------------------------------- #

_CHAT_PROTOTYPES: dict[str, tuple[str, ...]] = {
    "ask": (
        "answer this question",
        "what does this mean",
        "explain this concept",
        "why does this happen",
        "tell me about this",
        "can you clarify this",
        "responde esta pregunta",
        "qué significa esto",
        "explica este concepto",
        "por qué sucede esto",
        "cuéntame sobre esto",
        "puedes aclarar esto",
        # BUG-001: "Explain how the X system works" / "Explica cómo funciona
        # el sistema de X" are explanation asks about EXISTING code, not
        # multi-step builds. Without these the shared word "system" pulled
        # them toward the auto prototype "build the whole system from
        # scratch" (observed live: auto 0.33 over ask 0.05).
        "explain how the system works",
        "explain how this works",
        "how does this work",
        "how does the system work",
        "explain how the algorithm works",
        "describe how this works",
        "explain what this does",
        "explica cómo funciona el sistema",
        "explica cómo funciona",
        "cómo funciona esto",
        "cómo funciona el sistema",
        "describe cómo funciona",
        "explica qué hace esto",
        # Brief summaries and complexity questions are read-only asks too.
        "give me a one-line summary",
        "summarize this briefly",
        "analyze the complexity of this code",
        "what is the time complexity of this",
        "dame un resumen de una línea",
        "resume esto brevemente",
        "analiza la complejidad de este código",
        "cuál es la complejidad de este código",
    ),
    "task": (
        "implement this feature",
        "fix this bug",
        "add a test for this",
        "write the code now",
        "refactor this function",
        "update the documentation",
        "implementa esta función",
        "arregla este error",
        "agrega una prueba",
        "escribe el código ahora",
        "refactoriza esta función",
        "actualiza la documentación",
        # RTR-01: concrete feature/level/component additions are edit
        # requests, not planning or open-ended "auto" asks. These bilingual
        # prototypes keep a new floor, enemy, level or component above the
        # 0.65 routing threshold instead of falling back to the heuristic.
        "add a third floor with dart traps and pressure plates",
        "add a new enemy type and weapon pickup",
        "add a new level with moving platforms",
        "add a new component to the existing feature",
        "agrega un tercer piso con trampas de dardos y placas de presión",
        "agrega un nuevo tipo de enemigo y objeto",
        "agrega un nuevo nivel con plataformas móviles",
        "agrega un nuevo componente a la función existente",
        # BUG-001: single-feature HUD/key/button edits ("Add a mute toggle
        # key to the HUD" / "Agrega una tecla de silencio en el HUD") are
        # one-shot task edits. The generic task prototypes shared no
        # vocabulary with them, so they scored ~0.27-0.45 and fell back.
        "add a toggle key to the HUD",
        "add a mute button",
        "add a mute toggle key",
        "add a key binding for muting",
        "add a pause button to the menu",
        "add a new keyboard shortcut",
        "agrega una tecla al HUD",
        "agrega una tecla de silencio",
        "agrega un botón de silencio",
        "agrega una tecla de atajo",
        "agrega un botón de pausa al menú",
        "agrega un atajo de teclado",
        # Bug-report phrasings ("The API returns a 500 error on empty input")
        # are fix requests even without an imperative verb.
        "the API returns an error on empty input",
        "fix the crash on empty input",
        "the button is broken on mobile",
        "el botón no funciona en el móvil",
        "arregla el error que devuelve la API",
        # Single-feature data edits: migrating ONE dataset or building ONE
        # pipeline is a task, unlike migrating the entire project (auto).
        "migrate the data to a new database",
        "migrate the data from one database to another",
        "build an ETL pipeline for the data files",
        "migra los datos a una nueva base de datos",
        "migra los datos de una base de datos a otra",
        "construye un pipeline ETL para los archivos de datos",
        # BUG-001: Spanish UI/CSS polish prompts ("Mejora el estilo CSS y la
        # animación del sonar en el canvas") are clear one-shot edits. Without
        # these prototypes the shared "CSS"/"canvas" words pulled them toward
        # the read-only ask class and they fell back below threshold.
        "improve the CSS style and canvas animation",
        "adjust the CSS design of the interface",
        "optimize the animation on the canvas",
        "restyle the CSS and the animation in the canvas",
        "mejora el estilo CSS y la animación del canvas",
        "mejora el estilo CSS y la animación del sonar en el canvas",
        "ajusta el diseño CSS de la interfaz",
        "optimiza la animación en el canvas",
        "rediseña el estilo CSS de la interfaz",
    ),
    "auto": (
        "you decide what to do",
        "do whatever is best",
        "take the next step",
        "figure out the best action",
        "just handle it for me",
        # Multi-step / architecture phrasing (the corpus's "auto" semantics).
        "refactor across the backend and frontend",
        "build the whole system from scratch",
        "migrate the entire project",
        "implement a plugin architecture",
        "set up an end-to-end pipeline",
        "redesign the schema and update every service",
        "overhaul the frontend and backend",
        # A complete multi-component build from scratch (API + database +
        # auth + tests) is auto, unlike a single data migration/ETL task.
        "build a complete API with database, auth and tests",
        "build a complete app with database and tests from scratch",
        "construye una API completa con base de datos y pruebas",
        "construye una aplicación completa con base de datos y pruebas desde cero",
        "tú decides qué hacer",
        "haz lo que sea mejor",
        "da el siguiente paso",
        "determina la mejor acción",
        "solo encárgate tú",
        "refactoriza en el backend y el frontend",
        "construye el sistema completo desde cero",
        "migra todo el proyecto",
        "implementa una arquitectura de plugins",
        "rediseña el esquema y actualiza cada servicio",
        "renueva el frontend y el backend",
    ),
    "plan": (
        "plan how to do this",
        "design a solution",
        "outline the steps",
        "create a roadmap",
        "break this into tasks",
        "draft a proposal",
        "planea cómo hacerlo",
        "diseña una solución",
        "describe los pasos",
        "crea un plan de trabajo",
        "divide esto en tareas",
        "elabora una propuesta",
        # WP-9007 rebalance: planning phrasings beyond the bare imperative,
        # bilingual, so plan/how are not dwarfed by the task vocabulary.
        "outline a plan before coding",
        "propose an approach before implementing",
        "what steps should we take",
        "draft a design document",
        "plan the migration before starting",
        "esboza un plan antes de programar",
        "propón un enfoque antes de implementar",
        "qué pasos deberíamos seguir",
    ),
    "how": (
        "how do I do this",
        "step by step tutorial",
        "show me how to do it",
        "walk me through it",
        "guide me through this",
        "give me instructions",
        "cómo hago esto",
        "tutorial paso a paso",
        "muéstrame cómo hacerlo",
        "guíame por esto",
        "instrúyeme sobre esto",
        "dame instrucciones",
        "guide me through setting it up",
        "guide me through the configuration",
        "guíame para configurarlo",
        "guíame para configurar la base de datos",
        # WP-9007 rebalance: setup/installation walkthroughs, bilingual.
        "how do I set this up",
        "show me the steps to configure it",
        "walk me through the installation",
        "cómo configuro esto",
        "muéstrame los pasos para instalarlo",
        "enséñame a usarlo",
    ),
}

_SPECIALTY_PROTOTYPES: dict[str, tuple[str, ...]] = {
    "coding": (
        "write some code",
        "fix the bug in the code",
        "refactor this module",
        "implement the class",
        "debug this function",
        "review the code",
        "escribe código",
        "arregla el error del código",
        "refactoriza el módulo",
        "implementa la clase",
        "depura esta función",
        "revisa el código",
    ),
    "frontend_ui": (
        "build the user interface",
        "style this component",
        "write the CSS layout",
        "create the HTML page",
        "build a React component",
        "make it responsive",
        "construye la interfaz de usuario",
        "estilos de este componente",
        "escribe el diseño CSS",
        "crea la página HTML",
        "componente de React",
        "hazlo responsive",
    ),
    "3d_graphics_svg": (
        "draw an SVG graphic",
        "build a 3D model",
        "render a vector graphic",
        "animate this shape",
        "draw the path and shape",
        "create a 3D scene",
        "dibuja un gráfico SVG",
        "construye un modelo 3D",
        "renderiza un gráfico vectorial",
        "anima esta figura",
        "dibuja la ruta y la forma",
        "crea una escena 3D",
    ),
    "math_algorithms": (
        "solve this equation",
        "analyze the algorithm complexity",
        "what is the big O",
        "sort this list",
        "compute this formula",
        "solve the math problem",
        "resuelve esta ecuación",
        "analiza la complejidad del algoritmo",
        "cuál es el orden de complejidad",
        "ordena esta lista",
        "calcula esta fórmula",
        "resuelve el problema de matemáticas",
    ),
    "testing_qa": (
        "write a unit test",
        "add test coverage",
        "verify this behavior",
        "run the quality checks",
        "write a pytest case",
        "escribe una prueba unitaria",
        "agrega cobertura de pruebas",
        "verifica este comportamiento",
        "ejecuta los controles de calidad",
        "escribe un caso de pytest",
    ),
    "sql_data": (
        "write a SQL query",
        "design the database schema",
        "join these tables",
        "migrate the data",
        "query the database",
        "build a data pipeline",
        "escribe una consulta SQL",
        "diseña el esquema de la base de datos",
        "une estas tablas",
        "migra los datos",
        "consulta la base de datos",
        "construye un pipeline de datos",
    ),
    "translation_i18n": (
        "translate this text",
        "localize the strings",
        "Spanish translation",
        "internationalize the app",
        "edit the language file",
        "traduce este texto",
        "localiza los textos",
        "traducción al español",
        "internacionaliza la aplicación",
        "edita el archivo de idioma",
    ),
    "quick_qa": (
        "quick question",
        "short answer please",
        "one line response",
        "yes or no answer",
        "explain briefly",
        "pregunta rápida",
        "respuesta corta por favor",
        "respuesta de una línea",
        "respuesta de sí o no",
        "explica brevemente",
    ),
}

_COMPLEXITY_PROTOTYPES: dict[str, tuple[str, ...]] = {
    "simple": (
        "small change",
        "one file edit",
        "simple fix",
        "single function",
        "quick tweak",
        "minor update",
        "cambio pequeño",
        "edición de un solo archivo",
        "arreglo simple",
        "una sola función",
        "ajuste rápido",
        "actualización menor",
    ),
    "multi_file": (
        "refactor across multiple files",
        "change many modules",
        "full project change",
        "touch several files",
        "large refactor",
        "system wide update",
        "refactoriza varios archivos",
        "cambia muchos módulos",
        "cambio en todo el proyecto",
        "modifica varios archivos",
        "refactorización grande",
        "actualización de todo el sistema",
    ),
}


def _normalize(vector: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vector))
    if norm == 0.0:
        return list(vector)
    return [x / norm for x in vector]


def _dot(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


# BUG-001 calibration, measured against the 260-prompt EN/ES corpus with the
# real ``minishlab/potion-multilingual-128M`` model.
#
# ``potion-multilingual-128M`` raw cosines on clear real prompts sit around
# 0.27-0.45 (nonsense/empty prompts around 0.0-0.2), so a raw cosine can never
# be compared against the 0.65 routing threshold directly. The confidence is
# therefore a temperature-scaled softmax over per-class TOP-K MEAN cosine
# similarities (the mean of a class's k best-matching prototypes, which is
# robust to one stray prototype and rewards a class that matches the prompt
# from several angles), multiplied by a linear raw-cosine floor gate:
#
# * ``_TOP_K`` prototypes per class feed the mean;
# * ``_SOFTMAX_TEMPERATURE`` sharpens the class separation (at the old 0.5 a
#   5-class softmax caps near 0.396 even on verbatim phrases, so the semantic
#   backend never cleared 0.65 and the heuristic always won);
# * the gate ramps 0 -> 1 between ``_RAW_COSINE_FLOOR`` and
#   ``_RAW_COSINE_CLEAR``: a winning class whose best-k mean cosine is at or
#   below the floor carries NO evidence (nonsense, empty or off-topic prompts
#   stay near 0.0, safely below 0.65), while a clear EN/ES match at or above
#   the clear point keeps its full softmax confidence (~0.8-1.0).
_TOP_K = 3
_SOFTMAX_TEMPERATURE = 0.075
_RAW_COSINE_FLOOR = 0.22
_RAW_COSINE_CLEAR = 0.34


def _top_k_mean(sims: list[float], k: int = _TOP_K) -> float:
    """Mean of the ``k`` largest similarities (all of them when fewer)."""
    top = sorted(sims, reverse=True)[:max(1, k)]
    return sum(top) / len(top) if top else 0.0


def _raw_floor_gate(raw: float) -> float:
    """Linear 0..1 evidence gate on the winning class's raw top-k mean cosine.

    At/below :data:`_RAW_COSINE_FLOOR` the match carries no evidence (0.0);
    at/above :data:`_RAW_COSINE_CLEAR` it is a clear match (1.0); in between it
    ramps linearly, so borderline prompts keep a proportionally lower
    confidence and fall back to the heuristic below the 0.65 threshold."""
    if raw <= _RAW_COSINE_FLOOR:
        return 0.0
    if raw >= _RAW_COSINE_CLEAR:
        return 1.0
    return (raw - _RAW_COSINE_FLOOR) / (_RAW_COSINE_CLEAR - _RAW_COSINE_FLOOR)


def _softmax(sims: dict[str, float],
             temperature: float = _SOFTMAX_TEMPERATURE) -> dict[str, float]:
    """Temperature-scaled softmax over ``label -> score`` into ``[0, 1]``."""
    labels = list(sims)
    values = [sims[label] for label in labels]
    peak = max(values)
    exps = [math.exp((v - peak) / temperature) for v in values]
    total = sum(exps)
    return {label: exps[i] / total for i, label in enumerate(labels)}


class Model2VecSemanticRouter(SemanticRouter):
    """CPU-only static-embedding router backed by ``model2vec``.

    The ``model2vec.StaticModel`` is loaded lazily on the first routed turn and
    its normalized prototype vectors are precomputed once and cached in
    memory. All scoring is pure-Python (per-class top-k mean cosine similarity
    + temperature softmax + raw-cosine floor gate) over the model's float
    vectors, so this class can be unit-tested with a mock model that returns
    plain lists and no ``numpy`` in the interpreter.
    """

    def __init__(self, model_name: str = DEFAULT_ROUTER_MODEL, *,
                 local_files_only: bool = True):
        self.model_name = model_name
        self.backend = "model2vec"
        self.model = model_name
        self.local_files_only = bool(local_files_only)
        self._model = None
        self._prototype_vectors: dict[str, dict[str, list[list[float]]]] = {}
        self._load_error: str | None = None
        # ARCH-15: serialize lazy loading so two concurrent first turns never
        # race the model load, and classify failures for retry-on-env-change.
        self._load_lock = threading.Lock()
        self._deps_missing = False
        self._offline_miss = False

    # -- loading ------------------------------------------------------------ #

    def _encode(self, model, texts: list[str]) -> list[list[float]]:
        encoded = model.encode(texts)
        return [[float(value) for value in row] for row in encoded]

    def _build_prototype_vectors(
            self, model) -> dict[str, dict[str, list[list[float]]]]:
        """Normalized per-prototype vectors, kept per class (BUG-001).

        Scoring uses the mean of each class's top-k prototype cosines rather
        than one averaged centroid: a centroid smears distinctive phrasings
        into the class mean, while the top-k mean rewards the prototypes that
        actually match the prompt."""
        all_vectors: dict[str, dict[str, list[list[float]]]] = {}
        for domain, prototypes in (
            ("chat", _CHAT_PROTOTYPES),
            ("specialty", _SPECIALTY_PROTOTYPES),
            ("complexity", _COMPLEXITY_PROTOTYPES),
        ):
            labels = list(prototypes)
            phrases = [phrase for label in labels for phrase in prototypes[label]]
            vectors = self._encode(model, phrases)
            domain_vectors: dict[str, list[list[float]]] = {}
            offset = 0
            for label in labels:
                count = len(prototypes[label])
                domain_vectors[label] = [
                    _normalize(v) for v in vectors[offset:offset + count]]
                offset += count
            all_vectors[domain] = domain_vectors
        return all_vectors

    def _cached_snapshot_dir(self, name: str) -> str:
        """Best-effort direct read of the HF cache snapshot directory.

        ``snapshot_download(local_files_only=True)`` raises on an *incomplete*
        snapshot (e.g. missing eval artifacts) even when every file needed to
        load the model is present. Scan the cache directly and accept a
        snapshot whose core model files exist, so an offline router still
        works from a partially cached repo -- with zero network access.
        """
        try:
            from huggingface_hub.constants import HF_HUB_CACHE  # noqa: PLC0415
        except Exception:  # noqa: BLE001 - hub absent: no cache to scan
            return ""
        repo_dir = os.path.join(HF_HUB_CACHE,
                                "models--" + str(name).replace("/", "--"))
        snapshots = os.path.join(repo_dir, "snapshots")
        if not os.path.isdir(snapshots):
            return ""
        preferred = ""
        try:
            with open(os.path.join(repo_dir, "refs", "main"),
                      encoding="utf-8") as fh:
                preferred = fh.read().strip()
        except OSError:
            preferred = ""
        try:
            candidates = sorted(os.listdir(snapshots))
        except OSError:
            return ""
        if preferred and preferred in candidates:
            candidates = [preferred] + [c for c in candidates
                                        if c != preferred]
        for rev in candidates:
            snap = os.path.join(snapshots, rev)
            if not os.path.isdir(snap):
                continue
            has_config = os.path.isfile(os.path.join(snap, "config.json"))
            has_weights = any(
                os.path.isfile(os.path.join(snap, fname))
                for fname in ("model.safetensors", "pytorch_model.bin"))
            if has_config and has_weights:
                return snap
        return ""

    def _resolve_model_path(self) -> str:
        """Resolve the model id to a loadable LOCAL source for
        ``from_pretrained``, or "" when offline resolution fails.

        Real ``model2vec`` (0.3.x-0.12.x) accepts a local directory or a Hub id
        but has no ``local_files_only`` parameter, so offline/local-cache support
        is handled here rather than forwarded. A model id that already names an
        existing directory is used as-is. Otherwise, when ``local_files_only`` is
        set, the Hub snapshot is resolved from the local Hugging Face cache only
        (``snapshot_download(..., local_files_only=True)``, then a direct scan
        of the cached snapshot for the core model files). When nothing loadable
        exists locally, "" is returned and the loader fails with an offline
        reason: ``from_pretrained`` is NEVER handed the bare Hub id in offline
        mode, so no unconsented download can happen (ARCH-15). With
        ``local_files_only=False`` the original id is returned and any download
        or failure degrades gracefully through the loader's try/except.
        """
        name = self.model_name
        if name and os.path.isdir(os.path.expanduser(name)):
            return name
        if self.local_files_only:
            try:
                from huggingface_hub import snapshot_download  # noqa: PLC0415

                local = snapshot_download(name, local_files_only=True)
                if local and os.path.isdir(local):
                    return str(local)
            except Exception:  # noqa: BLE001 - not cached / incomplete / no hub
                pass
            snap = self._cached_snapshot_dir(name)
            if snap:
                return snap
            return ""
        return name

    def reset(self) -> None:
        """Drop the loaded model and any sticky load error so the next routed
        turn retries loading (after installing deps, caching weights, or an
        explicit reset)."""
        with self._load_lock:
            self._model = None
            self._prototype_vectors = {}
            self._load_error = None
            self._deps_missing = False
            self._offline_miss = False

    def _ensure_loaded(self) -> bool:
        if self._model is not None:
            return True
        with self._load_lock:
            # Double-check under the lock: a concurrent first turn may have
            # finished loading while we waited (ARCH-15 lock-free load race).
            if self._model is not None:
                return True
            if self._load_error is not None:
                # Retry when the environment changed: deps were installed, or
                # the offline cache may have been populated since the miss.
                # Other failures (broken weights) stay sticky until reset().
                retryable = ((self._deps_missing and router_available())
                             or self._offline_miss)
                if not retryable:
                    return False
                self._load_error = None
                self._deps_missing = False
                self._offline_miss = False
            if not router_available():
                self._deps_missing = True
                self._load_error = ("model2vec and/or numpy are not installed; "
                                    "install with: pip install 'pedacito[router]'")
                return False
            try:
                from model2vec import StaticModel  # noqa: PLC0415 - lazy import

                path = self._resolve_model_path()
                if not path:
                    self._offline_miss = True
                    self._load_error = (
                        f"offline: {self.model_name} is not in the local "
                        "Hugging Face cache and local_files_only=True forbids "
                        "downloading it; pre-cache the model or pass "
                        "local_files_only=False to consent to a download")
                    return False
                # Never forward ``local_files_only`` to a model2vec that does
                # not accept it (0.3.x-0.12.x raise TypeError). Offline
                # resolution is handled by :meth:`_resolve_model_path`.
                kwargs: dict[str, object] = {}
                if "local_files_only" in inspect.signature(
                        StaticModel.from_pretrained).parameters:
                    kwargs["local_files_only"] = self.local_files_only
                model = StaticModel.from_pretrained(path, **kwargs)
                vectors = self._build_prototype_vectors(model)
                # Publish only when BOTH are ready, vectors first: a
                # concurrent reader must never see a loaded model with empty
                # prototype vectors (the ARCH-15 ``KeyError: 'chat'`` race).
                self._prototype_vectors = vectors
                self._model = model
                return True
            except Exception as exc:  # noqa: BLE001 - graceful fallback
                self._load_error = f"{type(exc).__name__}: {exc}"
                self._model = None
                return False

    # -- scoring ------------------------------------------------------------ #

    def _score(self, domain: str, vector: list[float]) -> tuple[str, float, dict[str, float]]:
        """ ``(best_label, confidence, probs)`` for one domain (BUG-001).

        ``probs`` is the temperature-scaled softmax over the per-class top-k
        mean cosines (a distribution summing to 1, reported as ``scores``).
        ``confidence`` is the winning class's probability multiplied by the
        raw-cosine floor gate, so nonsense/empty prompts stay near 0.0 while
        clear EN/ES matches keep their full softmax confidence."""
        means = {
            label: _top_k_mean([_dot(vector, pv) for pv in prototypes])
            for label, prototypes in self._prototype_vectors[domain].items()
        }
        probs = _softmax(means)
        best = max(means, key=means.get)
        confidence = probs[best] * _raw_floor_gate(means[best])
        return best, confidence, probs

    # -- public routing ----------------------------------------------------- #

    def route_chat(self, prompt: str) -> SemanticRouteResult:
        if not self._ensure_loaded():
            return SemanticRouteResult(
                "auto", 0.0, 0.0, self.backend, self.model, {},
                self._load_error or "router unavailable")
        started = time.perf_counter()
        vector = _normalize(self._encode(self._model, [prompt])[0])
        route, confidence, scores = self._score("chat", vector)
        latency_ms = (time.perf_counter() - started) * 1000.0
        return SemanticRouteResult(route, confidence, latency_ms, self.backend,
                                   self.model, scores)

    def route_specialty(self, prompt: str) -> SpecialtyRouteResult:
        if not self._ensure_loaded():
            return SpecialtyRouteResult(
                "", "", 0.0, 0.0, self.backend, self.model, {},
                self._load_error or "router unavailable")
        started = time.perf_counter()
        vector = _normalize(self._encode(self._model, [prompt])[0])
        specialty, confidence, scores = self._score("specialty", vector)
        complexity, _, _ = self._score("complexity", vector)
        latency_ms = (time.perf_counter() - started) * 1000.0
        return SpecialtyRouteResult(specialty, complexity, confidence,
                                    latency_ms, self.backend, self.model, scores)


_RouterFactory = Callable[..., SemanticRouter]

_router_backends: dict[str, _RouterFactory] = {"model2vec": Model2VecSemanticRouter}
# ARCH-15: the cache is touched from concurrent routing threads; the lock
# guards lookup/insert, and the key includes ``local_files_only`` so an
# offline router is never served to a caller that consented to downloads
# (or vice versa).
_router_cache: dict[tuple, SemanticRouter] = {}
_router_cache_lock = threading.Lock()


def router_available() -> bool:
    """True when ``model2vec`` and ``numpy`` are importable (never imports them)."""
    return (
        importlib.util.find_spec("model2vec") is not None
        and importlib.util.find_spec("numpy") is not None
    )


def register_router_backend(name: str, factory: _RouterFactory) -> None:
    """Register a backend factory (e.g. an ONNX INT8 build) under ``name``."""
    _router_backends[name] = factory


def reset_router_cache() -> None:
    """Clear the process-level router cache (for tests and long-lived hosts)."""
    with _router_cache_lock:
        _router_cache.clear()


def get_semantic_router(
    model_name: str = DEFAULT_ROUTER_MODEL,
    backend: str = "model2vec",
    **kwargs,
) -> SemanticRouter:
    """Return a cached :class:`SemanticRouter`, keyed by
    ``(backend, model_name, local_files_only, other kwargs)``.

    Raises :class:`RouterUnavailableError` for an unknown backend; a backend's
    own constructor may raise the same error when its model cannot be built.
    Thread-safe: concurrent first calls may both construct a router, but only
    one instance per key is ever cached and returned.
    """
    local_only = bool(kwargs.get("local_files_only", True))
    extra = tuple(sorted((str(k), str(v)) for k, v in kwargs.items()
                         if k != "local_files_only"))
    key = (backend, model_name, local_only, extra)
    with _router_cache_lock:
        cached = _router_cache.get(key)
    if cached is not None:
        return cached
    factory = _router_backends.get(backend)
    if factory is None:
        raise RouterUnavailableError(f"unknown router backend {backend!r}")
    router = factory(model_name=model_name, **kwargs)
    with _router_cache_lock:
        existing = _router_cache.get(key)
        if existing is not None:
            return existing
        _router_cache[key] = router
    return router


__all__ = [
    "DEFAULT_ROUTER_MODEL",
    "SUPPORTED_ROUTER_MODELS",
    "ROUTER_MODEL_ALIASES",
    "SemanticRouteResult",
    "SpecialtyRouteResult",
    "SemanticRouter",
    "RouterUnavailableError",
    "Model2VecSemanticRouter",
    "router_available",
    "register_router_backend",
    "reset_router_cache",
    "get_semantic_router",
]
