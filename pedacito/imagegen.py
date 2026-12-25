"""Local image generation: detection, calibration support, and the agent tool.

    from .imagegen import generate_image, sniff_image_format, is_image_model

    result = generate_image(cfg, "a lighthouse at dusk", size="1024x1024")

Image generation is a *discovery* modality, not a chat model: the same
OpenAI-compatible surface that serves `/chat/completions` can also serve
`/images/generations` (Lemonade's `sd-cpp` recipes, Stable Diffusion, Flux, and
the hosted DALL-E / GPT-Image endpoints). This module detects which configured
profile is an image generator (by `modality`, server `labels`/`recipe`
metadata, or the model id), posts a JSON generation request, decodes the
`b64_json` (or fetches the returned `url`), sniffs the pixel format and
dimensions without Pillow, and writes the bytes atomically into the workspace.

Zero new runtime dependencies: stdlib plus the `requests` already used by
`llm.py`. No Pillow.
"""

from __future__ import annotations

import base64
import copy
import re
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

from . import fileio, security
from ._lazy import LazyModule

# `requests` is deferred to first use so importing this module never loads it.
requests = LazyModule("requests")


class ImageGenError(RuntimeError):
    """Image generation failed, or no image-generation profile is configured."""


# Model-id fragments that mark an image GENERATOR. Kept separate from the
# vision-language chat models below: those take images in, they do not emit
# them, so they must never be offered a generate_image tool.
_IMAGE_MODEL_MARKERS = (
    "sd-turbo", "sdxl", "sd-1.5", "sd-2.1", "sd3", "stable-diffusion",
    "flux", "z-image", "qwen-image", "lsdir", "dall-e", "gpt-image",
    "imagen", "kolors", "auraflow", "pixart", "kandinsky", "hidream",
    "cogview", "hunyuan-dit",
)

# Vision-LANGUAGE chat models: they understand images, they do not produce
# them. These win over any generator marker so a `gemma-3`/`qwen-vl` profile is
# never mislabelled as an image generator.
_VISION_LANG_MARKERS = (
    "-vl", "qwen-vl", "minicpm-o", "llava", "pixtral", "internvl",
    "gemma-3", "gemma-4",
)

# Recipe spellings Lemonade reports for its image backends.
_IMAGE_RECIPES = frozenset({
    "sd-cpp", "sdcpp", "stable-diffusion", "thenoise", "diffusers", "flux",
})

# Common spelling variants of the image recipe labels (Lemonade/server
# metadata is matched case-insensitively after this normalisation).
_IMAGE_RECIPE_ALIASES = {
    "sd_cpp": "sd-cpp",
    "sd.cpp": "sd-cpp",
    "stable_diffusion": "stable-diffusion",
    "stable-diffusion.cpp": "stable-diffusion",
    "stable-diffusion-cpp": "sd-cpp",
    "the-noise": "thenoise",
    "the_noise": "thenoise",
    "noise": "thenoise",
}

# Recipe spellings reported by known text/chat backends. These veto the
# model-id heuristics just like a non-image `labels` list: a llama.cpp model
# whose name contains "flux" or "image" is still a text/vision chat model.
_TEXT_RECIPES = frozenset({
    "llamacpp", "llama.cpp", "llama-cpp", "llama_cpp", "llama", "ollama",
    "mlx", "mlx-lm", "mlx_lm", "vllm", "lmstudio", "lm-studio", "lm_studio",
    "openai", "openai-compatible", "custom", "hosted", "transformers",
    "tgi", "text-generation-inference", "exllama", "exllamav2",
    "koboldcpp", "sglang", "tabbyapi",
})

# Non-image modalities that close the question even without server metadata.
_NON_IMAGE_MODALITIES = frozenset({"text", "audio", "embedding"})


def _clean_labels(labels) -> list[str]:
    """Normalise a server `labels` value to a list of non-empty lowercase tags."""
    if labels is None:
        return []
    if isinstance(labels, str):
        labels = [labels]
    if not isinstance(labels, (list, tuple, set, frozenset)):
        return []
    out: list[str] = []
    for label in labels:
        text = str(label or "").strip().lower()
        if text:
            out.append(text)
    return out


def labels_support_vision(labels) -> bool | None:
    """Whether authoritative server labels mark a vision-language chat model.

    Returns None when no labels are supplied (unknown), otherwise a bool: any
    ``vision``/``multimodal`` tag (case-insensitive, including compound tags
    like ``vision-language``) marks the model vision-capable; any other label
    set is a known non-vision answer.
    """
    labs = _clean_labels(labels)
    if not labs:
        return None
    return any(("vision" in lab) or lab == "multimodal" for lab in labs)


def _normalize_recipe(recipe) -> str:
    """Lowercase/trim a recipe label and fold known spelling aliases."""
    rec = str(recipe or "").strip().lower()
    return _IMAGE_RECIPE_ALIASES.get(rec, rec)


def metadata_modality(*, labels=None, recipe=None) -> str | None:
    """The modality implied by authoritative server metadata, or None when the
    endpoint supplied no metadata at all.

    Non-empty labels are decisive: any `"image"` label is an image generator,
    any other label set is a non-image model. A recipe is decisive too: known
    image recipes are image generators, every other recipe is a text/non-image
    backend. The name heuristics must never override either answer."""
    labs = _clean_labels(labels)
    if labs:
        return "image" if "image" in labs else "text"
    rec = _normalize_recipe(recipe)
    if rec:
        return "image" if rec in _IMAGE_RECIPES else "text"
    return None


def name_suggests_image_model(model_id: str) -> bool:
    """Name-only image-generator heuristic, used strictly when no server
    metadata exists. Vision-language chat families are always refused."""
    name = str(model_id or "").lower()
    if any(vl in name for vl in _VISION_LANG_MARKERS):
        return False
    return any(m in name for m in _IMAGE_MODEL_MARKERS)


def is_image_model(model_id: str, *, labels=None, recipe=None,
                   modality=None) -> bool:
    """Whether `model_id` is an image GENERATOR (not a vision chat model).

    Decided in order: an explicit `modality` wins outright ("image" -> True,
    a known non-image modality -> False); non-empty server `labels` are
    authoritative (an `"image"` label -> True, any other label set -> False);
    server `recipe` is authoritative (known image recipe -> True, any other
    recipe -> False); only metadata-free endpoints fall through to the
    model-id heuristics, which first refuse vision-language chat families.
    """
    if modality is not None:
        mod = str(modality).strip().lower()
        if mod == "image":
            return True
        if mod in _NON_IMAGE_MODALITIES:
            return False

    labs = _clean_labels(labels)
    if labs:
        return "image" in labs

    rec = _normalize_recipe(recipe)
    if rec:
        if rec in _IMAGE_RECIPES:
            return True
        return False

    return name_suggests_image_model(model_id)


