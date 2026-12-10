"""Base-architecture recommended settings for local models.

`pedacito calibrate` measures what a model can do; this library records what
its architecture family is known to want -- the sampler temperature, the
context window it was trained for, and the specialty tags it advertises.
Calibration merges these into the model card's `choices` (only for LOCAL
models, and `apply()` only fills settings the user left at their defaults),
so a freshly imported Qwen-coder or Gemma starts from sensible numbers
instead of the generic tier preset.

Each entry carries two temperature pairs: the non-thinking pair
(`temperature` / `temperature_answer`, used for ordinary, JSON-tool-call
runs) and the thinking pair (`thinking_temperature` /
`thinking_temperature_answer`, used when the model keeps its reasoning
blocks on). `recommended_temperatures()` picks the right pair.

Matching is by model-id substring, case-insensitive, with `-`/`_` folded to
`.` on both sides so `Qwen2.5-Coder-32B`, `qwen2_5_coder` and
`qwen2.5-coder` all land on the same entry. The library is ordered
specific-first: the coder variants precede the base family they contain.

WP-9006 (ARCH-26): the library itself is data -- `pedacito/data/arch_library.json`
(schema-validated at import) merged with optional user overrides from
`~/.config/pedacito/arch_overrides.json` / `.toml`. `ARCH_LIBRARY`,
`_GGUF_ARCH_MAP` and `_THINKING_OVERRIDES` keep their historical shapes.
"""

from __future__ import annotations

import json
import os
import re
import struct
import time
import tomllib
from pathlib import Path

# ---------------------------------------------------------------------------
# WP-9006 (ARCH-26): the family library is DATA, not code. The bundled
# `pedacito/data/arch_library.json` is schema-validated at import and merged
# with optional user overrides from `~/.config/pedacito/arch_overrides.json`
# (or `.toml`). `ARCH_LIBRARY`, `_GGUF_ARCH_MAP` and `_THINKING_OVERRIDES`
# keep their historical shapes (tuple of dicts / dict / tuple of pairs), so
# every existing caller keeps working unchanged.
#
# Each entry: the id fragments that select it, the recommended sampler and
# window, the specialty tags the family is good at, and (optionally) the
# representative KV geometry (`num_layers`, `num_kv_heads`, `head_dim`),
# native tool format and parameter counts used for offline VRAM math.
# `family` is the human-readable label recorded on the card as `arch_family`.
# Geometry numbers are REPRESENTATIVE of the family's common local member;
# live server metadata and calibration always outrank them.
#
# Temperatures stay warm enough to escape degenerate verbatim loops: logic
# families answer at 0.3-0.4, the creative/frontend families at 0.6. Reasoning
# (thinking-on) runs get warmer temperatures, since the hidden thought block
# already spends budget and a cold sampler cuts it short.
# ---------------------------------------------------------------------------

_LIBRARY_PATH = Path(__file__).resolve().parent / "data" / "arch_library.json"
_THINKING_MODES = ("none", "toggle", "levels", "always_on_levels")
_GEOMETRY_INT_KEYS = ("num_layers", "num_kv_heads", "head_dim")
_GEOMETRY_FLOAT_KEYS = ("params_b", "active_params_b")
_TEMP_KEYS = ("temperature", "temperature_answer",
              "thinking_temperature", "thinking_temperature_answer")

ARCH_LIBRARY: tuple[dict, ...] = ()
_GGUF_ARCH_MAP: dict[str, str] = {}
_THINKING_OVERRIDES: tuple[tuple[tuple[str, ...], dict], ...] = ()
_LIBRARY_ERROR: str = ""


def _is_num(val) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool)


def _validate_spec(spec, where: str) -> None:
    if not isinstance(spec, dict):
        raise ValueError(f"{where}: thinking_spec must be an object")
    mode = spec.get("mode")
    if mode not in _THINKING_MODES:
        raise ValueError(f"{where}: unknown thinking mode {mode!r}")
    levels = spec.get("levels")
    if not isinstance(levels, (list, tuple)) \
            or not all(isinstance(x, str) for x in levels):
        raise ValueError(f"{where}: thinking levels must be a list of strings")
    default = spec.get("default")
    hint = spec.get("wire_hint")
    if not isinstance(default, str) or not default:
        raise ValueError(f"{where}: thinking default must be a non-empty string")
    if not isinstance(hint, str) or not hint:
        raise ValueError(f"{where}: thinking wire_hint must be a non-empty string")
    if mode == "none":
        if levels or default != "none":
            raise ValueError(
                f"{where}: mode 'none' needs empty levels and default 'none'")
    elif default not in levels:
        raise ValueError(f"{where}: default {default!r} not in levels")


