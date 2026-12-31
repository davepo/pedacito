"""Local-server lifecycle: model listing, warmup, tokenizer, probes."""
from __future__ import annotations

import base64
import copy
import json
import re
import sys
import threading
import time
from pathlib import Path
from urllib.parse import quote, urlparse

from ..caching import _load_mode_cache, _save_mode_cache
from ..diagnostics import (
    CONNECT_HELP,
    _GIB,
    _OOM_MARKERS,
    _always_thinks,
    _close,
    _hosted_sampling,
    _model_name,
    _omit_hosted_temp,
    _positive_int,
)
from ..errors import CancelledError, LLMError
from ..routing import _api_key, _is_local_server, _server_root, requests
from .base import request_scope
from ..tokens import (
    _PROBE_SCHEMA,
    _TOKENIZER_SAMPLE,
    extract_content,
    strip_reasoning,
)

READINESS_STATES = (
    "reachable",
    "listed",
    "resident",
    "generation_verified",
    "unverified_identity",
    "missing_model",
    "inaccessible",
    "wrong_served_model",
)

_DEFAULT_READINESS_TTL_S = 1800.0
_LIST_DISABLED_STATUSES = frozenset({404, 405, 501})
_CONTEXT_OOM_HINTS = tuple(_OOM_MARKERS) + (
    "vram",
    "kv cache",
    "context_length",
    "context length",
    "context window",
    "context size",
    "n_ctx",
    "exceeds the available context",
    "too many tokens",
    "failed to load model",
    "error loading model",
)

# HuggingFace hub cache GGUF layout (normalized to POSIX "/" and lowercase):
#   .../models--<org>--<repo>/snapshots/<hash>/[subdir/]<filename>.gguf
_HF_CACHE_GGUF_RE = re.compile(
    r"(?:^|/)models--([^/]+?)--([^/]+)/snapshots/[^/]+/(?:.+/)?([^/]+\.gguf)$"
)
# Multi-part GGUF shard suffix: -00001-of-00002
_GGUF_SHARD_SUFFIX_RE = re.compile(r"[-_]\d{5}-of-\d{5}$")
# Exact trailing GGUF quantization tag (e.g. Q6_K, Q4_K_M, UD-IQ4_XS, IQ3_S,
# Q8_0, BF16, F16, Q2_0, MXFP4_MOE, TQ1_0, Q4_0_4_8).
_GGUF_QUANT_RE = re.compile(
    r"(?:^|[-_.:/@])("
    r"(?:ud[_-])?"
    r"(?:"
    r"iq[1-4][_-](?:xxs|xs|s|m|l|xl|nl)"
    r"|q[1-8][_-](?:k(?:[_-](?:xxs|xs|s|m|l|xl))?|[01](?:[_-][48][_-][48])?|nl)"
    r"|tq[12][_-]0"
    r"|mxfp[48](?:[_-]moe)?"
    r"|(?:bf16|fp16|fp32|fp8(?:[_-]e[45]m[23])?|f16|f32)"
    r")"
    r")$"
)


def _normalize_model_tokens(text: str) -> str:
    tokens = [
        tok for tok in re.split(r"[^a-z0-9.]+", str(text or "").lower())
        if tok and tok != "gguf"
    ]
    return "-".join(tokens)


def _normalize_quant_tag(tag: str) -> str:
    tokens = [tok for tok in re.split(r"[^a-z0-9]+", str(tag or "").lower()) if tok]
    return "-".join(tokens)


class _InFlightProbe:
    """Single-flight coordination state for concurrent warmup/readiness probes."""

    def __init__(self, key: tuple, epoch: int) -> None:
        self.key = key
        self.epoch = epoch
        self.event = threading.Event()
        self.result: dict | None = None
        self.error: BaseException | None = None
        self.invalidated = False


_READINESS_LOCK = threading.Lock()
_READINESS_CACHE: dict[tuple, dict] = {}
_INFLIGHT_PROBES: dict[tuple, _InFlightProbe] = {}
_ENDPOINT_EPOCH: dict[tuple[str, str], int] = {}
_GLOBAL_INVALIDATION_EPOCH = 0
_INVALIDATION_LOG: list[dict] = []


def _canonical_endpoint(base_url: str) -> str:
    """Normalize an endpoint URL for readiness/tokenizer cache keying."""
    raw = str(base_url or "").strip().rstrip("/")
    if not raw:
        return ""
    try:
        from ... import servers as servers_mod
        norm = servers_mod.normalize_url(raw)
        if norm:
            return norm
    except Exception:
        pass
    try:
        parts = urlparse(raw)
        scheme = (parts.scheme or "http").lower()
        host = (parts.hostname or "").lower()
        if host == "localhost":
            host = "127.0.0.1"
        port = f":{parts.port}" if parts.port else ""
        path = parts.path.rstrip("/")
        for suffix in ("/api/v1", "/v1"):
            if path.endswith(suffix):
                path = path[:-len(suffix)].rstrip("/")
                break
        return f"{scheme}://{host}{port}{path}"
    except Exception:
        return raw.lower()


def _canonical_model(model_id: str) -> str:
    return str(model_id or "").strip()


def _epoch_for_locked(endpoint: str, model_id: str) -> int:
    return (
        _GLOBAL_INVALIDATION_EPOCH
        + _ENDPOINT_EPOCH.get((endpoint, "*"), 0)
        + (_ENDPOINT_EPOCH.get((endpoint, model_id.lower()), 0) if model_id else 0)
    )


def invalidate_readiness(endpoint_url: str, model_id: str | None = None, *,
                         reason: str = "") -> int:
    """Invalidate cached readiness and tokenizer calibration entries.

    Contract (Task 9D / LH3 / A3):
      - ``endpoint_url="*"`` clears the entire readiness cache.
      - ``model_id=None`` (or ``""``) invalidates all models for ``endpoint_url``
        (e.g. server restart or server-wide eviction).
      - ``model_id="<id>"`` invalidates entries whose requested or resolved
        model ID matches ``model_id`` at ``endpoint_url`` (e.g. model unload,
        model swap, fingerprint/alias/template/quantization change).
    Any matching in-flight single-flight probe is marked ``invalidated=True``
    so late completion never writes stale data into the cache.
    Returns the number of cached entries removed.
    """
    global _GLOBAL_INVALIDATION_EPOCH
    endpoint = "*" if str(endpoint_url or "").strip() == "*" else _canonical_endpoint(endpoint_url)
    target_model = _canonical_model(model_id or "").lower()
    removed = 0
    with _READINESS_LOCK:
        if endpoint == "*":
            removed = len(_READINESS_CACHE)
            _READINESS_CACHE.clear()
            _GLOBAL_INVALIDATION_EPOCH += 1
            for key, flight in list(_INFLIGHT_PROBES.items()):
                flight.invalidated = True
                _INFLIGHT_PROBES.pop(key, None)
        elif not target_model:
            _ENDPOINT_EPOCH[(endpoint, "*")] = _ENDPOINT_EPOCH.get((endpoint, "*"), 0) + 1
            for key in list(_READINESS_CACHE.keys()):
                if key[0] == endpoint:
                    _READINESS_CACHE.pop(key, None)
                    removed += 1
            for key, flight in list(_INFLIGHT_PROBES.items()):
                if key[0] == endpoint:
                    flight.invalidated = True
                    _INFLIGHT_PROBES.pop(key, None)
        else:
            _ENDPOINT_EPOCH[(endpoint, target_model)] = (
                _ENDPOINT_EPOCH.get((endpoint, target_model), 0) + 1
            )
            for key in list(_READINESS_CACHE.keys()):
                if key[0] != endpoint:
                    continue
                entry = _READINESS_CACHE.get(key) or {}
                req = str(key[1] or "").lower()
                res = str(entry.get("resolved_model") or "").lower()
                if target_model in (req, res) or req.split("@", 1)[0] == target_model:
                    _READINESS_CACHE.pop(key, None)
                    removed += 1
            for key, flight in list(_INFLIGHT_PROBES.items()):
                if key[0] == endpoint and (
                    str(key[1] or "").lower() == target_model
                    or str(key[1] or "").lower().split("@", 1)[0] == target_model
                ):
                    flight.invalidated = True
                    _INFLIGHT_PROBES.pop(key, None)
        _INVALIDATION_LOG.append({
            "ts": time.time(),
            "endpoint": endpoint,
            "model_id": model_id or "",
            "reason": str(reason or "manual"),
            "removed": removed,
        })
        if len(_INVALIDATION_LOG) > 200:
            del _INVALIDATION_LOG[:-200]
    # LH3 / A3: couple readiness invalidation to persisted KV slot ownership.
    # Clean model unload/swap bumps the readiness epoch (clearing stale restore
    # suppression so reload can restore), while server restart, drift, alias
    # repointing, or global clear purges incompatible slot ownership records.
    low_reason = str(reason or "").strip().lower()
    purge_kv = (
        endpoint == "*"
        or low_reason in (
            "server_restart",
            "server_generation_changed",
            "test_setup",
            "test_teardown",
        )
        or low_reason.startswith((
            "fingerprint",
            "alias_repointed",
            "card_identity_drift",
            "live_fingerprint",
            "template",
            "config",
            "wrong_served_model",
            "wrong_resident_model",
            "legacy_card",
            "kv_card_unverified",
            "clear",
        ))
    )
    if purge_kv:
        try:
            from ... import kv_persist
            kv_persist.invalidate_slot_ownership(
                endpoint,
                None if (endpoint == "*" or not target_model) else model_id,
                reason=low_reason or "readiness_invalidated",
            )
        except Exception:
            pass
    return removed


def _cfg_identity_tuple(cfg) -> tuple:
    """Stable configuration identity fields affecting readiness/tokenizer."""
    if cfg is None:
        return ()
    return (
        int(getattr(cfg, "model_size_bytes", 0) or 0),
        str(getattr(cfg, "model_digest", "") or "").strip(),
        str(getattr(cfg, "model_quant", "") or "").strip().lower(),
        str(getattr(cfg, "json_mode", "") or "").strip().lower(),
        str(getattr(cfg, "server_kind", "") or "").strip().lower(),
        str(getattr(cfg, "chat_template", "") or getattr(cfg, "template", "") or "").strip(),
        str(getattr(cfg, "tokenizer", "") or "").strip(),
    )