def profile_modality(model_id: str, *, labels=None, recipe=None,
                     modality=None) -> str | None:
    """The profile `modality` value to persist for a scanned/imported model.

    Returns "image" for an image generator, explicit `"text"` when
    authoritative metadata contradicts image-looking name markers (or an
    explicit image claim), and None when no modality annotation is needed.
    A plain text model (e.g. `qwen2.5-coder` with `labels=["text"]`) keeps the
    empty/default modality rather than gaining a redundant `modality = "text"`
    line; a model whose name looks like a generator (`flux`, `qwen-image`, …)
    gets explicit `"text"` so offline config readers cannot re-claim it.
    """
    mod = str(modality or "").strip().lower()
    meta = metadata_modality(labels=labels, recipe=recipe)
    if meta == "image":
        return "image"
    if meta == "text":
        if mod == "image" or name_suggests_image_model(model_id):
            return "text"
        return None
    # No server metadata: honour an explicit modality, then the name heuristic.
    if mod == "image":
        return "image"
    if mod in _NON_IMAGE_MODALITIES:
        if mod == "text" and name_suggests_image_model(model_id):
            return "text"
        return None
    if name_suggests_image_model(model_id):
        return "image"
    return None


def metadata_from_entry(entry) -> dict:
    """Extract the classification and fingerprint fields from one `/v1/models`
    entry (Lemonade-style `labels`/`recipe`, plus size/context/digest)."""
    if not isinstance(entry, dict):
        return {}
    meta: dict = {}
    labels = entry.get("labels")
    if isinstance(labels, (list, tuple)):
        clean = [str(x).strip() for x in labels if str(x or "").strip()]
        if clean:
            meta["labels"] = clean
    elif labels:
        text = str(labels).strip()
        if text:
            meta["labels"] = text
    recipe = entry.get("recipe")
    if recipe:
        meta["recipe"] = str(recipe).strip()
    modality = entry.get("modality")
    if modality:
        meta["modality"] = str(modality).strip().lower()

    def _int(value) -> int:
        try:
            return int(value or 0)
        except (TypeError, ValueError):
            return 0

    size = entry.get("size_bytes")
    if size is not None:
        n = _int(size)
        if n > 0:
            meta["size_bytes"] = n
    elif entry.get("size") is not None:
        try:
            n = int(float(entry["size"]) * (1024 ** 3))
        except (TypeError, ValueError):
            n = 0
        if n > 0:
            meta["size_bytes"] = n
    ctx = (entry.get("context_length") or entry.get("max_context_length")
           or entry.get("max_context_window"))
    n_ctx = _int(ctx)
    if n_ctx > 0:
        meta["context_length"] = n_ctx
    digest = (entry.get("digest") or entry.get("model_digest")
              or entry.get("sha256") or "")
    if digest:
        meta["digest"] = str(digest).strip()
    quant = entry.get("quantization") or entry.get("quant") or ""
    if quant:
        meta["quantization"] = str(quant).strip().lower()
    resolved = entry.get("resolved_model") or entry.get("canonical_model")
    if resolved:
        meta["resolved_model"] = str(resolved).strip()
    return meta


def metadata_from_payload(payload) -> dict[str, dict]:
    """`{model_id: metadata}` from a `/v1/models`-shaped JSON payload."""
    if isinstance(payload, list):
        entries = [e for e in payload if isinstance(e, dict)]
    elif isinstance(payload, dict):
        raw = payload.get("data")
        if raw is None:
            raw = payload.get("models")
        if isinstance(raw, dict):
            raw = [raw]
        entries = [e for e in raw if isinstance(e, dict)] if isinstance(
            raw, list) else []
        if not entries:
            entries = [payload]
    else:
        return {}
    out: dict[str, dict] = {}
    for entry in entries:
        mid = str(entry.get("id") or entry.get("model")
                  or entry.get("name") or "").strip()
        if not mid:
            continue
        meta = metadata_from_entry(entry)
        if meta:
            out.setdefault(mid, {}).update(meta)
        else:
            out.setdefault(mid, {})
    return out


def fetch_server_models_metadata(base_url: str, *, headers=None,
                                 timeout: float = 2.0) -> dict[str, dict]:
    """Best-effort GET of a server's model listing with its metadata intact.

    Reads `/v1/models` (or `/api/v1/models` for a root URL) and returns
    `{model_id: {labels, recipe, modality, size_bytes, ...}}`. Never raises:
    an unreachable endpoint or non-JSON reply yields `{}`."""
    base = str(base_url or "").strip().rstrip("/")
    if not base.startswith(("http://", "https://")):
        return {}
    if base.endswith("/v1") or base.endswith("/api/v1"):
        urls = [base + "/models"]
    else:
        urls = [base + "/v1/models", base + "/api/v1/models", base + "/models"]
    seen: set[str] = set()
    for url in urls:
        if url in seen:
            continue
        seen.add(url)
        try:
            resp = requests.get(url, headers=headers or None,
                                timeout=max(0.05, float(timeout or 2.0)))
        except Exception:
            continue
        try:
            if getattr(resp, "status_code", 0) != 200:
                continue
            try:
                payload = resp.json()
            except Exception:
                continue
            parsed = metadata_from_payload(payload)
            if parsed:
                return parsed
        finally:
            _close_quietly(resp)
    return {}


def fetch_server_model_metadata(base_url: str, model_id: str, *,
                                headers=None, timeout: float = 2.0) -> dict:
    """Best-effort metadata for one model id on `base_url` ({} when absent)."""
    mid = str(model_id or "").strip()
    if not mid:
        return {}
    found = fetch_server_models_metadata(base_url, headers=headers,
                                         timeout=timeout)
    if mid in found:
        return dict(found[mid])
    low = mid.lower()
    for key, value in found.items():
        if str(key).lower() == low:
            return dict(value)
    return {}


def _reconcile_legacy_modality(model: str, modality: str, labels, recipe,
                                base_url: str = "") -> tuple[str, object, object]:
    """Reconcile a legacy contradictory ``modality="image"`` badge when
    authoritative server metadata proves the model is a text/vision chat model.

    The explicit modality is still honoured whenever no contradicting metadata
    exists, so deliberate user image classifications are never overridden.
    Cached model-card metadata is consulted when the profile body carries no
    labels/recipe (e.g. pre-v0.9.2 configs and scan/import cards)."""
    mod = str(modality or "").strip()
    labs, rec = labels, recipe
    meta_mod = metadata_modality(labels=labs, recipe=rec)
    if mod.lower() == "image" and meta_mod is None:
        try:
            from . import modelcard
            cached = modelcard.server_metadata_for(base_url, model)
        except Exception:
            cached = {}
        if isinstance(cached, dict):
            if labs is None and cached.get("labels") is not None:
                labs = cached.get("labels")
            if not rec and cached.get("recipe"):
                rec = cached.get("recipe")
            meta_mod = metadata_modality(labels=labs, recipe=rec)
    if mod.lower() == "image" and meta_mod == "text":
        mod = "text"
    return mod, labs, rec