def _validate_entry(entry, where: str) -> None:
    if not isinstance(entry, dict):
        raise ValueError(f"{where}: entry must be an object")
    family = entry.get("family")
    if not isinstance(family, str) or not family.strip():
        raise ValueError(f"{where}: family must be a non-empty string")
    patterns = entry.get("patterns")
    if not isinstance(patterns, (list, tuple)) or not patterns \
            or not all(isinstance(p, str) and p.strip() for p in patterns):
        raise ValueError(f"{where}: patterns must be a non-empty list of strings")
    _validate_spec(entry.get("thinking_spec"), where)
    for key in _TEMP_KEYS:
        val = entry.get(key)
        if not _is_num(val) or not 0.0 <= float(val) <= 2.0:
            raise ValueError(f"{where}: {key} must be a number in [0, 2]")
    sampler = entry.get("sampler")
    if not isinstance(sampler, dict) \
            or not all(isinstance(k, str) and _is_num(v)
                       for k, v in sampler.items()):
        raise ValueError(f"{where}: sampler must be an object of numbers")
    ctx = entry.get("context_tokens")
    if not isinstance(ctx, int) or isinstance(ctx, bool) or ctx <= 0:
        raise ValueError(f"{where}: context_tokens must be a positive integer")
    tags = entry.get("specialties")
    if not isinstance(tags, (list, tuple)) \
            or not all(isinstance(t, str) for t in tags):
        raise ValueError(f"{where}: specialties must be a list of strings")
    if "prefer_native_tools" in entry \
            and not isinstance(entry["prefer_native_tools"], bool):
        raise ValueError(f"{where}: prefer_native_tools must be a boolean")
    fmt = entry.get("native_tool_format")
    if fmt is not None and (not isinstance(fmt, str) or not fmt.strip()):
        raise ValueError(f"{where}: native_tool_format must be a non-empty string")
    for key in _GEOMETRY_INT_KEYS:
        if key in entry:
            val = entry[key]
            if not isinstance(val, int) or isinstance(val, bool) or val <= 0:
                raise ValueError(f"{where}: {key} must be a positive integer")
    for key in _GEOMETRY_FLOAT_KEYS:
        if key in entry:
            val = entry[key]
            if not _is_num(val) or float(val) <= 0:
                raise ValueError(f"{where}: {key} must be a positive number")


def _validate_library_data(data, where: str) -> dict:
    """Schema-validate a whole library document (bundled or merged). Raises
    ValueError with a precise location on the first bad field."""
    if not isinstance(data, dict):
        raise ValueError(f"{where}: top level must be an object")
    version = data.get("version", 1)
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise ValueError(f"{where}: version must be a positive integer")
    lib = data.get("library")
    if not isinstance(lib, list) or not lib:
        raise ValueError(f"{where}: library must be a non-empty list")
    families: set[str] = set()
    for i, entry in enumerate(lib):
        _validate_entry(entry, f"{where} library[{i}]")
        fam = entry["family"]
        if fam in families:
            raise ValueError(f"{where}: duplicate family {fam!r}")
        families.add(fam)
    gmap = data.get("gguf_arch_map", {})
    if not isinstance(gmap, dict) \
            or not all(isinstance(k, str) and isinstance(v, str)
                       for k, v in gmap.items()):
        raise ValueError(f"{where}: gguf_arch_map must be an object of strings")
    for slug, fam in gmap.items():
        if fam not in families:
            raise ValueError(
                f"{where}: gguf_arch_map[{slug!r}] -> unknown family {fam!r}")
    overrides = data.get("thinking_overrides", [])
    if not isinstance(overrides, list):
        raise ValueError(f"{where}: thinking_overrides must be a list")
    for i, ov in enumerate(overrides):
        if not isinstance(ov, dict):
            raise ValueError(f"{where} thinking_overrides[{i}]: must be an object")
        pats = ov.get("patterns")
        if not isinstance(pats, (list, tuple)) or not pats \
                or not all(isinstance(p, str) and p.strip() for p in pats):
            raise ValueError(
                f"{where} thinking_overrides[{i}]: patterns must be a non-empty list")
        _validate_spec(ov.get("spec"), f"{where} thinking_overrides[{i}]")
    return data


