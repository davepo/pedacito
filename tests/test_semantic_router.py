"""WP-8301: optional CPU semantic router backend and the ``pedacito[router]`` extra.

Covers ``pedacito.semantic_router`` (strict lazy-loading, the ``SemanticRouter``
adapter ABC, ``Model2VecSemanticRouter`` against a deterministic mock model,
graceful degradation, process-level caching and backend substitutability) and
the ``router`` extra / offline cache helper in ``pedacito.deps``. Everything is
offline: the model is mocked and no real model2vec/numpy download or subprocess
ever runs.
"""

from __future__ import annotations

import hashlib
import math
import random
import subprocess
import sys
import tomllib
import types
from collections import Counter
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import deps, semantic_router, setup_wizard  # noqa: E402
from pedacito.semantic_router import (  # noqa: E402
    Model2VecSemanticRouter,
    RouterUnavailableError,
    SemanticRouteResult,
    SemanticRouter,
    SpecialtyRouteResult,
    get_semantic_router,
    register_router_backend,
    reset_router_cache,
    router_available,
)

ROOT = Path(__file__).resolve().parents[1]

# --------------------------------------------------------------------------- #
# Deterministic mock model2vec (pure Python, no numpy).
#
# A per-token pseudo-random vector weighted by inverse document frequency over
# the production prototype phrases, so content words dominate and common
# function words ("this", "write", "a") do not smear the classification.
# --------------------------------------------------------------------------- #

_EMBED_DIM = 384


def _token_vector(token: str) -> list[float]:
    digest = hashlib.sha256(token.encode("utf-8")).digest()
    rng = random.Random(int.from_bytes(digest[:8], "big"))
    return [rng.uniform(-1.0, 1.0) for _ in range(_EMBED_DIM)]


def _all_prototype_phrases():
    for domain in (
        semantic_router._CHAT_PROTOTYPES,
        semantic_router._SPECIALTY_PROTOTYPES,
        semantic_router._COMPLEXITY_PROTOTYPES,
    ):
        for phrases in domain.values():
            yield from phrases


_PHRASES = list(_all_prototype_phrases())
_DOC_FREQ = Counter()
for _phrase in _PHRASES:
    _DOC_FREQ.update(set(_phrase.lower().split()))
_N_DOCS = len(_PHRASES)


def _idf(token: str) -> float:
    return math.log((_N_DOCS + 1) / (_DOC_FREQ.get(token, 0) + 1)) + 1.0


def _embed_text(text: str) -> list[float]:
    vec = [0.0] * _EMBED_DIM
    for token in text.lower().split():
        weight = _idf(token)
        for i, value in enumerate(_token_vector(token)):
            vec[i] += weight * value
    # The real model2vec `StaticModel` returns L2-normalized embeddings, so a
    # long phrase is not automatically "louder" than a short one. Normalizing
    # here keeps the mock's phrase geometry faithful (and its centroids stable
    # as the prototype corpus grows).
    norm = math.sqrt(sum(value * value for value in vec))
    return [value / norm for value in vec] if norm else vec


class _FakeStaticModel:
    def __init__(self, model_id: str):
        self.model_id = model_id

    @classmethod
    def from_pretrained(cls, path, token=None, normalize=None,
                        force_download=False):
        # Mirror the real model2vec signature (0.3.x-0.12.x): no
        # `local_files_only`, no `**kwargs`, so an unexpected kwarg raises
        # TypeError exactly like the real package.
        return cls(path)

    def encode(self, texts):
        return [_embed_text(str(t)) for t in texts]


def _install_fake_model2vec(monkeypatch):
    module = types.ModuleType("model2vec")
    module.StaticModel = _FakeStaticModel
    monkeypatch.setitem(sys.modules, "model2vec", module)
    monkeypatch.setattr(semantic_router, "router_available", lambda: True)
    monkeypatch.setattr(Model2VecSemanticRouter, "_resolve_model_path",
                        lambda self: self.model_name)


def _router():
    return Model2VecSemanticRouter()


# --------------------------------------------------------------------------- #
# Strict lazy-loading.
# --------------------------------------------------------------------------- #