def _classify_profile_image(cfg, model: str, modality: str, labels, recipe,
                            base_url: str, *, probe_server: bool = False,
                            timeout: float = 1.0) -> bool:
    """Classify one profile after filling metadata gaps.

    Explicit profile metadata always wins. When it is absent the cached
    model-card metadata is consulted, and callers that are about to contact
    the endpoint anyway (calibration) can pass ``probe_server=True`` so live
    authoritative labels/recipe veto an image-looking model name. Only a
    metadata-free endpoint falls through to the model-id heuristic.
    """
    if metadata_modality(labels=labels, recipe=recipe) is None:
        cached: dict = {}
        if model and base_url:
            try:
                from . import modelcard
                cached = modelcard.server_metadata_for(base_url, model)
            except Exception:
                cached = {}
        live: dict = {}
        if probe_server and model and base_url:
            headers = None
            try:
                from .llm import _api_key
                key = _api_key(cfg) or ""
                if key:
                    headers = {"Authorization": f"Bearer {key}"}
            except Exception:
                headers = None
            try:
                live = fetch_server_model_metadata(
                    base_url, model, headers=headers, timeout=timeout)
            except Exception:
                live = {}
        # Live server metadata is freshest; the cached card fills any gap.
        for source in (live, cached):
            if not isinstance(source, dict):
                continue
            if labels is None and source.get("labels") is not None:
                labels = source.get("labels")
            if not recipe and source.get("recipe"):
                recipe = source.get("recipe")
            if metadata_modality(labels=labels, recipe=recipe) is not None:
                break
    modality, labels, recipe = _reconcile_legacy_modality(
        model, modality, labels, recipe, base_url)
    return is_image_model(model, labels=labels, recipe=recipe,
                          modality=modality or None)


def profile_is_image_model(cfg, name: str | None = None, *,
                           probe_server: bool = False,
                           timeout: float = 1.0) -> bool:
    """True when profile `name` (the active profile when None) is an image
    generator, from its `modality`, server labels/recipe, and `model` (or the
    top-level config). A legacy explicit ``modality="image"`` contradicted by
    authoritative server metadata (labels/recipe or a cached metadata card) is
    reconciled to text; with no contradicting metadata it is preserved.

    ``probe_server=True`` is opt-in (calibration dispatch): when the profile
    and cached card carry no labels/recipe, one bounded GET of the endpoint's
    `/models` listing supplies authoritative metadata before the name
    heuristic is considered. Rendering/listing callers keep the no-network
    default."""
    if name is None:
        name = str(getattr(cfg, "active_profile", "") or "")
    profiles = getattr(cfg, "profiles", None) or {}
    body = profiles.get(name) if isinstance(profiles, dict) else None
    if isinstance(body, dict):
        modality = str(body.get("modality", "") or "").strip()
        model = str(body.get("model", "") or "")
        if modality or model:
            base_url = str(
                body.get("base_url") or getattr(cfg, "base_url", "") or "")
            return _classify_profile_image(
                cfg, model, modality, body.get("labels"), body.get("recipe"),
                base_url, probe_server=probe_server, timeout=timeout)
    modality = str(getattr(cfg, "modality", "") or "").strip()
    model = str(getattr(cfg, "model", "") or "")
    base_url = str(getattr(cfg, "base_url", "") or "")
    return _classify_profile_image(
        cfg, model, modality, getattr(cfg, "labels", None),
        getattr(cfg, "recipe", None), base_url,
        probe_server=probe_server, timeout=timeout)


def _profile_cfg(cfg, name: str):
    """A Config copy with profile `name` applied (via the roles helper, so the
    tier preset, coercion and hosted-ness are re-derived). Image profiles
    bypass the text model-policy resolver (WP-9702)."""
    try:
        from . import roles
        derived = roles.derive_config(cfg, name, bypass_text_policy=True)
        if derived is not None:
            return derived
    except Exception:
        pass
    new = copy.copy(cfg)
    body = (getattr(cfg, "profiles", None) or {}).get(name) or {}
    if isinstance(body, dict):
        for key, value in body.items():
            setattr(new, key, value)
    new.active_profile = name
    return new


def _image_profile_rank(cfg, name: str) -> int:
    """Rank a configured image profile: 0 = not an image generator, 1 =
    name-heuristic only, 2 = metadata-verified (explicit `modality = "image"`
    or authoritative server `labels`/`recipe`)."""
    if not profile_is_image_model(cfg, name):
        return 0
    profiles = getattr(cfg, "profiles", None) or {}
    body = profiles.get(name) if isinstance(profiles, dict) else None
    if isinstance(body, dict):
        modality = str(body.get("modality", "") or "").strip().lower()
        if modality == "image":
            return 2
        meta = metadata_modality(labels=body.get("labels"),
                                 recipe=body.get("recipe"))
        if meta == "image":
            return 2
    return 1


def _find_image_profile_name(cfg, explicit: str | None = None) -> str | None:
    """The image profile's NAME (no config derivation, no network).

    Resolution order: explicit `--profile` -> `cfg.image_profile` -> the
    active profile when it is an image generator -> metadata-verified image
    profiles (`labels=["image"]` / `recipe="sd-cpp"` / explicit modality) ->
    heuristic-only name matches. Dispatches therefore never silently pick a
    different image-named profile from merged config over the active one.
    """
    profiles = getattr(cfg, "profiles", None) or {}
    if explicit:
        name = str(explicit).strip()
        return name if name and name in profiles else None
    image_profile = str(getattr(cfg, "image_profile", "") or "").strip()
    if image_profile and image_profile in profiles:
        return image_profile
    active = str(getattr(cfg, "active_profile", "") or "").strip()
    if active and active in profiles and profile_is_image_model(cfg, active):
        return active
    best: str | None = None
    best_rank = 0
    for name in profiles:
        rank = _image_profile_rank(cfg, name)
        if rank > best_rank:
            best = name
            best_rank = rank
            if rank >= 2:
                break
    return best


def has_image_profile(cfg) -> bool:
    """True when an image profile is configured (cheap, safe for `schema_for`):
    a named image profile exists, or the active config itself is one."""
    return _find_image_profile_name(cfg) is not None \
        or profile_is_image_model(cfg)


def find_image_profile(cfg, explicit: str | None = None):
    """(profile_name, Config) for the image profile to use, or (None, None).

    Resolution order: the explicit name -> `cfg.image_profile` -> the first
    profile in `cfg.profiles` that is an image model -> the active config
    itself when it already IS an image model.
    """
    name = _find_image_profile_name(cfg, explicit)
    if name is not None:
        return name, _profile_cfg(cfg, name)
    # No named profile: the active config may itself be an image model.
    if profile_is_image_model(cfg):
        return str(getattr(cfg, "active_profile", "") or "") or None, cfg
    return None, None