def _suggest_smaller_preset(cfg, error_text: str = "") -> dict | None:
    """For local context/OOM failures, offer a measured smaller preset with exact diffs."""
    if cfg is None or not _is_local_server(cfg):
        return None
    low = str(error_text or "").lower()
    if low and not any(marker in low for marker in _CONTEXT_OOM_HINTS):
        return None
    try:
        from ...config.schema import PRESETS
    except Exception:
        return None
    try:
        cur_ctx = int(getattr(cfg, "context_tokens", 8192) or 8192)
    except (TypeError, ValueError):
        cur_ctx = 8192

    chosen_name = ""
    chosen_preset: dict | None = None
    for tier_name in ("large", "medium", "small", "tiny"):
        preset = PRESETS.get(tier_name)
        if not isinstance(preset, dict):
            continue
        p_ctx = int(preset.get("context_tokens", 0) or 0)
        if 0 < p_ctx < cur_ctx:
            chosen_name = tier_name
            chosen_preset = dict(preset)
            break

    if chosen_preset is None:
        tiny = PRESETS.get("tiny")
        if isinstance(tiny, dict) and cur_ctx > 2048:
            chosen_name = "custom-half"
            chosen_preset = dict(tiny)
            chosen_preset["context_tokens"] = max(2048, cur_ctx // 2)
            chosen_preset["reserve_tokens"] = min(
                int(chosen_preset.get("reserve_tokens", 1024) or 1024),
                max(512, chosen_preset["context_tokens"] // 4),
            )
        else:
            return None

    tracked_fields = (
        "context_tokens",
        "reserve_tokens",
        "max_tokens_step",
        "max_tokens_answer",
        "max_gathered_chars",
    )
    changes: dict[str, dict] = {}
    parts: list[str] = []
    for field in tracked_fields:
        if field not in chosen_preset:
            continue
        new_val = chosen_preset[field]
        old_val = getattr(cfg, field, None)
        if old_val != new_val:
            changes[field] = {"from": old_val, "to": new_val}
            if isinstance(old_val, int) and isinstance(new_val, int):
                parts.append(f"{field}: {old_val:,} -> {new_val:,}")
            else:
                parts.append(f"{field}: {old_val} -> {new_val}")

    if not changes:
        return None
    summary = (
        f"Try smaller preset '{chosen_name}' ({', '.join(parts)})"
        if chosen_name != "custom-half"
        else f"Lower context window ({', '.join(parts)})"
    )
    return {
        "preset": chosen_name,
        "changes": changes,
        "summary": summary,
    }


class _LocalTransportMixin:
    """Embeddings, vision, model metadata, warmup, tokenizer calibration and
    the ``config --doctor`` probes (all local /v1 + native endpoints)."""

    @request_scope
    def embed(self, texts: list[str]) -> list[list[float]]:
        """One embedding vector per text via `<base_url>/embeddings`, in input
        order. Used only by optional semantic search (semantic.py); no chat
        retry/template handling.

        WP-9618 Repair 4: embeddings are an outbound request like any other,
        so they go through the same request-local policy/consent/local_only/
        credential binding and dispatch validation as chat. A revoked hybrid
        consent or local_only boundary refuses before any HTTP POST."""
        if isinstance(texts, str):
            texts = [texts]
        if not texts:
            return []
        payload_texts = list(texts)
        prompt_tokens = 0
        for text in payload_texts:
            try:
                prompt_tokens += max(0, self.estimate_tokens(str(text)))
            except Exception:
                prompt_tokens += max(1, len(str(text)) // 4)
        self._bind_request(prompt_tokens, 0)
        url = self.cfg.base_url.rstrip("/") + "/embeddings"
        model = getattr(self.cfg, "embedding_model", "") or self.cfg.model
        payload = {"model": model, "input": payload_texts}
        try:
            r = self._dispatch_post(url, headers=self.headers, json=payload,
                                    timeout=self.cfg.timeout)
        except requests.exceptions.ConnectionError as e:
            raise LLMError(CONNECT_HELP.format(url=self.cfg.base_url)) from e
        except requests.exceptions.RequestException as e:
            raise LLMError(f"Embeddings request failed: "
                           f"{type(e).__name__}: {str(e)[:200]}") from e
        try:
            if r.status_code >= 400:
                raise LLMError(
                    f"Embeddings request failed ({r.status_code}): {r.text[:300]}. "
                    f"Set embedding_model to a model your server can load, or turn "
                    f"semantic_search off.")
            try:
                data = r.json()["data"]
                if isinstance(data, dict):        # single-input server shape
                    data = [data]
                data = sorted(data, key=lambda d: d.get("index", 0))
                with self._stats_lock:
                    self.stats["calls"] += 1
                return [[float(x) for x in d["embedding"]] for d in data]
            except Exception as e:                  # pragma: no cover - server shape
                raise LLMError(
                    f"Unexpected embeddings response: {r.text[:300]}") from e
        finally:
            _close(r)

    @request_scope
    def vision(self, prompt: str, image_path, model: str | None = None,
               max_tokens: int = 400) -> str:
        """Ask a multimodal model to describe one local image (sent as an
        image_url data URI). A text-only model will reject it; the caller
        reports that as an observation."""
        path = Path(image_path)
        mime = {".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                ".webp": "image/webp"}.get(path.suffix.lower(), "image/png")
        b64 = base64.b64encode(path.read_bytes()).decode("ascii")
        try:
            prompt_tokens = max(0, self.estimate_tokens(str(prompt)))
        except Exception:
            prompt_tokens = max(1, len(str(prompt)) // 4)
        self._bind_request(prompt_tokens, int(max_tokens or 0))
        payload = {
            "model": model or getattr(self.cfg, "vision_model", "")
            or self.cfg.model,
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url",
                 "image_url": {"url": f"data:{mime};base64,{b64}"}},
            ]}],
            "max_tokens": max_tokens,
        }
        hosted, pinned_temp = _hosted_sampling(self.cfg)
        if not _omit_hosted_temp(self.cfg, hosted, pinned_temp):
            payload["temperature"] = (
                pinned_temp if pinned_temp is not None
                else getattr(self.cfg, "temperature", 0.2))
        r = self._post(payload)
        try:
            msg = r.json()["choices"][0]["message"]
            content = msg.get("content") or ""
            with self._stats_lock:
                self.stats["calls"] += 1
            return strip_reasoning(content).strip()
        except Exception as e:                  # pragma: no cover - server shape
            raise LLMError(
                f"Unexpected vision response: {r.text[:300]}") from e
        finally:
            _close(r)

    def _kv_persist_enabled(self) -> bool:
        """Whether persistent slot KV-cache save/restore applies to this client.

        The ``/slots`` save/restore API is llama.cpp-specific: identified
        non-llama.cpp runtimes (Ollama, LM Studio, vLLM, MLX, Lemonade, ...)
        are never probed. A generic/unknown local endpoint is assumed to be
        llama.cpp (the reference server for this API); the once-per-cold-prefix
        restore guard bounds any mistaken probe to a single request.
        """
        if not bool(getattr(self.cfg, "kv_cache_persist", False)):
            return False
        if not _is_local_server(self.cfg):
            return False
        kind = str(getattr(self.cfg, "server_kind", "") or "").strip().lower()
        if not kind:
            try:
                from ... import servers
                kind = str(servers._kind_for(
                    "", str(getattr(self.cfg, "provider", "") or ""),
                    str(getattr(self.cfg, "base_url", "") or "")) or "").lower()
            except Exception:
                kind = ""
        return kind in ("", "custom", "local", "llama-server", "llamacpp",
                        "llama.cpp", "llama-cpp")

    def _slot_prefix_sha(self, messages: list[dict]) -> str:
        """Model-scoped canonical prefix digest for slot cache files.

        Two models sharing the same ``messages[:2]`` prefix must never restore
        each other's KV files, so the model id is mixed into the digest while
        the on-disk filename stays the safe pure-hex ``<sha[:16]>.bin``.
        """
        from ... import kv_persist
        return kv_persist.model_scoped_prefix_sha(
            kv_persist.prefix_hash(messages),
            str(getattr(self.cfg, "model", "") or ""))

    def _kv_local_state(self):
        """Per-thread scratch for verified live slot observation & routing."""
        st = getattr(self, "_kv_local", None)
        if st is None:
            st = threading.local()
            self._kv_local = st
        return st

    def _kv_session_id(self) -> str:
        """Authorized session scope for KV slot ownership (LH3).

        Uses an explicit client/config/SessionContext ``session_id`` when
        present, falling back to a unique per-client instance token so distinct
        conversations never cross-restore each other's slots.
        """
        for candidate in (
            getattr(self, "session_id", ""),
            getattr(self.cfg, "_session_id", ""),
            getattr(self.cfg, "session_id", ""),
        ):
            text = str(candidate or "").strip()
            if text:
                return text
        try:
            from ... import session_ctx
            sess = session_ctx.current_session()
            if sess is not None:
                sid = str(getattr(sess, "session_id", "") or "").strip()
                if sid:
                    return sid
        except Exception:
            pass
        token = getattr(self, "_kv_client_session_id", "")
        if not token:
            token = f"client:{id(self)}"
            self._kv_client_session_id = token
        return token

    def _kv_readiness_epoch(self) -> int:
        """Current readiness invalidation epoch for this client's endpoint/model."""
        endpoint = _canonical_endpoint(getattr(self.cfg, "base_url", ""))
        wire_model = _canonical_model(
            getattr(self, "_wire_model", "") or getattr(self.cfg, "model", ""))
        with _READINESS_LOCK:
            return _epoch_for_locked(endpoint, wire_model)

    def _kv_current_identity(self, *, probe_if_missing: bool = False) -> dict:
        """Collect current live identity for KV compatibility checks without
        sending redundant warmup or tokenizer probes."""
        from ... import kv_persist
        endpoint = _canonical_endpoint(getattr(self.cfg, "base_url", ""))
        model_id = str(getattr(self.cfg, "model", "") or "").strip()
        wire_model = _canonical_model(getattr(self, "_wire_model", "") or model_id)
        cfg_fp = _cfg_identity_tuple(self.cfg)
        cached_entry = None
        with _READINESS_LOCK:
            epoch = _epoch_for_locked(endpoint, wire_model)
            for key, entry in _READINESS_CACHE.items():
                if (
                    key[0] == endpoint
                    and key[1] == wire_model.lower()
                    and entry.get("epoch") == epoch
                    and entry.get("cfg_fp") == cfg_fp
                ):
                    cached_entry = dict(entry)
                    break

        observed_gen = str(getattr(self, "_observed_server_generation", "") or "").strip()
        cached_gen = str((cached_entry or {}).get("server_generation") or "").strip()
        server_gen = observed_gen or cached_gen

        resolved_model = (
            str(getattr(self, "_resolved_model_id", "") or "").strip()
            or str((cached_entry or {}).get("resolved_model") or "").strip()
            or wire_model
        )
        absorbed = dict((cached_entry or {}).get("absorbed_info") or {})
        obs_info = getattr(self, "_observed_absorbed_info", None)
        if isinstance(obs_info, dict):
            for k, v in obs_info.items():
                if v and not absorbed.get(k):
                    absorbed[k] = v

        # When readiness cache is cold (e.g. fresh client after unload/reload)
        # and a persisted slot ownership record exists, perform a read-only
        # metadata/health check (zero generation/tokenizer probes) so we verify
        # live server_generation and model fingerprint before any restore.
        if probe_if_missing and cached_entry is None and not obs_info and hasattr(self, "_active_response_lock"):
            try:
                mprobe = self._probe_models_endpoint()
                if isinstance(mprobe, dict) and mprobe.get("ok"):
                    mgen = str(mprobe.get("server_generation") or "").strip()
                    if mgen and not server_gen:
                        server_gen = mgen
                    entries = mprobe.get("entries") or []
                    m_entry = self._pick_model(entries, wire_model)
                    if m_entry is not None:
                        canon = self._entry_canonical_id(m_entry)
                        if canon:
                            resolved_model = canon
                            self._resolved_model_id = canon
                        got = self._absorb_model_list(entries, "openai-models", wire_model)
                        if got:
                            absorbed.update(got)
                            self._observed_absorbed_info = dict(absorbed)
                if not server_gen:
                    live = self._probe_live_identity(paths=("/health",))
                    lgen = str(live.get("server_generation") or "").strip()
                    if lgen:
                        server_gen = lgen
                if server_gen:
                    self._observed_server_generation = server_gen
            except Exception:
                pass

        live_info = dict(absorbed)
        if resolved_model:
            live_info["resolved_model"] = resolved_model
        runtime = str(getattr(self.cfg, "server_kind", "") or "").strip().lower() or "llamacpp"
        quant = (
            str(live_info.get("quantization") or "").strip().lower()
            or str(getattr(self.cfg, "model_quant", "") or "").strip().lower()
        )
        tokenizer = (
            str(live_info.get("tokenizer") or "").strip()
            or str(getattr(self.cfg, "tokenizer", "") or "").strip()
        )
        template = (
            str(live_info.get("template") or "").strip()
            or str(getattr(self.cfg, "chat_template", "") or getattr(self.cfg, "template", "") or "").strip()
        )
        ctx_len = int(
            live_info.get("context_length")
            or getattr(self.cfg, "context_tokens", 0)
            or 0
        )
        size_bytes = int(
            live_info.get("size_bytes")
            or getattr(self.cfg, "model_size_bytes", 0)
            or 0
        )
        model_digest = (
            str(live_info.get("digest") or live_info.get("model_digest") or "").strip()
            or str(getattr(self.cfg, "model_digest", "") or "").strip()
        )
        if quant:
            live_info["quantization"] = quant
        if tokenizer:
            live_info["tokenizer"] = tokenizer
        if template:
            live_info["template"] = template
        if ctx_len:
            live_info["context_length"] = ctx_len
        if size_bytes:
            live_info["size_bytes"] = size_bytes
        if model_digest:
            live_info["model_digest"] = model_digest
        live_info["runtime"] = runtime

        fp_sig = kv_persist.fingerprint_signature(
            live_info,
            runtime=runtime,
            model_id=model_id,
            resolved_model=resolved_model,
            quantization=quant,
            tokenizer=tokenizer,
            template=template,
            context_length=ctx_len,
            size_bytes=size_bytes,
            model_digest=model_digest,
        )
        return {
            "endpoint": endpoint,
            "model_id": model_id,
            "resolved_model": resolved_model,
            "server_generation": server_gen,
            "fingerprint_sig": fp_sig,
            "live_info": live_info,
            "epoch": epoch,
            "session_id": self._kv_session_id(),
        }

    def _clear_observed_slot_for_call(self) -> None:
        st = self._kv_local_state()
        st.last_call_slot_id = None

    def _observed_slot_for_call(self) -> int | None:
        st = self._kv_local_state()
        sid = getattr(st, "last_call_slot_id", None)
        if sid is None or isinstance(sid, bool):
            return None
        try:
            val = int(sid)
            return val if val >= 0 else None
        except (TypeError, ValueError):
            return None

    def _record_live_slot_observation(
        self,
        *,
        slot_id: int | None = None,
        server_generation: str = "",
        served_model: str = "",
        system_fingerprint: str = "",
    ) -> None:
        """Record live slot_id & server generation observed from a completion response."""
        st = self._kv_local_state()
        if slot_id is not None and not isinstance(slot_id, bool):
            try:
                val = int(slot_id)
                if val >= 0:
                    st.last_call_slot_id = val
                    self._last_verified_slot_id = val
            except (TypeError, ValueError):
                pass
        gen = str(server_generation or "").strip()
        if gen:
            prev_gen = str(getattr(self, "_observed_server_generation", "") or "").strip()
            self._observed_server_generation = gen
            if prev_gen and prev_gen != gen:
                invalidate_readiness(
                    getattr(self.cfg, "base_url", ""),
                    None,
                    reason="server_generation_changed",
                )
        if served_model:
            self._last_served_model = str(served_model).strip()
        if system_fingerprint:
            self._last_system_fingerprint = str(system_fingerprint).strip()

    def _prepare_kv_post_payload(self, payload: dict) -> dict:
        """Prepare a chat completions payload with verified ``id_slot`` if active."""
        self._clear_observed_slot_for_call()
        if getattr(self, "_in_warmup", False) or not self._kv_persist_enabled():
            return payload
        if not isinstance(payload, dict) or "id_slot" in payload:
            return payload
        st = self._kv_local_state()
        target = getattr(st, "target_slot_id", None)
        if target is not None and not isinstance(target, bool):
            try:
                val = int(target)
                if val >= 0:
                    return {**payload, "id_slot": val}
            except (TypeError, ValueError):
                pass
        return payload

    def _observe_kv_post_response(self, resp, *, stream: bool = False) -> None:
        """Capture verified live ``slot_id`` and ``server_generation`` from HTTP responses."""
        if getattr(self, "_in_warmup", False) or resp is None:
            return
        try:
            from ... import kv_persist
            hdrs = getattr(resp, "headers", None)
            hdr_gen = self._extract_server_generation(hdrs, None)
            hdr_slot = kv_persist.extract_slot_id(None, headers=hdrs)
            if hdr_slot is not None or hdr_gen:
                self._record_live_slot_observation(
                    slot_id=hdr_slot,
                    server_generation=hdr_gen,
                )
            is_sse = bool(stream) or getattr(self, "_response_is_sse", lambda _r: False)(resp)
            if not is_sse:
                try:
                    body = resp.json()
                except Exception:
                    body = None
                if isinstance(body, dict):
                    sid = kv_persist.extract_slot_id(body, headers=hdrs)
                    gen = self._extract_server_generation(hdrs, body)
                    self._record_live_slot_observation(
                        slot_id=sid,
                        server_generation=gen,
                        served_model=str(body.get("model") or ""),
                        system_fingerprint=str(body.get("system_fingerprint") or ""),
                    )
            else:
                orig_iter = getattr(resp, "iter_lines", None)
                if callable(orig_iter):
                    def _tee_kv_lines(*ia, **ik):
                        for line in orig_iter(*ia, **ik):
                            try:
                                s = (
                                    line.decode("utf-8", errors="ignore")
                                    if isinstance(line, (bytes, bytearray))
                                    else str(line)
                                )
                                if s.startswith("data:") and "{" in s:
                                    obj = json.loads(s[5:].strip())
                                    if isinstance(obj, dict):
                                        sid = kv_persist.extract_slot_id(obj)
                                        gen = self._extract_server_generation(None, obj)
                                        if sid is not None or gen or obj.get("model"):
                                            self._record_live_slot_observation(
                                                slot_id=sid,
                                                server_generation=gen,
                                                served_model=str(obj.get("model") or ""),
                                                system_fingerprint=str(obj.get("system_fingerprint") or ""),
                                            )
                            except Exception:
                                pass
                            yield line
                    resp.iter_lines = _tee_kv_lines
        except Exception:
            pass

    def _observe_kv_timings(self, timings: dict | None) -> None:
        """Secondary capture of live ``slot_id`` from server ``timings`` block."""
        if getattr(self, "_in_warmup", False) or not isinstance(timings, dict):
            return
        try:
            from ... import kv_persist
            sid = kv_persist.extract_slot_id(timings=timings)
            if sid is not None:
                self._record_live_slot_observation(slot_id=sid)
        except Exception:
            pass

    def _slot_cache_restore(self, messages: list[dict]) -> bool:
        """Best-effort restore of a verified llama.cpp slot KV cache (opt-in, LH3).

        No-op unless ``kv_cache_persist`` is on and the endpoint is a llama.cpp
        local server. Restores at most once per cold prefix per readiness epoch
        (so unloading/reloading invalidates stale restore suppression cleanly).
        Before restoring, checks A3 ``modelcard.verify_card_identity`` and
        verifies slot ownership against current ``server_generation``, model
        fingerprint, and authorized ``session_id``; any mismatch cold-prefills
        cleanly without touching an arbitrary slot. Never mutates ``messages``,
        never raises.
        """
        st = self._kv_local_state()
        st.target_slot_id = None
        if getattr(self, "_in_warmup", False):
            return False
        if not self._kv_persist_enabled():
            return False
        if not messages or not isinstance(messages, list):
            return False
        try:
            from ... import kv_persist
            sha = self._slot_prefix_sha(messages)
            sess_id = self._kv_session_id()
            has_candidate = kv_persist.has_slot_ownership(
                self.cfg.base_url, prefix_sha=sha, session_id=sess_id,
            )
            ident = self._kv_current_identity(probe_if_missing=has_candidate)
            epoch = ident["epoch"]
            seen = getattr(self, "_kv_restored_prefixes", None)
            if seen is None:
                seen = set()
                self._kv_restored_prefixes = seen
            # A3 / readiness_invalidation_contract.md Section 3:
            # verify saved model card identity before any KV restore.
            try:
                from ... import modelcard as modelcard_mod
                saved_card = modelcard_mod.load(self.cfg, allow_stale=True)
                if saved_card is not None:
                    id_check = modelcard_mod.verify_card_identity(
                        saved_card,
                        info=ident["live_info"],
                        cfg=self.cfg,
                        invalidate_on_mismatch=True,
                    )
                    if not id_check.get("verified"):
                        kv_persist.invalidate_slot_ownership(
                            self.cfg.base_url,
                            ident["model_id"],
                            reason=str(id_check.get("status") or "unverified_identity"),
                        )
                        if not (id_check.get("drift") or id_check.get("alias_repointed")):
                            invalidate_readiness(
                                self.cfg.base_url,
                                ident["model_id"],
                                reason="kv_card_unverified",
                            )
                        return False
            except Exception:
                pass

            record = kv_persist.lookup_slot_ownership(
                self.cfg.base_url,
                model_id=ident["model_id"],
                prefix_sha=sha,
                session_id=ident["session_id"],
                server_generation=ident["server_generation"],
                fingerprint_sig=ident["fingerprint_sig"],
            )
            slot_id = record.slot_id if record is not None else None

            if (sha, epoch) in seen:
                # Already warm in VRAM for this epoch; still route to our
                # verified owned slot so multi-slot servers preserve locality.
                if slot_id is not None:
                    st.target_slot_id = slot_id
                return False

            seen.add((sha, epoch))
            restored = bool(kv_persist.restore_slot_cache(
                self.cfg.base_url,
                backend="llamacpp",
                model_id=ident["model_id"],
                prefix_sha=sha,
                slot_id=slot_id,
                headers=self.headers,
                timeout=5.0,
                server_generation=ident["server_generation"],
                session_id=ident["session_id"],
                fingerprint_sig=ident["fingerprint_sig"],
                require_verified_slot=True,
            ))
            if restored and slot_id is not None:
                st.target_slot_id = slot_id
            return restored
        except Exception:
            return False

    def _slot_cache_save(self, messages: list[dict]):
        """Best-effort save of the current prefix from its verified live slot."""
        if getattr(self, "_in_warmup", False):
            return None
        if not self._kv_persist_enabled():
            return None
        if not messages or not isinstance(messages, list):
            return None
        try:
            from ... import kv_persist
            slot_id = self._observed_slot_for_call()
            ident = self._kv_current_identity()
            slot_save_dir = getattr(self.cfg, "kv_slot_save_dir", None) or None
            return kv_persist.save_slot_cache(
                self.cfg.base_url,
                backend="llamacpp",
                model_id=ident["model_id"],
                prefix_sha=self._slot_prefix_sha(messages),
                slot_id=slot_id,
                headers=self.headers,
                timeout=5.0,
                server_generation=ident["server_generation"],
                session_id=ident["session_id"],
                fingerprint_sig=ident["fingerprint_sig"],
                require_verified_slot=True,
                slot_save_dir=slot_save_dir,
            )
        except Exception:
            return None

    @request_scope
    def loaded_models(self) -> dict[str, str] | None:
        """{model_id: state} from LM Studio's native /api/v0/models (the
        OpenAI /v1/models lists everything downloaded, not what is resident).
        None when the server lacks the endpoint."""
        self._bind_request(None, 0)
        base = _server_root(self.cfg.base_url)
        try:
            r = requests.get(base + "/api/v0/models", headers=self.headers, timeout=10)
            try:
                if r.status_code != 200:
                    return None
                data = r.json().get("data", [])
            finally:
                _close(r)
        except Exception:
            return None
        out = {m.get("id", "?"): m.get("state", "unknown") for m in data if isinstance(m, dict)}
        return out or None

    @staticmethod
    def _entry_canonical_id(entry: dict) -> str:
        if not isinstance(entry, dict):
            return ""
        for key in ("id", "key", "name", "model", "model_name",
                    "canonical_id", "canonical_model"):
            val = entry.get(key)
            if val:
                text = str(val).strip()
                if text.startswith("models/"):
                    text = text[len("models/"):]
                if text:
                    return text
        return ""

    @staticmethod
    def _entry_names(entry: dict) -> list[str]:
        if not isinstance(entry, dict):
            return []
        raw: list[str] = []
        for key in ("id", "key", "name", "model", "model_name", "display_name",
                    "canonical_id", "canonical_model", "root", "alias",
                    "checkpoint", "model_path", "path"):
            val = entry.get(key)
            if val and not isinstance(val, (dict, list, tuple, set)):
                raw.append(str(val))
        aliases = entry.get("aliases")
        if isinstance(aliases, (list, tuple, set)):
            for a in aliases:
                if a and not isinstance(a, (dict, list, tuple, set)):
                    raw.append(str(a))
        out: list[str] = []
        for item in raw:
            low = item.strip().lower()
            if low.startswith("models/"):
                low = low[len("models/"):]
            if low and low not in out:
                out.append(low)
        return out

    @classmethod
    def _pick_model(cls, entries, model: str) -> dict | None:
        """Find the entry for `model` in a server's model list.

        Servers spell the name differently (`id`/`key` with an optional
        `@q4_k_m` variant suffix on LM Studio, `name` on Ollama, `aliases`
        on OpenAI-compatible gateways, `models/` prefix on Gemini). Exact
        matches win, then alias matches, then a match ignoring an `@quant`
        suffix on the entry when `model` itself carries no `@` qualifier.
        """
        want = str(model or "").strip().lower()
        if want.startswith("models/"):
            want = want[len("models/"):]
        if not want:
            return None

        for entry in entries or ():
            if isinstance(entry, dict) and want in cls._entry_names(entry):
                return entry
        if "@" not in want:
            for entry in entries or ():
                if not isinstance(entry, dict):
                    continue
                if any(n.split("@", 1)[0] == want
                       for n in cls._entry_names(entry)):
                    return entry
        return None

    @staticmethod
    def _normalize_gguf_id(raw: str) -> str:
        """Canonicalize a model ID or GGUF shard path for identity comparison.

        llama-server / Lemonade / Strata often report the loaded GGUF file path
        (e.g. ``/.../UD-IQ4_XS/Qwen4-35B-A3B-UD-IQ4_XS-00001-of-00002.gguf``)
        when requested by recipe/alias ID (``Qwen4-35B-A3B-GGUF-UD-IQ4_XS``).
        Stripping directory components, ``.gguf``, multi-part shard suffixes
        (``-00001-of-00002``), ``:latest``, and the redundant ``-gguf`` format
        tag preserves exact model + quantization identity (so ``UD-IQ4_XS``
        still mismatches ``Q8_0`` or another model).
        """
        s = str(raw or "").strip().lower()
        if not s:
            return ""
        if s.startswith("models/"):
            s = s[len("models/"):]
        if s.endswith(":latest"):
            s = s[:-len(":latest")]
        # Only strip directory components when the string is a filesystem path
        # (Windows drive, leading slash, or .gguf/.bin/.safetensors file path).
        is_fs_path = (
            s.endswith(".gguf")
            or s.startswith("/")
            or (len(s) >= 3 and s[1] == ":" and s[2] in ("/", "\\"))
            or "\\" in s
        )
        if is_fs_path:
            s = s.replace("\\", "/").rsplit("/", 1)[-1]
        if s.endswith(".gguf"):
            s = s[:-len(".gguf")]
        # Multi-part GGUF shard suffix: -00001-of-00002
        s = _GGUF_SHARD_SUFFIX_RE.sub("", s)
        # Normalize separators and drop standalone format marker "gguf"
        return _normalize_model_tokens(s)

    @staticmethod
    def _split_quant_tag(stem: str) -> tuple[str, str]:
        """Split a trailing GGUF quantization tag from a filename or recipe ID.

        Returns ``(base_before_quant, normalized_quant)`` or ``(stem, "")``
        when no recognized quantization tag is present.
        """
        s = str(stem or "").strip().lower()
        if s.endswith(".gguf"):
            s = s[:-len(".gguf")]
        s = _GGUF_SHARD_SUFFIX_RE.sub("", s)
        m = _GGUF_QUANT_RE.search(s)
        if not m:
            return s, ""
        return s[:m.start()], _normalize_quant_tag(m.group(1))

    @classmethod
    def _parse_hf_cache_gguf(cls, raw: str) -> tuple[str, str, str] | None:
        """Extract ``(org, repo_base, quant)`` from an HF hub cache GGUF path.

        Recognizes both POSIX and Windows paths of the form:
        ``.../models--<org>--<repo>/snapshots/<hash>/[subdir/]<filename>.gguf``

        Returns ``None`` when ``raw`` is not an HF cache GGUF path, refers to
        an ``mmproj`` projector file, or lacks a recognized quantization tag
        in ``<filename>.gguf``.
        """
        s = str(raw or "").strip().replace("\\", "/").lower()
        if not s or not s.endswith(".gguf"):
            return None
        m = _HF_CACHE_GGUF_RE.search(s)
        if not m:
            return None
        filename = m.group(3)
        if "mmproj" in filename:
            return None
        org = _normalize_model_tokens(m.group(1))
        repo_base = _normalize_model_tokens(m.group(2))
        _, quant = cls._split_quant_tag(filename)
        if not repo_base or not quant:
            return None
        return org, repo_base, quant

    @classmethod
    def _parse_logical_gguf_id(cls, raw: str) -> tuple[str, str, str] | None:
        """Extract ``(org, base, quant)`` from a logical recipe or checkpoint ID.

        Supports forms such as:
        - ``<repo>-<quant>`` (e.g. ``Qwopus3.5-9B-Coder-GGUF-Q6_K``)
        - ``<org>/<repo>:<quant>`` (e.g. ``Jackrong/Qwopus3.5-9B-Coder-GGUF:Q6_K``)
        - ``<org>/<repo>:<filename>.gguf``
        - ``<org>/<repo>-<quant>`` or ``<org>/<repo>@<quant>``

        Returns ``None`` for filesystem paths or IDs without a recognized
        trailing quantization tag.
        """
        s = str(raw or "").strip().lower()
        if not s:
            return None
        if s.startswith("models/"):
            s = s[len("models/"):]
        if s.endswith(":latest"):
            s = s[:-len(":latest")]
        # HF/Lemonade checkpoint "<org>/<repo>:<quant_or_gguf_filename>"
        # (not a filesystem path: no leading "/", no "\", no Windows drive).
        if (
            ":" in s
            and "/" in s
            and not s.startswith("/")
            and "\\" not in s
            and not (len(s) >= 3 and s[1] == ":" and s[2] in ("/", "\\"))
        ):
            repo_part, _, spec_part = s.partition(":")
            parts = repo_part.split("/")
            if len(parts) == 2 and parts[0] and parts[1]:
                org = _normalize_model_tokens(parts[0])
                base = _normalize_model_tokens(parts[1])
                _, quant = cls._split_quant_tag(spec_part)
                if org and base and quant:
                    return org, base, quant
                return None
        is_fs_path = (
            s.endswith(".gguf")
            or s.startswith("/")
            or (len(s) >= 3 and s[1] == ":" and s[2] in ("/", "\\"))
            or "\\" in s
        )
        if is_fs_path:
            return None
        org = ""
        rest = s
        if "/" in s:
            parts = s.split("/")
            if len(parts) != 2:
                return None
            org = _normalize_model_tokens(parts[0])
            rest = parts[1]
        base_raw, quant = cls._split_quant_tag(rest)
        base = _normalize_model_tokens(base_raw)
        if not base or not quant:
            return None
        return org, base, quant

    @classmethod
    def _gguf_ids_match(cls, na: str, nb: str) -> bool:
        """Quantization-exact matching for GGUF paths, HF cache paths, and checkpoints."""
        # 1. Normalized filename/recipe match when a GGUF/path/slash is involved
        if (na.endswith(".gguf") or nb.endswith(".gguf")
                or "/" in na or "/" in nb or "\\" in na or "\\" in nb):
            ga = cls._normalize_gguf_id(na)
            gb = cls._normalize_gguf_id(nb)
            if ga and gb and ga == gb:
                return True

        # 2. HF cache GGUF path vs logical recipe / checkpoint ID:
        #    .../models--<org>--<repo>/snapshots/<hash>/<filename>.gguf
        #    matches <repo>-<quant> or <org>/<repo>:<quant> only when the
        #    normalized <repo> (without -gguf) AND exact quant tag both match.
        hf_a = cls._parse_hf_cache_gguf(na)
        hf_b = cls._parse_hf_cache_gguf(nb)
        if hf_a is not None and hf_b is None:
            log_b = cls._parse_logical_gguf_id(nb)
            if log_b is not None:
                hf_org, hf_repo, hf_quant = hf_a
                log_org, log_base, log_quant = log_b
                if (hf_repo == log_base and hf_quant == log_quant
                        and (not log_org or log_org == hf_org)):
                    return True
        if hf_b is not None and hf_a is None:
            log_a = cls._parse_logical_gguf_id(na)
            if log_a is not None:
                hf_org, hf_repo, hf_quant = hf_b
                log_org, log_base, log_quant = log_a
                if (hf_repo == log_base and hf_quant == log_quant
                        and (not log_org or log_org == hf_org)):
                    return True

        # 3. Logical recipe ID vs HF checkpoint ID (e.g.
        #    Qwopus3.5-9B-Coder-GGUF-Q6_K vs Jackrong/Qwopus3.5-9B-Coder-GGUF:Q6_K)
        if hf_a is None and hf_b is None and (
            "/" in na or "/" in nb or ":" in na or ":" in nb
        ):
            log_a = cls._parse_logical_gguf_id(na)
            log_b = cls._parse_logical_gguf_id(nb)
            if log_a is not None and log_b is not None:
                org_a, base_a, quant_a = log_a
                org_b, base_b, quant_b = log_b
                if (base_a == base_b and quant_a == quant_b
                        and (not org_a or not org_b or org_a == org_b)):
                    return True

        return False

    def _model_ids_match(self, a: str, b: str,
                         entry: dict | None = None) -> bool:
        """True when two model IDs refer to the same served model or alias."""
        na = str(a or "").strip().lower()
        nb = str(b or "").strip().lower()
        if na.startswith("models/"):
            na = na[len("models/"):]
        if nb.startswith("models/"):
            nb = nb[len("models/"):]
        if not na or not nb:
            return False
        if na == nb:
            return True
        if entry is not None:
            names = set(self._entry_names(entry))
            if na in names and nb in names:
                return True
            if na in names and any(self._gguf_ids_match(nb, n) for n in names):
                return True
            if nb in names and any(self._gguf_ids_match(na, n) for n in names):
                return True
        if "@" not in na and "@" in nb and nb.split("@", 1)[0] == na:
            return True
        if "@" not in nb and "@" in na and na.split("@", 1)[0] == nb:
            return True
        # Match GGUF shard / HF cache filesystem paths returned by llama-server
        # / Lemonade against logical recipe/checkpoint IDs while keeping
        # quantization exact.
        if self._gguf_ids_match(na, nb):
            return True
        return False

    def _absorb_model_list(self, entries, source: str,
                           model: str | None = None) -> dict:
        """Extract size/context/identity from the entry for `model` in a model list.

        Absorbs both extensions of the OpenAI /v1/models shape:
          * LM Studio v1: `size_bytes`, `loaded_instances[].config.context_length`,
            `max_context_length`.
          * Lemonade: `size` in GB, `context_length`, `max_context_window`.
        """
        req_model = model or self.cfg.model
        m = self._pick_model(entries, req_model)
        if not m:
            return {}

        got: dict = {}
        raw_size = m.get("size_bytes")
        if raw_size is not None:
            try:
                got["size_bytes"] = int(raw_size)
            except (TypeError, ValueError):
                pass
        if not got.get("size_bytes") and m.get("size") is not None:
            # Lemonade reports model size as a GB number, not bytes.
            try:
                got["size_bytes"] = int(float(m["size"]) * _GIB)
            except (TypeError, ValueError):
                pass
        loaded = m.get("loaded_instances") or []
        loaded_ctx = None
        if loaded and isinstance(loaded[0], dict):
            loaded_ctx = _positive_int(
                (loaded[0].get("config") or {}).get("context_length"))
        # Lemonade's recipe_options carry the effective ctx_size (with saved
        # overrides); prefer it over the top-level context_length, which some
        # versions leave at the registry default.
        recipe = m.get("recipe_options") or {}
        ctx = (loaded_ctx or _positive_int(recipe.get("ctx_size"))
               or _positive_int(m.get("context_length"))
               or _positive_int(recipe.get("num_ctx")))
        if ctx:
            got["context_length"] = ctx
        max_ctx = _positive_int(m.get("max_context_length")
                                or m.get("max_context_window"))
        if max_ctx:
            got["max_context_length"] = max_ctx
        # Runtime/GGUF architecture hints for fine-tunes whose model id does
        # not name their base family (LM Studio `arch`, llama-server `meta`,
        # Lemonade `checkpoint`). Generic wrappers like "llamacpp" are skipped.
        meta = m.get("meta") if isinstance(m.get("meta"), dict) else {}
        arch = (m.get("arch") or m.get("architecture")
                or meta.get("general.architecture") or "")
        if arch and str(arch).strip().lower() not in ("llamacpp", "llama.cpp"):
            got["architecture"] = str(arch).strip()
        for src_k, dst_k in (("general.base_model.0.name", "base_model"),
                             ("general.basename", "basename")):
            val = meta.get(src_k) or m.get(dst_k)
            if val:
                got[dst_k] = str(val).strip()
        ckpt = m.get("checkpoint")
        if ckpt:
            got["checkpoint"] = str(ckpt).strip()
        mpath = m.get("model_path") or m.get("path")
        if mpath and str(mpath).strip().lower().endswith(".gguf"):
            got["model_path"] = str(mpath).strip()
        quant = (m.get("quantization") or m.get("quant")
                 or meta.get("general.quantization_version") or "")
        if quant:
            got["quantization"] = str(quant).strip().lower()
        digest = (m.get("digest") or m.get("model_digest")
                  or m.get("sha256") or "")
        if digest:
            got["digest"] = str(digest).strip()
        tokenizer = m.get("tokenizer") or m.get("tokenizer_id") or ""
        if tokenizer:
            got["tokenizer"] = str(tokenizer).strip()
        template = m.get("chat_template") or m.get("template") or ""
        if template:
            got["template"] = str(template).strip()
        canonical = self._entry_canonical_id(m)
        if canonical and canonical.lower() != str(req_model or "").strip().lower():
            got["resolved_model"] = canonical
        if got:
            if str(m.get("owned_by", "")).lower() == "lemonade" \
                    or m.get("recipe"):
                source = "lemonade"
            got["source"] = source
        return got

    def _lemonade_health_context(self, root: str,
                                 model: str | None = None) -> tuple[int | None, int | None]:
        """Context a currently loaded Lemonade model was launched with, from its
        health endpoint (the model list's `context_length` can lag behind).
        Tries both prefixes because older builds expose /api/v0/health."""
        for path in ("/api/v1/health", "/api/v0/health"):
            try:
                r = requests.get(root + path, headers=self.headers, timeout=5)
                try:
                    if r.status_code != 200:
                        continue
                    data = r.json()
                finally:
                    _close(r)
            except Exception:
                continue
            entries = data.get("all_models_loaded") or []
            entry = self._pick_model(entries, model or self.cfg.model)
            if not entry:
                continue
            opts = entry.get("recipe_options") or {}
            ctx = (_positive_int(opts.get("ctx_size"))
                   or _positive_int(entry.get("context_length")))
            max_ctx = _positive_int(entry.get("max_context_window"))
            if ctx or max_ctx:
                return ctx, max_ctx
        return None, None

    def _lemonade_options_context(self, root: str,
                                  model: str | None = None) -> int | None:
        """The ctx_size Lemonade would use for a load right now, from
        /v1/models/{id}/options (`resolved_ctx_size` covers automatic sizing).
        Absent on older versions, hence the silent failure."""
        url = (root + "/v1/models/" + quote(str(model or self.cfg.model), safe="")
               + "/options")
        try:
            r = requests.get(url, headers=self.headers, timeout=5)
            try:
                if r.status_code != 200:
                    return None
                data = r.json()
            finally:
                _close(r)
        except Exception:
            return None
        ctx = _positive_int(data.get("resolved_ctx_size"))
        if ctx:
            return ctx
        for key in ("effective", "saved"):
            opts = data.get(key) or {}
            if isinstance(opts, dict):
                ctx = _positive_int(opts.get("ctx_size"))
                if ctx:
                    return ctx
        return None

    @request_scope
    def model_info(self, model: str | None = None) -> dict | None:
        """Metadata for a model ID (default `cfg.model`): any of `size_bytes`,
        `context_length`, `max_context_length`, plus `source`; None when nothing
        answers. Used by auto-fit to size the context window from the machine's
        VRAM, and by `models scan` to describe each listed model.

        Tried in order, stopping once both size and context are known:
          * LM Studio v1 `/api/v1/models`
          * OpenAI-compatible `/v1/models` (Lemonade adds `size` in GB,
            `context_length`, `max_context_window`)
          * LM Studio v0 `/api/v0/models` (older builds)
          * Ollama `/api/show` (also implemented by Lemonade)

        Every probe is best-effort; failures just yield nothing.
        """
        self._bind_request(None, 0)
        model = model or self.cfg.model
        root = _server_root(self.cfg.base_url)
        out: dict = {}

        def enough() -> bool:
            return bool(out.get("size_bytes") and (
                out.get("context_length") or out.get("max_context_length")))

        def merge(got: dict) -> None:
            for key, value in got.items():
                if key == "source":
                    continue
                if value and not out.get(key):
                    out[key] = value
            if got.get("source"):
                out.setdefault("source", got["source"])

        for url, source in (
                (root + "/api/v1/models", "lmstudio-v1"),
                (root + "/v1/models", "openai-models"),
                (root + "/api/v0/models", "lmstudio-v0")):
            if enough():
                break
            try:
                r = requests.get(url, headers=self.headers, timeout=5)
                try:
                    if r.status_code != 200:
                        continue
                    data = r.json()
                finally:
                    _close(r)
                if isinstance(data, dict):
                    entries = data.get("models") or data.get("data") or []
                else:
                    entries = data if isinstance(data, list) else []
                merge(self._absorb_model_list(entries, source, model))
            except Exception:
                pass

        # Lemonade's loaded/saved recipe options beat a list entry that may
        # carry the registry default window.
        if out.get("source") == "lemonade":
            health_ctx, health_max = self._lemonade_health_context(root, model)
            if health_max and not out.get("max_context_length"):
                out["max_context_length"] = health_max
            if health_ctx:
                out["context_length"] = health_ctx
                out["context_source"] = "lemonade loaded options"
            else:
                options_ctx = self._lemonade_options_context(root, model)
                if options_ctx:
                    out["context_length"] = options_ctx
                    out["context_source"] = "lemonade saved options"

        # Ollama /api/show reports the weights size and context length.
        if not enough():
            try:
                r = requests.post(root + "/api/show",
                                  json={"name": model}, timeout=5)
                try:
                    d = r.json() if r.status_code == 200 else None
                finally:
                    _close(r)
                if d is not None:
                    got: dict = {}
                    size = d.get("size")
                    if size is not None:
                        try:
                            got["size_bytes"] = int(size)
                        except (TypeError, ValueError):
                            pass
                    info = d.get("model_info") or {}
                    params = d.get("parameters") or {}
                    num_ctx = (params.get("num_ctx")
                               if isinstance(params, dict) else None)
                    # Keys are architecture-prefixed (llama., qwen2., gemma.,
                    # ...): accept any *.context_length, taking the largest.
                    max_ctx = max(
                        (v for v in (_positive_int(x)
                                     for k, x in info.items()
                                     if k.endswith(".context_length")) if v),
                        default=0) or None
                    ctx = _positive_int(num_ctx) or max_ctx
                    if ctx:
                        got["context_length"] = ctx
                    if max_ctx:
                        got["max_context_length"] = max_ctx
                    details = d.get("details") or {}
                    if not got.get("size_bytes") and details.get("parameter_size"):
                        got["parameter_size"] = details["parameter_size"]
                    qlevel = details.get("quantization_level")
                    if qlevel:
                        got["quantization"] = str(qlevel).strip().lower()
                    if d.get("digest"):
                        got["digest"] = str(d["digest"]).strip()
                    if d.get("template"):
                        got["template"] = str(d["template"]).strip()
                    tok_model = info.get("tokenizer.ggml.model")
                    if tok_model:
                        got["tokenizer"] = str(tok_model).strip()
                    arch = info.get("general.architecture")
                    if arch and str(arch).strip().lower() not in (
                            "llamacpp", "llama.cpp"):
                        got["architecture"] = str(arch).strip()
                    if info.get("general.base_model.0.name"):
                        got["base_model"] = str(
                            info["general.base_model.0.name"]).strip()
                    if info.get("general.basename"):
                        got["basename"] = str(info["general.basename"]).strip()
                    fam = details.get("family")
                    if fam and str(fam).strip().lower() not in (
                            "llamacpp", "llama.cpp"):
                        got["family"] = str(fam).strip()
                    fams = [str(x).strip()
                            for x in (details.get("families") or ())
                            if x and str(x).strip().lower() not in (
                                "llamacpp", "llama.cpp")]
                    if fams:
                        got["families"] = fams
                    if got:
                        got["source"] = "ollama"
                    merge(got)
            except Exception:
                pass

        # Strata/Avalon name their service and context window on the public
        # /health endpoint; absorb it when the model listing never carried a
        # context length (their key-protected /v1/models answers 401, so the
        # listing probes above learned nothing).
        if not out.get("context_length") and not out.get("max_context_length"):
            try:
                r = requests.get(root + "/health", headers=self.headers,
                                 timeout=5)
                try:
                    data = r.json() if r.status_code == 200 else None
                finally:
                    _close(r)
            except Exception:
                data = None
            if isinstance(data, dict) and \
                    str(data.get("service") or "").lower() in ("strata",
                                                               "avalon"):
                ctx = _positive_int(data.get("max_context")
                                    or data.get("context_length"))
                if ctx:
                    out["context_length"] = ctx
                    out["context_source"] = "strata health"
                    out.setdefault("source", "strata")

        if not (out.get("size_bytes") or out.get("context_length")
                or out.get("max_context_length") or out.get("architecture")
                or out.get("family") or out.get("checkpoint")
                or out.get("model_path") or out.get("quantization")
                or out.get("digest") or out.get("template")
                or out.get("tokenizer")):
            return None
        return out

    @staticmethod
    def _extract_server_generation(headers, payload) -> str:
        """Extract a stable server generation / boot / instance token if exposed."""
        hdrs = headers or {}
        for hkey in ("X-Server-Generation", "x-server-generation",
                     "X-Boot-Id", "x-boot-id",
                     "X-Instance-Id", "x-instance-id",
                     "Server-Generation", "server-generation"):
            val = hdrs.get(hkey)
            if val:
                return str(val).strip()
        if isinstance(payload, dict):
            for pkey in ("server_generation", "generation", "instance_id",
                         "boot_id", "started_at", "start_time", "pid"):
                val = payload.get(pkey)
                if val not in (None, "", 0):
                    return str(val).strip()
        return ""

    def _readiness_cache_scope(self) -> tuple[str, str, tuple]:
        endpoint = _canonical_endpoint(getattr(self.cfg, "base_url", ""))
        wire_model = _canonical_model(
            getattr(self, "_wire_model", "") or getattr(self.cfg, "model", ""))
        try:
            transport_sig = (
                id(requests.get),
                id(requests.post),
                id(type(self).chat),
            )
        except Exception:
            transport_sig = ()
        return endpoint, wire_model, transport_sig

    def _apply_cached_readiness(self, entry: dict) -> None:
        cpt = float(entry.get("chars_per_token") or 0.0)
        if cpt > 0.0:
            self.chars_per_token = cpt
        if entry.get("no_system_role"):
            self._no_system_role = True
        if entry.get("schema_supported") is not None and getattr(self, "_schema_supported", None) is None:
            self._schema_supported = entry["schema_supported"]
        if entry.get("resolved_model"):
            self._resolved_model_id = entry["resolved_model"]
        if entry.get("server_generation"):
            self._observed_server_generation = str(entry["server_generation"])
        if isinstance(entry.get("absorbed_info"), dict) and entry.get("absorbed_info"):
            self._observed_absorbed_info = dict(entry["absorbed_info"])

    def invalidate_readiness(self, model_id: str | None = None, *,
                             reason: str = "") -> int:
        """Invalidate cached readiness/tokenizer entries for this client's endpoint."""
        target = model_id
        if target is None:
            target = getattr(self.cfg, "model", None)
        return invalidate_readiness(
            getattr(self.cfg, "base_url", ""), target, reason=reason)

    def _probe_models_endpoint(self) -> dict:
        """Probe the server's /models endpoint, classifying list-disabled vs
        inaccessible vs success without raising LLMError on HTTP status codes."""
        if self._cancel_requested():
            raise CancelledError("model check cancelled (Stop pressed)")
        from ... import transport_anthropic, transport_gemini, transport_openai
        native_anth = transport_anthropic.is_anthropic_native(self.cfg)
        native_gem = transport_gemini.is_gemini_native(self.cfg)
        native_resp = transport_openai.is_openai_responses(self.cfg)
        try:
            if native_anth:
                ep = transport_anthropic.messages_endpoint(self.cfg.base_url)
                url = ep[: -len("/messages")] + "/models"
                headers = transport_anthropic.build_headers(_api_key(self.cfg))
            elif native_gem:
                url = transport_gemini.models_endpoint(self.cfg.base_url)
                headers = transport_gemini.build_headers(_api_key(self.cfg))
            elif native_resp:
                url = transport_openai.models_endpoint(self.cfg.base_url)
                headers = self.headers
            else:
                url = self.cfg.base_url.rstrip("/") + "/models"
                headers = self.headers
        except LLMError as e:
            return {
                "ok": False, "reachable": False, "list_disabled": False,
                "inaccessible": True, "status_code": 0, "entries": [], "ids": [],
                "server_generation": "", "error_detail": str(e),
                "next_step": "Provide the required API key and re-check.",
            }

        r = None
        try:
            if self._cancel_requested():
                raise CancelledError("model check cancelled (Stop pressed)")
            r = requests.get(url, headers=headers, timeout=15)
            with self._active_response_lock:
                self._active_response = r
            if self._cancel_requested():
                raise CancelledError("model check cancelled (Stop pressed)")
            status = int(getattr(r, "status_code", 0) or 0)
            hdrs = getattr(r, "headers", None)
            if status >= 400:
                try:
                    body = str(getattr(r, "text", "") or "")[:500]
                except Exception:
                    body = ""
                low = body.lower()
                list_disabled = (
                    status in _LIST_DISABLED_STATUSES
                    or (status == 403 and "list" in low and "disable" in low)
                )
                if list_disabled:
                    return {
                        "ok": False, "reachable": True, "list_disabled": True,
                        "inaccessible": False, "status_code": status,
                        "entries": [], "ids": [],
                        "server_generation": self._extract_server_generation(hdrs, None),
                        "error_detail": f"Model listing returned HTTP {status} (disabled/unsupported).",
                        "next_step": "Verify gateway routing or configure a server with /v1/models enabled.",
                    }
                hint = ""
                if status in (401, 403):
                    hint = "Check API credentials or model entitlement/permissions."
                elif status >= 500:
                    hint = "Inspect server logs; endpoint returned a server error."
                else:
                    hint = "Verify base_url and endpoint configuration."
                return {
                    "ok": False, "reachable": True, "list_disabled": False,
                    "inaccessible": True, "status_code": status,
                    "entries": [], "ids": [],
                    "server_generation": self._extract_server_generation(hdrs, None),
                    "error_detail": f"Server returned {status}: {body}" if body else f"Server returned {status}.",
                    "next_step": hint,
                }

            payload = r.json()
            server_gen = self._extract_server_generation(hdrs, payload)
            entries: list[dict] = []
            ids: list[str] = []
            if native_gem and isinstance(payload, dict) and "models" in payload:
                for m in payload.get("models") or []:
                    if not isinstance(m, dict):
                        continue
                    entries.append(m)
                    mid = self._entry_canonical_id(m)
                    if mid:
                        ids.append(mid)
            elif isinstance(payload, dict):
                raw_list = payload.get("data")
                if raw_list is None:
                    raw_list = payload.get("models")
                for m in raw_list or []:
                    if isinstance(m, dict):
                        entries.append(m)
                        mid = self._entry_canonical_id(m) or str(m.get("id") or "?")
                        if mid:
                            ids.append(mid)
            elif isinstance(payload, list):
                for m in payload:
                    if isinstance(m, dict):
                        entries.append(m)
                        mid = self._entry_canonical_id(m) or str(m.get("id") or "?")
                        if mid:
                            ids.append(mid)
            return {
                "ok": True, "reachable": True, "list_disabled": False,
                "inaccessible": False, "status_code": status,
                "entries": entries, "ids": ids,
                "server_generation": server_gen,
                "error_detail": "", "next_step": "",
                "raw_payload": payload,
            }
        except CancelledError:
            raise
        except requests.exceptions.Timeout:
            self._emit_event("timeout", timeout_s=15.0, reason_code="model_list")
            return {
                "ok": False, "reachable": False, "list_disabled": False,
                "inaccessible": True, "status_code": 0, "entries": [], "ids": [],
                "server_generation": "",
                "error_detail": (
                    f"The server at {self.cfg.base_url} did not answer within 15s "
                    "while listing models."
                ),
                "next_step": "Check whether the server is still loading or overloaded and retry.",
            }
        except ValueError:
            return {
                "ok": False, "reachable": True, "list_disabled": False,
                "inaccessible": True, "status_code": 0, "entries": [], "ids": [],
                "server_generation": "",
                "error_detail": (
                    f"The server at {self.cfg.base_url} answered with non-JSON "
                    "while listing models."
                ),
                "next_step": "Check base_url (a proxy/HTML error page answered instead of JSON).",
            }
        except Exception as e:
            return {
                "ok": False, "reachable": False, "list_disabled": False,
                "inaccessible": True, "status_code": 0, "entries": [], "ids": [],
                "server_generation": "",
                "error_detail": f"Cannot reach the server at {self.cfg.base_url}: {e}",
                "next_step": "Start the model server or verify base_url in your profile.",
            }
        finally:
            with self._active_response_lock:
                if self._active_response is r:
                    self._active_response = None
            if r is not None:
                _close(r)

    def _probe_live_identity(self, *, paths: tuple[str, ...] | None = None) -> dict:
        """Best-effort read-only check of resident models and server generation.
        Never runs generation and never touches KV slots."""
        root = _server_root(self.cfg.base_url)
        state = self.loaded_models()
        resident: list[str] = []
        unloaded: list[str] = []
        if isinstance(state, dict):
            for mid, st in state.items():
                low_st = str(st or "").strip().lower()
                if low_st == "loaded":
                    resident.append(str(mid))
                elif low_st in ("not-loaded", "unloaded", "idle"):
                    unloaded.append(str(mid))
        server_gen = ""
        supported_paths: list[str] = []
        if state is not None:
            supported_paths.append("/api/v0/models")
        probe_list = paths if paths is not None else ("/health", "/api/v1/health", "/props")
        for path in probe_list:
            if path == "/api/v0/models":
                continue
            try:
                r = requests.get(root + path, headers=self.headers, timeout=2)
                try:
                    if getattr(r, "status_code", 0) != 200:
                        continue
                    supported_paths.append(path)
                    try:
                        data = r.json()
                    except Exception:
                        data = None
                    gen = self._extract_server_generation(getattr(r, "headers", None), data)
                    if gen and not server_gen:
                        server_gen = gen
                    if isinstance(data, dict):
                        loaded_list = data.get("all_models_loaded") or data.get("loaded_models")
                        if isinstance(loaded_list, list):
                            for item in loaded_list:
                                mid = (self._entry_canonical_id(item)
                                       if isinstance(item, dict) else str(item or "").strip())
                                if mid and mid not in resident:
                                    resident.append(mid)
                        if path == "/props" and not resident:
                            mpath = data.get("model_alias") or data.get("model_path")
                            if mpath:
                                resident.append(str(mpath).strip())
                finally:
                    _close(r)
            except Exception:
                continue
        return {
            "state": state,
            "resident": resident,
            "unloaded": unloaded,
            "server_generation": server_gen,
            "supported_paths": tuple(supported_paths),
        }

    @staticmethod
    def _card_identity_sig(card: dict | None) -> tuple | None:
        if not isinstance(card, dict) or not card:
            return None
        fp = card.get("fingerprint")
        fp_items = (
            tuple(sorted((str(k), str(v)) for k, v in fp.items()))
            if isinstance(fp, dict) and fp
            else ()
        )
        measured = card.get("measured") if isinstance(card.get("measured"), dict) else {}
        return (
            str(card.get("key") or ""),
            float(card.get("ts") or 0.0),
            int(card.get("version") or 0),
            fp_items,
            measured.get("size_bytes"),
            measured.get("context_length"),
            measured.get("quantization") or card.get("quantization"),
            card.get("resolved_model"),
        )

    @staticmethod
    def _live_identity_sig(resolved_model: str = "", absorbed: dict | None = None,
                           server_gen: str = "", cfg_fp: tuple = ()) -> tuple:
        info = absorbed if isinstance(absorbed, dict) else {}
        fp_fields = tuple(
            (k, info.get(k))
            for k in ("size_bytes", "context_length", "quantization", "digest", "tokenizer", "template")
            if info.get(k) not in (None, "", 0)
        )
        return (
            str(resolved_model or "").lower(),
            fp_fields,
            str(server_gen or ""),
            cfg_fp,
        )

    def _verify_cached_entry_live(self, entry: dict) -> bool:
        """Confirm a cached local readiness entry is still live (not unloaded,
        swapped, restarted, or alias-repointed). Never sends generation probes."""
        paths = tuple(entry.get("probe_paths") or ())
        loaded_overridden = "loaded_models" in self.__dict__ or (
            type(self).loaded_models is not _LocalTransportMixin.loaded_models
        )
        cached_gen = str(entry.get("server_generation") or "")
        live_gen = cached_gen

        if paths or loaded_overridden:
            live = self._probe_live_identity(paths=paths)
            probe_gen = str(live.get("server_generation") or "")
            if cached_gen and probe_gen and cached_gen != probe_gen:
                try:
                    from ... import kv_persist
                    kv_persist.invalidate_slot_ownership(
                        self.cfg.base_url, None, reason="server_generation_changed",
                    )
                except Exception:
                    pass
                return False
            if probe_gen:
                live_gen = probe_gen

            # If a previously reachable /health or /props endpoint suddenly stopped
            # answering 200, treat the server as restarted/down.
            if paths and any(p in ("/health", "/api/v1/health", "/props") for p in paths):
                if not any(p in live["supported_paths"] for p in ("/health", "/api/v1/health", "/props")):
                    return False

            state = live.get("state")
            if isinstance(state, dict):
                want = str(entry.get("resolved_model") or entry.get("requested_model") or "")
                matched_keys = [k for k in state if self._model_ids_match(k, want)]
                if matched_keys:
                    if any(str(state[k] or "").lower() != "loaded" for k in matched_keys):
                        return False
                elif entry.get("was_resident"):
                    return False

            resident = live.get("resident") or []
            if resident:
                want = str(entry.get("resolved_model") or entry.get("requested_model") or "")
                if not any(self._model_ids_match(r, want) for r in resident):
                    return False

        live_info = dict(entry.get("absorbed_info") or {})
        live_resolved = str(entry.get("resolved_model") or "")
        checked_models = False

        if "/v1/models" in paths or entry.get("check_alias_on_reuse"):
            checked_models = True
            mprobe = self._probe_models_endpoint()
            if mprobe.get("ok"):
                mgen = str(mprobe.get("server_generation") or "")
                if cached_gen and mgen and cached_gen != mgen:
                    try:
                        from ... import kv_persist
                        kv_persist.invalidate_slot_ownership(
                            self.cfg.base_url, None, reason="server_generation_changed",
                        )
                    except Exception:
                        pass
                    return False
                if mgen:
                    live_gen = mgen
                m_entry = self._pick_model(mprobe.get("entries") or [], entry.get("requested_model") or "")
                if m_entry is None:
                    return False
                new_resolved = self._entry_canonical_id(m_entry)
                old_resolved = str(entry.get("resolved_model") or "")
                if old_resolved and new_resolved and new_resolved.lower() != old_resolved.lower():
                    try:
                        from ... import kv_persist
                        kv_persist.invalidate_slot_ownership(
                            self.cfg.base_url,
                            entry.get("requested_model") or None,
                            reason="alias_repointed",
                        )
                    except Exception:
                        pass
                    return False
                new_fp = self._absorb_model_list([m_entry], "openai-models", entry.get("requested_model"))
                old_fp = entry.get("absorbed_info") or {}
                for k in ("size_bytes", "context_length", "quantization", "digest", "tokenizer", "template"):
                    if old_fp.get(k) and new_fp.get(k) and old_fp[k] != new_fp[k]:
                        try:
                            from ... import kv_persist
                            kv_persist.invalidate_slot_ownership(
                                self.cfg.base_url,
                                entry.get("requested_model") or None,
                                reason="live_fingerprint_changed",
                            )
                        except Exception:
                            pass
                        return False
                if new_fp:
                    live_info = new_fp
                if new_resolved:
                    live_resolved = new_resolved

        # A3: verify saved model card identity; legacy cards without a fingerprint
        # or requires_reprobe must re-probe unless already verified for this exact
        # card and live runtime/fingerprint/generation.
        try:
            from ... import modelcard as modelcard_mod
            saved_card = modelcard_mod.load(self.cfg, allow_stale=True)
            if saved_card is not None:
                if not checked_models:
                    mprobe = self._probe_models_endpoint()
                    if mprobe.get("ok"):
                        mgen = str(mprobe.get("server_generation") or "")
                        if cached_gen and mgen and cached_gen != mgen:
                            return False
                        if mgen:
                            live_gen = mgen
                        m_entry = self._pick_model(
                            mprobe.get("entries") or [],
                            entry.get("requested_model") or "",
                        )
                        if m_entry is None:
                            return False
                        new_resolved = self._entry_canonical_id(m_entry)
                        old_resolved = str(entry.get("resolved_model") or "")
                        if old_resolved and new_resolved and new_resolved.lower() != old_resolved.lower():
                            return False
                        new_fp = self._absorb_model_list(
                            [m_entry], "openai-models", entry.get("requested_model"))
                        old_fp = entry.get("absorbed_info") or {}
                        for k in ("size_bytes", "context_length", "quantization", "digest", "tokenizer", "template"):
                            if old_fp.get(k) and new_fp.get(k) and old_fp[k] != new_fp[k]:
                                return False
                        if new_fp:
                            live_info = new_fp
                        if new_resolved:
                            live_resolved = new_resolved
                card_info = dict(live_info)
                if live_resolved:
                    card_info["resolved_model"] = live_resolved
                id_check = modelcard_mod.verify_card_identity(
                    saved_card,
                    info=card_info,
                    cfg=self.cfg,
                    invalidate_on_mismatch=False,
                )
                if id_check.get("drift") or id_check.get("alias_repointed"):
                    return False
                if id_check.get("requires_reprobe") or id_check.get("legacy_no_fingerprint"):
                    card_sig = self._card_identity_sig(saved_card)
                    live_sig = self._live_identity_sig(
                        live_resolved or str(entry.get("wire_model") or ""),
                        live_info,
                        live_gen,
                        _cfg_identity_tuple(self.cfg),
                    )
                    if (
                        entry.get("verified_card_sig") != card_sig
                        or entry.get("verified_live_sig") != live_sig
                    ):
                        return False
        except Exception:
            pass
        return True

    def warmup(self, *, force: bool = False) -> None:
        """Load the model with one tiny generation before real work begins, so
        a load failure or model-switch wait surfaces once, up front.

        LH3: Confirmed readiness and tokenizer calibration are cached by
        canonical ``(endpoint_url, model_id, fingerprint/server_generation)``
        with single-flight coalescing across isolated ``LLMClient`` instances.
        ``force=True`` bypasses the read cache for explicit user checks.
        """
        # E-09: hosted APIs never load local VRAM weights -- warmup is pure
        # latency plus a billed round-trip. Skip it entirely.
        if not _is_local_server(self.cfg):
            return
        # A Stop that landed before warmup must not kick off a load.
        if self._cancel_requested():
            raise CancelledError("warmup cancelled (Stop pressed)")

        instance_chat_override = "chat" in self.__dict__
        class_chat_patched = type(self).chat.__qualname__ != "_LocalTransportMixin.chat" and (
            getattr(type(self).chat, "__module__", "") != "pedacito.llm.client"
        )
        bypass_cache = bool(force or instance_chat_override)

        endpoint, wire_model, transport_sig = self._readiness_cache_scope()
        cfg_fp = _cfg_identity_tuple(self.cfg)
        cache_key = (endpoint, wire_model.lower(), transport_sig)
        now_mono = time.monotonic()

        if not bypass_cache:
            with _READINESS_LOCK:
                cur_epoch = _epoch_for_locked(endpoint, wire_model)
                cached_entry = _READINESS_CACHE.get(cache_key)
                valid_entry = (
                    cached_entry is not None
                    and cached_entry.get("generation_verified")
                    and cached_entry.get("epoch") == cur_epoch
                    and cached_entry.get("cfg_fp") == cfg_fp
                    and (now_mono - float(cached_entry.get("verified_at", 0.0))) < _DEFAULT_READINESS_TTL_S
                )
                entry_copy = dict(cached_entry) if valid_entry else None
            if entry_copy is not None:
                if self._verify_cached_entry_live(entry_copy):
                    self._apply_cached_readiness(entry_copy)
                    self._last_warmup_cached = True
                    return
                invalidate_readiness(endpoint, wire_model, reason="stale_on_reuse")

        while True:
            if self._cancel_requested():
                raise CancelledError("warmup cancelled (Stop pressed)")
            leader = False
            with _READINESS_LOCK:
                start_epoch = _epoch_for_locked(endpoint, wire_model)
                if not bypass_cache:
                    cached_entry = _READINESS_CACHE.get(cache_key)
                    if (
                        cached_entry is not None
                        and cached_entry.get("generation_verified")
                        and cached_entry.get("epoch") == start_epoch
                        and cached_entry.get("cfg_fp") == cfg_fp
                        and (time.monotonic() - float(cached_entry.get("verified_at", 0.0))) < _DEFAULT_READINESS_TTL_S
                    ):
                        entry_copy = dict(cached_entry)
                    else:
                        entry_copy = None
                else:
                    entry_copy = None
                if entry_copy is None:
                    flight_key = (endpoint, wire_model.lower(), transport_sig, start_epoch)
                    flight = None if instance_chat_override else _INFLIGHT_PROBES.get(flight_key)
                    if flight is None:
                        flight = _InFlightProbe(flight_key, start_epoch)
                        if not instance_chat_override:
                            _INFLIGHT_PROBES[flight_key] = flight
                        leader = True

            if entry_copy is not None:
                if self._verify_cached_entry_live(entry_copy):
                    self._apply_cached_readiness(entry_copy)
                    self._last_warmup_cached = True
                    return
                invalidate_readiness(endpoint, wire_model, reason="stale_on_reuse")
                continue

            if not leader:
                while not flight.event.wait(0.05):
                    if self._cancel_requested():
                        raise CancelledError("warmup cancelled (Stop pressed)")
                if flight.error is not None:
                    if isinstance(flight.error, CancelledError) and not self._cancel_requested():
                        continue
                    raise flight.error
                if not flight.invalidated and flight.result is not None:
                    self._apply_cached_readiness(flight.result)
                    self._last_warmup_cached = True
                    return
                continue

            # Leader executes the warmup probe and publishes result/error to waiters.
            self._last_warmup_cached = False
            try:
                entry = self._execute_warmup_leader(
                    force=force,
                    endpoint=endpoint,
                    wire_model=wire_model,
                    cfg_fp=cfg_fp,
                    start_epoch=start_epoch,
                    skip_extra_probes=class_chat_patched or instance_chat_override,
                )
                with _READINESS_LOCK:
                    cur_epoch = _epoch_for_locked(endpoint, wire_model)
                    flight.result = entry
                    if (
                        not flight.invalidated
                        and not instance_chat_override
                        and cur_epoch == start_epoch
                    ):
                        _READINESS_CACHE[cache_key] = entry
                    if _INFLIGHT_PROBES.get(flight.key) is flight:
                        _INFLIGHT_PROBES.pop(flight.key, None)
                    flight.event.set()
                return
            except BaseException as exc:
                with _READINESS_LOCK:
                    flight.error = exc
                    if _INFLIGHT_PROBES.get(flight.key) is flight:
                        _INFLIGHT_PROBES.pop(flight.key, None)
                    flight.event.set()
                raise

    def _execute_warmup_leader(self, *, force: bool, endpoint: str,
                               wire_model: str, cfg_fp: tuple,
                               start_epoch: int,
                               skip_extra_probes: bool = False) -> dict:
        if skip_extra_probes:
            state = self.loaded_models()
            live = {"state": state, "resident": [], "server_generation": "", "supported_paths": ()}
        else:
            live = self._probe_live_identity()
            state = live.get("state")

        if state is not None:
            resident = [m for m, st in state.items() if st == "loaded"]
            if resident and self.cfg.model not in resident:
                print(f"[server currently has {', '.join(resident)} loaded; "
                      f"requesting '{self.cfg.model}']", file=sys.stderr)

        # LM Studio's native API lists `supported_parameters` per model; if
        # that list omits response_format/json_schema, use plain JSON
        # prompting instead of getting prose back from a "constrained" call.
        # A remembered verdict (server_modes.json) skips the probe.
        if self._schema_supported is None and self.cfg.json_mode != "object":
            cached = _load_mode_cache(self.cfg.base_url, self.cfg.model)
            if cached is not None:
                self._schema_supported = cached
                if not cached:
                    print("[remembered server capability: no constrained "
                          "JSON; using plain JSON prompting]", file=sys.stderr)
            else:
                try:
                    root = _server_root(self.cfg.base_url)
                    r = requests.get(root + "/api/v0/models",
                                     headers=self.headers, timeout=5)
                    try:
                        if r.status_code == 200:
                            for m in r.json().get("data", []):
                                if not isinstance(m, dict):
                                    continue
                                if m.get("id") == self.cfg.model or m.get("key") == self.cfg.model:
                                    sp = [str(x).lower() for x in
                                          (m.get("supported_parameters") or [])]
                                    if any("response_format" in x or "json_schema" in x
                                           for x in sp):
                                        self._schema_supported = True
                                    elif sp:
                                        self._schema_supported = False
                                        print("[server does not support constrained "
                                              "JSON; using plain JSON prompting]",
                                              file=sys.stderr)
                                    break
                    finally:
                        _close(r)
                except Exception:
                    pass   # best-effort probe
                if self._schema_supported is not None:
                    _save_mode_cache(self.cfg.base_url, self.cfg.model,
                                     self._schema_supported)

        t0 = time.time()
        always = _always_thinks(_model_name(self.cfg))
        warmup_tokens = (2048 if always else 512 if self.local_moe else 32)

        # B-02: detach all stream/call callbacks + echo during warmup so "ok"
        # never leaks into chat, terminal, or events.jsonl, and snapshot/restore
        # stats and last-* telemetry so warmup never pollutes turn metrics.
        prev_cb = self.stream_callback
        prev_echo = self.echo_stream
        prev_on_stream = getattr(self, "on_stream", None)
        prev_on_stream_ev = getattr(self, "on_stream_event", None)
        prev_on_call = getattr(self, "on_call", None)
        prev_stats = copy.deepcopy(dict(self.stats))
        prev_last = {k: getattr(self, k, None) for k in (
            "last_prompt_tokens", "last_completion_tokens", "last_total_tokens",
            "last_reasoning_tokens", "last_elapsed_s", "last_tok_per_s",
            "last_ttft_s", "last_prefill_tok_per_s", "last_decode_tok_per_s",
            "last_timings", "last_cache_hit_at")}

        observed_meta: dict[str, str] = {"model": "", "system_fingerprint": ""}
        has_post = callable(getattr(self, "_post", None)) and "chat" not in self.__dict__
        orig_post = getattr(self, "_post", None) if has_post else None

        def _wrapped_post(*args, **kwargs):
            resp = orig_post(*args, **kwargs)
            try:
                gen = self._extract_server_generation(getattr(resp, "headers", None), None)
                if gen and not observed_meta.get("server_generation"):
                    observed_meta["server_generation"] = gen
                if not getattr(self, "_response_is_sse", lambda _r: False)(resp):
                    body = resp.json()
                    if isinstance(body, dict):
                        if body.get("model"):
                            observed_meta["model"] = str(body["model"]).strip()
                        if body.get("system_fingerprint"):
                            observed_meta["system_fingerprint"] = str(body["system_fingerprint"]).strip()
                else:
                    orig_iter = getattr(resp, "iter_lines", None)
                    if callable(orig_iter):
                        def _tee_lines(*ia, **ik):
                            for line in orig_iter(*ia, **ik):
                                try:
                                    s = line.decode("utf-8", errors="ignore") if isinstance(line, (bytes, bytearray)) else str(line)
                                    if s.startswith("data:") and "{" in s:
                                        obj = json.loads(s[5:].strip())
                                        if isinstance(obj, dict):
                                            if obj.get("model") and not observed_meta["model"]:
                                                observed_meta["model"] = str(obj["model"]).strip()
                                            if obj.get("system_fingerprint") and not observed_meta["system_fingerprint"]:
                                                observed_meta["system_fingerprint"] = str(obj["system_fingerprint"]).strip()
                                except Exception:
                                    pass
                                yield line
                        resp.iter_lines = _tee_lines
            except Exception:
                pass
            return resp

        self.stream_callback = None
        self.echo_stream = False
        self.on_stream = None
        if hasattr(self, "on_stream_event"):
            self.on_stream_event = None
        self.on_call = None
        if has_post and orig_post is not None:
            self._post = _wrapped_post
        prev_in_warmup = bool(getattr(self, "_in_warmup", False))
        self._in_warmup = True
        try:
            self.chat([{"role": "system", "content": "You are a terse assistant."},
                       {"role": "user", "content": "Reply with the single word: ok"}],
                      max_tokens=warmup_tokens, stream=False,
                      disable_thinking=True)
        finally:
            self._in_warmup = prev_in_warmup
            if has_post:
                if "_post" in self.__dict__:
                    del self.__dict__["_post"]
            self.stream_callback = prev_cb
            self.echo_stream = prev_echo
            self.on_stream = prev_on_stream
            if hasattr(self, "on_stream_event"):
                self.on_stream_event = prev_on_stream_ev
            self.on_call = prev_on_call
            self.stats.clear()
            self.stats.update(prev_stats)
            for k, v in prev_last.items():
                setattr(self, k, v)

        served_model = observed_meta.get("model", "")
        self._last_warmup_served_model = served_model
        self._last_warmup_system_fingerprint = observed_meta.get("system_fingerprint", "")

        resolved_model = getattr(self, "_resolved_model_id", "") or ""
        matched_entry = None
        mprobe = None
        if served_model and not self._model_ids_match(served_model, wire_model) and not (
            resolved_model and self._model_ids_match(served_model, resolved_model)
        ):
            # Check /models once in case cfg.model is an alias mapped to served_model.
            if not skip_extra_probes:
                mprobe = self._probe_models_endpoint()
                if mprobe.get("ok"):
                    matched_entry = self._pick_model(mprobe.get("entries") or [], wire_model)
                    if matched_entry is not None:
                        resolved_model = self._entry_canonical_id(matched_entry) or resolved_model
            if not self._model_ids_match(served_model, wire_model, matched_entry):
                raise LLMError(
                    f"wrong_served_model: requested '{self.cfg.model}', "
                    f"but server responded with '{served_model}'."
                )

        absorbed_info: dict = {}
        mprobe_gen = ""
        probe_paths_set = set(live.get("supported_paths") or ())
        check_alias_on_reuse = False
        if not skip_extra_probes:
            if mprobe is None:
                mprobe = self._probe_models_endpoint()
            if isinstance(mprobe, dict) and mprobe.get("ok"):
                mprobe_gen = str(mprobe.get("server_generation") or "")
                entries = mprobe.get("entries") or []
                if matched_entry is None:
                    matched_entry = self._pick_model(entries, wire_model)
                if matched_entry is not None:
                    resolved_model = self._entry_canonical_id(matched_entry) or resolved_model
                    if resolved_model:
                        self._resolved_model_id = resolved_model
                    absorbed_info = self._absorb_model_list(entries, "openai-models", wire_model)
                    probe_paths_set.add("/v1/models")
                    check_alias_on_reuse = True

        took = time.time() - t0
        if took > 5:
            print(f"[model ready after {took:.0f}s]", file=sys.stderr)
        # The model is resident now: one cheap request can measure the real
        # chars-per-token so the fit math stops guessing.
        if force:
            try:
                self.calibrate_tokenizer(force=True)
            except TypeError:
                self.calibrate_tokenizer()
        else:
            self.calibrate_tokenizer()

        post_resident = list(live.get("resident") or [])
        if not skip_extra_probes and state is not None:
            post_state = self.loaded_models()
            if isinstance(post_state, dict):
                post_resident = [m for m, st in post_state.items() if st == "loaded"]
        was_resident = bool(
            post_resident and any(
                self._model_ids_match(r, wire_model, matched_entry)
                or (resolved_model and self._model_ids_match(r, resolved_model, matched_entry))
                for r in post_resident
            )
        )
        server_gen = (
            observed_meta.get("server_generation")
            or live.get("server_generation")
            or mprobe_gen
            or ""
        )
        if server_gen:
            self._observed_server_generation = server_gen
        if absorbed_info:
            self._observed_absorbed_info = dict(absorbed_info)
        final_resolved = resolved_model or wire_model
        # LH3 / A3: purge any persisted slot ownership records that conflict
        # with the newly verified live server_generation or model fingerprint.
        try:
            from ... import kv_persist
            live_ident = self._kv_current_identity()
            kv_persist.purge_incompatible_slots(
                self.cfg.base_url,
                model_id=str(getattr(self.cfg, "model", "") or ""),
                server_generation=server_gen,
                fingerprint_sig=live_ident["fingerprint_sig"],
            )
        except Exception:
            pass
        verified_card_sig = None
        try:
            from ... import modelcard as modelcard_mod
            saved_card = modelcard_mod.load(self.cfg, allow_stale=True)
            if saved_card is not None:
                verified_card_sig = self._card_identity_sig(saved_card)
        except Exception:
            pass
        verified_live_sig = self._live_identity_sig(
            final_resolved, absorbed_info, server_gen, cfg_fp,
        )
        return {
            "endpoint": endpoint,
            "requested_model": str(getattr(self.cfg, "model", "") or ""),
            "wire_model": wire_model,
            "resolved_model": final_resolved,
            "served_model": served_model,
            "system_fingerprint": observed_meta.get("system_fingerprint", ""),
            "server_generation": server_gen,
            "absorbed_info": dict(absorbed_info),
            "check_alias_on_reuse": check_alias_on_reuse,
            "probe_paths": tuple(sorted(probe_paths_set)),
            "was_resident": was_resident,
            "chars_per_token": float(getattr(self, "chars_per_token", 0.0) or 0.0),
            "no_system_role": bool(getattr(self, "_no_system_role", False)),
            "schema_supported": getattr(self, "_schema_supported", None),
            "cfg_fp": cfg_fp,
            "epoch": start_epoch,
            "verified_at": time.monotonic(),
            "generation_verified": True,
            "verified_card_sig": verified_card_sig,
            "verified_live_sig": verified_live_sig,
        }

    @request_scope
    def calibrate_tokenizer(self, *, force: bool = False) -> None:
        """Derive chars-per-token from the server's tokenizer endpoint
        (LM Studio `/api/v0/tokenize`, llama.cpp `/tokenize`). Best-effort:
        with no endpoint the module heuristic (~3.6) stays in effect."""
        if self._cancel_requested():
            raise CancelledError(
                "tokenizer calibration cancelled (Stop pressed)")
        self._bind_request(None, 0)
        endpoint, wire_model, transport_sig = self._readiness_cache_scope()
        cfg_fp = _cfg_identity_tuple(self.cfg)
        cache_key = (endpoint, wire_model.lower(), transport_sig)
        if not force:
            with _READINESS_LOCK:
                cur_epoch = _epoch_for_locked(endpoint, wire_model)
                cached = _READINESS_CACHE.get(cache_key)
                if (
                    cached is not None
                    and cached.get("epoch") == cur_epoch
                    and cached.get("cfg_fp") == cfg_fp
                    and float(cached.get("chars_per_token") or 0.0) > 0.0
                    and (time.monotonic() - float(cached.get("verified_at", 0.0))) < _DEFAULT_READINESS_TTL_S
                ):
                    self.chars_per_token = float(cached["chars_per_token"])
                    return

        sample = _TOKENIZER_SAMPLE
        root = _server_root(self.cfg.base_url)
        for url, payload in (
                (root + "/api/v0/tokenize",
                 {"model": self.cfg.model, "prompt": sample,
                  "add_special_tokens": False}),
                (root + "/tokenize", {"content": sample})):
            if self._cancel_requested():
                raise CancelledError(
                    "tokenizer calibration cancelled (Stop pressed)")
            try:
                r = requests.post(url, headers=self.headers, json=payload,
                                  timeout=10)
                try:
                    if r.status_code != 200:
                        continue
                    d = r.json()
                finally:
                    _close(r)
                n = _positive_int(d.get("count")) or \
                    (len(d["tokens"]) if isinstance(d.get("tokens"), list) else 0)
                if n > 0:
                    cpt = len(sample) / n
                    if 1.0 <= cpt <= 8.0:
                        self.chars_per_token = cpt
                        with _READINESS_LOCK:
                            cur_epoch = _epoch_for_locked(endpoint, wire_model)
                            existing = _READINESS_CACHE.get(cache_key)
                            if existing is not None and existing.get("epoch") == cur_epoch:
                                existing["chars_per_token"] = cpt
                            else:
                                _READINESS_CACHE[cache_key] = {
                                    "endpoint": endpoint,
                                    "requested_model": str(getattr(self.cfg, "model", "") or ""),
                                    "wire_model": wire_model,
                                    "resolved_model": wire_model,
                                    "chars_per_token": cpt,
                                    "cfg_fp": cfg_fp,
                                    "epoch": cur_epoch,
                                    "verified_at": time.monotonic(),
                                    "generation_verified": False,
                                }
                        return
            except Exception:
                continue

    def check_readiness(self, *, probe_generation: bool = True,
                        force: bool = False) -> dict:
        """LH6: Truthful structured readiness check.

        Distinguishes ``reachable``, ``listed``, ``resident``,
        ``generation_verified``, ``unverified_identity``, ``missing_model``,
        ``inaccessible``, and ``wrong_served_model`` with exact evidence and an
        actionable next step.

        Hosted endpoints NEVER silently bill a generation call during a status
        check. Local context/OOM failures include a measured smaller preset
        suggestion showing the exact config changes.
        """
        if self._cancel_requested():
            raise CancelledError("model readiness check cancelled (Stop pressed)")

        requested_model = str(getattr(self.cfg, "model", "") or "").strip()
        wire_model = _canonical_model(
            getattr(self, "_wire_model", "") or requested_model)
        hosted = not _is_local_server(self.cfg)
        endpoint = _canonical_endpoint(getattr(self.cfg, "base_url", ""))

        mprobe = self._probe_models_endpoint()
        server_gen = str(mprobe.get("server_generation") or "")
        listed_ids = list(mprobe.get("ids") or [])
        entries = list(mprobe.get("entries") or [])

        if mprobe.get("inaccessible"):
            return {
                "status": "inaccessible",
                "ok": False,
                "reachable": bool(mprobe.get("reachable")),
                "listed": False,
                "resident": False,
                "generation_verified": False,
                "generation_ok": False,
                "identity_verified": False,
                "hosted": hosted,
                "requested_model": requested_model,
                "resolved_model": "",
                "served_model": "",
                "alias_mapped": False,
                "listed_models": [],
                "resident_models": [],
                "endpoint": endpoint,
                "fingerprint": {},
                "server_generation": server_gen,
                "evidence": str(mprobe.get("error_detail") or "Endpoint inaccessible."),
                "next_step": str(mprobe.get("next_step") or "Check credentials, endpoint URL, and server status."),
                "suggested_preset": None,
                "cached": False,
            }

        list_disabled = bool(mprobe.get("list_disabled"))
        matched_entry = None
        resolved_model = ""
        alias_mapped = False
        listed = False
        absorbed: dict = {}

        if mprobe.get("ok"):
            matched_entry = self._pick_model(entries, wire_model)
            if matched_entry is None:
                return {
                    "status": "missing_model",
                    "ok": False,
                    "reachable": True,
                    "listed": False,
                    "resident": False,
                    "generation_verified": False,
                    "generation_ok": False,
                    "identity_verified": False,
                    "hosted": hosted,
                    "requested_model": requested_model,
                    "resolved_model": "",
                    "served_model": "",
                    "alias_mapped": False,
                    "listed_models": listed_ids,
                    "resident_models": [],
                    "endpoint": endpoint,
                    "fingerprint": {},
                    "server_generation": server_gen,
                    "evidence": (
                        f"Endpoint reachable; requested model '{requested_model}' "
                        f"is missing from model list ({len(listed_ids)} listed"
                        + (f": {', '.join(listed_ids[:8])}" if listed_ids else "")
                        + ")."
                    ),
                    "next_step": (
                        f"Switch to a listed model ({', '.join(listed_ids[:5])}) "
                        f"or load '{requested_model}' on the server."
                        if listed_ids else
                        f"Load or pull '{requested_model}' on the server."
                    ),
                    "suggested_preset": None,
                    "cached": False,
                }
            listed = True
            resolved_model = self._entry_canonical_id(matched_entry) or wire_model
            alias_mapped = bool(
                resolved_model and resolved_model.lower() != wire_model.lower()
            )
            if resolved_model:
                self._resolved_model_id = resolved_model
            absorbed = self._absorb_model_list(entries, "openai-models", wire_model)

        # Hosted endpoints NEVER bill a generation call to check status.
        if hosted:
            if list_disabled:
                return {
                    "status": "unverified_identity",
                    "ok": None,
                    "reachable": True,
                    "listed": False,
                    "resident": False,
                    "generation_verified": False,
                    "generation_ok": False,
                    "identity_verified": False,
                    "hosted": True,
                    "requested_model": requested_model,
                    "resolved_model": "",
                    "served_model": "",
                    "alias_mapped": False,
                    "listed_models": [],
                    "resident_models": [],
                    "endpoint": endpoint,
                    "fingerprint": {},
                    "server_generation": server_gen,
                    "evidence": (
                        f"Gateway answered HTTP {mprobe.get('status_code') or '?'} on "
                        "/models (listing disabled); hosted generation probe skipped "
                        "to avoid billing."
                    ),
                    "next_step": (
                        "Model identity cannot be verified from /models without billing; "
                        "send a real turn to verify gateway routing."
                    ),
                    "suggested_preset": None,
                    "cached": False,
                }
            alias_note = f" (alias mapped to '{resolved_model}')" if alias_mapped else ""
            return {
                "status": "listed",
                "ok": True,
                "reachable": True,
                "listed": True,
                "resident": False,
                "generation_verified": False,
                "generation_ok": False,
                "identity_verified": True,
                "hosted": True,
                "requested_model": requested_model,
                "resolved_model": resolved_model,
                "served_model": "",
                "alias_mapped": alias_mapped,
                "listed_models": listed_ids,
                "resident_models": [],
                "endpoint": endpoint,
                "fingerprint": {k: v for k, v in absorbed.items() if k in (
                    "size_bytes", "context_length", "quantization", "digest", "tokenizer", "template")},
                "server_generation": server_gen,
                "evidence": (
                    f"Hosted catalog confirmed '{requested_model}'{alias_note}; "
                    "generation probe skipped to avoid billing."
                ),
                "next_step": (
                    "Catalog listing does not prove entitlement, tool support, or usable "
                    "context; those are confirmed on your first turn."
                ),
                "suggested_preset": None,
                "cached": False,
            }

        # Local server: check residency + A3 card identity drift before probing.
        live = self._probe_live_identity()
        if live.get("server_generation") and not server_gen:
            server_gen = str(live["server_generation"])
        resident_models = list(live.get("resident") or [])
        is_resident = any(
            self._model_ids_match(r, wire_model, matched_entry)
            or (resolved_model and self._model_ids_match(r, resolved_model, matched_entry))
            for r in resident_models
        )

        endpoint_key, wire_key, transport_sig = self._readiness_cache_scope()
        cache_key = (endpoint_key, wire_key.lower(), transport_sig)
        cfg_fp = _cfg_identity_tuple(self.cfg)
        with _READINESS_LOCK:
            cur_epoch = _epoch_for_locked(endpoint_key, wire_key)
            raw_cached = _READINESS_CACHE.get(cache_key)
            cached_entry = dict(raw_cached) if raw_cached is not None else None

        if cached_entry is not None:
            cached_resolved = str(cached_entry.get("resolved_model") or "")
            cached_gen = str(cached_entry.get("server_generation") or "")
            cached_absorbed = cached_entry.get("absorbed_info") or {}
            if resolved_model and cached_resolved and resolved_model.lower() != cached_resolved.lower():
                invalidate_readiness(
                    endpoint, requested_model,
                    reason=f"alias_repointed:{cached_resolved}->{resolved_model}",
                )
                cached_entry = None
            elif server_gen and cached_gen and server_gen != cached_gen:
                invalidate_readiness(
                    endpoint, requested_model,
                    reason="server_generation_changed",
                )
                cached_entry = None
            elif any(
                absorbed.get(k) and cached_absorbed.get(k) and absorbed[k] != cached_absorbed[k]
                for k in ("size_bytes", "context_length", "quantization", "digest", "tokenizer", "template")
            ):
                invalidate_readiness(
                    endpoint, requested_model,
                    reason="live_fingerprint_changed",
                )
                cached_entry = None

        # A3: check saved card identity against live metadata; invalidate on drift/repoint/reprobe.
        saved_card = None
        try:
            from ... import modelcard as modelcard_mod
            live_info = dict(absorbed)
            if resolved_model:
                live_info["resolved_model"] = resolved_model
            saved_card = modelcard_mod.load(self.cfg, allow_stale=True)
            if saved_card is not None:
                id_check = modelcard_mod.verify_card_identity(
                    saved_card, info=live_info, cfg=self.cfg)
                if id_check.get("drift") or id_check.get("alias_repointed"):
                    invalidate_readiness(
                        endpoint, requested_model,
                        reason="card_identity_drift:" + ",".join(id_check.get("drift") or ["alias"]),
                    )
                elif id_check.get("requires_reprobe") or id_check.get("legacy_no_fingerprint"):
                    card_sig = self._card_identity_sig(saved_card)
                    live_sig = self._live_identity_sig(
                        resolved_model or wire_model,
                        absorbed,
                        server_gen,
                        cfg_fp,
                    )
                    already_verified = (
                        cached_entry is not None
                        and bool(cached_entry.get("generation_verified"))
                        and cached_entry.get("epoch") == cur_epoch
                        and cached_entry.get("cfg_fp") == cfg_fp
                        and cached_entry.get("verified_card_sig") == card_sig
                        and cached_entry.get("verified_live_sig") == live_sig
                    )
                    if not already_verified:
                        invalidate_readiness(
                            endpoint, requested_model,
                            reason="legacy_card_requires_reprobe",
                        )
        except Exception:
            pass

        if not probe_generation:
            if is_resident:
                return {
                    "status": "resident",
                    "ok": True,
                    "reachable": True,
                    "listed": listed,
                    "resident": True,
                    "generation_verified": False,
                    "generation_ok": False,
                    "identity_verified": bool(listed or is_resident),
                    "hosted": False,
                    "requested_model": requested_model,
                    "resolved_model": resolved_model or wire_model,
                    "served_model": "",
                    "alias_mapped": alias_mapped,
                    "listed_models": listed_ids,
                    "resident_models": resident_models,
                    "endpoint": endpoint,
                    "fingerprint": absorbed,
                    "server_generation": server_gen,
                    "evidence": f"Model '{resolved_model or requested_model}' is resident in server memory (generation not probed).",
                    "next_step": "Run generation check or send a prompt to verify inference.",
                    "suggested_preset": None,
                    "cached": False,
                }
            if listed:
                return {
                    "status": "listed",
                    "ok": True,
                    "reachable": True,
                    "listed": True,
                    "resident": False,
                    "generation_verified": False,
                    "generation_ok": False,
                    "identity_verified": True,
                    "hosted": False,
                    "requested_model": requested_model,
                    "resolved_model": resolved_model,
                    "served_model": "",
                    "alias_mapped": alias_mapped,
                    "listed_models": listed_ids,
                    "resident_models": resident_models,
                    "endpoint": endpoint,
                    "fingerprint": absorbed,
                    "server_generation": server_gen,
                    "evidence": f"Model '{requested_model}' is listed by the local server (not yet resident/probed).",
                    "next_step": "Run Check Model or send a prompt to load weights and verify generation.",
                    "suggested_preset": None,
                    "cached": False,
                }
            return {
                "status": "reachable",
                "ok": None,
                "reachable": True,
                "listed": False,
                "resident": False,
                "generation_verified": False,
                "generation_ok": False,
                "identity_verified": False,
                "hosted": False,
                "requested_model": requested_model,
                "resolved_model": "",
                "served_model": "",
                "alias_mapped": False,
                "listed_models": [],
                "resident_models": resident_models,
                "endpoint": endpoint,
                "fingerprint": {},
                "server_generation": server_gen,
                "evidence": "Local endpoint answered HTTP, but model listing is disabled and generation was not probed.",
                "next_step": "Run a generation check to confirm the served model.",
                "suggested_preset": None,
                "cached": False,
            }

        # Run local generation verification via warmup (coalesced / cached).
        was_cached = False
        try:
            self.warmup(force=force)
            was_cached = bool(getattr(self, "_last_warmup_cached", False))
        except CancelledError:
            raise
        except LLMError as exc:
            msg = str(exc)
            if "wrong_served_model:" in msg:
                served_hint = msg.split("responded with", 1)[-1].strip(" .'")
                return {
                    "status": "wrong_served_model",
                    "ok": False,
                    "reachable": True,
                    "listed": listed,
                    "resident": is_resident,
                    "generation_verified": False,
                    "generation_ok": False,
                    "identity_verified": False,
                    "hosted": False,
                    "requested_model": requested_model,
                    "resolved_model": resolved_model,
                    "served_model": served_hint,
                    "alias_mapped": alias_mapped,
                    "listed_models": listed_ids,
                    "resident_models": resident_models,
                    "endpoint": endpoint,
                    "fingerprint": absorbed,
                    "server_generation": server_gen,
                    "evidence": msg,
                    "next_step": (
                        f"Load '{requested_model}' on the server or update the profile "
                        f"model to '{served_hint or 'the active model'}'."
                    ),
                    "suggested_preset": None,
                    "cached": False,
                }
            preset = _suggest_smaller_preset(self.cfg, msg)
            err_line = msg.splitlines()[0][:240] if msg else "local warmup failed"
            next_step = (
                preset["summary"]
                if preset is not None
                else "Inspect server logs or load the model manually in your model server."
            )
            return {
                "status": "inaccessible",
                "ok": False,
                "reachable": True,
                "listed": listed,
                "resident": is_resident,
                "generation_verified": False,
                "generation_ok": False,
                "identity_verified": False,
                "hosted": False,
                "requested_model": requested_model,
                "resolved_model": resolved_model,
                "served_model": "",
                "alias_mapped": alias_mapped,
                "listed_models": listed_ids,
                "resident_models": resident_models,
                "endpoint": endpoint,
                "fingerprint": absorbed,
                "server_generation": server_gen,
                "evidence": err_line,
                "next_step": next_step,
                "suggested_preset": preset,
                "cached": False,
            }

        served_model = str(getattr(self, "_last_warmup_served_model", "") or "")
        # Refresh residency after warmup if the server exposes it.
        post_live = self._probe_live_identity(paths=live.get("supported_paths") or ())
        post_resident = list(post_live.get("resident") or resident_models)
        if post_live.get("server_generation") and not server_gen:
            server_gen = str(post_live["server_generation"])

        if served_model and not (
            self._model_ids_match(served_model, wire_model, matched_entry)
            or (resolved_model and self._model_ids_match(served_model, resolved_model, matched_entry))
        ):
            invalidate_readiness(endpoint, requested_model, reason="wrong_served_model")
            return {
                "status": "wrong_served_model",
                "ok": False,
                "reachable": True,
                "listed": listed,
                "resident": bool(post_resident),
                "generation_verified": False,
                "generation_ok": False,
                "identity_verified": False,
                "hosted": False,
                "requested_model": requested_model,
                "resolved_model": resolved_model,
                "served_model": served_model,
                "alias_mapped": alias_mapped,
                "listed_models": listed_ids,
                "resident_models": post_resident,
                "endpoint": endpoint,
                "fingerprint": absorbed,
                "server_generation": server_gen,
                "evidence": (
                    f"Requested '{requested_model}', but server responded with "
                    f"model '{served_model}'."
                ),
                "next_step": (
                    f"Unload '{served_model}' and load '{requested_model}', or switch "
                    f"the profile model to '{served_model}'."
                ),
                "suggested_preset": None,
                "cached": False,
            }

        if post_resident and not any(
            self._model_ids_match(r, wire_model, matched_entry)
            or (resolved_model and self._model_ids_match(r, resolved_model, matched_entry))
            for r in post_resident
        ) and not (served_model and self._model_ids_match(served_model, wire_model, matched_entry)):
            invalidate_readiness(endpoint, requested_model, reason="wrong_resident_model")
            return {
                "status": "wrong_served_model",
                "ok": False,
                "reachable": True,
                "listed": listed,
                "resident": True,
                "generation_verified": False,
                "generation_ok": False,
                "identity_verified": False,
                "hosted": False,
                "requested_model": requested_model,
                "resolved_model": resolved_model,
                "served_model": post_resident[0],
                "alias_mapped": alias_mapped,
                "listed_models": listed_ids,
                "resident_models": post_resident,
                "endpoint": endpoint,
                "fingerprint": absorbed,
                "server_generation": server_gen,
                "evidence": (
                    f"Requested '{requested_model}', but server has "
                    f"{', '.join(post_resident)} resident instead."
                ),
                "next_step": (
                    f"Load '{requested_model}' on the server or switch the profile "
                    f"to '{post_resident[0]}'."
                ),
                "suggested_preset": None,
                "cached": False,
            }

        # Update cache entry with absorbed /models metadata & alias resolution so
        # warm follow-ups detect alias repointing and fingerprint drift.
        with _READINESS_LOCK:
            cached_entry = _READINESS_CACHE.get(cache_key)
            if cached_entry is not None:
                if resolved_model:
                    cached_entry["resolved_model"] = resolved_model
                if absorbed:
                    cached_entry["absorbed_info"] = dict(absorbed)
                if server_gen and not cached_entry.get("server_generation"):
                    cached_entry["server_generation"] = server_gen
                paths = set(cached_entry.get("probe_paths") or ())
                if mprobe.get("ok"):
                    paths.add("/v1/models")
                    cached_entry["check_alias_on_reuse"] = True
                cached_entry["probe_paths"] = tuple(sorted(paths))
                if saved_card is not None:
                    cached_entry["verified_card_sig"] = self._card_identity_sig(saved_card)
                cached_entry["verified_live_sig"] = self._live_identity_sig(
                    str(cached_entry.get("resolved_model") or wire_key),
                    cached_entry.get("absorbed_info"),
                    str(cached_entry.get("server_generation") or ""),
                    cfg_fp,
                )

        # List-disabled gateway where generation succeeded but response omitted model ID.
        if list_disabled and not served_model and not post_resident:
            return {
                "status": "unverified_identity",
                "ok": None,
                "reachable": True,
                "listed": False,
                "resident": False,
                "generation_verified": False,
                "generation_ok": True,
                "identity_verified": False,
                "hosted": False,
                "requested_model": requested_model,
                "resolved_model": "",
                "served_model": "",
                "alias_mapped": False,
                "listed_models": [],
                "resident_models": [],
                "endpoint": endpoint,
                "fingerprint": absorbed,
                "server_generation": server_gen,
                "evidence": (
                    "Model listing is disabled on this gateway and the generation "
                    "response omitted a model id; reply succeeded, but model identity "
                    "is unverified."
                ),
                "next_step": (
                    "Expose /v1/models or have the gateway echo 'model' in chat "
                    "responses to verify served model identity."
                ),
                "suggested_preset": None,
                "cached": was_cached,
            }

        alias_note = f" (alias mapped to '{resolved_model}')" if alias_mapped else ""
        src_note = (
            "via generation response (model list disabled)"
            if list_disabled
            else "via model list and generation probe"
        )
        return {
            "status": "generation_verified",
            "ok": True,
            "reachable": True,
            "listed": listed,
            "resident": True,
            "generation_verified": True,
            "generation_ok": True,
            "identity_verified": True,
            "hosted": False,
            "requested_model": requested_model,
            "resolved_model": resolved_model or served_model or wire_model,
            "served_model": served_model or resolved_model or wire_model,
            "alias_mapped": alias_mapped,
            "listed_models": listed_ids,
            "resident_models": post_resident,
            "endpoint": endpoint,
            "fingerprint": absorbed,
            "server_generation": server_gen,
            "evidence": (
                f"Confirmed '{requested_model}'{alias_note} {src_note}"
                + (f"; tokenizer cpt={self.chars_per_token:.2f}"
                   if getattr(self, "chars_per_token", 0.0) else "")
                + "."
            ),
            "next_step": "",
            "suggested_preset": None,
            "cached": was_cached,
        }

    def doctor_prompt_cache(self, delay: float = 2.0) -> str:
        """Send one >= 1.2k-token prompt twice, a few seconds apart, and report
        whether the second call hit a cache: 'observed', 'not observed', or
        'explicit-only' (the provider table says explicit markers are the only
        path). Never 'unsupported': DeepSeek-style caches persist
        asynchronously, so a single miss proves nothing."""
        from ...providers import provider_for
        text = "\n".join(
            f"Line {i:03d}: the quick brown fox jumps over the lazy dog."
            for i in range(130))
        msgs = [{"role": "system", "content": text}]
        try:
            self.chat(msgs, max_tokens=8)
            time.sleep(delay)
            before = int(self.stats.get("cached_tokens", 0) or 0)
            self.chat(msgs, max_tokens=8)
        except Exception:
            return "not observed"
        if int(self.stats.get("cached_tokens", 0) or 0) > before:
            return "observed"
        prov = provider_for(self.cfg.base_url, self.cfg.model)
        if prov.cache_mode == "explicit":
            return "explicit-only"
        return "not observed"

    @request_scope
    def probe_json_modes(self) -> list[tuple[str, bool, str]]:
        """`pedacito config --doctor`: one tiny request per structured-output
        mode. Returns [(mode, ok, detail)] for json_schema (strict grammar),
        json_object, and plain prompting; `ok` means the reply parsed as the
        expected JSON object. A json_schema verdict is remembered for runs.

        WP-9618 Repair 4: each probe binds the request-local policy first;
        a policy denial fails closed with zero POSTs and never poisons the
        7-day server_modes.json cache with schema_supported=false."""
        from ... import model_policy as _mp
        user = ("Reply with one JSON object only, no prose: "
                '{"action": "done", "file": "", "reasoning": "probe"}')
        results: list[tuple[str, bool, str]] = []
        policy_denied = False
        for mode, fmt in (
                ("json_schema",
                 {"type": "json_schema",
                  "json_schema": {"name": "step", "strict": True,
                                  "schema": _PROBE_SCHEMA}}),
                ("json_object", {"type": "json_object"}),
                ("prompt", None)):
            try:
                try:
                    prompt_tokens = max(0, self.estimate_tokens(user))
                except Exception:
                    prompt_tokens = max(1, len(user) // 4)
                self._bind_request(prompt_tokens, 120)
                payload = {
                    "model": self.cfg.model,
                    "messages": [{"role": "user", "content": user}],
                    "max_tokens": 120,
                    "stream": False,
                }
                hosted, pinned_temp = _hosted_sampling(self.cfg)
                if not _omit_hosted_temp(self.cfg, hosted, pinned_temp):
                    payload["temperature"] = (
                        pinned_temp if pinned_temp is not None
                        else self.cfg.temperature)
                if fmt is not None:
                    payload["response_format"] = fmt
                try:
                    from ...lora import apply_lora_adapter_payload
                    apply_lora_adapter_payload(self.cfg, payload)
                except Exception:
                    pass
                r = self._post(payload)
                try:
                    data = r.json()
                finally:
                    _close(r)
                text = (extract_content(data["choices"][0]["message"]) or "").strip()
                i, j = text.find("{"), text.rfind("}")
                obj = json.loads(text[i:j + 1]) if i != -1 and j > i else None
                if isinstance(obj, dict) and obj.get("action") == "done":
                    results.append((mode, True, "valid JSON object"))
                else:
                    results.append((mode, False,
                                    f"reply was not the expected object: "
                                    f"{text[:80]!r}"))
            except _mp.ModelPolicyError as e:
                policy_denied = True
                results.append((mode, False,
                                f"model policy denied: {e}"[:160]))
            except LLMError as e:
                results.append((mode, False, str(e).split("\n")[0][:160]))
            except Exception as e:
                results.append((mode, False, f"{type(e).__name__}: {e}"[:160]))
        if self.cfg.json_mode != "object" and not policy_denied:
            for mode, ok, _detail in results:
                if mode == "json_schema":
                    self._schema_supported = ok
                    _save_mode_cache(self.cfg.base_url, self.cfg.model, ok)
        return results

    @request_scope
    def check(self, warn: bool = True) -> str:
        """Verify the server is reachable and return its comma-joined model ids;
        with `warn`, print a warning if the configured model is not listed."""
        # A Stop must abort a hung probe immediately, before any network call.
        if self._cancel_requested():
            raise CancelledError("model check cancelled (Stop pressed)")
        self._bind_request(None, 0)
        from ... import transport_anthropic, transport_gemini, transport_openai
        native_anth = transport_anthropic.is_anthropic_native(self.cfg)
        native_gem = transport_gemini.is_gemini_native(self.cfg)
        native_resp = transport_openai.is_openai_responses(self.cfg)
        if native_anth:
            # Anthropic lists models at <origin>/v1/models with x-api-key.
            ep = transport_anthropic.messages_endpoint(self.cfg.base_url)
            url = ep[: -len("/messages")] + "/models"
            headers = transport_anthropic.build_headers(_api_key(self.cfg))
        elif native_gem:
            url = transport_gemini.models_endpoint(self.cfg.base_url)
            headers = transport_gemini.build_headers(_api_key(self.cfg))
        elif native_resp:
            url = transport_openai.models_endpoint(self.cfg.base_url)
            headers = self.headers
        else:
            url = self.cfg.base_url.rstrip("/") + "/models"
            headers = self.headers
        r = None
        try:
            # Re-check after the native-endpoint detection above; register the
            # in-flight response so `cancel()` can close its socket mid-request.
            if self._cancel_requested():
                raise CancelledError("model check cancelled (Stop pressed)")
            r = requests.get(url, headers=headers, timeout=15)
            with self._active_response_lock:
                self._active_response = r
            if self._cancel_requested():
                raise CancelledError("model check cancelled (Stop pressed)")
            r.raise_for_status()
            payload = r.json()
            if native_gem and isinstance(payload, dict) and "models" in payload:
                ids = []
                for m in payload.get("models") or []:
                    if not isinstance(m, dict):
                        continue
                    mid = str(m.get("id") or m.get("name") or "")
                    if mid.startswith("models/"):
                        mid = mid[len("models/"):]
                    if mid:
                        ids.append(mid)
            else:
                ids = [m.get("id", "?") for m in payload.get("data", [])]
        except requests.exceptions.HTTPError as e:
            # BUG-007: the server WAS reached and answered with an error.
            # Name the status (as _post does) instead of sending the user to
            # check their port; a 5xx or a rejected key is not a dead server.
            resp = e.response
            status = resp.status_code if resp is not None else 0
            try:
                body = (resp.text if resp is not None else "")[:500]
            except Exception:
                body = ""
            hint = ""
            if status in (401, 403):
                if native_anth:
                    hint = ("\n  - Anthropic rejected the credentials: set "
                            "ANTHROPIC_API_KEY (or api_key_env), or api_key in "
                            "the profile; it is sent as the x-api-key header.")
                elif native_gem:
                    hint = ("\n  - Gemini rejected the credentials: set "
                            "GEMINI_API_KEY (or api_key_env), or api_key in "
                            "the profile; it is sent as x-goog-api-key.")
                else:
                    env = str(getattr(self.cfg, "api_key_env", "") or "").strip()
                    if env:
                        hint = ("\n  - The server rejected the credentials: "
                                f"api_key_env = \"{env}\" is set, so make sure "
                                f"that environment variable holds a valid key "
                                f"(export {env}=...), or store it with "
                                "`pdc config --keys`.")
                    else:
                        hint = ("\n  - The server rejected the credentials: "
                                "set api_key_env in the profile, or store the "
                                "key in the OS keyring with `pdc config "
                                "--keys`.")
            raise LLMError(f"Server returned {status}: {body}{hint}") from e
        except requests.exceptions.Timeout as e:
            self._emit_event("timeout", timeout_s=15.0,
                             reason_code="model_list")
            raise LLMError(
                f"The server at {self.cfg.base_url} did not answer within "
                "15s while listing models. A local model may still be "
                "loading; try again shortly.") from e
        except ValueError as e:
            # The server answered but with something that is not JSON (an HTML
            # error page, a proxy login screen). That is not an unreachable
            # server, so do not send the user to check the port.
            raise LLMError(
                f"The server at {self.cfg.base_url} answered, but not with "
                "JSON while listing models (an HTML error page or proxy "
                "response is likely). Check base_url and the server logs; "
                "`pedacito doctor` probes the endpoint and model.") from e
        except Exception as e:
            raise LLMError(
                CONNECT_HELP.format(url=self.cfg.base_url) + "\n"
                "  - Set base_url in your config: `pedacito config --init`, then\n"
                "    `pedacito config --check` to test it."
            ) from e
        finally:
            with self._active_response_lock:
                if self._active_response is r:
                    self._active_response = None
            if r is not None:
                _close(r)
        if warn and self.cfg.model not in ids:
            print(f"[warn] model '{self.cfg.model}' not in loaded list: {ids}",
                  file=sys.stderr)
        return ", ".join(ids)