def test_cold_import_never_pulls_model2vec_or_numpy():
    code = (
        "import sys\n"
        "import pedacito\n"
        "import pedacito.semantic_router\n"
        "import pedacito.intent_router\n"
        "import pedacito.llm.routing\n"
        "import pedacito.cost_router\n"
        "import pedacito.roles\n"
        "import pedacito.hybrid_routing\n"
        "import pedacito.routing_benchmark\n"
        "import pedacito.verify\n"
        "assert 'model2vec' not in sys.modules, 'model2vec leaked into sys.modules'\n"
        "assert 'numpy' not in sys.modules, 'numpy leaked into sys.modules'\n"
    )
    subprocess.run([sys.executable, "-c", code], cwd=str(ROOT), check=True)


def test_router_available_never_imports_packages():
    # Run in a fresh interpreter so earlier tests in the same xdist worker
    # cannot pollute sys.modules; the assertion itself stays strict.
    code = (
        "import sys\n"
        "import pedacito.semantic_router as semantic_router\n"
        "assert 'model2vec' not in sys.modules, 'model2vec already imported'\n"
        "assert 'numpy' not in sys.modules, 'numpy already imported'\n"
        "result = semantic_router.router_available()\n"
        "assert isinstance(result, bool), f'expected bool, got {type(result)!r}'\n"
        "assert 'model2vec' not in sys.modules, 'model2vec leaked into sys.modules'\n"
        "assert 'numpy' not in sys.modules, 'numpy leaked into sys.modules'\n"
    )
    subprocess.run([sys.executable, "-c", code], cwd=str(ROOT), check=True)


def test_router_available_tracks_find_spec(monkeypatch):
    monkeypatch.setattr(
        semantic_router.importlib.util, "find_spec",
        lambda name: object() if name in ("model2vec", "numpy") else None)
    assert router_available() is True
    monkeypatch.setattr(
        semantic_router.importlib.util, "find_spec",
        lambda name: {"model2vec": None}.get(name))
    assert router_available() is False


# --------------------------------------------------------------------------- #
# Dataclass + interface contracts.
# --------------------------------------------------------------------------- #


def test_semantic_route_result_dataclass_contract():
    fields = list(SemanticRouteResult.__dataclass_fields__)
    assert fields == ["route", "confidence", "latency_ms", "backend", "model",
                      "scores", "fallback_reason"]
    result = SemanticRouteResult("ask", 0.9, 1.5, "model2vec", "m", {"ask": 0.9})
    assert result.fallback_reason == ""
    with pytest.raises(Exception):
        result.route = "task"  # frozen


def test_specialty_route_result_dataclass_contract():
    fields = list(SpecialtyRouteResult.__dataclass_fields__)
    assert fields == ["specialty", "complexity", "confidence", "latency_ms",
                      "backend", "model", "scores", "fallback_reason"]
    result = SpecialtyRouteResult("coding", "multi_file", 0.8, 2.0,
                                  "model2vec", "m", {"coding": 0.8})
    assert result.fallback_reason == ""
    with pytest.raises(Exception):
        result.specialty = "sql_data"  # frozen


def test_model2vec_router_is_a_semantic_router():
    assert issubclass(Model2VecSemanticRouter, SemanticRouter)


def test_supported_models_constant():
    assert "minishlab/potion-multilingual-128M" in semantic_router.SUPPORTED_ROUTER_MODELS
    assert "minishlab/potion-base-8M" in semantic_router.SUPPORTED_ROUTER_MODELS
    assert "minishlab/blink-8M" in semantic_router.SUPPORTED_ROUTER_MODELS
    assert semantic_router.DEFAULT_ROUTER_MODEL == "minishlab/potion-multilingual-128M"
    assert semantic_router.ROUTER_MODEL_ALIASES["blink-8M"] == "minishlab/blink-8M"


# --------------------------------------------------------------------------- #
# Chat-type routing (EN + ES) with a deterministic mock model.
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "prompt,expected",
    [
        ("what does this mean", "ask"),
        ("qué significa esto", "ask"),
        ("implement this feature", "task"),
        ("implementa esta función", "task"),
        ("you decide what to do", "auto"),
        ("design a solution", "plan"),
        ("step by step tutorial", "how"),
    ],
)
def test_route_chat_classifies_en_and_es(monkeypatch, prompt, expected):
    _install_fake_model2vec(monkeypatch)
    result = _router().route_chat(prompt)
    assert result.route == expected
    assert 0.0 <= result.confidence <= 1.0
    assert result.latency_ms >= 0.0
    assert result.backend == "model2vec"
    assert result.fallback_reason == ""
    assert set(result.scores) == {"ask", "task", "auto", "plan", "how"}
    assert sum(result.scores.values()) == pytest.approx(1.0, abs=1e-6)