def _jpeg_size(data: bytes) -> tuple[int, int]:
    """(width, height) from a JPEG's SOF marker, or (0, 0)."""
    n = len(data)
    i = 2                                   # skip SOI
    while i + 4 <= n:
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker == 0xFF:                  # fill byte between markers
            i += 1
            continue
        if marker in (0x01, 0xD0, 0xD1, 0xD2, 0xD3, 0xD4, 0xD5, 0xD6, 0xD7):
            i += 2                          # standalone marker, no length
            continue
        if marker in (0xD8, 0xD9):
            i += 2
            continue
        if i + 4 > n:
            break
        seglen = int.from_bytes(data[i + 2:i + 4], "big")
        if seglen < 2:
            break
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                      0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            if i + 9 > n:
                break
            h = int.from_bytes(data[i + 5:i + 7], "big")
            w = int.from_bytes(data[i + 7:i + 9], "big")
            return w, h
        i += 2 + seglen
    return 0, 0


def _webp_size(data: bytes) -> tuple[int, int]:
    """(width, height) from a WebP container (VP8X, VP8L or VP8), or (0, 0)."""
    n = len(data)
    if n < 16:
        return 0, 0
    fourcc = data[12:16]
    if fourcc == b"VP8X" and n >= 30:
        w = int.from_bytes(data[24:27], "little") + 1
        h = int.from_bytes(data[27:30], "little") + 1
        return w, h
    if fourcc == b"VP8L" and n >= 25:
        bits = int.from_bytes(data[21:25], "little")
        return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
    if fourcc == b"VP8 " and n >= 26:
        bits = int.from_bytes(data[23:26], "little")
        return bits & 0x3FFF, (bits >> 14) & 0x3FFF
    return 0, 0


def sniff_image_format(data: bytes) -> tuple[str, int, int]:
    """(format, width, height) for PNG, JPEG, WebP or GIF bytes, else
    ("bin", 0, 0). Pure magic-byte + header parsing, no Pillow."""
    data = bytes(data or b"")
    if len(data) < 8:
        return "bin", 0, 0
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        if len(data) >= 24:
            return "png", int.from_bytes(data[16:20], "big"), \
                int.from_bytes(data[20:24], "big")
        return "png", 0, 0
    if data[:2] == b"\xff\xd8":
        w, h = _jpeg_size(data)
        return "jpg", w, h
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        w, h = _webp_size(data)
        return "webp", w, h
    if data[:6] in (b"GIF87a", b"GIF89a"):
        if len(data) >= 10:
            w = int.from_bytes(data[6:8], "little")
            h = int.from_bytes(data[8:10], "little")
            return "gif", w, h
        return "gif", 0, 0
    return "bin", 0, 0


def verify_png_asset(path: Path | str) -> str | None:
    """Validate that ``path`` is a real PNG: magic bytes plus plausible IHDR
    dimensions. Returns an error string, or None when it is a valid PNG.

    A 130-byte placeholder text file (or any non-PNG bytes, or a truncated
    header) fails this check instead of passing an existence/content
    verification that only looked at the path or a substring (WP-8103)."""
    p = Path(path)
    try:
        data = p.read_bytes()
    except OSError as exc:
        return f"cannot read {p}: {exc}"
    fmt, width, height = sniff_image_format(data)
    if fmt != "png":
        return (f"{p.name} is not a valid PNG: {len(data)} byte(s) that do "
                "not start with the PNG magic signature")
    if width <= 0 or height <= 0:
        return f"{p.name} has invalid PNG dimensions ({width}x{height})"
    return None


# ------------------------------------------------------ multimodal attachments
MAX_IMAGE_ATTACH_BYTES = 10 * 1024 * 1024
MAX_IMAGE_ATTACHMENTS = 4
ALLOWED_IMAGE_MIMES = ("image/png", "image/jpeg", "image/webp", "image/gif")
_FORMAT_TO_MIME = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "webp": "image/webp",
    "gif": "image/gif",
}


def _build_image_attachment(raw: bytes, name: str) -> dict:
    """Validate raw image bytes via magic-byte sniffing and size ceiling."""
    if not raw:
        raise ValueError("Image attachment is empty.")
    if len(raw) > MAX_IMAGE_ATTACH_BYTES:
        mb = len(raw) / (1024 * 1024)
        max_mb = MAX_IMAGE_ATTACH_BYTES // (1024 * 1024)
        raise ValueError(
            f"Image '{name}' is too large ({mb:.1f} MB; max {max_mb} MB)."
        )
    fmt, width, height = sniff_image_format(raw)
    mime = _FORMAT_TO_MIME.get(fmt)
    if not mime or mime not in ALLOWED_IMAGE_MIMES:
        raise ValueError(
            f"Image '{name}' is not a supported PNG, JPEG, WebP, or GIF image."
        )
    return {
        "name": str(name or f"image.{fmt}").strip() or f"image.{fmt}",
        "kind": "image",
        "mime": mime,
        "data_b64": base64.b64encode(raw).decode("ascii"),
        "width": int(width),
        "height": int(height),
        "bytes": len(raw),
    }


def load_image_attachment(path: Path | str) -> dict:
    """Read, validate, and base64-encode a local image file for multimodal input.

    Raises FileNotFoundError if missing, ValueError if not a regular file,
    larger than MAX_IMAGE_ATTACH_BYTES, or invalid/unsupported magic bytes.
    """
    p = Path(path).expanduser()
    if not p.exists():
        raise FileNotFoundError(f"Image file not found: {p}")
    if not p.is_file():
        raise ValueError(f"Image path is not a file: {p}")
    size = p.stat().st_size
    if size > MAX_IMAGE_ATTACH_BYTES:
        mb = size / (1024 * 1024)
        max_mb = MAX_IMAGE_ATTACH_BYTES // (1024 * 1024)
        raise ValueError(
            f"Image '{p.name}' is too large ({mb:.1f} MB; max {max_mb} MB)."
        )
    raw = p.read_bytes()
    return _build_image_attachment(raw, p.name)