def _merge_raw(bundled: dict, user: dict) -> dict:
    """Merge user overrides into the bundled document, specific-first:

    * a user entry whose `family` already exists REPLACES the bundled entry
      in place (the library's specific-first order is preserved);
    * a user entry with a NEW family is prepended, so it wins over broader
      bundled patterns;
    * `gguf_arch_map` keys are overridden per slug;
    * user `thinking_overrides` are checked before the bundled ones.
    """
    lib = list(bundled.get("library") or [])
    user_lib = user.get("library") or []
    if not isinstance(user_lib, list):
        raise ValueError("override library must be a list")
    if user_lib:
        position: dict[str, int] = {}
        for i, e in enumerate(lib):
            position.setdefault(str(e.get("family")), i)
        prepend: list = []
        for e in user_lib:
            if not isinstance(e, dict):
                raise ValueError("override library entry must be an object")
            fam = e.get("family")
            if isinstance(fam, str) and fam in position:
                lib[position[fam]] = e
            else:
                prepend.append(e)
        lib = prepend + lib
    gmap = dict(bundled.get("gguf_arch_map") or {})
    user_map = user.get("gguf_arch_map") or {}
    if not isinstance(user_map, dict):
        raise ValueError("override gguf_arch_map must be an object")
    gmap.update(user_map)
    user_ovs = user.get("thinking_overrides") or []
    if not isinstance(user_ovs, list):
        raise ValueError("override thinking_overrides must be a list")
    ovs = list(user_ovs) + list(bundled.get("thinking_overrides") or [])
    return {"version": bundled.get("version", 1), "library": lib,
            "gguf_arch_map": gmap, "thinking_overrides": ovs}


def _entry_from_raw(raw: dict) -> dict:
    entry = dict(raw)
    entry["patterns"] = tuple(raw["patterns"])
    entry["specialties"] = tuple(raw.get("specialties") or ())
    spec = dict(raw["thinking_spec"])
    spec["levels"] = tuple(spec.get("levels") or ())
    entry["thinking_spec"] = spec
    entry["sampler"] = dict(raw.get("sampler") or {})
    return entry


def _install_library(data: dict) -> None:
    global ARCH_LIBRARY, _GGUF_ARCH_MAP, _THINKING_OVERRIDES
    ARCH_LIBRARY = tuple(_entry_from_raw(e) for e in data.get("library") or ())
    _GGUF_ARCH_MAP = dict(data.get("gguf_arch_map") or {})
    _THINKING_OVERRIDES = tuple(
        (tuple(ov["patterns"]),
         dict(ov["spec"], levels=tuple(ov["spec"].get("levels") or ())))
        for ov in data.get("thinking_overrides") or ())


def _read_user_overrides() -> dict | None:
    """Best-effort read of `arch_overrides.json` / `.toml` beside the user
    config. Never raises: a missing, unreadable or non-object file is a miss."""
    try:
        from . import config as config_mod
        base = Path(config_mod.user_config_dir())
    except Exception:
        return None
    for name in ("arch_overrides.json", "arch_overrides.toml"):
        p = base / name
        try:
            if not p.is_file():
                continue
            text = p.read_text(encoding="utf-8")
            data = tomllib.loads(text) if name.endswith(".toml") \
                else json.loads(text)
            if isinstance(data, dict) and data:
                return data
        except Exception:
            continue
    return None


def reload_arch_library() -> str:
    """(Re)load the bundled JSON library plus user overrides into the module
    globals. Returns "" on success, or a short detail string when something
    was degraded. A broken OVERRIDE file is ignored (the bundled library
    stands); a missing/corrupt BUNDLED file leaves an empty library and a
    recorded error instead of breaking every import (packaging safety)."""
    global _LIBRARY_ERROR
    try:
        raw = json.loads(_LIBRARY_PATH.read_text(encoding="utf-8"))
        bundled = _validate_library_data(raw, "arch_library.json")
    except Exception as exc:
        _LIBRARY_ERROR = f"bundled arch library unavailable: {exc}"
        _install_library({})
        return _LIBRARY_ERROR
    detail = ""
    data = bundled
    user = _read_user_overrides()
    if user:
        try:
            data = _validate_library_data(_merge_raw(bundled, user),
                                          "arch_overrides")
        except Exception as exc:
            detail = f"ignored invalid arch overrides: {exc}"
            data = bundled
    _install_library(data)
    _LIBRARY_ERROR = detail
    return detail


def library_status() -> dict:
    """Diagnostics for `config --doctor`: entry count, source path, and any
    degradation detail from the last load."""
    return {"entries": len(ARCH_LIBRARY), "path": str(_LIBRARY_PATH),
            "error": _LIBRARY_ERROR}


reload_arch_library()

