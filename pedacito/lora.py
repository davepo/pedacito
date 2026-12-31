"""Optional local LoRA adapter helpers.

Kept stdlib-only so the config surface, discovery, the local request builder
and model-card fingerprinting can all share one compatibility predicate and
one deterministic adapter identity without importing a transport or a web
client.

The profile field is ``lora_adapter`` (empty = none). It is passed to a local
inference server only when that endpoint is compatible (llama.cpp /
llama-server, Lemonade, vLLM, or a generic local loopback/LAN server) and is
never sent to hosted APIs or the native Responses / Anthropic / Gemini
transports.
"""

from __future__ import annotations

import hashlib
import re
import threading
from pathlib import Path

# Canonical runtime labels that accept a per-request `lora_adapter` field.
COMPATIBLE_RUNTIMES = frozenset({"llamacpp", "lemonade", "vllm"})

# Known local runtimes whose request schema does not accept `lora_adapter`.
INCOMPATIBLE_LOCAL_RUNTIMES = frozenset({
    "ollama", "lmstudio", "strata", "avalon", "localmoe", "sglang",
    "koboldcpp", "tabbyapi", "mlx", "mlxlm", "textgenerationwebui",
    "oobabooga", "openwebui",
})

# Generic OpenAI-compatible labels: at a local endpoint these are treated as
# a generic local loopback/LAN server.
_GENERIC_RUNTIMES = frozenset({
    "", "openai", "openaicompatible", "openai-compatible", "compatible",
    "local", "custom", "generic", "localdense", "llamaserver",
})

_RUNTIME_ALIASES = {
    "llamacpp": "llamacpp",
    "llama": "llamacpp",
    "llamaserver": "llamacpp",
    "llamacppserver": "llamacpp",
    "lemonade": "lemonade",
    "lemond": "lemonade",
    "lemonadeserver": "lemonade",
    "vllm": "vllm",
    "vllmserver": "vllm",
    "ollama": "ollama",
    "lmstudio": "lmstudio",
    "lmstudioclient": "lmstudio",
    "strata": "strata",
    "avalon": "avalon",
    "localmoe": "localmoe",
    "localmoeserver": "localmoe",
    "sglang": "sglang",
    "koboldcpp": "koboldcpp",
    "tabbyapi": "tabbyapi",
    "mlx": "mlx",
    "mlxlm": "mlx",
    "openai": "openai",
    "openaicompatible": "openaicompatible",
    "compatible": "openaicompatible",
    "local": "local",
    "custom": "custom",
    "generic": "generic",
}

_HASH_CACHE: dict[tuple[str, int, int], str] = {}
_HASH_LOCK = threading.Lock()


def canonical_runtime_label(*labels) -> str:
    """The first recognised runtime label among `labels`, compacted."""
    for raw in labels:
        text = str(raw or "").strip().lower()
        if not text:
            continue
        compact = re.sub(r"[\s_.\-/]+", "", text)
        if compact in _RUNTIME_ALIASES:
            return _RUNTIME_ALIASES[compact]
        if compact.startswith("llama"):
            return "llamacpp"
        if "lemonade" in compact or compact == "lemond":
            return "lemonade"
        if compact.startswith("vllm"):
            return "vllm"
        if compact.startswith("lmstudio"):
            return "lmstudio"
        if compact.startswith("ollama"):
            return "ollama"
        return compact
    return ""


def runtime_supports_lora(runtime: str) -> bool:
    """True for a recognised LoRA-capable local runtime or a generic label."""
    r = canonical_runtime_label(runtime)
    if r in COMPATIBLE_RUNTIMES:
        return True
    if r in INCOMPATIBLE_LOCAL_RUNTIMES:
        return False
    return r in _GENERIC_RUNTIMES or not r