# RTR-01: concrete feature/level/component additions ("add a third floor with
# dart traps") are edit requests. Without dedicated bilingual prototypes the
# real model2vec routed them to `plan`/`auto` at ~0.43-0.47, below the 0.65
# threshold, and the heuristic fallback then chose `plan`.
@pytest.mark.parametrize(
    "prompt",
    [
        "Add a third floor with dart traps and two pressure plates",
        "Agrega un tercer piso con trampas de dardos y dos placas de presión",
        "Add a new enemy type and weapon pickup",
        "Agrega un nuevo tipo de enemigo y objeto",
        "Implement a new level with moving platforms",
        "Implementa un nuevo nivel con plataformas móviles",
    ],
)
def test_route_chat_concrete_feature_additions_are_tasks(monkeypatch, prompt):
    _install_fake_model2vec(monkeypatch)
    result = _router().route_chat(prompt)
    assert result.route == "task"
    assert result.fallback_reason == ""


def test_task_prototypes_cover_concrete_feature_additions():
    """Guard the RTR-01 prototypes (bilingual) against accidental removal."""
    task = " | ".join(semantic_router._CHAT_PROTOTYPES["task"])
    for phrase in ("third floor", "tercer piso", "dart traps", "trampas de dardos",
                   "new enemy", "nuevo tipo de enemigo", "moving platforms",
                   "plataformas móviles", "new component", "nuevo componente"):
        assert phrase in task


# --------------------------------------------------------------------------- #
# Specialty + complexity routing.
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "prompt,expected",
    [
        ("debug this function", "coding"),
        ("build a React component", "frontend_ui"),
        ("draw an SVG graphic", "3d_graphics_svg"),
        ("solve this equation", "math_algorithms"),
        ("write a unit test", "testing_qa"),
        ("write a SQL query", "sql_data"),
        ("translate this text", "translation_i18n"),
        ("yes or no answer", "quick_qa"),
        ("traduce este texto", "translation_i18n"),
    ],
)
def test_route_specialty_classifies(monkeypatch, prompt, expected):
    _install_fake_model2vec(monkeypatch)
    result = _router().route_specialty(prompt)
    assert result.specialty == expected
    assert result.complexity in ("simple", "multi_file")
    assert 0.0 <= result.confidence <= 1.0
    assert result.latency_ms >= 0.0
    assert result.fallback_reason == ""
    assert set(result.scores) == {
        "coding", "frontend_ui", "3d_graphics_svg", "math_algorithms",
        "testing_qa", "sql_data", "translation_i18n", "quick_qa",
    }


@pytest.mark.parametrize(
    "prompt,expected",
    [
        ("one file edit", "simple"),
        ("edición de un solo archivo", "simple"),
        ("refactor across multiple files", "multi_file"),
        ("cambia muchos módulos", "multi_file"),
    ],
)
def test_route_specialty_complexity(monkeypatch, prompt, expected):
    _install_fake_model2vec(monkeypatch)
    result = _router().route_specialty(prompt)
    assert result.complexity == expected


# --------------------------------------------------------------------------- #
# from_pretrained signature parity + local/offline cache resolution.
# --------------------------------------------------------------------------- #


def test_fake_static_model_mirrors_real_model2vec_signature():
    """The mock's ``from_pretrained`` mirrors real model2vec and rejects the
    unsupported ``local_files_only`` kwarg exactly like the real package."""
    assert _FakeStaticModel.from_pretrained(
        "minishlab/potion-base-8M").model_id == "minishlab/potion-base-8M"
    with pytest.raises(TypeError):
        _FakeStaticModel.from_pretrained("x", local_files_only=True)