# Generic runtime wrappers that carry no model-family signal.
_GENERIC_ARCH_TAGS = frozenset((
    "", "llamacpp", "llama.cpp", "gguf", "onnx", "mlx", "transformers",
    "unknown", "custom", "auto",
))

_GGUF_WANT_KEYS = frozenset((
    "general.architecture",
    "general.basename",
    "general.name",
    "general.base_model.0.name",
    "general.finetune",
))

# GGUF scalar value type -> byte width (v2/v3 spec). Type 8 = string, 9 = array.
_GGUF_SCALAR_SIZES = {
    0: 1,   # UINT8
    1: 1,   # INT8
    2: 2,   # UINT16
    3: 2,   # INT16
    4: 4,   # UINT32
    5: 4,   # INT32
    6: 4,   # FLOAT32
    7: 1,   # BOOL
    10: 8,  # UINT64
    11: 8,  # INT64
    12: 8,  # FLOAT64
}
_GGUF_MAX_KV = 256
_GGUF_MAX_STR = 4096
_GGUF_MAX_ARRAY_SKIP = 1_000_000


def _norm(text: str) -> str:
    return str(text or "").lower().replace("_", ".").replace("-", ".")


def _entry_by_family(family: str) -> dict | None:
    for entry in ARCH_LIBRARY:
        if entry["family"] == family:
            return entry
    return None


def _pattern_hits(name: str, pattern: str) -> bool:
    """Substring match with a token boundary for version-like patterns.

    A pattern ending in a digit (``qwen3.8``, ``gemma-3``, ``lfm2``) must land
    on a boundary: it matches bare ``qwen3.8`` and ``qwen3.8-27b`` (normalized
    ``qwen3.8.27b``) but NEVER ``Qwen3-8B`` (normalized ``qwen3.8b``). This is
    what lets the library carry bare version ids without the old trailing-dot
    patterns that missed them."""
    pat = _norm(pattern)
    if not pat:
        return False
    if not pat[-1].isdigit():
        return pat in name
    start = 0
    while True:
        i = name.find(pat, start)
        if i < 0:
            return False
        end = i + len(pat)
        if end >= len(name) or not name[end].isalnum():
            return True
        start = i + 1


def _match_text(text: str) -> dict | None:
    name = _norm(text)
    if not name or name in _GENERIC_ARCH_TAGS:
        return None
    # Exact GGUF/runtime architecture slugs win first (e.g. "qwen35" must map
    # to "qwen3.5", not fall into the broader "qwen3" substring pattern).
    compact = name.replace(".", "")
    mapped = _GGUF_ARCH_MAP.get(name) or _GGUF_ARCH_MAP.get(compact)
    if mapped:
        return _entry_by_family(mapped)
    for entry in ARCH_LIBRARY:
        if any(_pattern_hits(name, p) for p in entry["patterns"]):
            return entry
    return None


def read_gguf_metadata(path: str | Path) -> dict[str, str]:
    """Read base-model identity keys from a local GGUF v2/v3 file header.

    Pure stdlib (`struct`), reads only header metadata (never weights), and
    bounds string/KV/array sizes so a corrupt or truncated file is always a
    fast silent miss returning `{}`."""
    p = Path(path)
    try:
        if not p.is_file():
            return {}
        out: dict[str, str] = {}
        with p.open("rb") as fh:
            if fh.read(4) != b"GGUF":
                return {}
            hdr = fh.read(20)
            if len(hdr) < 20:
                return {}
            ver, _n_tensors, n_kv = struct.unpack("<IQQ", hdr)
            if ver not in (2, 3):
                return {}

            def read_u64() -> int:
                raw = fh.read(8)
                if len(raw) < 8:
                    raise ValueError("truncated u64")
                return struct.unpack("<Q", raw)[0]

            def read_str(capture: bool = True) -> str:
                n = read_u64()
                if n > _GGUF_MAX_STR:
                    if capture:
                        raise ValueError("oversized gguf string")
                    fh.seek(n, 1)
                    return ""
                raw = fh.read(n)
                if len(raw) < n:
                    raise ValueError("truncated gguf string")
                return raw.decode("utf-8", "replace") if capture else ""

            def skip_val(vtype: int) -> None:
                width = _GGUF_SCALAR_SIZES.get(vtype)
                if width is not None:
                    fh.seek(width, 1)
                    return
                if vtype == 8:
                    n = read_u64()
                    fh.seek(n, 1)
                    return
                if vtype == 9:
                    raw = fh.read(12)
                    if len(raw) < 12:
                        raise ValueError("truncated gguf array")
                    elem_type, count = struct.unpack("<IQ", raw)
                    if count > _GGUF_MAX_ARRAY_SKIP:
                        raise ValueError("oversized gguf array")
                    elem_w = _GGUF_SCALAR_SIZES.get(elem_type)
                    if elem_w is not None:
                        fh.seek(elem_w * count, 1)
                        return
                    for _ in range(count):
                        skip_val(elem_type)
                    return
                raise ValueError(f"unknown gguf type {vtype}")

            for _ in range(min(int(n_kv), _GGUF_MAX_KV)):
                key = read_str(capture=True)
                raw_vt = fh.read(4)
                if len(raw_vt) < 4:
                    break
                vtype = struct.unpack("<I", raw_vt)[0]
                if key in _GGUF_WANT_KEYS and vtype == 8:
                    val = read_str(capture=True).strip()
                    if val:
                        out[key] = val
                    if len(out) >= len(_GGUF_WANT_KEYS):
                        break
                else:
                    skip_val(vtype)
        return out
    except (OSError, ValueError, struct.error):
        return {}