def lora_passthrough_supported(cfg) -> bool:
    """True when `cfg` targets a compatible local endpoint for `lora_adapter`.

    Requires a concrete local loopback/LAN endpoint (never a hosted or public
    URL, even when a local provider label is inherited) and a compatible
    server/provider label (llama.cpp/llama-server, Lemonade, vLLM, or a
    generic local server).
    """
    if cfg is None:
        return False
    try:
        if bool(getattr(cfg, "_hosted_server", False)):
            return False
        tier = str(getattr(cfg, "active_tier", "")
                   or getattr(cfg, "tier", "") or "").strip().lower()
        if tier == "hosted":
            return False
        base_url = str(getattr(cfg, "base_url", "") or "").strip()
        if not base_url:
            return False
        scope = "public"
        try:
            from .discovery import url_scope
            scope = url_scope(base_url)
        except Exception:
            from urllib.parse import urlparse
            host = (urlparse(base_url).hostname or "").lower()
            if host in ("localhost", "127.0.0.1", "0.0.0.0", "::1"):
                scope = "loopback"
        if scope not in ("loopback", "lan"):
            return False
        provider = str(getattr(cfg, "provider", "") or "").strip()
        server_kind = str(getattr(cfg, "server_kind", "") or "").strip()
        labels = [x for x in (server_kind, provider) if x]
        if not labels:
            return True
        canonical = [canonical_runtime_label(x) for x in labels]
        if any(c in INCOMPATIBLE_LOCAL_RUNTIMES for c in canonical):
            return False
        if any(c in COMPATIBLE_RUNTIMES for c in canonical):
            return True
        # Everything else at a loopback/LAN endpoint is a generic local
        # OpenAI-compatible server.
        return True
    except Exception:
        return False


def apply_lora_adapter_payload(cfg, payload):
    """Attach `lora_adapter` to a local chat-completions payload when allowed.

    Mutates and returns `payload` for convenience. A hosted/external endpoint,
    an incompatible local runtime, an empty adapter or a native
    Responses/Anthropic/Gemini transport leaves the payload untouched.
    """
    if not isinstance(payload, dict) or cfg is None:
        return payload
    value = str(getattr(cfg, "lora_adapter", "") or "").strip()
    if not value:
        return payload
    if bool(getattr(cfg, "openai_responses", False)):
        return payload
    provider = str(getattr(cfg, "provider", "") or "").strip().lower()
    if provider in ("anthropic", "gemini", "google", "openai-responses",
                    "responses"):
        return payload
    if not lora_passthrough_supported(cfg):
        return payload
    # Responses / Anthropic / Gemini use their own translated request bodies
    # and never accept this OpenAI-compatible extension field.
    try:
        from .llm.routing import _native_transport
        if _native_transport(cfg):
            return payload
    except Exception:
        return payload
    payload["lora_adapter"] = value
    return payload


def _file_sha256(path: Path, mtime_ns: int, size_bytes: int) -> str:
    key = (str(path), int(mtime_ns), int(size_bytes))
    with _HASH_LOCK:
        hit = _HASH_CACHE.get(key)
    if hit:
        return hit
    digest = ""
    try:
        h = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        digest = h.hexdigest()
    except OSError:
        digest = hashlib.sha256(
            f"{path}|{mtime_ns}|{size_bytes}".encode("utf-8")).hexdigest()
    with _HASH_LOCK:
        if len(_HASH_CACHE) > 512:
            _HASH_CACHE.clear()
        _HASH_CACHE[key] = digest
    return digest


def lora_adapter_fingerprint_value(value, *, root=None) -> str:
    """A stable identity string for a configured/advertised LoRA adapter.

    - Empty -> "".
    - A local file (the configured value itself, or an already-canonical
      identity) -> ``file:<identifier>|mtime_ns=<n>|size=<n>|sha256=<hex>``.
    - Anything else (a server-advertised adapter id) -> ``server:<id>``.

    The caller's raw identifier is preserved in the identity so moving or
    swapping an adapter changes the fingerprint; for a local file the mtime,
    size and content digest are included so editing or replacing the file at
    the same path also changes it.
    """
    raw = str(value or "").strip()
    if not raw:
        return ""
    if raw.startswith("file:") and "|mtime_ns=" in raw and "|sha256=" in raw:
        return raw
    if raw.startswith("server:") and "|mtime_ns=" not in raw \
            and "|sha256=" not in raw:
        return raw
    try:
        p = Path(raw).expanduser()
        if not p.is_absolute() and root:
            p = Path(root).expanduser() / p
        if p.exists() and p.is_file():
            st = p.stat()
            digest = _file_sha256(p, st.st_mtime_ns, st.st_size)
            return (f"file:{raw}|mtime_ns={int(st.st_mtime_ns)}"
                    f"|size={int(st.st_size)}|sha256={digest}")
    except (OSError, ValueError):
        pass
    return f"server:{raw}"


__all__ = [
    "COMPATIBLE_RUNTIMES",
    "INCOMPATIBLE_LOCAL_RUNTIMES",
    "apply_lora_adapter_payload",
    "canonical_runtime_label",
    "lora_adapter_fingerprint_value",
    "lora_passthrough_supported",
    "runtime_supports_lora",
]