def test_router_never_forwards_local_files_only(monkeypatch):
    """The loader resolves the model id itself and never forwards the
    unsupported ``local_files_only`` kwarg: the real-signature fake raises
    TypeError for it, so a clean classification proves it was not passed."""
    _install_fake_model2vec(monkeypatch)
    result = _router().route_chat("implement this feature")
    assert result.route == "task"
    assert result.fallback_reason == ""


def test_router_loads_from_local_directory(monkeypatch, tmp_path):
    """A model id that is an existing directory is used directly (offline)."""
    _install_fake_model2vec(monkeypatch)
    model_dir = tmp_path / "local-model"
    model_dir.mkdir()
    router = Model2VecSemanticRouter(model_name=str(model_dir))
    result = router.route_chat("implement this feature")
    assert result.route == "task"
    assert router._model.model_id == str(model_dir)


# --------------------------------------------------------------------------- #
# Graceful degradation when model2vec/numpy is missing.
# --------------------------------------------------------------------------- #


def test_router_falls_back_when_deps_missing(monkeypatch):
    monkeypatch.setattr(semantic_router, "router_available", lambda: False)
    router = _router()

    chat = router.route_chat("what does this mean")
    assert chat.route == "auto"
    assert chat.confidence == 0.0
    assert chat.fallback_reason
    assert chat.scores == {}

    specialty = router.route_specialty("write some code")
    assert specialty.specialty == ""
    assert specialty.complexity == ""
    assert specialty.confidence == 0.0
    assert specialty.fallback_reason


def test_router_falls_back_on_model_load_failure(monkeypatch):
    monkeypatch.setattr(semantic_router, "router_available", lambda: True)
    module = types.ModuleType("model2vec")

    class _BrokenStaticModel:
        @classmethod
        def from_pretrained(cls, path, token=None, normalize=None,
                            force_download=False):
            raise RuntimeError("weights not cached")

    module.StaticModel = _BrokenStaticModel
    monkeypatch.setitem(sys.modules, "model2vec", module)

    result = Model2VecSemanticRouter(
        local_files_only=False).route_chat("anything")
    assert result.fallback_reason
    assert result.confidence == 0.0
    assert "RuntimeError" in result.fallback_reason


# --------------------------------------------------------------------------- #
# Process-level caching and backend substitutability.
# --------------------------------------------------------------------------- #


def test_get_semantic_router_caches_and_resets():
    reset_router_cache()
    first = get_semantic_router("minishlab/potion-base-8M")
    second = get_semantic_router("minishlab/potion-base-8M")
    assert first is second
    reset_router_cache()
    third = get_semantic_router("minishlab/potion-base-8M")
    assert third is not first


def test_get_semantic_router_unknown_backend_raises():
    with pytest.raises(RouterUnavailableError):
        get_semantic_router(backend="onnx-int8-unknown")


def test_custom_backend_plugs_in_without_touching_core():
    class _OnnxInt8Router(SemanticRouter):
        backend = "onnx-int8"
        model = "onnx-int8-model"

        def __init__(self, model_name="onnx-int8-model", **kwargs):
            self.model = model_name

        def route_chat(self, prompt):
            return SemanticRouteResult(
                "task", 1.0, 0.5, "onnx-int8", self.model, {"task": 1.0})

        def route_specialty(self, prompt):
            return SpecialtyRouteResult(
                "coding", "simple", 1.0, 0.5, "onnx-int8", self.model,
                {"coding": 1.0})

    register_router_backend("onnx-int8", _OnnxInt8Router)
    reset_router_cache()
    router = get_semantic_router(backend="onnx-int8", model_name="fake-int8")
    assert isinstance(router, _OnnxInt8Router)
    assert router.route_chat("do it").route == "task"
    assert router.route_specialty("do it").specialty == "coding"


# --------------------------------------------------------------------------- #
# deps.py: the ``router`` extra and the offline cache helper.
# --------------------------------------------------------------------------- #


def test_router_extra_is_registered():
    assert "router" in deps.EXTRAS
    assert deps._EXTRA_SPECS["router"] == ("model2vec>=0.3", "numpy>=1.24")
    assert deps._EXTRA_MODULES["router"] == ("model2vec", "numpy")
    assert deps._EXTRA_VERSION_DIST["router"] == "model2vec"