def locate_gguf_for_checkpoint(checkpoint: str, *,
                               extra_dirs=()) -> Path | None:
    """Locate a local `.gguf` file for a HuggingFace/Lemonade checkpoint string
    like `RadixArk/DaisyRose-27B-GGUF:Q4_K_XL` or a direct local `.gguf` path.

    Checks only bounded HuggingFace / LM Studio / Lemonade cache directories
    (never recursive full-disk scans). Returns None when not found."""
    raw = str(checkpoint or "").strip()
    if not raw:
        return None
    direct = Path(raw).expanduser()
    if direct.suffix.lower() == ".gguf" and direct.is_file():
        return direct
    repo, _, quant = raw.partition(":")
    repo = repo.strip().strip("/")
    quant = quant.strip().lower()
    if "/" not in repo:
        return None
    org, _, name = repo.partition("/")
    if not org or not name:
        return None
    hub_dir_name = f"models--{org}--{name}"

    roots: list[Path] = []
    for d in extra_dirs or ():
        if d:
            roots.append(Path(d).expanduser())
    for env_key, sub in (
        ("HF_HUB_CACHE", ""),
        ("HF_HOME", "hub"),
        ("LEMONADE_CACHE_DIR", ""),
        ("LEMONADE_CACHE_DIR", "hub"),
    ):
        val = os.environ.get(env_key, "").strip()
        if val:
            p = Path(val).expanduser()
            roots.append(p / sub if sub else p)
    home = Path.home()
    roots.append(home / ".cache" / "huggingface" / "hub")
    roots.append(home / ".cache" / "lm-studio" / "models")

    seen: set[str] = set()
    candidates: list[Path] = []
    for root in roots:
        key = str(root)
        if key in seen:
            continue
        seen.add(key)
        # HuggingFace hub layout: <root>/models--Org--Repo/snapshots/*/*.gguf
        snap_root = root / hub_dir_name / "snapshots"
        try:
            if snap_root.is_dir():
                for g in sorted(snap_root.glob("*/*.gguf")):
                    if "mmproj" not in g.name.lower() and g.is_file():
                        candidates.append(g)
        except OSError:
            pass
        # LM Studio / direct repo layout: <root>/Org/Repo/*.gguf
        direct_repo = root / org / name
        try:
            if direct_repo.is_dir():
                for g in sorted(direct_repo.glob("*.gguf")):
                    if "mmproj" not in g.name.lower() and g.is_file():
                        candidates.append(g)
        except OSError:
            pass
    if not candidates:
        return None
    if quant:
        for g in candidates:
            if quant in g.name.lower():
                return g
    return candidates[0]


_HF_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_HF_CACHE_TTL = 30 * 24 * 3600.0


def _hf_cache_path() -> Path | None:
    try:
        from . import config as config_mod
        return config_mod.user_config_dir() / "hf_arch_cache.json"
    except Exception:
        return None