def normalize_image_attachment(item: dict) -> dict:
    """Validate and normalize an image attachment dict (from GUI/API/TUI).

    Accepts dicts with `data_b64`, `data_url`, `url` (data: URI), or `path`.
    Enforces magic bytes via `sniff_image_format()` and `MAX_IMAGE_ATTACH_BYTES`.
    """
    if not isinstance(item, dict):
        raise ValueError("Image attachment must be a JSON object.")
    name = str(item.get("name") or "").strip()
    b64_raw = item.get("data_b64")
    if not b64_raw:
        data_url = item.get("data_url") or item.get("url")
        if isinstance(data_url, str) and data_url.startswith("data:"):
            b64_raw = data_url
    if not b64_raw and item.get("path"):
        out = load_image_attachment(item["path"])
        if name:
            out["name"] = name
        return out
    if not isinstance(b64_raw, str) or not b64_raw.strip():
        raise ValueError(f"Image attachment '{name or 'image'}' has no image data.")
    payload = b64_raw.strip()
    if payload.startswith("data:"):
        header, sep, body = payload.partition(",")
        if not sep or ";base64" not in header.lower():
            raise ValueError(f"Image attachment '{name or 'image'}' is not a base64 data URL.")
        payload = body.strip()
    # Quick upper-bound check before allocating decoded bytes (~4/3 expansion).
    if len(payload) > (MAX_IMAGE_ATTACH_BYTES * 4 // 3) + 64:
        max_mb = MAX_IMAGE_ATTACH_BYTES // (1024 * 1024)
        raise ValueError(
            f"Image '{name or 'image'}' exceeds the {max_mb} MB attachment limit."
        )
    try:
        raw = base64.b64decode(payload, validate=True)
    except (ValueError, TypeError) as e:
        raise ValueError(
            f"Image '{name or 'image'}' contains invalid base64 data."
        ) from e
    return _build_image_attachment(raw, name or "image")


def normalize_image_attachments(items) -> list[dict]:
    """Validate a sequence of image attachment dicts and enforce MAX_IMAGE_ATTACHMENTS."""
    if not items:
        return []
    if not isinstance(items, (list, tuple)):
        raise ValueError("Image attachments must be a list.")
    if len(items) > MAX_IMAGE_ATTACHMENTS:
        raise ValueError(
            f"Too many image attachments ({len(items)}; max {MAX_IMAGE_ATTACHMENTS})."
        )
    return [normalize_image_attachment(item) for item in items]


def make_multimodal_content(text: str, images: list[dict] | None) -> str | list[dict]:
    """Return plain `text` when `images` is empty (byte-identical for text-only
    tasks), or an OpenAI-compatible multimodal content array when non-empty."""
    if not images:
        return text
    parts: list[dict] = [{"type": "text", "text": text}]
    for img in images:
        if not isinstance(img, dict):
            continue
        mime = str(img.get("mime") or "image/png").strip()
        b64 = str(img.get("data_b64") or "").strip()
        if not b64:
            continue
        parts.append({
            "type": "image_url",
            "image_url": {"url": f"data:{mime};base64,{b64}"},
        })
    return parts if len(parts) > 1 else text


def image_part_mime(part: dict) -> str:
    """Extract the MIME type from an OpenAI `image_url` or Anthropic `image` part."""
    if not isinstance(part, dict):
        return "image/unknown"
    ptype = part.get("type")
    if ptype == "image_url":
        url = str((part.get("image_url") or {}).get("url") or "")
        if url.startswith("data:"):
            head = url[5:].split(";", 1)[0].strip()
            if head:
                return head
        return "image/unknown"
    if ptype == "image":
        src = part.get("source") or {}
        if isinstance(src, dict) and src.get("media_type"):
            return str(src["media_type"])
    return "image/unknown"


def sanitize_multimodal_content(content):
    """Replace embedded base64 image parts with lightweight `[image: <mime>]`
    placeholders for logs, trajectories, and previews. Plain strings pass through."""
    if not isinstance(content, list):
        return content
    out: list = []
    for part in content:
        if isinstance(part, dict) and part.get("type") in ("image_url", "image"):
            mime = image_part_mime(part)
            out.append({"type": "text", "text": f"[image: {mime}]"})
        else:
            out.append(part)
    return out


def images_endpoint(base_url: str) -> str:
    """`<base_url>/images/generations`, normalised for `/v1` and `/api/v1`
    roots (and idempotent when the path is already the full endpoint)."""
    base = str(base_url or "").strip().rstrip("/")
    if base.endswith("/images/generations"):
        return base
    return base + "/images/generations"


def _fetch_image_bytes(url: str, base_url: str, timeout: float) -> bytes:
    """Fetch an image `url` returned by the endpoint, loopback-safe.

    The image server may hand back a URL on its own host (loopback or LAN), so
    that host is always allowed; a different loopback/private host is refused
    (an image response must not become an SSRF probe of the user's network).
    Public hosts are reached normally. Returns b"" on any refusal/failure."""
    raw = str(url or "").strip().strip("`\"'")
    if not raw:
        return b""
    try:
        host = (urlparse(raw).hostname or "").lower()
        base_host = (urlparse(str(base_url or "")).hostname or "").lower()
    except ValueError:
        return b""
    if not host or (urlparse(raw).scheme or "").lower() not in ("http", "https"):
        return b""
    if host != base_host and security.is_private_host(host):
        return b""                          # SSRF guard: never a private host
    try:
        resp = requests.get(raw, timeout=timeout,
                            headers={"User-Agent": "pedacito-imagegen/1.0"})
    except requests.exceptions.RequestException:
        return b""
    if getattr(resp, "status_code", 0) != 200:
        return b""
    content = resp.content
    resp.close()
    return bytes(content or b"")


_SETUP_MSG = (
    "No image-generation profile is configured. Add one to your config with "
    "`modality = \"image\"`, for example:\n\n"
    "  [profiles.flux]\n"
    "  base_url = \"http://localhost:8001/v1\"\n"
    "  model = \"flux-schnell\"\n"
    "  modality = \"image\"\n\n"
    "Then set `image_profile = \"flux\"` (or select it with --profile). Image "
    "generation is opt-in: set `allow_image_gen = true` to expose the "
    "generate_image tool to the agent."
)

# GUI/API preset: append deterministic seamless-texture guidance so a
# generated material tiles edge-to-edge instead of ending in a visible frame.
SEAMLESS_TEXTURE_GUIDANCE = (
    "seamless tileable texture, edge-to-edge, no visible borders or seams, "
    "repeating pattern, seamlessly wrapping edges"
)
IMAGE_PRESETS = {
    "seamless": SEAMLESS_TEXTURE_GUIDANCE,
    "seamless_texture": SEAMLESS_TEXTURE_GUIDANCE,
    "seamless_tileable_texture": SEAMLESS_TEXTURE_GUIDANCE,
    "tileable_texture": SEAMLESS_TEXTURE_GUIDANCE,
}

# A server out-of-memory response after a resident LLM hogged the same GPU.
_VRAM_FAILURE_TOKENS = (
    "out of memory", "out-of-memory", "outofmemory", "oom", "cuda out",
    "cuda error", "hip error", "vram", "failed to allocate",
    "memory allocation", "not enough memory", "insufficient memory",
)


def apply_image_preset(prompt: str, preset: str = "") -> str:
    """Return `prompt` with a named preset's guidance appended exactly once.

    Unknown/empty presets leave the prompt byte-identical. The seamless preset
    teaches the diffusion model to make a texture whose opposite edges meet,
    which is what the GUI's 2x2 preview then checks."""
    text = str(prompt or "")
    key = str(preset or "").strip().lower().replace("-", "_").replace(" ", "_")
    guidance = IMAGE_PRESETS.get(key)
    if not guidance:
        return text
    lowered = text.lower()
    if guidance.lower() in lowered or "seamless tileable" in lowered:
        return text
    if not text.strip():
        return guidance
    return text.rstrip().rstrip(",.") + ". " + guidance


_DETERMINISTIC_IMAGE_ERROR_CODES = frozenset({
    "unsupported_operation", "model_load_error",
})


def _image_error_fields(resp) -> tuple[str, str, str, object]:
    """Best-effort `(code, type, message, payload)` from a server response."""
    payload = None
    try:
        payload = resp.json()
    except Exception:
        payload = None
    code = err_type = message = ""
    if isinstance(payload, dict):
        err = payload.get("error")
        if isinstance(err, dict):
            code = str(err.get("code") or "").strip().lower()
            err_type = str(err.get("type") or "").strip().lower()
            message = str(err.get("message") or err.get("detail") or "")
        elif isinstance(err, str):
            message = err
        if not code:
            code = str(payload.get("code") or "").strip().lower()
        if not err_type:
            err_type = str(payload.get("type") or "").strip().lower()
        if not message:
            message = str(payload.get("message") or "")
    # Lemonade sometimes puts the code only in `type` and vice versa.
    if not code:
        code = err_type
    if not err_type:
        err_type = code
    return code, err_type, message, payload


def _is_deterministic_image_error(resp) -> bool:
    """True for a deterministic backend rejection that must never be retried
    as VRAM contention or annotated with a VRAM hint."""
    code, err_type, message, _payload = _image_error_fields(resp)
    hay = " ".join((code, err_type, message)).lower()
    if any(token in hay for token in _DETERMINISTIC_IMAGE_ERROR_CODES):
        return True
    if "not supported by gpu" in hay or "llama-server failed to start" in hay:
        return True
    if "failed to load model" in hay and not any(
            token in hay for token in _VRAM_FAILURE_TOKENS):
        return True
    try:
        text = str(getattr(resp, "text", "") or "").lower()
    except Exception:
        text = ""
    return any(token in text for token in _DETERMINISTIC_IMAGE_ERROR_CODES)


def _looks_like_vram_failure(resp) -> bool:
    """True for an error response whose body names VRAM/OOM pressure."""
    if _is_deterministic_image_error(resp):
        return False
    try:
        status = int(getattr(resp, "status_code", 0) or 0)
    except (TypeError, ValueError):
        return False
    if status not in (400, 500, 502, 503, 507):
        return False
    try:
        text = str(getattr(resp, "text", "") or "").lower()
    except Exception:
        return False
    if any(token in text for token in _VRAM_FAILURE_TOKENS):
        return True
    _code, _type, message, _payload = _image_error_fields(resp)
    return any(token in message.lower() for token in _VRAM_FAILURE_TOKENS)


# B-32: a local image server under VRAM pressure can answer a raw HTTP 500
# (or a 200/400 wrapping "generate_image returned no results") with NO OOM
# token in the body. That is still contention, and deserves one eviction +
# short wait + retry before surfacing an actionable error.
_VRAM_RETRY_WAIT_S = 2.0


def _looks_like_vram_contention(resp) -> bool:
    """True ONLY for an OOM/VRAM-token reply, an explicit "no results"
    message, or an HTTP-200 empty-results reply. Deterministic backend errors
    (`unsupported_operation`, `model_load_error`) and other raw HTTP 500s are
    never misclassified as VRAM contention. Only used for LOCAL servers."""
    if _is_deterministic_image_error(resp):
        return False
    try:
        status = int(getattr(resp, "status_code", 0) or 0)
    except (TypeError, ValueError):
        return False
    if _looks_like_vram_failure(resp):
        return True
    try:
        text = str(getattr(resp, "text", "") or "").lower()
    except Exception:
        text = ""
    _code, _type, message, payload = _image_error_fields(resp)
    hay = (text + " " + message).lower()
    if any(token in hay for token in _VRAM_FAILURE_TOKENS):
        return True
    if "no results" in hay:
        return True
    if status == 200:
        if not isinstance(payload, dict):
            try:
                payload = resp.json()
            except Exception:
                return False
        data = payload.get("data") if isinstance(payload, dict) else None
        if isinstance(data, list) and not data:
            return True
    return False


def _close_quietly(resp) -> None:
    try:
        close = getattr(resp, "close", None)
        if callable(close):
            close()
    except Exception:
        pass


def _post_cancellable(endpoint: str, headers: dict, payload: dict,
                      timeout: float, cancel_event):
    """POST with a hard wall-clock timeout and Stop-event cancellation.

    `requests` has no cross-thread abort. The request therefore runs on a
    daemon worker while the caller watches the deadline and the session's
    cancel event; on Stop (or timeout) the response is closed when it exists
    and `ImageGenError` is raised immediately, so an agent's Stop never hangs
    on a slow diffusion server."""
    result: dict = {}

    def _work():
        try:
            result["resp"] = requests.post(endpoint, headers=headers,
                                           json=payload, timeout=timeout)
        except BaseException as exc:                # noqa: BLE001 - hand off
            result["exc"] = exc

    worker = threading.Thread(target=_work, name="imagegen-post", daemon=True)
    worker.start()
    limit = float(timeout or 0)
    deadline = (time.monotonic() + max(0.1, limit)) if limit > 0 else None
    while True:
        if cancel_event is not None:
            try:
                if hasattr(cancel_event, "is_set"):
                    cancelled = bool(cancel_event.is_set())
                elif callable(cancel_event):
                    cancelled = bool(cancel_event())
                else:
                    cancelled = False
            except Exception:
                cancelled = False
            if cancelled:
                _close_quietly(result.get("resp"))
                raise ImageGenError(
                    "image generation cancelled (Stop pressed)")
        if deadline is None:
            remaining = 0.05
        else:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _close_quietly(result.get("resp"))
                raise ImageGenError(
                    f"image generation timed out after {limit:.0f}s")
        worker.join(min(0.05, max(0.0, remaining)))
        if not worker.is_alive():
            break
    exc = result.get("exc")
    if exc is not None:
        raise ImageGenError(
            "image endpoint request failed: "
            f"{type(exc).__name__}: {str(exc)[:200]}")
    return result.get("resp")


def _slug(prompt: str) -> str:
    """A filename-safe slug of the prompt, for the default output name."""
    s = re.sub(r"[^A-Za-z0-9]+", "-", str(prompt or "").lower()).strip("-")
    return s[:40] or "image"


def _validate_image_destination(cfg, resolved_root: Path, dest: Path,
                                rel: str, *, output_path_supplied: bool) -> None:
    """Apply the write-policy, sensitive-path, and protected-path gates to a
    resolved image destination. Both the route and `generate_image` call this
    BEFORE any network request so refused paths fail fast. `.pedacito/images/`
    is the GUI's generated-image area and stays allowed (it is not VCS state
    written by the model)."""
    from . import policy as policy_mod
    from . import safety
    try:
        d = policy_mod.enforce(cfg, "write", rel, root=resolved_root)
    except Exception as exc:
        raise ImageGenError(f"policy evaluation error (write): {exc}")
    if d is not None and d.decision == "deny":
        raise ImageGenError(f"refused by policy ({d.matched_rule}): {d.reason}")
    allowed, why = security.check_sensitive_write(
        resolved_root, rel, action="write")
    if not allowed:
        raise ImageGenError(f"refused: {why}")
    if output_path_supplied:
        low = rel.replace("\\", "/").lower()
        if not low.startswith(".pedacito/images/"):
            why = safety.is_protected(rel, cfg)
            if why:
                raise ImageGenError(f"refused: {why}")


def _check_output_destination(dest: Path) -> None:
    """Fail fast when `dest` cannot be used as a file path (for example it is
    an existing directory, or one of its ancestors is a regular file). Called
    before any network request so an invalid save path never triggers an
    image generation."""
    if dest.exists() and dest.is_dir():
        raise ImageGenError(
            f"invalid image output path {dest}: it is a directory; choose a "
            "file path (for example --out image.png)")
    parent = dest.parent
    while True:
        if parent.exists():
            if not parent.is_dir():
                raise ImageGenError(
                    f"invalid image output path {dest}: parent {parent} is "
                    "not a directory")
            return
        nxt = parent.parent
        if nxt == parent:
            return
        parent = nxt


def generate_image(cfg, prompt: str, *, output_path=None, size="", steps=0,
                   cfg_scale=None, seed=None, negative_prompt="", profile=None,
                   root=None, timeout=None, user_out: bool = False,
                   cancel_event=None) -> dict:
    """Generate one image and write it into the workspace (or `output_path`).

    Returns `{ok, path, rel_path, format, width, height, bytes, elapsed_s,
    model, profile, base_url, prompt, vram_handoff, retried}`. Raises
    `ImageGenError` when no image profile is configured, the endpoint returns
    no image, the hard timeout expires, `cancel_event` is set, or the server
    keeps failing after the one VRAM-handoff retry; a path outside `root`
    raises `security.SecurityError`.

    ``user_out=True`` (the CLI's explicit ``--out``) trusts the user's path:
    an absolute path or a parent directory is written verbatim. The
    model-called ``generate_image`` tool never sets it, so its output stays
    inside `root` via ``resolve_safe_path``.
    """
    from .llm import _api_key, _is_local_server

    profile_name, pcfg = find_image_profile(cfg, explicit=profile)
    if pcfg is None:
        raise ImageGenError(_SETUP_MSG)

    if root is None:
        root = getattr(cfg, "_root", None) or Path.cwd()
    resolved_root = Path(root).expanduser().resolve()

    model = str(getattr(pcfg, "model", "") or "").strip()
    base_url = str(getattr(pcfg, "base_url", "") or "").strip()
    if not model or not base_url:
        raise ImageGenError(
            "The image profile is missing a model id or base_url. Set both in "
            f"the [profiles.{profile_name}] table (model and base_url).")

    # Resolve and validate an explicit output path BEFORE eviction probes or
    # the image POST, so a refused or unwritable path never makes the server
    # generate an image only to discard it.
    early_dest = None
    early_rel = ""
    if output_path:
        if user_out:
            # Explicit CLI --out: honor an absolute path (or one relative to
            # the current directory / parent dir); the model-called tool never
            # reaches this branch.
            out_p = Path(str(output_path)).expanduser()
            early_dest = (out_p.resolve() if out_p.is_absolute()
                          else (resolved_root / out_p).resolve())
            try:
                early_rel = early_dest.relative_to(resolved_root).as_posix()
            except ValueError:
                early_rel = str(early_dest)
        else:
            early_dest = security.resolve_safe_path(resolved_root,
                                                    str(output_path))
            try:
                early_rel = early_dest.relative_to(resolved_root).as_posix()
            except ValueError:
                early_rel = str(early_dest)
            _validate_image_destination(
                cfg, resolved_root, early_dest, early_rel,
                output_path_supplied=True)
        _check_output_destination(early_dest)

    try:
        local_server = bool(_is_local_server(pcfg))
    except Exception:
        local_server = False
    auto_evict = bool(getattr(pcfg, "auto_evict_servers", True))

    # A local image server shares the GPU with the chat server(s): evict any
    # other resident local model first (best-effort, never fatal). Every
    # confirmed eviction invalidates the readiness/tokenizer cache per
    # readiness_invalidation_contract.md.
    other_eviction = None
    if auto_evict and local_server:
        try:
            from . import servers
            other_eviction = servers.evict_other_local_servers(
                str(getattr(pcfg, "active_profile", "") or "") or base_url,
                pcfg)
        except Exception:
            other_eviction = None
    if other_eviction:
        try:
            from . import roles
            roles._invalidate_evictions(other_eviction.get("evicted"),
                                        reason="unload")
        except Exception:
            pass

    # Lemonade can keep a text LLM resident on the very same endpoint. Its
    # weights are still in VRAM when the diffusion recipe starts, which is the
    # classic in-process OOM handoff failure. Evict that resident set first.
    vram_handoff = ""
    same_server_eviction = None
    if auto_evict and local_server:
        try:
            from . import servers
            same_server_eviction = servers.evict_resident_llms_for_image(
                base_url, model, pcfg)
            if same_server_eviction.get("evicted"):
                vram_handoff = str(
                    same_server_eviction.get("message") or "")
        except Exception:
            same_server_eviction = None
    if same_server_eviction:
        try:
            from . import roles
            roles._invalidate_evictions(same_server_eviction.get("evicted"),
                                        reason="unload")
        except Exception:
            pass

    # D14 / H7: the model-called image tool is gated by the unified policy
    # engine (network to the image endpoint, write to the output path). The
    # CLI (`user_out`) is the user's own action and stays ungated.
    if not user_out:
        from . import policy as policy_mod
        try:
            host = (urlparse(base_url).hostname or "") or base_url
            d = policy_mod.enforce(cfg, "network", host, root=resolved_root)
        except Exception as exc:
            raise ImageGenError(f"policy evaluation error (network): {exc}")
        if d is not None and d.decision == "deny":
            raise ImageGenError(
                f"refused by policy ({d.matched_rule}): {d.reason}")

    size = str(size or "").strip() \
        or str(getattr(pcfg, "image_default_size", "") or "").strip()
    steps = int(steps or 0) or int(getattr(pcfg, "image_default_steps", 0) or 0)
    timeout = float(timeout) if timeout else \
        float(getattr(pcfg, "timeout", 0) or 120.0)

    endpoint = images_endpoint(base_url)
    headers = {"Content-Type": "application/json"}
    key = _api_key(pcfg)
    if key:
        headers["Authorization"] = f"Bearer {key}"

    body: dict = {"model": model, "prompt": str(prompt or ""),
                  "n": 1, "response_format": "b64_json"}
    if size:
        body["size"] = size
    if steps:
        body["steps"] = steps
    if cfg_scale is not None:
        body["cfg_scale"] = cfg_scale
    if seed is not None:
        body["seed"] = seed
    if negative_prompt:
        body["negative_prompt"] = negative_prompt

    t0 = time.time()

    def _post(payload: dict):
        return _post_cancellable(endpoint, headers, payload, timeout,
                                 cancel_event)

    vram_retried = False

    def _vram_retry(suffix: str = "") -> None:
        """One eviction + retry after the server answered with an OOM (or,
        B-32, a raw contention failure with no OOM token)."""
        nonlocal vram_handoff, vram_retried
        if vram_retried:
            return
        vram_retried = True
        message = ""
        if auto_evict and local_server:
            try:
                from . import servers
                info = servers.evict_resident_llms_for_image(
                    base_url, model, pcfg)
                message = str((info or {}).get("message") or "")
            except Exception:
                message = ""
        suffix = suffix or "retried once after an out-of-memory response"
        vram_handoff = f"{message}; {suffix}" if message else (
            f"VRAM handoff: {suffix}")

    resp = _post(body)
    if _looks_like_vram_failure(resp):
        _vram_retry()
        resp = _post(body)
    if resp.status_code in (400, 422) and any(
            k in body for k in ("steps", "cfg_scale", "seed",
                                "negative_prompt", "response_format")):
        # A server that rejects the local-only keys gets one stripped retry.
        stripped = {k: v for k, v in body.items()
                    if k not in ("steps", "cfg_scale", "seed",
                                 "negative_prompt", "response_format")}
        resp = _post(stripped)
        if _looks_like_vram_failure(resp) and not vram_retried:
            _vram_retry()
            resp = _post(stripped)
    # B-32: a raw 500 / "returned no results" / HTTP-200-empty-data reply on
    # a LOCAL server is VRAM contention even without an OOM token: evict the
    # resident text model once more, wait briefly for the lease to free, and
    # retry once before failing.
    if local_server and not vram_retried \
            and _looks_like_vram_contention(resp):
        _vram_retry("retried once after a VRAM-contention response "
                    "(HTTP 500 / empty results)")
        time.sleep(_VRAM_RETRY_WAIT_S)
        resp = _post(body)

    if resp.status_code != 200:
        deterministic_error = _is_deterministic_image_error(resp)
        try:
            detail = str(resp.text or "")[:2000]
        except Exception:
            detail = ""
        if not detail:
            try:
                _c, _t, _m, _payload = _image_error_fields(resp)
                if _payload is not None:
                    import json as _json
                    detail = _json.dumps(_payload, ensure_ascii=False)[:2000]
                elif _m:
                    detail = _m[:2000]
            except Exception:
                detail = ""
        if vram_handoff and not deterministic_error:
            detail = f"{detail}; {vram_handoff}"
        if local_server and not deterministic_error and (
                _looks_like_vram_failure(resp)
                or _looks_like_vram_contention(resp)
                or vram_retried):
            detail += ("; the image model may not fit in free VRAM while "
                       "another model is resident -- wait for the lease to "
                       "free or evict the resident text model, then retry "
                       "(or use a smaller image model/size)")
        raise ImageGenError(
            f"image endpoint returned HTTP {resp.status_code} "
            f"for '{model}': {detail}")

    try:
        payload = resp.json()
    except Exception:
        raise ImageGenError("image endpoint returned a non-JSON response")

    items = (payload or {}).get("data") or []
    item = items[0] if isinstance(items, list) and items else {}
    image_bytes = b""
    b64 = item.get("b64_json") if isinstance(item, dict) else None
    if b64:
        try:
            image_bytes = base64.b64decode(str(b64))
        except (ValueError, TypeError):
            image_bytes = b""
    if not image_bytes and isinstance(item, dict) and item.get("url"):
        image_bytes = _fetch_image_bytes(item.get("url"), base_url, timeout)

    if not image_bytes:
        if local_server:
            raise ImageGenError(
                "image endpoint returned no image data (no b64_json and no "
                "fetchable url). The image model likely does not fit in free "
                "VRAM while another model is resident: wait for the lease to "
                "free or evict the resident text model, then retry (or use a "
                "smaller image model/size).")
        raise ImageGenError(
            "image endpoint returned no image data (no b64_json and no "
            "fetchable url)")

    fmt, width, height = sniff_image_format(image_bytes)

    if output_path:
        dest = early_dest
        rel = early_rel
    else:
        ext = {"png": "png", "jpg": "jpg", "webp": "webp"}.get(fmt, "bin")
        name = f"{time.strftime('%Y%m%d-%H%M%S')}_{_slug(str(prompt or ''))}.{ext}"
        dest = security.resolve_safe_path(
            resolved_root, str(Path(".pedacito") / "images" / name))
        try:
            rel = dest.relative_to(resolved_root).as_posix()
        except ValueError:
            rel = str(dest)

    # H7: refuse to write the image bytes over a secret/credential path
    # (`.env`, `id_rsa`), a VCS/hook path (`.git/hooks/x`), or the trusted
    # policy file (`.pedacito/policy.toml`). Explicit paths were already
    # validated before the server call; the default stays under
    # `.pedacito/images/` (exempt from the protected-path guard).
    if not user_out and not early_dest:
        _validate_image_destination(
            cfg, resolved_root, dest, rel, output_path_supplied=bool(output_path))

    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        fileio.write_bytes(dest, image_bytes)
    except OSError as exc:
        raise ImageGenError(
            f"could not save generated image to {dest}: {exc}") from exc

    # W096: after LOCAL image generation, unload the diffusion weights and
    # re-warm the chat LLM so the conversation continues with context intact.
    # Only when the calling config is a chat model (not itself an image
    # profile) — a pure image-profile caller has no chat LLM to restore.
    # Best-effort: a failure never discards the generated image.
    rewind = None
    chat_client = None
    try:
        from . import session_ctx
        sess = session_ctx.current_session()
        if sess is not None:
            chat_client = getattr(sess, "client", None)
    except Exception:
        chat_client = None
    if local_server and not profile_is_image_model(cfg):
        try:
            from . import roles
            # Only re-warm an actual chat conversation; direct image calls
            # (CLI/API/calibration) have no session chat client and must not
            # make a stray text-LLM /chat request. The diffusion model is
            # still unloaded.
            rewind = roles.rewind_after_image(
                cfg, pcfg, chat_client=chat_client,
                cancel_event=cancel_event,
                rewarm=(chat_client is not None))
        except Exception:
            rewind = None

    return {
        "ok": True,
        "path": str(dest),
        "rel_path": rel,
        "format": fmt,
        "width": width,
        "height": height,
        "bytes": len(image_bytes),
        "elapsed_s": round(time.time() - t0, 3),
        "model": model,
        "profile": profile_name or "",
        "base_url": base_url,
        "prompt": str(prompt or ""),
        "vram_handoff": vram_handoff,
        "retried": bool(vram_retried),
        "same_server_eviction": same_server_eviction,
        "rewind": rewind,
    }