def test_router_extra_in_pyproject():
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    optional = data["project"]["optional-dependencies"]
    assert optional["router"] == ["model2vec>=0.3", "numpy>=1.24"]
    # core dependencies must not pull in model2vec or numpy.
    core = data["project"]["dependencies"]
    assert not any("model2vec" in dep for dep in core)
    assert not any("numpy" in dep for dep in core)


def test_router_extra_status_shape(monkeypatch):
    monkeypatch.setattr(deps.update_mod, "detect_install_method",
                        lambda **kw: "venv")
    status = deps.extra_status("router")
    assert status.name == "router"
    assert status.packages == ("model2vec>=0.3", "numpy>=1.24")
    assert status.install_argv[:3] == (sys.executable, "-m", "pip")
    assert "model2vec>=0.3" in status.install_argv
    assert "numpy>=1.24" in status.install_argv


def test_install_router_dry_run_runs_nothing(monkeypatch):
    def no_proc(*a, **k):
        raise AssertionError("subprocess spawned on a dry run")

    monkeypatch.setattr(deps.update_mod, "run_upgrade", no_proc)
    result = deps.install_extra("router", dry_run=True)
    assert result["ok"] is True and result["dry_run"] is True
    assert result["argv"][-1] == "numpy>=1.24"


def test_cache_router_model_dry_run(monkeypatch):
    def no_proc(*a, **k):
        raise AssertionError("subprocess spawned on a dry run")

    monkeypatch.setattr(deps.update_mod, "run_upgrade", no_proc)
    monkeypatch.setattr(deps, "_router_importable", lambda: True)
    result = deps.cache_router_model(dry_run=True)
    assert result["ok"] is True and result["dry_run"] is True
    assert result["installed"] is True
    assert result["argv"][0] == sys.executable
    assert result["argv"][1] == "-c"
    assert "model2vec" in result["argv"][2]
    assert result["model"] in result["argv"]


def test_cache_router_model_refuses_without_confirmation(monkeypatch):
    monkeypatch.setattr(deps, "_router_importable", lambda: True)
    result = deps.cache_router_model()
    assert result["ok"] is False and result["refused"] is True


def test_cache_router_model_missing_deps_reports(monkeypatch):
    monkeypatch.setattr(deps, "_router_importable", lambda: False)
    result = deps.cache_router_model(dry_run=True)
    assert result["ok"] is False
    assert result["installed"] is False
    assert "model2vec" in result["argv"][2]
    assert "pedacito[router]" in result["detail"]


def test_cache_router_model_confirmed_streams_output(monkeypatch):
    calls = []

    def fake_run(argv, on_line=None, timeout=None):
        calls.append(argv)
        on_line("downloading weights")
        return 0

    monkeypatch.setattr(deps, "_router_importable", lambda: True)
    monkeypatch.setattr(deps.update_mod, "run_upgrade", fake_run)
    result = deps.cache_router_model(confirm=True)
    assert result["ok"] is True and result["returncode"] == 0
    assert "downloading weights" in result["output"]
    assert calls and calls[0][0] == sys.executable


def test_cache_router_model_cache_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(deps, "_router_importable", lambda: True)
    cache_dir = tmp_path / "router-cache"
    result = deps.cache_router_model(cache_dir=cache_dir, dry_run=True)
    assert result["argv"][-1] == str(cache_dir)


# --------------------------------------------------------------------------- #
# setup_wizard: router cache status.
# --------------------------------------------------------------------------- #


def test_router_cache_status_reports_install_state(monkeypatch):
    monkeypatch.setattr(
        deps, "cache_router_model",
        lambda model, dry_run=True: {
            "installed": True, "model": model,
            "argv": [sys.executable, "-c", "script", model]})
    info = setup_wizard.router_cache_status()
    assert info["installed"] is True
    assert info["model"] == deps.ROUTER_DEFAULT_MODEL
    assert info["pre_cache_argv"][0] == sys.executable


def test_format_setup_report_renders_router(monkeypatch):
    monkeypatch.setattr(
        deps, "cache_router_model",
        lambda model, dry_run=True: {
            "installed": False, "model": model,
            "argv": [sys.executable, "-c", "script", model]})
    info = setup_wizard.router_cache_status()
    report = setup_wizard.format_setup_report({"ok": True, "router": info})
    assert "CPU router" in report
    assert "not installed" in report