def fetch_hf_gguf_arch(checkpoint: str, *,
                       timeout: float = 3.0, cfg=None) -> dict[str, str]:
    """Best-effort anonymous HuggingFace Hub metadata lookup for a GGUF repo
    such as ``RadixArk/DaisyRose-27B-GGUF:Q4_K_XL``.

    Used only during calibration when a remote/LAN server (e.g. Lemonade on
    another machine) reports a HuggingFace checkpoint whose `.gguf` file is
    not on the client's local disk. Results are cached for 30 days under the
    user config directory (atomic write); any network/offline error returns
    ``{}`` silently. The network call obeys the same opt-out as the hosted
    catalog (``model_catalog.catalog_enabled``): a fresh disk-cache hit is
    still served when networking is disabled."""
    raw = str(checkpoint or "").strip()
    repo = raw.partition(":")[0].strip().strip("/")
    if not _HF_REPO_RE.fullmatch(repo):
        return {}

    now = time.time()
    cache_file = _hf_cache_path()
    store: dict = {}
    if cache_file is not None:
        try:
            if cache_file.is_file():
                loaded = json.loads(cache_file.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    store = loaded
                    entry = store.get(repo)
                    if (isinstance(entry, dict)
                            and now - float(entry.get("ts") or 0) < _HF_CACHE_TTL
                            and isinstance(entry.get("meta"), dict)):
                        return dict(entry["meta"])
        except Exception:
            store = {}

    # When a config is supplied, the network call obeys the same opt-out as
    # the hosted catalog. A direct `allow_hf_lookup=True` call (no cfg) is
    # already an explicit opt-in by the caller.
    if cfg is not None:
        try:
            from . import model_catalog
            if not model_catalog.catalog_enabled(cfg):
                return {}
        except Exception:
            pass

    r = None
    try:
        import requests
        r = requests.get(f"https://huggingface.co/api/models/{repo}",
                         headers={"Accept": "application/json"},
                         timeout=timeout)
        if getattr(r, "status_code", 0) != 200:
            return {}
        data = r.json()
    except Exception:
        return {}
    finally:
        close = getattr(r, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass
    if not isinstance(data, dict):
        return {}

    meta: dict[str, str] = {}
    gguf = data.get("gguf")
    if isinstance(gguf, dict) and gguf.get("architecture"):
        meta["general.architecture"] = str(gguf["architecture"]).strip()
    card = data.get("cardData")
    if isinstance(card, dict):
        bm = card.get("base_model")
        if isinstance(bm, list) and bm:
            bm = bm[0]
        if isinstance(bm, str) and bm.strip():
            meta["general.base_model.0.name"] = bm.strip()

    if cache_file is not None and meta:
        try:
            from . import fileio
            store[repo] = {"ts": now, "meta": meta}
            fileio.write_bytes(cache_file,
                               json.dumps(store, indent=2).encode("utf-8"))
        except OSError:
            pass
    return meta


def match_arch(model_id: str, info: dict | None = None, *,
               allow_hf_lookup: bool = False, cfg=None) -> dict | None:
    """The library entry matching `model_id` (or GGUF/runtime metadata in
    `info`), or None.

    Resolution order (specific-first):
      1. `model_id` itself (e.g. `qwen3-coder` matches coder, not base qwen3).
      2. Server-reported metadata in `info` (`base_model`, `basename`,
         `architecture`, `family`, `families`) -- covers Ollama `/api/show`,
         LM Studio `arch`, and llama-server `meta`.
      3. Local GGUF header metadata from `info["model_path"]` or a local cache
         hit for `info["checkpoint"]` (Lemonade fine-tunes like DaisyRose-27B).
      4. When `allow_hf_lookup=True` and no local `.gguf` exists (e.g. a
         Windows laptop talking to a LAN Lemonade server), a cached anonymous
         HuggingFace Hub metadata lookup for `info["checkpoint"]`.
    """
    hit = _match_text(model_id)
    if hit is not None:
        return hit
    if not isinstance(info, dict) or not info:
        return None
    # Check specific base-model names before coarse GGUF architecture slugs.
    candidates: list[str] = []
    for key in ("base_model", "basename", "architecture", "family"):
        val = info.get(key)
        if val:
            candidates.append(str(val))
    for fam in info.get("families") or ():
        if fam:
            candidates.append(str(fam))
    for cand in candidates:
        hit = _match_text(cand)
        if hit is not None:
            return hit

    # Local GGUF header metadata from a local path or checkpoint cache.
    gguf_path: Path | None = None
    raw_path = str(info.get("model_path") or "").strip()
    if raw_path:
        p = Path(raw_path).expanduser()
        if p.is_file():
            gguf_path = p
    if gguf_path is None and info.get("checkpoint"):
        gguf_path = locate_gguf_for_checkpoint(str(info["checkpoint"]))
    if gguf_path is not None:
        meta = read_gguf_metadata(gguf_path)
        for key in ("general.base_model.0.name", "general.basename",
                    "general.name", "general.architecture"):
            val = meta.get(key)
            if val:
                hit = _match_text(val)
                if hit is not None:
                    return hit

    # Remote/LAN server fallback: resolve GGUF architecture from HuggingFace
    # Hub metadata when the client has no local copy of the GGUF file.
    if allow_hf_lookup and info.get("checkpoint"):
        meta = fetch_hf_gguf_arch(str(info["checkpoint"]), cfg=cfg)
        for key in ("general.base_model.0.name", "general.architecture"):
            val = meta.get(key)
            if val:
                hit = _match_text(val)
                if hit is not None:
                    return hit
    return None


# `_THINKING_OVERRIDES` (defined at the top of this module) is populated from
# the `thinking_overrides` section of `data/arch_library.json`: explicit
# per-generation entries for family groupings whose ARCH_LIBRARY patterns span
# a thinking generation. The coder entry matches qwen3-coder (a toggle model)
# alongside non-thinking qwen2.5-coder; gemma-4, granite-3.2/4 and
# lfm2.5-thinking are toggle models inside otherwise non-thinking families.
# Checked specific-first before the family entry's own ``thinking_spec``.
# User `arch_overrides` entries are checked before the bundled ones.


def arch_thinking_spec(model_id: str, info: dict | None = None) -> dict | None:
    """The thinking spec for a LOCAL model family, specific-first.

    A small ordered override table fixes family groupings whose
    ``ARCH_LIBRARY`` patterns span a thinking generation (qwen3-coder, gemma-4,
    granite-3.2/4 and lfm2.5-thinking). Otherwise the matched family entry's own
    ``thinking_spec`` is returned; an unknown model yields ``None``.
    """
    name = _norm(str(model_id or ""))
    for patterns, spec in _THINKING_OVERRIDES:
        if any(_norm(p) in name for p in patterns):
            return dict(spec)
    entry = match_arch(model_id, info=info)
    if entry is None:
        return None
    spec = entry.get("thinking_spec")
    return dict(spec) if isinstance(spec, dict) else None


def recommended_temperatures(entry: dict, *, thinking_enabled: bool = False,
                             tier: str = "") -> tuple[float, float, dict]:
    """(temperature, temperature_answer, sampler) for a family entry.

    Selects the thinking vs non-thinking pair from the entry, and for tiny /
    small tiers with thinking OFF caps the gather temperature at <= 0.3 so
    strict JSON/tool calls stay reliable while the answer keeps its warmth.
    """
    if thinking_enabled:
        temp = entry.get("thinking_temperature", entry.get("temperature", 0.3))
        answer = entry.get("thinking_temperature_answer",
                           entry.get("temperature_answer", 0.3))
    else:
        temp = entry.get("temperature", 0.3)
        answer = entry.get("temperature_answer", 0.3)
        if str(tier or "") in ("tiny", "small"):
            temp = min(float(temp), 0.3)
    sampler = dict(entry.get("sampler") or {})
    return float(temp), float(answer), sampler


def arch_context_tokens(entry: dict, info: dict, vram_gb: int = 0,
                        size_bytes: int = 0, *,
                        is_local_moe: bool = False,
                        k_cache_quant: str = "",
                        v_cache_quant: str = "",
                        kv_cache_bytes_per_token: int = 0) -> int:
    """The recommended window capped by what the machine can actually hold:
    the server's reported context length and the VRAM KV-cache estimate
    (the same `auto_fit` window). A missing signal simply does not cap.

    For tiered `local-moe` servers (Strata/Avalon), weights spill across DDR5
    and the server explicitly advertises its configured `max_context` (often
    64k–131k): trust the server's reported window instead of shrinking it down
    to a dense-GPU 32k architecture preset or GPU-only VRAM cap.

    WP-8106: the K/V cache hints (`k_cache_quant`, `v_cache_quant`,
    `kv_cache_bytes_per_token`) are forwarded to `hardware_context_tokens` so
    the calibrated window matches `auto_fit` and `profiler.py` instead of
    assuming an f16 cache."""
    from .config import hardware_context_tokens
    ctx = int(entry.get("context_tokens") or 8192)
    server = int((info or {}).get("context_length")
                 or (info or {}).get("max_context_length") or 0)
    if is_local_moe:
        if server > 0:
            return max(1024, server)
        return max(1024, ctx)
    if server > 0:
        ctx = min(ctx, server)
    if vram_gb and size_bytes:
        fits = hardware_context_tokens(
            int(vram_gb), int(size_bytes),
            str(k_cache_quant or ""), str(v_cache_quant or ""),
            int(kv_cache_bytes_per_token or 0))
        if fits > 0:
            ctx = min(ctx, fits)
    return max(1024, ctx)


def needle_step_down(window: int) -> int | None:
    """The next smaller window to retry the long-context needle at after a
    miss (>64k -> 65536, >32k -> 32768, >16k -> 16384, then -> 8192);
    None when there is nothing smaller."""
    if window > 65536:
        return 65536
    if window > 32768:
        return 32768
    if window > 16384:
        return 16384
    if window > 8192:
        return 8192
    return None


def arch_kv_geometry(model_id: str, info: dict | None = None) -> dict:
    """Representative KV geometry and tool format for a model's family, from
    the data-driven library: ``num_layers``, ``num_kv_heads``, ``head_dim``,
    ``native_tool_format`` and (when known) ``params_b`` / ``active_params_b``.

    Empty dict for an unknown family. These are REPRESENTATIVE numbers for the
    family's common local member; live server metadata and a calibrated card
    always outrank them (see `kvcache.kv_bytes_per_token` evidence precedence).
    """
    entry = match_arch(model_id, info=info)
    if entry is None:
        return {}
    out: dict = {}
    for key in ("num_layers", "num_kv_heads", "head_dim", "native_tool_format",
                "params_b", "active_params_b"):
        if key in entry:
            out[key] = entry[key]
    return out


def recommend_local_models(vram_gb: float, *, quant: str = "Q4_K_M",
                           context_tokens: int = 32768,
                           limit: int = 8) -> list[dict]:
    """Offline, deterministic local-model family recommendations for a VRAM
    budget (the library surface behind `pdc models recommend`).

    Pure: no network, no server probes, no hardware reads. For every library
    family with a representative parameter count, estimates the Q4-ish weight
    residency (MoE families count TOTAL weights -- all experts stay resident)
    plus an f16 KV cache at `context_tokens` from the family geometry, and a
    10% (min 1 GiB) runtime reserve. Returns the families that fit, largest
    first; when nothing fits, returns the single cheapest family honestly
    marked ``fits=False``. An unknown/zero VRAM budget returns ``[]``.
    """
    try:
        vram = float(vram_gb)
    except (TypeError, ValueError):
        return []
    if vram <= 0:
        return []
    from . import kvcache
    try:
        from . import profiler
        bpp = float(profiler.quant_bytes_per_param(quant))
    except Exception:
        bpp = 0.0
    if bpp <= 0:
        bpp = 0.58                      # conservative Q4_K_M-ish default
    ctx = max(1024, int(context_tokens or 32768))
    reserve = max(1.0, vram * 0.10)
    gib = 1024 ** 3
    recs: list[dict] = []
    for entry in ARCH_LIBRARY:
        params = float(entry.get("params_b") or 0.0)
        if params <= 0:
            continue
        active = float(entry.get("active_params_b") or 0.0)
        is_moe = 0 < active < params
        weights_gb = params * 1e9 * bpp / gib
        layers = int(entry.get("num_layers") or 0)
        heads = int(entry.get("num_kv_heads") or 0)
        dim = int(entry.get("head_dim") or 0)
        kv_gb = 0.0
        if layers > 0 and heads > 0 and dim > 0:
            bpt = kvcache.kv_bytes_per_token(
                n_layers=layers, n_kv_heads=heads, head_dim=dim)
            kv_gb = bpt * ctx / gib
        need = weights_gb + kv_gb + reserve
        fits = need <= vram
        size = (f"{params:g}B MoE ({active:g}B active)" if is_moe
                else f"{params:g}B")
        if fits:
            reason = (f"{entry['family']} {size}: ~{weights_gb:.1f} GB weights "
                      f"+ ~{kv_gb:.1f} GB KV at {ctx} ctx fits {vram:g} GB "
                      f"VRAM ({quant}).")
        else:
            reason = (f"{entry['family']} {size}: needs ~{need:.1f} GB "
                      f"(weights + KV + reserve) > {vram:g} GB VRAM; use a "
                      f"smaller quant, a shorter context, or CPU offload.")
        recs.append({
            "family": entry["family"],
            "params_b": params,
            "active_params_b": active if is_moe else 0.0,
            "is_moe": is_moe,
            "quant": str(quant or "Q4_K_M"),
            "context_tokens": ctx,
            "est_weights_gb": round(weights_gb, 2),
            "est_kv_gb": round(kv_gb, 2),
            "est_need_gb": round(need, 2),
            "fits": fits,
            "specialties": list(entry.get("specialties") or ()),
            "native_tool_format": str(entry.get("native_tool_format") or ""),
            "reason": reason,
        })
    fitting = sorted((r for r in recs if r["fits"]),
                     key=lambda r: -r["params_b"])
    if fitting:
        return fitting[:max(1, int(limit))]
    if not recs:
        return []
    return [min(recs, key=lambda r: r["est_need_gb"])]
