"""Local-server lifecycle: model listing, warmup, tokenizer, probes."""
from __future__ import annotations

import base64
import copy
import json
import sys
import time
from pathlib import Path
from urllib.parse import quote

from ..caching import _load_mode_cache, _save_mode_cache
from ..diagnostics import (
    CONNECT_HELP,
    _GIB,
    _always_thinks,
    _close,
    _hosted_sampling,
    _model_name,
    _omit_hosted_temp,
    _positive_int,
)
from ..errors import CancelledError, LLMError
from ..routing import _api_key, _is_local_server, _server_root, requests
from ..tokens import (
    _PROBE_SCHEMA,
    _TOKENIZER_SAMPLE,
    extract_content,
    strip_reasoning,
)


class _LocalTransportMixin:
    """Embeddings, vision, model metadata, warmup, tokenizer calibration and
    the ``config --doctor`` probes (all local /v1 + native endpoints)."""

    def embed(self, texts: list[str]) -> list[list[float]]:
        """One embedding vector per text via `<base_url>/embeddings`, in input
        order. Used only by optional semantic search (semantic.py); no chat
        retry/template handling."""
        if isinstance(texts, str):
            texts = [texts]
        if not texts:
            return []
        url = self.cfg.base_url.rstrip("/") + "/embeddings"
        model = getattr(self.cfg, "embedding_model", "") or self.cfg.model
        try:
            r = self._http_post(url, headers=self.headers,
                                json={"model": model, "input": list(texts)},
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

    def vision(self, prompt: str, image_path, model: str | None = None,
               max_tokens: int = 400) -> str:
        """Ask a multimodal model to describe one local image (sent as an
        image_url data URI). A text-only model will reject it; the caller
        reports that as an observation."""
        path = Path(image_path)
        mime = {".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                ".webp": "image/webp"}.get(path.suffix.lower(), "image/png")
        b64 = base64.b64encode(path.read_bytes()).decode("ascii")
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

    def _slot_cache_restore(self, messages: list[dict]) -> None:
        """Best-effort restore of a saved llama.cpp slot KV cache (opt-in).

        No-op unless `kv_cache_persist` is on and the endpoint is a llama.cpp
        local server; the HTTP call is time-boxed and a server without the
        slot API is silently skipped. Restores at most once per cold prefix
        per client: on Turn 2+ the slot is already warm in VRAM and a stale
        disk restore would clobber it. Never mutates `messages`, never raises.
        """
        if not self._kv_persist_enabled():
            return
        if not messages or not isinstance(messages, list):
            return
        try:
            from ... import kv_persist
            sha = self._slot_prefix_sha(messages)
            seen = getattr(self, "_kv_restored_prefixes", None)
            if seen is None:
                seen = set()
                self._kv_restored_prefixes = seen
            if sha in seen:
                return
            seen.add(sha)
            kv_persist.restore_slot_cache(
                self.cfg.base_url, backend="llamacpp",
                model_id=str(getattr(self.cfg, "model", "") or ""),
                prefix_sha=sha,
                headers=self.headers, timeout=5.0)
        except Exception:
            pass

    def _slot_cache_save(self, messages: list[dict]) -> None:
        """Best-effort save of the current prefix as a llama.cpp slot cache."""
        if not self._kv_persist_enabled():
            return
        if not messages or not isinstance(messages, list):
            return
        try:
            from ... import kv_persist
            kv_persist.save_slot_cache(
                self.cfg.base_url, backend="llamacpp",
                model_id=str(getattr(self.cfg, "model", "") or ""),
                prefix_sha=self._slot_prefix_sha(messages),
                headers=self.headers, timeout=5.0)
        except Exception:
            pass

    def loaded_models(self) -> dict[str, str] | None:
        """{model_id: state} from LM Studio's native /api/v0/models (the
        OpenAI /v1/models lists everything downloaded, not what is resident).
        None when the server lacks the endpoint."""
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
    def _pick_model(entries, model: str) -> dict | None:
        """Find the entry for `model` in a server's model list.

        Servers spell the name differently (`id`/`key` with an optional
        `@q4_k_m` variant suffix on LM Studio, `name` on Ollama). Exact matches
        win, then a match ignoring the `@` suffix.
        """
        want = str(model or "").strip().lower()
        if not want:
            return None

        def names(entry: dict) -> list[str]:
            vals = (entry.get("id"), entry.get("key"), entry.get("name"),
                    entry.get("model"), entry.get("model_name"),
                    entry.get("display_name"))
            return [str(v).strip().lower() for v in vals if v]

        for entry in entries:
            if isinstance(entry, dict) and want in names(entry):
                return entry
        base = want.split("@", 1)[0]
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            if any(n.split("@", 1)[0] == base for n in names(entry)):
                return entry
        return None

    def _absorb_model_list(self, entries, source: str,
                           model: str | None = None) -> dict:
        """Extract size/context from the entry for `model` in a model list.

        Absorbs both extensions of the OpenAI /v1/models shape:
          * LM Studio v1: `size_bytes`, `loaded_instances[].config.context_length`,
            `max_context_length`.
          * Lemonade: `size` in GB, `context_length`, `max_context_window`.
        """
        m = self._pick_model(entries, model or self.cfg.model)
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
                or out.get("model_path")):
            return None
        return out

    def warmup(self) -> None:
        """Load the model with one tiny generation before real work begins, so
        a load failure or model-switch wait surfaces once, up front."""
        # E-09: hosted APIs never load local VRAM weights -- warmup is pure
        # latency plus a billed round-trip. Skip it entirely.
        if not _is_local_server(self.cfg):
            return
        # A Stop that landed before warmup must not kick off a load.
        if self._cancel_requested():
            raise CancelledError("warmup cancelled (Stop pressed)")
        state = self.loaded_models()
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
        # Include a system message so a template without a system role (Gemma)
        # is discovered HERE, before the first real turn -- a mid-run flip
        # would rewrite the head of the conversation and break the server's
        # prompt cache at the worst moment.
        # Always-reasoning models (LFM2.5-24B-A2B, GPT-OSS) and tiered
        # local-MoE servers emit a reasoning block before "ok": a 5-token cap
        # starves reasoning and triggers a false model-fit failure during
        # warmup even though the model works fine. Non-thinking models still
        # stop immediately on EOS after "ok".
        # Reserve a guaranteed visible answer for always-thinking families:
        # 512 tokens could be entirely hidden reasoning, so give their warmup
        # a larger budget and ask for non-thinking mode (servers that honour
        # the switch answer immediately; the rest still have room to finish).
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
        self.stream_callback = None
        self.echo_stream = False
        self.on_stream = None
        if hasattr(self, "on_stream_event"):
            self.on_stream_event = None
        self.on_call = None
        try:
            self.chat([{"role": "system", "content": "You are a terse assistant."},
                       {"role": "user", "content": "Reply with the single word: ok"}],
                      max_tokens=warmup_tokens, disable_thinking=True)
        finally:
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
        took = time.time() - t0
        if took > 5:
            print(f"[model ready after {took:.0f}s]", file=sys.stderr)
        # The model is resident now: one cheap request can measure the real
        # chars-per-token so the fit math stops guessing.
        self.calibrate_tokenizer()

    def calibrate_tokenizer(self) -> None:
        """Derive chars-per-token from the server's tokenizer endpoint
        (LM Studio `/api/v0/tokenize`, llama.cpp `/tokenize`). Best-effort:
        with no endpoint the module heuristic (~3.6) stays in effect."""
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
                        return
            except Exception:
                continue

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

    def probe_json_modes(self) -> list[tuple[str, bool, str]]:
        """`pedacito config --doctor`: one tiny request per structured-output
        mode. Returns [(mode, ok, detail)] for json_schema (strict grammar),
        json_object, and plain prompting; `ok` means the reply parsed as the
        expected JSON object. A json_schema verdict is remembered for runs."""
        user = ("Reply with one JSON object only, no prose: "
                '{"action": "done", "file": "", "reasoning": "probe"}')
        results: list[tuple[str, bool, str]] = []
        for mode, fmt in (
                ("json_schema",
                 {"type": "json_schema",
                  "json_schema": {"name": "step", "strict": True,
                                  "schema": _PROBE_SCHEMA}}),
                ("json_object", {"type": "json_object"}),
                ("prompt", None)):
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
            except LLMError as e:
                results.append((mode, False, str(e).split("\n")[0][:160]))
            except Exception as e:
                results.append((mode, False, f"{type(e).__name__}: {e}"[:160]))
        if self.cfg.json_mode != "object":
            for mode, ok, _detail in results:
                if mode == "json_schema":
                    self._schema_supported = ok
                    _save_mode_cache(self.cfg.base_url, self.cfg.model, ok)
        return results

    def check(self, warn: bool = True) -> str:
        """Verify the server is reachable and return its comma-joined model ids;
        with `warn`, print a warning if the configured model is not listed."""
        # A Stop must abort a hung probe immediately, before any network call.
        if self._cancel_requested():
            raise CancelledError("model check cancelled (Stop pressed)")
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
