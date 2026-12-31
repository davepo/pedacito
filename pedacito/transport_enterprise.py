"""Native enterprise provider transports (Azure OpenAI, Amazon Bedrock, Vertex AI).

This module is deliberately pure and offline: every helper is a function of its
arguments and never opens a socket or imports an optional cloud SDK at import
time.  ``LLMClient`` remains the sole owner of HTTP, retries, cancellation,
streaming telemetry and cost accounting; this module provides the wire
translation, auth-header construction, SigV4 signing hook, event-stream parsing
and WP-9208 receipt metadata for the three enterprise providers.

All enterprise transports are strictly opt-in: selecting one requires
``provider = "azure-openai"``, ``"aws-bedrock"`` or ``"google-vertex"`` (or
the matching enterprise config flags).  Default personal/local providers and
routes are untouched.

Public API (see ``__all__`` at the bottom):

* Provider selection: :func:`is_enterprise_provider`,
  :func:`canonical_provider`, :data:`ENTERPRISE_PROVIDER_IDS`.
* Azure OpenAI: :func:`azure_endpoint`, :func:`azure_build_headers`,
  :func:`azure_build_request`, :func:`azure_parse_response`,
  :func:`azure_parse_sse_stream`.
* Amazon Bedrock: :func:`bedrock_endpoint`, :func:`sigv4_sign_request`,
  :func:`sign_bedrock_request`, :func:`bedrock_build_headers`,
  :func:`bedrock_build_request`, :func:`bedrock_parse_response`,
  :func:`bedrock_parse_converse_stream`, :func:`parse_event_stream`,
  :func:`encode_event_stream_event`.
* Vertex AI: :func:`vertex_endpoint`, :func:`vertex_build_headers`,
  :func:`vertex_token_metadata`, :func:`vertex_validate_token`,
  :func:`vertex_build_request`, :func:`vertex_parse_response`,
  :func:`vertex_parse_sse_stream`.
* Generic dispatch: :func:`enterprise_endpoint`, :func:`build_headers`,
  :func:`build_request`, :func:`build_payload`, :func:`parse_response`,
  :func:`parse_json_response`, :func:`parse_sse_stream`.
* Credentials and surrogate isolation: :func:`enterprise_approved_hosts`,
  :func:`register_enterprise_credential`,
  :func:`enterprise_auth_headers`, :func:`resolve_enterprise_headers`,
  :func:`enterprise_surrogate_env`.
* Billing / metadata: :func:`resolve_enterprise_pricing`,
  :func:`enterprise_usage_receipt`, :func:`enterprise_deployment_mapping`,
  :func:`enterprise_metadata`, plus the cache/retention/tier constants.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import hmac
import importlib
import json
import os
import struct
import time
import zlib
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urlparse, urlunparse

# ---------------------------------------------------------------------------
# Provider identifiers
# ---------------------------------------------------------------------------

AZURE_OPENAI = "azure-openai"
AWS_BEDROCK = "aws-bedrock"
GOOGLE_VERTEX = "google-vertex"

ENTERPRISE_PROVIDER_IDS: tuple[str, ...] = (
    AZURE_OPENAI,
    AWS_BEDROCK,
    GOOGLE_VERTEX,
)

_PROVIDER_ALIASES: dict[str, str] = {
    AZURE_OPENAI: AZURE_OPENAI,
    "azure": AZURE_OPENAI,
    "azure_openai": AZURE_OPENAI,
    "azure-openai": AZURE_OPENAI,
    "azureai": AZURE_OPENAI,
    "aws-bedrock": AWS_BEDROCK,
    "aws_bedrock": AWS_BEDROCK,
    "awsbedrock": AWS_BEDROCK,
    "bedrock": AWS_BEDROCK,
    "aws": AWS_BEDROCK,
    "google-vertex": GOOGLE_VERTEX,
    "google_vertex": GOOGLE_VERTEX,
    "googlevertex": GOOGLE_VERTEX,
    "vertex": GOOGLE_VERTEX,
    "vertex-ai": GOOGLE_VERTEX,
    "vertex_ai": GOOGLE_VERTEX,
    "vertexai": GOOGLE_VERTEX,
}

ENTERPRISE_LABELS = {
    AZURE_OPENAI: "Azure OpenAI",
    AWS_BEDROCK: "Amazon Bedrock",
    GOOGLE_VERTEX: "Google Vertex AI",
}

#: Cache behaviour metadata per provider.  These describe only documented
#: usage fields / cache modes; they never invent a discount or retention claim.
CACHE_BEHAVIOR: dict[str, dict[str, Any]] = {
    AZURE_OPENAI: {
        "mode": "implicit",
        "reads": ("prompt_tokens_details.cached_tokens", "cached_tokens"),
        "writes": (
            "prompt_tokens_details.cache_creation_tokens",
            "cache_write_tokens",
        ),
        "supports_explicit_markers": False,
        "discount_inherited_from_direct_provider": False,
    },
    AWS_BEDROCK: {
        "mode": "explicit_or_implicit_model_defined",
        "reads": ("cacheReadInputTokens",),
        "writes": ("cacheWriteInputTokens",),
        "supports_explicit_markers": True,
        "discount_inherited_from_direct_provider": False,
    },
    GOOGLE_VERTEX: {
        "mode": "implicit_and_explicit_context_cache",
        "reads": ("cachedContentTokenCount",),
        "writes": (),
        "supports_explicit_markers": True,
        "explicit_cache_field": "cachedContent",
        "discount_inherited_from_direct_provider": False,
    },
}

#: Retention metadata.  Enterprise deployments carry provider/region policy;
#: Pedacito never assumes zero-data-retention unless the deployment sets it.
RETENTION_METADATA: dict[str, dict[str, Any]] = {
    AZURE_OPENAI: {
        "data_residency": "deployment_resource_region",
        "region_bound": True,
        "zero_data_retention_assumed": False,
        "retention_policy": "provider_deployment_configured",
        "abuse_monitoring_opt_out_assumed": False,
    },
    AWS_BEDROCK: {
        "data_residency": "bedrock_runtime_region",
        "region_bound": True,
        "zero_data_retention_assumed": False,
        "retention_policy": "provider_region_configured",
        "model_training_assumed": False,
    },
    GOOGLE_VERTEX: {
        "data_residency": "vertex_location",
        "region_bound": True,
        "zero_data_retention_assumed": False,
        "retention_policy": "provider_location_configured",
        "abuse_monitoring_opt_out_assumed": False,
    },
}

SERVICE_TIERS: dict[str, tuple[str, ...]] = {
    AZURE_OPENAI: ("standard", "provisioned", "batch", "flex"),
    AWS_BEDROCK: ("standard", "priority", "flex"),
    GOOGLE_VERTEX: ("standard", "flex", "batch"),
}

DEFAULT_AZURE_API_VERSION = "2024-10-21"
DEFAULT_AWS_REGION = "us-east-1"
DEFAULT_VERTEX_LOCATION = "us-central1"


class StreamCancelled(Exception):
    """``parse_sse_stream`` / ``parse_converse_stream`` saw ``cancel_check()``."""


class StreamError(Exception):
    """An enterprise provider error payload arrived mid-stream."""

    def __init__(self, err_type: str = "", message: str = ""):
        super().__init__(message or err_type or "Enterprise stream error")
        self.err_type = err_type or ""


def canonical_provider(provider_or_cfg: Any) -> str:
    """Return the canonical enterprise provider id, or ``""`` when not one."""
    if provider_or_cfg is None:
        return ""
    if not isinstance(provider_or_cfg, str) and not isinstance(
            provider_or_cfg, (bytes, bytearray)):
        raw = str(getattr(provider_or_cfg, "provider", "") or "")
    else:
        raw = str(provider_or_cfg or "")
    key = raw.strip().lower().replace(" ", "-")
    return _PROVIDER_ALIASES.get(key, "")


normalize_enterprise_provider = canonical_provider


def is_enterprise_provider(cfg_or_provider: Any) -> bool:
    """True when ``cfg`` / provider string selects a native enterprise provider."""
    return bool(canonical_provider(cfg_or_provider))


def enterprise_provider_label(provider_or_cfg: Any) -> str:
    prov = canonical_provider(provider_or_cfg)
    return ENTERPRISE_LABELS.get(prov, prov)


# ---------------------------------------------------------------------------
# Presence-preserving usage normalization
# ---------------------------------------------------------------------------


def _usage_field(usage: dict, key: str) -> tuple[bool, int | None]:
    """Preserve provider field presence; explicit zero is valid."""
    if not isinstance(usage, dict) or key not in usage:
        return False, None
    value = usage.get(key)
    if value is None or isinstance(value, bool):
        return True, None
    try:
        if isinstance(value, float):
            if value != value or value in (float("inf"), float("-inf")) \
                    or value < 0 or not value.is_integer():
                return True, None
            n = int(value)
        elif isinstance(value, str):
            raw = value.strip()
            if not raw:
                return True, None
            n = int(raw)
        else:
            n = int(value)
    except (TypeError, ValueError, OverflowError):
        return True, None
    if n < 0:
        return True, None
    return True, n


def _first_field_raw(usage: dict, *keys: str) -> tuple[bool, Any]:
    for key in keys:
        if key not in usage:
            continue
        _present, value = _usage_field(usage, key)
        if value is not None:
            return True, value
        return True, usage.get(key)
    return False, None


def _pick_field(details: dict, usage: dict, key: str) -> tuple[bool, Any]:
    if key in details:
        _present, value = _usage_field(details, key)
        return True, value if value is not None else details.get(key)
    if key in usage:
        _present, value = _usage_field(usage, key)
        return True, value if value is not None else usage.get(key)
    return False, None


def _normalise_usage(usage: dict | None,
                     provider: str = AZURE_OPENAI) -> dict:
    """Normalize Azure/Bedrock/Vertex usage into WP-9619 field evidence keys.

    Emits optional fields only when the provider payload carried them; explicit
    zeros survive; malformed/negative/non-finite values propagate raw so
    ``billing.normalize_usage_evidence`` rejects them instead of treating a bad
    value as reported ``0``.
    """
    usage = usage if isinstance(usage, dict) else {}
    prov = canonical_provider(provider) or AZURE_OPENAI
    out: dict[str, Any] = {}
    if prov == AWS_BEDROCK:
        p_present, p_val = _first_field_raw(usage, "inputTokens", "prompt_tokens")
        c_present, c_val = _first_field_raw(usage, "outputTokens", "completion_tokens")
        r_present, r_val = _first_field_raw(usage, "cacheReadInputTokens", "cached_tokens")
        w_present, w_val = _first_field_raw(
            usage, "cacheWriteInputTokens", "cache_write_tokens")
        t_present, t_val = _first_field_raw(usage, "totalTokens", "total_tokens")
        if p_present:
            out["prompt_tokens"] = p_val
        if c_present:
            out["completion_tokens"] = c_val
        if r_present:
            out["cached_tokens"] = r_val
        if w_present:
            out["cache_write_tokens"] = w_val
        if t_present:
            out["total_tokens"] = t_val
        return out
    if prov == GOOGLE_VERTEX:
        p_present, p_val = _first_field_raw(usage, "promptTokenCount", "prompt_tokens")
        cand_present, cand_val = _first_field_raw(
            usage, "candidatesTokenCount", "completion_tokens")
        thoughts_present, thoughts_val = _first_field_raw(
            usage, "thoughtsTokenCount", "reasoning_tokens")
        cached_present, cached_val = _first_field_raw(
            usage, "cachedContentTokenCount", "cached_tokens")
        write_present, write_val = _first_field_raw(
            usage, "cacheWriteTokenCount", "cache_write_tokens")
        total_present, total_val = _first_field_raw(
            usage, "totalTokenCount", "total_tokens")
        if cached_present:
            out["cached_tokens"] = cached_val
        if write_present:
            out["cache_write_tokens"] = write_val
        if p_present:
            out["prompt_tokens"] = p_val
        completion_known = (
            cand_present and isinstance(cand_val, int)
            and not isinstance(cand_val, bool)
            and (not thoughts_present or (
                isinstance(thoughts_val, int)
                and not isinstance(thoughts_val, bool))))
        if completion_known:
            effective_thoughts = thoughts_val or 0
            out["completion_tokens"] = cand_val + effective_thoughts
            if thoughts_present:
                out["reasoning_tokens"] = effective_thoughts
                out["completion_tokens_details"] = {
                    "reasoning_tokens": effective_thoughts,
                }
        elif cand_present and isinstance(cand_val, int) \
                and not isinstance(cand_val, bool) and not thoughts_present:
            out["completion_tokens"] = cand_val
        elif thoughts_present:
            out["reasoning_tokens"] = thoughts_val
            out["completion_tokens_details"] = {"reasoning_tokens": thoughts_val}
        if total_present:
            out["total_tokens"] = total_val
        return out

    # Azure / OpenAI-compatible shape.
    in_details = usage.get("prompt_tokens_details")
    if not isinstance(in_details, dict):
        in_details = {}
    out_details = usage.get("completion_tokens_details")
    if not isinstance(out_details, dict):
        out_details = {}
    prompt_present, prompt_val = _first_field_raw(
        usage, "prompt_tokens", "input_tokens")
    completion_present, completion_val = _first_field_raw(
        usage, "completion_tokens", "output_tokens")
    cached_present, cached_val = _pick_field(in_details, usage, "cached_tokens")
    if not cached_present:
        cached_present, cached_val = _first_field_raw(
            usage, "prompt_cache_hit_tokens", "cache_read_input_tokens")
    write_present, write_val = _pick_field(
        in_details, usage, "cache_creation_tokens")
    if not write_present:
        write_present, write_val = _pick_field(
            in_details, usage, "cache_write_tokens")
    if not write_present:
        write_present, write_val = _first_field_raw(
            usage, "cache_creation_input_tokens", "cache_write_tokens")
    reasoning_present, reasoning_val = _pick_field(
        out_details, usage, "reasoning_tokens")
    total_present, total_val = _first_field_raw(usage, "total_tokens")
    if cached_present:
        out["cached_tokens"] = cached_val
    if write_present:
        out["cache_write_tokens"] = write_val
    if prompt_present:
        out["prompt_tokens"] = prompt_val
    if completion_present:
        out["completion_tokens"] = completion_val
    if reasoning_present:
        out["reasoning_tokens"] = reasoning_val
        out["completion_tokens_details"] = {"reasoning_tokens": reasoning_val}
    if total_present:
        out["total_tokens"] = total_val
    return out


# ---------------------------------------------------------------------------
# Azure OpenAI
# ---------------------------------------------------------------------------


def _with_query(url: str, extra: dict[str, str]) -> str:
    if not extra:
        return url
    parsed = urlparse(url)
    pairs = parse_qsl(parsed.query, keep_blank_values=True)
    have = {k for k, _v in pairs}
    for key, value in extra.items():
        if value is None or key in have:
            continue
        pairs.append((key, str(value)))
    query = urlencode(pairs)
    return urlunparse(parsed._replace(query=query))


def _format_template(template: str, **values: str) -> str:
    out = str(template or "")
    for key, val in values.items():
        out = out.replace("{" + key + "}", str(val or ""))
    return out


_DEFAULT_LOCAL_BASE_URL = "http://localhost:1234/v1"


def _configured_base_url(cfg: Any, explicit: str = "", field: str = "") -> str:
    """Configured URL for an enterprise provider without the local default."""
    raw = str(explicit or "").strip()
    if raw:
        return raw
    if cfg is not None and field:
        val = str(getattr(cfg, field, "") or "").strip()
        if val:
            return val
    if cfg is None:
        return ""
    base = str(getattr(cfg, "base_url", "") or "").strip()
    if not base:
        return ""
    if base.rstrip("/") == _DEFAULT_LOCAL_BASE_URL.rstrip("/"):
        try:
            src = str((getattr(cfg, "sources", None) or {}).get(
                "base_url", "default") or "default")
        except Exception:
            src = "default"
        if src in ("default", "provider default"):
            return ""
    return base


def azure_endpoint(
    resource: str | None = None,
    deployment: str | None = None,
    api_version: str | None = None,
    *,
    base_url: str = "",
    endpoint: str = "",
    cfg: Any = None,
    path: str = "chat/completions",
) -> str:
    """Map Azure resource/deployment settings to a full endpoint URL.

    Produces ``https://{resource}.openai.azure.com/openai/deployments/
    {deployment}/chat/completions?api-version=...`` (or preserves a configured
    loopback/base URL for offline contract tests).  ``resource`` may also be a
    full https URL.
    """
    res = str(resource if resource is not None else getattr(
        cfg, "azure_openai_resource", "") or "").strip()
    dep = str(deployment if deployment is not None else getattr(
        cfg, "azure_openai_deployment", "") or "").strip()
    ver = str(api_version if api_version is not None else getattr(
        cfg, "azure_openai_api_version", "") or DEFAULT_AZURE_API_VERSION).strip()
    base = _configured_base_url(
        cfg, str(endpoint or base_url or "").strip(), "azure_openai_endpoint")
    if not base and res:
        if res.startswith(("http://", "https://")):
            base = res
        else:
            base = f"https://{res}.openai.azure.com"
    if not base:
        return ""
    base = _format_template(base, resource=res, deployment=dep)
    # Avoid reusing the generic local default as an Azure endpoint unless the
    # caller explicitly passed it (cfg.base_url default is localhost:1234).
    parsed = urlparse(base)
    host = (parsed.hostname or "").lower()
    if "{" in base:
        return ""
    path_part = parsed.path.rstrip("/")
    if path_part.endswith(("/chat/completions", "/responses")):
        url = base
    elif path_part.endswith("/openai/deployments") or "/openai/deployments/" in path_part:
        if dep and not path_part.rstrip("/").split("/")[-1] == dep:
            path_part = path_part.rstrip("/") + "/" + quote(dep, safe="-._~")
        url = urlunparse(parsed._replace(path=path_part + "/" + path.lstrip("/")))
    elif host.endswith(".openai.azure.com") or host.endswith(".cognitiveservices.azure.com") \
            or (dep and not path_part):
        seg = "/openai/deployments/" + quote(dep or "deployment", safe="-._~")
        url = urlunparse(parsed._replace(
            path=path_part + seg + "/" + path.lstrip("/")))
    else:
        # Custom gateway / loopback mock: append the Azure deployment path only
        # when a deployment was explicitly supplied, else use base + path.
        if dep:
            seg = "/openai/deployments/" + quote(dep, safe="-._~")
            url = urlunparse(parsed._replace(
                path=path_part + seg + "/" + path.lstrip("/")))
        else:
            url = urlunparse(parsed._replace(path=path_part + "/" + path.lstrip("/")))
    return _with_query(url, {"api-version": ver})


def azure_build_headers(
    api_key: str = "",
    idempotency_key: str | None = None,
    *,
    auth_mode: str = "api-key",
    aad_token: str = "",
    token_expires_at: float | None = None,
    cfg: Any = None,
) -> dict[str, str]:
    """Build Azure OpenAI request headers.

    ``auth_mode`` ``"api-key"`` sends ``api-key``; ``"aad"`` / ``"bearer"`` /
    ``"entra"`` sends ``Authorization: Bearer <token>``.  Header values may be
    opaque ``pdc-surrogate-...`` handles; the host resolves them at the HTTP
    boundary with :func:`resolve_enterprise_headers`.
    """
    mode = str(auth_mode or getattr(cfg, "azure_openai_auth_mode", "") or "api-key")
    mode = mode.strip().lower()
    key = str(api_key or "")
    tok = str(aad_token or "")
    if mode in ("aad", "bearer", "entra", "azure-ad", "azure_ad", "token"):
        bearer = tok or key
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if bearer:
            headers["Authorization"] = f"Bearer {bearer}"
    else:
        headers = {"Content-Type": "application/json"}
        if key:
            headers["api-key"] = key
    if idempotency_key:
        headers["Idempotency-Key"] = str(idempotency_key)
    # Expiry metadata is validated by callers (azure_token_metadata) rather
    # than emitted as an unverifiable header.
    if token_expires_at is not None and _token_expired(
            token_expires_at):
        raise ValueError("Azure OpenAI AAD token has expired")
    return headers


azure_headers = azure_build_headers


def azure_token_metadata(access_token: str = "", *, expires_at: float | None = None,
                         token_type: str = "Bearer",
                         now: float | None = None) -> dict[str, Any]:
    """Metadata about an Azure AAD token without echoing the secret value."""
    exp = _coerce_timestamp(expires_at)
    cur = time.time() if now is None else float(now)
    expired = exp is not None and exp <= cur
    return {
        "provider": AZURE_OPENAI,
        "auth_mode": "aad",
        "token_type": str(token_type or "Bearer"),
        "token_present": bool(str(access_token or "")),
        "expires_at": exp,
        "expired": bool(expired),
        "expires_within_skew": bool(exp is not None and exp <= cur + 60.0),
        "now": cur,
    }


def _translate_user_content(content: Any) -> Any:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[dict] = []
        for part in content:
            if not isinstance(part, dict):
                continue
            ptype = part.get("type")
            if ptype in ("text", "input_text", "output_text"):
                parts.append({"type": "text", "text": part.get("text") or ""})
            elif ptype in ("image_url", "input_image"):
                img = part.get("image_url")
                if isinstance(img, dict):
                    url = img.get("url")
                else:
                    url = img or part.get("image_url")
                if url:
                    parts.append({"type": "image_url", "image_url": {"url": url}})
        return parts or ""
    return "" if content is None else str(content)


def _openai_messages(messages: list[dict]) -> list[dict]:
    out: list[dict] = []
    for msg in messages or []:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user")
        item: dict[str, Any] = {"role": role}
        content = msg.get("content")
        if role in ("user", "system", "developer"):
            item["content"] = _translate_user_content(content)
        elif role == "assistant":
            if isinstance(content, str):
                item["content"] = content
            elif content is not None:
                item["content"] = _translate_user_content(content)
            for call in msg.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                fn = call.get("function") if isinstance(call.get("function"), dict) else {}
                args = fn.get("arguments") if fn else call.get("arguments")
                if isinstance(args, (dict, list)):
                    args = json.dumps(args)
                item.setdefault("tool_calls", []).append({
                    "id": str(call.get("id") or ""),
                    "type": "function",
                    "function": {
                        "name": str(fn.get("name") or call.get("name") or ""),
                        "arguments": str(args if args is not None else "{}"),
                    },
                })
            if msg.get("reasoning_content"):
                item["reasoning_content"] = str(msg["reasoning_content"])
        elif role == "tool":
            item["content"] = _translate_user_content(content)
            item["tool_call_id"] = str(msg.get("tool_call_id") or "")
            if msg.get("name"):
                item["name"] = str(msg["name"])
        else:
            item["content"] = _translate_user_content(content)
        out.append(item)
    return out


def _openai_tools(tools: list[dict] | None,
                  tool_choice: Any = None) -> tuple[list[dict] | None, Any]:
    if not tools:
        return None, tool_choice
    out: list[dict] = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        if isinstance(tool.get("function"), dict):
            fn = tool["function"]
            out.append({
                "type": "function",
                "function": {
                    "name": fn.get("name") or tool.get("name") or "",
                    "description": fn.get("description") or tool.get("description") or "",
                    "parameters": fn.get("parameters") or tool.get("parameters")
                    or {"type": "object", "properties": {}},
                },
            })
        else:
            out.append({
                "type": "function",
                "function": {
                    "name": tool.get("name") or "",
                    "description": tool.get("description") or "",
                    "parameters": tool.get("parameters")
                    or {"type": "object", "properties": {}},
                },
            })
    return (out or None), tool_choice


def azure_build_request(
    cfg: Any,
    messages: list[dict],
    max_tokens: int,
    *,
    stream: bool = False,
    disable_thinking: bool | None = None,
    tools: list[dict] | None = None,
    tool_choice: Any = None,
    temperature: float | None = None,
    deployment: str | None = None,
    model: str | None = None,
    service_tier: str | None = None,
    json_schema: dict | None = None,
    response_format: dict | None = None,
) -> dict:
    """Build an Azure OpenAI Chat Completions request body."""
    dep = str(deployment if deployment is not None else getattr(
        cfg, "azure_openai_deployment", "") or "").strip()
    wire_model = str(model or dep or getattr(cfg, "model", "") or "")
    body: dict[str, Any] = {
        "messages": _openai_messages(messages),
        "stream": bool(stream),
    }
    if wire_model:
        body["model"] = wire_model
    if int(max_tokens or 0) > 0:
        body["max_tokens"] = int(max_tokens)
    if temperature is not None and disable_thinking is not True:
        body["temperature"] = temperature
    chat_tools, choice = _openai_tools(tools, tool_choice)
    if chat_tools:
        body["tools"] = chat_tools
        if choice is not None:
            body["tool_choice"] = choice
    if response_format is not None:
        body["response_format"] = response_format
    elif json_schema is not None:
        body["response_format"] = {
            "type": "json_schema",
            "json_schema": {
                "name": "pedacito_action",
                "strict": True,
                "schema": json_schema,
            },
        }
    tier = str(service_tier if service_tier is not None else getattr(
        cfg, "service_tier", "") or "").strip()
    if tier and tier.lower() != "auto":
        body["service_tier"] = tier
    if bool(stream):
        # Azure streams usage in the final chunk only when requested.
        body["stream_options"] = {"include_usage": True}
    return body


azure_build_payload = azure_build_request
azure_payload = azure_build_request


def _map_finish_reason(raw: Any, *, has_tool_calls: bool = False) -> str:
    text = str(raw or "").strip().lower()
    if has_tool_calls and text in ("", "stop", "tool_calls", "end_turn"):
        return "tool_calls"
    mapping = {
        "stop": "stop",
        "end_turn": "stop",
        "stop_sequence": "stop",
        "length": "length",
        "max_tokens": "length",
        "max_output_tokens": "length",
        "model_context_window_exceeded": "length",
        "tool_calls": "tool_calls",
        "tool_use": "tool_calls",
        "function_call": "tool_calls",
        "content_filter": "content_filter",
        "content_filtered": "content_filter",
        "guardrail_intervened": "content_filter",
        "safety": "content_filter",
        "recitation": "content_filter",
        "refusal": "content_filter",
    }
    return mapping.get(text, text)


def _parse_openai_message_choice(choice: dict) -> dict[str, Any]:
    message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
    content = message.get("content")
    text_parts: list[str] = []
    if isinstance(content, str):
        text_parts.append(content)
    elif isinstance(content, list):
        for part in content:
            if isinstance(part, dict):
                if isinstance(part.get("text"), str):
                    text_parts.append(part["text"])
                elif isinstance(part.get("refusal"), str):
                    text_parts.append(part["refusal"])
    reasoning = ""
    for key in ("reasoning_content", "reasoning"):
        if isinstance(message.get(key), str):
            reasoning = message[key]
            break
    tool_calls: list[dict] = []
    for call in message.get("tool_calls") or []:
        if not isinstance(call, dict):
            continue
        fn = call.get("function") if isinstance(call.get("function"), dict) else {}
        args = fn.get("arguments")
        if isinstance(args, (dict, list)):
            args_json = json.dumps(args)
        else:
            args_json = str(args if args is not None else "{}")
        tool_calls.append({
            "id": str(call.get("id") or ""),
            "name": str(fn.get("name") or call.get("name") or ""),
            "arguments_json": args_json,
        })
    return {
        "text": "".join(text_parts),
        "reasoning": reasoning,
        "tool_calls": tool_calls,
        "finish_reason": str(choice.get("finish_reason") or ""),
    }


def azure_parse_response(data: dict) -> dict:
    """Normalize one buffered Azure OpenAI Chat Completions response."""
    data = data if isinstance(data, dict) else {}
    choices = data.get("choices") or []
    choice = choices[0] if choices and isinstance(choices[0], dict) else {}
    parsed = _parse_openai_message_choice(choice)
    return {
        "id": str(data.get("id") or ""),
        "text": parsed["text"],
        "reasoning": parsed["reasoning"],
        "reasoning_items": [],
        "tool_calls": parsed["tool_calls"],
        "finish_reason": _map_finish_reason(
            parsed["finish_reason"], has_tool_calls=bool(parsed["tool_calls"])),
        "usage": _normalise_usage(data.get("usage"), AZURE_OPENAI),
    }


azure_parse_json_response = azure_parse_response


def azure_parse_sse_stream(resp, *, on_text=None, on_reasoning=None,
                           cancel_check=None) -> dict:
    """Parse an Azure OpenAI Chat Completions SSE stream."""
    response_id = ""
    text_parts: list[str] = []
    reasoning_parts: list[str] = []
    tool_buffers: dict[int, dict] = {}
    tool_order: list[int] = []
    usage: dict = {}
    finish_reason = ""
    from . import billing as _billing
    tracker = _billing.UsageStreamTracker(
        provider=AZURE_OPENAI, endpoint="chat/completions")
    for raw in resp.iter_lines(decode_unicode=True):
        if cancel_check is not None and cancel_check():
            raise StreamCancelled()
        if not raw:
            continue
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", "replace")
        if raw.startswith(":"):
            continue
        if not raw.startswith("data:"):
            continue
        body = raw[5:].lstrip()
        if body.strip() == "[DONE]":
            break
        try:
            obj = json.loads(body)
        except (TypeError, ValueError):
            continue
        if not isinstance(obj, dict):
            continue
        if isinstance(obj.get("error"), dict) or str(obj.get("type") or "") == "error":
            err = obj.get("error") if isinstance(obj.get("error"), dict) else obj
            raise StreamError(
                str(err.get("code") or err.get("type") or ""),
                str(err.get("message") or ""),
            )
        if obj.get("id"):
            response_id = str(obj.get("id"))
        if isinstance(obj.get("usage"), dict):
            usage = obj["usage"]
            tracker.observe(usage)
        for choice in obj.get("choices") or []:
            if not isinstance(choice, dict):
                continue
            delta = choice.get("delta")
            if not isinstance(delta, dict):
                delta = choice.get("message") if isinstance(
                    choice.get("message"), dict) else {}
            if isinstance(delta.get("content"), str) and delta["content"]:
                text_parts.append(delta["content"])
                if on_text is not None:
                    on_text(delta["content"])
            for key in ("reasoning_content", "reasoning"):
                if isinstance(delta.get(key), str) and delta[key]:
                    reasoning_parts.append(delta[key])
                    if on_reasoning is not None:
                        on_reasoning(delta[key])
            for call in delta.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                idx = int(call.get("index", len(tool_order))) \
                    if str(call.get("index", "")).strip().lstrip("-").isdigit() \
                    else (call.get("index") if call.get("index") is not None
                          else len(tool_order))
                if idx not in tool_buffers:
                    tool_order.append(idx)
                    tool_buffers[idx] = {"id": "", "name": "", "json": []}
                buf = tool_buffers[idx]
                if call.get("id"):
                    buf["id"] = str(call.get("id"))
                fn = call.get("function") if isinstance(call.get("function"), dict) else {}
                if fn.get("name"):
                    buf["name"] = str(fn.get("name"))
                arg_delta = fn.get("arguments")
                if isinstance(arg_delta, str):
                    buf["json"].append(arg_delta)
                elif isinstance(arg_delta, dict):
                    buf["json"].append(json.dumps(arg_delta))
            if choice.get("finish_reason"):
                finish_reason = str(choice.get("finish_reason"))
    if usage:
        tracker.observe(usage, final=True)
    tool_calls: list[dict] = []
    for idx in tool_order:
        buf = tool_buffers[idx]
        if buf.get("id") or buf.get("name") or buf.get("json"):
            tool_calls.append({
                "id": buf.get("id") or "",
                "name": buf.get("name") or "",
                "arguments_json": "".join(buf.get("json") or []) or "{}",
            })
    result = {
        "id": response_id,
        "text": "".join(text_parts),
        "reasoning": "".join(reasoning_parts),
        "reasoning_items": [],
        "tool_calls": tool_calls,
        "finish_reason": _map_finish_reason(
            finish_reason, has_tool_calls=bool(tool_calls)),
        "usage": _normalise_usage(usage, AZURE_OPENAI),
    }
    if tracker.observations:
        result["usage_tracking"] = tracker.settled_view()
    return result


# ---------------------------------------------------------------------------
# Amazon Bedrock (Converse / ConverseStream, SigV4 hook, event stream)
# ---------------------------------------------------------------------------


def bedrock_endpoint(
    region: str | None = None,
    *,
    base_url: str = "",
    endpoint: str = "",
    model: str = "",
    stream: bool = False,
    cfg: Any = None,
    service: str = "bedrock-runtime",
) -> str:
    """Map a Bedrock region to its regional runtime endpoint.

    With no model this returns ``https://bedrock-runtime.{region}.amazonaws.com``;
    with a model it appends the Converse / ConverseStream operation path.
    """
    reg = str(region if region is not None else getattr(
        cfg, "aws_bedrock_region", "") or "").strip() or DEFAULT_AWS_REGION
    base = _configured_base_url(
        cfg, str(endpoint or base_url or "").strip(), "aws_bedrock_endpoint")
    if not base:
        base = f"https://{service}.{reg}.amazonaws.com"
    base = _format_template(base, region=reg)
    base = base.rstrip("/")
    model_id = str(model if model is not None else getattr(cfg, "model", "") or "").strip()
    if model_id:
        op = "converse-stream" if stream else "converse"
        if "/model/" not in base:
            base = base + f"/model/{quote(model_id, safe='')}/{op}"
    return base


# ---- SigV4-compatible signing ------------------------------------------------

def _sha256_hex(data: bytes | str) -> str:
    raw = data.encode("utf-8") if isinstance(data, str) else bytes(data or b"")
    return hashlib.sha256(raw).hexdigest()


def _hmac(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def _aws_quote(value: str, safe: str = "-_.~") -> str:
    return quote(str(value), safe=safe)


def _canonical_query(query: str) -> str:
    pairs = parse_qsl(query or "", keep_blank_values=True)
    encoded = sorted(
        (_aws_quote(k), _aws_quote(v)) for k, v in pairs)
    return "&".join(f"{k}={v}" for k, v in encoded)


def sigv4_sign_request(
    method: str,
    url: str,
    headers: dict[str, str] | None = None,
    body: bytes | str = b"",
    *,
    region: str = DEFAULT_AWS_REGION,
    service: str = "bedrock",
    access_key: str = "",
    secret_key: str = "",
    session_token: str = "",
    amz_date: str | None = None,
) -> dict[str, str]:
    """Pure-stdlib AWS Signature Version 4 request signing.

    Returns a copy of ``headers`` plus ``Authorization``, ``X-Amz-Date``,
    ``X-Amz-Content-Sha256`` and (when supplied) ``X-Amz-Security-Token``.
    Raises ``ValueError`` if credentials are missing.
    """
    if not access_key or not secret_key:
        raise ValueError(
            "AWS access_key/secret_key are required for SigV4 signing")
    raw_body = body.encode("utf-8") if isinstance(body, str) else bytes(body or b"")
    parsed = urlparse(str(url))
    host = parsed.netloc
    now = _dt.datetime.now(_dt.timezone.utc)
    stamp = amz_date or now.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = stamp[:8]
    payload_hash = _sha256_hex(raw_body)
    out = {str(k): str(v) for k, v in dict(headers or {}).items()}
    if not any(k.lower() == "host" for k in out):
        out["Host"] = host
    out["X-Amz-Date"] = stamp
    out["X-Amz-Content-Sha256"] = payload_hash
    if session_token:
        out["X-Amz-Security-Token"] = str(session_token)
    canonical_headers: list[str] = []
    signed_headers: list[str] = []
    for key in sorted({k.lower() for k in out}):
        value = ""
        for k, v in out.items():
            if k.lower() == key:
                value = " ".join(str(v).strip().split())
                break
        signed_headers.append(key)
        canonical_headers.append(f"{key}:{value}\n")
    canonical_uri = _aws_quote(parsed.path or "/", safe="/-_.~")
    canonical_query = _canonical_query(parsed.query)
    canonical_request = "\n".join((
        str(method or "POST").upper(),
        canonical_uri,
        canonical_query,
        "".join(canonical_headers),
        ";".join(signed_headers),
        payload_hash,
    ))
    scope = f"{date_stamp}/{region}/{service}/aws4_request"
    string_to_sign = "\n".join((
        "AWS4-HMAC-SHA256",
        stamp,
        scope,
        _sha256_hex(canonical_request.encode("utf-8")),
    ))
    k_date = _hmac(("AWS4" + str(secret_key)).encode("utf-8"), date_stamp)
    k_region = _hmac(k_date, str(region))
    k_service = _hmac(k_region, str(service))
    k_signing = _hmac(k_service, "aws4_request")
    signature = hmac.new(
        k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    out["Authorization"] = (
        "AWS4-HMAC-SHA256 "
        f"Credential={access_key}/{scope}, "
        f"SignedHeaders={';'.join(signed_headers)}, "
        f"Signature={signature}"
    )
    return out


def boto3_sigv4_signer(*, method: str = "POST", url: str = "",
                       headers: dict[str, str] | None = None,
                       body: bytes | str = b"", region: str = DEFAULT_AWS_REGION,
                       service: str = "bedrock",
                       access_key: str = "", secret_key: str = "",
                       session_token: str = "", **_kw) -> dict[str, str]:
    """Optional boto3/botocore-backed signer (lazy import, never at module load)."""
    try:
        import botocore.auth  # type: ignore[import-not-found]
        import botocore.awsrequest  # type: ignore[import-not-found]
        import botocore.credentials  # type: ignore[import-not-found]
    except ImportError as exc:  # pragma: no cover - optional dependency
        raise RuntimeError(
            "The optional botocore package is not installed; use the built-in "
            "SigV4 signer or a custom aws_bedrock_signing_hook") from exc
    raw_body = body.encode("utf-8") if isinstance(body, str) else bytes(body or b"")
    aws_req = botocore.awsrequest.AWSRequest(
        method=str(method or "POST").upper(), url=url,
        data=raw_body, headers=dict(headers or {}))
    creds = botocore.credentials.Credentials(
        access_key, secret_key, session_token or None)
    botocore.auth.SigV4Auth(creds, service, region).add_auth(aws_req)
    out = {str(k): str(v) for k, v in dict(aws_req.headers or {}).items()}
    return out


def resolve_bedrock_signer(cfg: Any = None, signer: Any = None):
    """Resolve an injectable Bedrock signer callback or ``"boto3"``."""
    if callable(signer):
        return signer
    hook = signer if signer is not None else getattr(
        cfg, "aws_bedrock_signing_hook", None)
    if callable(hook):
        return hook
    text = str(hook or "").strip()
    if not text or text.lower() in ("sigv4", "builtin", "aws4"):
        return None
    if text.lower() in ("boto3", "botocore"):
        return boto3_sigv4_signer
    if ":" in text:
        mod_name, _, attr = text.partition(":")
        try:
            mod = importlib.import_module(mod_name)
            fn = mod
            for part in attr.split("."):
                fn = getattr(fn, part)
        except Exception as exc:
            raise ValueError(
                f"cannot import aws_bedrock_signing_hook {text!r}: {exc}") from exc
        if not callable(fn):
            raise ValueError(
                f"aws_bedrock_signing_hook {text!r} is not callable")
        return fn
    raise ValueError(
        f"unknown aws_bedrock_signing_hook {text!r}; use 'sigv4', 'boto3', "
        "a callable, or 'module:function'")


def _invoke_signer(fn, *, method: str, url: str, headers: dict[str, str],
                   body: bytes, region: str, service: str = "bedrock") -> dict:
    try:
        result = fn(method=method, url=url, headers=headers, body=body,
                    region=region, service=service)
    except TypeError:
        try:
            result = fn(method, url, headers, body, region)
        except TypeError:
            result = fn(headers, body, region)
    if result is None:
        return headers
    if not isinstance(result, dict):
        raise ValueError("Bedrock signing hook must return a header dict")
    return {str(k): str(v) for k, v in result.items()}


def sign_bedrock_request(
    cfg: Any = None,
    method: str = "POST",
    url: str = "",
    headers: dict[str, str] | None = None,
    body: bytes | str = b"",
    *,
    region: str = "",
    signer: Any = None,
    access_key: str = "",
    secret_key: str = "",
    session_token: str = "",
    require_credentials: bool = True,
    service: str = "bedrock",
) -> dict[str, str]:
    """Sign a Bedrock request via a configured hook or built-in SigV4.

    A custom hook receives ``(method=, url=, headers=, body=, region=, service=)``
    (or positional equivalents) and returns a header dict.  Without a hook the
    pure-stdlib SigV4 signer runs using explicit credentials, config fields
    ``aws_bedrock_access_key_id`` / ``aws_bedrock_secret_access_key`` /
    ``aws_bedrock_session_token``, or the standard ``AWS_*`` environment.
    """
    reg = str(region or getattr(cfg, "aws_bedrock_region", "") or "").strip() \
        or DEFAULT_AWS_REGION
    base_headers = {str(k): str(v) for k, v in dict(headers or {}).items()}
    if not any(k.lower() == "content-type" for k in base_headers):
        base_headers["Content-Type"] = "application/json"
    raw_body = body.encode("utf-8") if isinstance(body, str) else bytes(body or b"")
    hook = resolve_bedrock_signer(cfg, signer)
    if hook is not None:
        return _invoke_signer(
            hook, method=method, url=url, headers=base_headers, body=raw_body,
            region=reg, service=service)
    ak = str(access_key or getattr(cfg, "aws_bedrock_access_key_id", "")
             or os.environ.get("AWS_ACCESS_KEY_ID", "") or "")
    sk = str(secret_key or getattr(cfg, "aws_bedrock_secret_access_key", "")
             or os.environ.get("AWS_SECRET_ACCESS_KEY", "") or "")
    st = str(session_token or getattr(cfg, "aws_bedrock_session_token", "")
             or os.environ.get("AWS_SESSION_TOKEN", "") or "")
    if not ak or not sk:
        if require_credentials:
            raise ValueError(
                "AWS credentials are required for Bedrock SigV4 signing: set "
                "AWS_ACCESS_KEY_ID/AWS_SECRET_ACCESS_KEY, configure "
                "aws_bedrock_signing_hook, or pass a signer callback")
        return base_headers
    return sigv4_sign_request(
        method, url, base_headers, raw_body, region=reg, service=service,
        access_key=ak, secret_key=sk, session_token=st)


def bedrock_build_headers(
    cfg: Any = None,
    api_key: str = "",
    *,
    url: str = "",
    body: bytes | str = b"",
    method: str = "POST",
    region: str = "",
    signer: Any = None,
    headers: dict[str, str] | None = None,
    require_credentials: bool = False,
) -> dict[str, str]:
    """Build Content-Type + signed (or surrogate-bearing) Bedrock headers."""
    base = {str(k): str(v) for k, v in dict(headers or {}).items()}
    base.setdefault("Content-Type", "application/json")
    if api_key:
        if str(api_key).startswith("pdc-surrogate-"):
            base["Authorization"] = f"Bearer {api_key}"
        else:
            base["Authorization"] = f"Bearer {api_key}"
    if url:
        return sign_bedrock_request(
            cfg, method=method, url=url, headers=base, body=body,
            region=region, signer=signer,
            require_credentials=require_credentials)
    return base


bedrock_headers = bedrock_build_headers


def _bedrock_parse_args(args: Any) -> dict:
    if isinstance(args, dict):
        return args
    if isinstance(args, str):
        try:
            parsed = json.loads(args)
            return parsed if isinstance(parsed, dict) else {"value": parsed}
        except (TypeError, ValueError):
            return {}
    return {}


def bedrock_build_request(
    cfg: Any,
    messages: list[dict],
    max_tokens: int,
    *,
    stream: bool = False,
    tools: list[dict] | None = None,
    tool_choice: Any = None,
    temperature: float | None = None,
    model: str | None = None,
    top_p: float | None = None,
    additional_model_fields: dict | None = None,
) -> dict:
    """Build an Amazon Bedrock Converse / ConverseStream request body."""
    system_blocks: list[dict] = []
    converse_messages: list[dict] = []
    call_names: dict[str, str] = {}
    for msg in messages or []:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user")
        content = msg.get("content")
        if role in ("system", "developer"):
            text = ""
            if isinstance(content, str):
                text = content
            elif isinstance(content, list):
                text = "\n".join(
                    str(p.get("text") or "") for p in content
                    if isinstance(p, dict) and p.get("text") is not None)
            if text:
                system_blocks.append({"text": text})
            continue
        blocks: list[dict] = []
        if role == "tool":
            call_id = str(msg.get("tool_call_id") or "")
            name = str(msg.get("name") or call_names.get(call_id) or "step")
            text = content if isinstance(content, str) else (
                "\n".join(str(p.get("text") or "") for p in content or []
                          if isinstance(p, dict)) if isinstance(content, list) else "")
            tool_result: dict[str, Any] = {
                "toolUseId": call_id or name,
                "content": [{"text": text}],
                "status": "success",
            }
            blocks.append({"toolResult": tool_result})
            converse_role = "user"
        elif role == "assistant":
            if isinstance(content, str) and content:
                blocks.append({"text": content})
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and isinstance(part.get("text"), str):
                        blocks.append({"text": part["text"]})
            for item in msg.get("reasoning_content") or []:
                pass
            if isinstance(msg.get("reasoning_content"), str) and msg["reasoning_content"]:
                blocks.append({"reasoningContent": {
                    "reasoningText": {"text": msg["reasoning_content"]}}})
            for item in msg.get("reasoning_items") or []:
                if isinstance(item, dict):
                    rtext = item.get("text") or item.get("thinking")
                    if isinstance(rtext, str) and rtext:
                        blocks.append({"reasoningContent": {
                            "reasoningText": {"text": rtext}}})
            for call in msg.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                fn = call.get("function") if isinstance(call.get("function"), dict) else {}
                name = str(fn.get("name") or call.get("name") or "")
                cid = str(call.get("id") or "")
                if cid and name:
                    call_names[cid] = name
                raw_args = (fn.get("arguments")
                            if fn.get("arguments") is not None
                            else call.get("arguments"))
                if raw_args is None:
                    raw_args = call.get("arguments_json")
                blocks.append({"toolUse": {
                    "toolUseId": cid or name,
                    "name": name,
                    "input": _bedrock_parse_args(raw_args),
                }})
            converse_role = "assistant"
        else:
            if isinstance(content, str):
                if content:
                    blocks.append({"text": content})
            elif isinstance(content, list):
                for part in content:
                    if not isinstance(part, dict):
                        continue
                    if part.get("type") in ("text", "input_text", "output_text"):
                        text = part.get("text")
                        if isinstance(text, str) and text:
                            blocks.append({"text": text})
                    elif part.get("type") in ("image_url", "input_image"):
                        img = part.get("image_url")
                        url = img.get("url") if isinstance(img, dict) else img
                        if isinstance(url, str) and url.startswith("data:"):
                            header, _, data = url.partition(",")
                            mime = header[len("data:"):].split(";")[0] or "image/png"
                            fmt = mime.split("/")[-1] or "png"
                            blocks.append({"image": {
                                "format": fmt,
                                "source": {"bytes": data},
                            }})
            converse_role = "user"
        if not blocks:
            continue
        if converse_messages and converse_messages[-1]["role"] == converse_role:
            converse_messages[-1]["content"].extend(blocks)
        else:
            converse_messages.append({"role": converse_role, "content": blocks})
    body: dict[str, Any] = {"messages": converse_messages}
    if system_blocks:
        body["system"] = system_blocks
    inference: dict[str, Any] = {}
    if int(max_tokens or 0) > 0:
        inference["maxTokens"] = int(max_tokens)
    if temperature is not None:
        inference["temperature"] = temperature
    if top_p is not None:
        inference["topP"] = top_p
    if inference:
        body["inferenceConfig"] = inference
    if tools:
        specs: list[dict] = []
        for tool in tools:
            if not isinstance(tool, dict):
                continue
            fn = tool.get("function") if isinstance(tool.get("function"), dict) else tool
            specs.append({
                "toolSpec": {
                    "name": str(fn.get("name") or tool.get("name") or ""),
                    "description": str(
                        fn.get("description") or tool.get("description") or ""),
                    "inputSchema": {
                        "json": fn.get("parameters") or tool.get("parameters")
                        or {"type": "object", "properties": {}},
                    },
                }
            })
        if specs:
            tool_config: dict[str, Any] = {"tools": specs}
            choice = tool_choice
            if isinstance(choice, str):
                low = choice.strip().lower()
                if low == "auto":
                    tool_config["toolChoice"] = {"auto": {}}
                elif low in ("required", "any"):
                    tool_config["toolChoice"] = {"any": {}}
            elif isinstance(choice, dict):
                fn = choice.get("function") if isinstance(
                    choice.get("function"), dict) else {}
                name = fn.get("name") or choice.get("name")
                if name:
                    tool_config["toolChoice"] = {"tool": {"name": str(name)}}
            body["toolConfig"] = tool_config
    extra = additional_model_fields if isinstance(
        additional_model_fields, dict) else getattr(
            cfg, "aws_bedrock_additional_model_fields", None)
    if isinstance(extra, dict) and extra:
        body["additionalModelRequestFields"] = dict(extra)
    return body


bedrock_build_payload = bedrock_build_request
bedrock_payload = bedrock_build_request


def bedrock_parse_response(data: dict) -> dict:
    """Normalize one buffered Bedrock Converse response."""
    data = data if isinstance(data, dict) else {}
    output = data.get("output") if isinstance(data.get("output"), dict) else {}
    message = output.get("message") if isinstance(
        output.get("message"), dict) else {}
    text_parts: list[str] = []
    reasoning_parts: list[str] = []
    reasoning_items: list[dict] = []
    tool_calls: list[dict] = []
    for block in message.get("content") or []:
        if not isinstance(block, dict):
            continue
        if isinstance(block.get("text"), str):
            text_parts.append(block["text"])
        elif isinstance(block.get("toolUse"), dict):
            tu = block["toolUse"]
            args = tu.get("input")
            args_json = args if isinstance(args, str) else json.dumps(args or {})
            tool_calls.append({
                "id": str(tu.get("toolUseId") or ""),
                "name": str(tu.get("name") or ""),
                "arguments_json": args_json,
            })
        elif isinstance(block.get("reasoningContent"), dict):
            rc = block["reasoningContent"]
            rt = rc.get("reasoningText") if isinstance(
                rc.get("reasoningText"), dict) else {}
            text = rt.get("text") or rc.get("text") or ""
            if isinstance(text, str) and text:
                reasoning_parts.append(text)
                item: dict[str, Any] = {"text": text, "type": "reasoning"}
                if rt.get("signature"):
                    item["signature"] = rt["signature"]
                reasoning_items.append(item)
    stop = data.get("stopReason") or data.get("stop_reason")
    result = {
        "text": "".join(text_parts),
        "reasoning": "".join(reasoning_parts),
        "reasoning_items": reasoning_items,
        "tool_calls": tool_calls,
        "finish_reason": _map_finish_reason(
            stop, has_tool_calls=bool(tool_calls)),
        "usage": _normalise_usage(data.get("usage"), AWS_BEDROCK),
    }
    metrics = data.get("metrics")
    if isinstance(metrics, dict):
        result["metrics"] = dict(metrics)
    return result


bedrock_parse_json_response = bedrock_parse_response


# ---- AWS event-stream codec --------------------------------------------------

_HEADER_TYPE_STRING = 7
_HEADER_TYPE_BYTE_ARRAY = 6


def encode_event_stream_event(
    event_type: str,
    payload: dict | bytes | str,
    *,
    headers: dict[str, Any] | None = None,
    content_type: str = "application/json",
) -> bytes:
    """Encode one AWS ``application/vnd.amazon.eventstream`` frame.

    Exposed for offline contract tests and loopback mocks; no network or SDK.
    """
    payload_bytes = (payload.encode("utf-8") if isinstance(payload, str)
                     else payload if isinstance(payload, (bytes, bytearray))
                     else json.dumps(payload or {}).encode("utf-8"))
    hdrs: dict[str, Any] = {
        ":message-type": "event",
        ":event-type": str(event_type or ""),
        ":content-type": content_type,
    }
    hdrs.update(headers or {})
    parts: list[bytes] = []
    for name, value in hdrs.items():
        name_b = str(name).encode("utf-8")
        parts.append(struct.pack("!B", len(name_b)))
        parts.append(name_b)
        if isinstance(value, bool):
            parts.append(struct.pack("!B", 0 if value else 1))
        elif isinstance(value, int):
            parts.append(struct.pack("!Bh", 4, value))
        else:
            val_b = str(value).encode("utf-8")
            parts.append(struct.pack("!B", _HEADER_TYPE_STRING))
            parts.append(struct.pack("!H", len(val_b)))
            parts.append(val_b)
    headers_bytes = b"".join(parts)
    total_len = 16 + len(headers_bytes) + len(payload_bytes)
    prelude = struct.pack("!II", total_len, len(headers_bytes))
    prelude_crc = zlib.crc32(prelude) & 0xFFFFFFFF
    message = prelude + struct.pack("!I", prelude_crc) + headers_bytes + bytes(payload_bytes)
    msg_crc = zlib.crc32(message) & 0xFFFFFFFF
    return message + struct.pack("!I", msg_crc)


def _decode_event_headers(raw: bytes) -> dict[str, Any]:
    headers: dict[str, Any] = {}
    i = 0
    n = len(raw)
    while i < n:
        if i >= n:
            break
        name_len = raw[i]
        i += 1
        name = raw[i:i + name_len].decode("utf-8", "replace")
        i += name_len
        if i >= n:
            break
        htype = raw[i]
        i += 1
        if htype == 0:
            headers[name] = True
        elif htype == 1:
            headers[name] = False
        elif htype == 2:
            headers[name] = raw[i]
            i += 1
        elif htype == 3:
            headers[name] = struct.unpack("!h", raw[i:i + 2])[0]
            i += 2
        elif htype == 4:
            headers[name] = struct.unpack("!h", raw[i:i + 2])[0]
            i += 2
        elif htype == 5:
            headers[name] = struct.unpack("!i", raw[i:i + 4])[0]
            i += 4
        elif htype == 6:
            length = struct.unpack("!H", raw[i:i + 2])[0]
            i += 2
            headers[name] = raw[i:i + length]
            i += length
        elif htype == 7:
            length = struct.unpack("!H", raw[i:i + 2])[0]
            i += 2
            headers[name] = raw[i:i + length].decode("utf-8", "replace")
            i += length
        elif htype == 8:
            headers[name] = struct.unpack("!q", raw[i:i + 8])[0]
            i += 8
        elif htype == 9:
            headers[name] = struct.unpack("!d", raw[i:i + 8])[0]
            i += 8
        else:
            raise ValueError(f"unsupported event-stream header type {htype}")
    return headers


def parse_event_stream(raw: bytes | bytearray | memoryview) -> list[dict]:
    """Decode AWS event-stream bytes into ``[{event_type, headers, payload, data}]``."""
    data = bytes(raw or b"")
    events: list[dict] = []
    pos = 0
    while pos < len(data):
        if pos + 16 > len(data):
            raise ValueError("truncated event-stream prelude")
        total_len, headers_len = struct.unpack("!II", data[pos:pos + 8])
        if total_len < 16 or headers_len < 0 or pos + total_len > len(data):
            raise ValueError("invalid event-stream frame length")
        prelude = data[pos:pos + 8]
        (prelude_crc,) = struct.unpack("!I", data[pos + 8:pos + 12])
        if (zlib.crc32(prelude) & 0xFFFFFFFF) != prelude_crc:
            raise ValueError("event-stream prelude CRC mismatch")
        frame = data[pos:pos + total_len]
        (msg_crc,) = struct.unpack("!I", frame[-4:])
        if (zlib.crc32(frame[:-4]) & 0xFFFFFFFF) != msg_crc:
            raise ValueError("event-stream message CRC mismatch")
        headers_raw = frame[12:12 + headers_len]
        payload = frame[12 + headers_len:-4]
        headers = _decode_event_headers(headers_raw)
        event_type = str(
            headers.get(":event-type") or headers.get("event-type") or "")
        try:
            parsed = json.loads(payload.decode("utf-8")) if payload else {}
        except (TypeError, ValueError):
            parsed = None
        events.append({
            "event_type": event_type,
            "headers": headers,
            "payload": payload,
            "data": parsed,
            "message_type": str(headers.get(":message-type") or "event"),
            "exception_type": str(headers.get(":exception-type") or ""),
        })
        pos += total_len
    return events


decode_event_stream = parse_event_stream


def _apply_converse_event(event_name: str, event: dict, state: dict) -> None:
    """Apply one ConverseStream event to the accumulator state."""
    name = str(event_name or "")
    is_error = name in ("error", "exception") or lower_in(
        name, ("throttlingexception", "validationexception", "internalserverexception",
               "serviceunavailableexception", "accessdeniedexception",
               "modelstreamerrorexception"))
    if is_error:
        msg = ""
        err_type = name
        if isinstance(event, dict):
            inner = event.get(name)
            if isinstance(inner, dict):
                msg = str(inner.get("message") or "")
                err_type = str(inner.get("code") or err_type)
        raise StreamError(err_type, msg)
    on_text = state.get("on_text")
    on_reasoning = state.get("on_reasoning")
    if "contentBlockDelta" in event and isinstance(event["contentBlockDelta"], dict):
        delta = event["contentBlockDelta"].get("delta") or {}
        idx = event["contentBlockDelta"].get("contentBlockIndex", 0)
        if isinstance(delta, dict):
            if isinstance(delta.get("text"), str) and delta["text"]:
                state["text_parts"].append(delta["text"])
                if on_text is not None:
                    on_text(delta["text"])
            rc = delta.get("reasoningContent")
            if isinstance(rc, dict):
                rtext = rc.get("text")
                if isinstance(rtext, str) and rtext:
                    state["reasoning_parts"].append(rtext)
                    state["reasoning_items"].append({"text": rtext})
                    if on_reasoning is not None:
                        on_reasoning(rtext)
            tu = delta.get("toolUse")
            if isinstance(tu, dict) and isinstance(tu.get("input"), str):
                buf = state["tool_buffers"].setdefault(
                    idx, {"id": "", "name": "", "json": []})
                buf["json"].append(tu["input"])
                if idx not in state["tool_order"]:
                    state["tool_order"].append(idx)
    elif "contentBlockStart" in event and isinstance(event["contentBlockStart"], dict):
        start = event["contentBlockStart"].get("start") or {}
        idx = event["contentBlockStart"].get("contentBlockIndex", 0)
        if isinstance(start, dict) and isinstance(start.get("toolUse"), dict):
            tu = start["toolUse"]
            state["tool_buffers"][idx] = {
                "id": str(tu.get("toolUseId") or ""),
                "name": str(tu.get("name") or ""),
                "json": [],
            }
            if idx not in state["tool_order"]:
                state["tool_order"].append(idx)
    elif "messageStop" in event and isinstance(event["messageStop"], dict):
        state["stop_reason"] = str(event["messageStop"].get("stopReason") or "")
    elif "metadata" in event and isinstance(event["metadata"], dict):
        meta = event["metadata"]
        usage = meta.get("usage")
        if isinstance(usage, dict):
            state["last_usage"] = usage
            state["tracker"].observe(usage)


def lower_in(name: str, needles: tuple[str, ...]) -> bool:
    low = str(name or "").lower()
    return any(n in low for n in needles)


def bedrock_parse_converse_stream(resp, *, on_text=None, on_reasoning=None,
                                  cancel_check=None) -> dict:
    """Parse a Bedrock ConverseStream event stream into the common dict shape.

    Accepts a requests-like response with ``.content`` / ``.raw`` bytes or
    ``.iter_lines()``; both AWS binary event-stream frames and JSON/SSE
    fallbacks (offline mocks) are supported.
    """
    from . import billing as _billing
    tracker = _billing.UsageStreamTracker(
        provider=AWS_BEDROCK, endpoint="converse-stream")
    state: dict[str, Any] = {
        "text_parts": [],
        "reasoning_parts": [],
        "reasoning_items": [],
        "tool_buffers": {},
        "tool_order": [],
        "stop_reason": "",
        "last_usage": {},
        "tracker": tracker,
        "on_text": on_text,
        "on_reasoning": on_reasoning,
    }

    def handle_binary(raw_bytes: bytes) -> None:
        events = parse_event_stream(raw_bytes)
        for ev in events:
            if cancel_check is not None and cancel_check():
                raise StreamCancelled()
            if ev.get("message_type") == "exception" or ev.get("exception_type"):
                raise StreamError(
                    str(ev.get("exception_type") or ev.get("event_type") or ""),
                    str((ev.get("data") or {}).get("message") or "")
                    if isinstance(ev.get("data"), dict) else "")
            data = ev.get("data")
            event_type = str(ev.get("event_type") or "")
            if isinstance(data, dict):
                if event_type and event_type in data:
                    _apply_converse_event(event_type, data, state)
                elif event_type:
                    _apply_converse_event(event_type, {event_type: data}, state)
                else:
                    for key in data:
                        _apply_converse_event(key, {key: data[key]}, state)

    def handle_text_line(line: str) -> None:
        text = line.strip()
        if not text or text.startswith(":"):
            return
        if text.startswith("data:"):
            text = text[5:].strip()
        if text in ("[DONE]", ""):
            return
        try:
            obj = json.loads(text)
        except (TypeError, ValueError):
            return
        if not isinstance(obj, dict):
            return
        if isinstance(obj.get("message"), str) and ("error" in obj or "exception" in obj):
            raise StreamError(str(obj.get("code") or "error"), str(obj["message"]))
        for key in list(obj):
            _apply_converse_event(key, obj, state)

    raw_content = getattr(resp, "content", None)
    if isinstance(raw_content, (bytes, bytearray)) and raw_content:
        raw_bytes = bytes(raw_content)
        if len(raw_bytes) >= 16:
            try:
                handle_binary(raw_bytes)
            except ValueError:
                for line in raw_bytes.decode("utf-8", "replace").splitlines():
                    if cancel_check is not None and cancel_check():
                        raise StreamCancelled()
                    handle_text_line(line)
        else:
            for line in raw_bytes.decode("utf-8", "replace").splitlines():
                if cancel_check is not None and cancel_check():
                    raise StreamCancelled()
                handle_text_line(line)
    elif hasattr(resp, "iter_lines"):
        binary_buffer = bytearray()
        for raw in resp.iter_lines(decode_unicode=False):
            if cancel_check is not None and cancel_check():
                raise StreamCancelled()
            if not raw:
                continue
            if isinstance(raw, (bytes, bytearray)):
                chunk = bytes(raw)
                # Binary AWS frames are not newline-delimited; collect and
                # decode complete frames from the buffer when possible.
                if binary_buffer or (len(chunk) >= 16 and b"data:" not in chunk
                                     and chunk[0] in (0, 1, 2, 3)):
                    binary_buffer.extend(chunk)
                    while len(binary_buffer) >= 4:
                        total = struct.unpack("!I", binary_buffer[:4])[0]
                        if total < 16 or total > 16 * 1024 * 1024:
                            break
                        if len(binary_buffer) < total:
                            break
                        frame = bytes(binary_buffer[:total])
                        del binary_buffer[:total]
                        handle_binary(frame)
                    continue
                line = chunk.decode("utf-8", "replace")
            else:
                line = str(raw)
            handle_text_line(line)
        if binary_buffer:
            try:
                handle_binary(bytes(binary_buffer))
            except ValueError:
                pass
    elif hasattr(resp, "read"):
        raw = resp.read()
        if isinstance(raw, str):
            raw = raw.encode("utf-8")
        if raw:
            try:
                handle_binary(raw)
            except ValueError:
                for line in raw.decode("utf-8", "replace").splitlines():
                    if cancel_check is not None and cancel_check():
                        raise StreamCancelled()
                    handle_text_line(line)

    tool_calls: list[dict] = []
    for idx in state["tool_order"]:
        buf = state["tool_buffers"].get(idx)
        if not buf:
            continue
        if buf.get("id") or buf.get("name") or buf.get("json"):
            tool_calls.append({
                "id": buf.get("id") or "",
                "name": buf.get("name") or "",
                "arguments_json": "".join(buf.get("json") or []) or "{}",
            })
    usage_raw = state.get("last_usage") or {}
    if usage_raw:
        tracker.observe(usage_raw, final=True)
    result = {
        "text": "".join(state["text_parts"]),
        "reasoning": "".join(state["reasoning_parts"]),
        "reasoning_items": state["reasoning_items"],
        "tool_calls": tool_calls,
        "finish_reason": _map_finish_reason(
            state.get("stop_reason"), has_tool_calls=bool(tool_calls)),
        "usage": _normalise_usage(usage_raw, AWS_BEDROCK),
    }
    if tracker.observations:
        result["usage_tracking"] = tracker.settled_view()
    return result


bedrock_parse_stream = bedrock_parse_converse_stream
parse_converse_stream = bedrock_parse_converse_stream


# ---------------------------------------------------------------------------
# Google Vertex AI
# ---------------------------------------------------------------------------


def vertex_endpoint(
    project: str | None = None,
    location: str | None = None,
    model: str | None = None,
    *,
    base_url: str = "",
    endpoint: str = "",
    stream: bool = False,
    cfg: Any = None,
) -> str:
    """Map Vertex project/location/model to generateContent / streamGenerateContent."""
    proj = str(project if project is not None else getattr(
        cfg, "vertex_project", "") or "").strip()
    loc = str(location if location is not None else getattr(
        cfg, "vertex_location", "") or "").strip() or DEFAULT_VERTEX_LOCATION
    model_id = str(model if model is not None else getattr(
        cfg, "model", "") or "").strip()
    if model_id.startswith("publishers/google/models/"):
        model_id = model_id.split("/")[-1]
    if "/" in model_id and not model_id.startswith("projects/"):
        # Vertex accepts publisher/model paths; keep the tail for the Google URL.
        model_id = model_id.split("/")[-1]
    base = _configured_base_url(
        cfg, str(endpoint or base_url or "").strip(), "vertex_endpoint")
    suffix = ":streamGenerateContent?alt=sse" if stream else ":generateContent"
    if endpoint and (":generateContent" in endpoint or ":streamGenerateContent" in endpoint):
        stem = endpoint.split(":", 1)[0]
        # Preserve scheme colon when endpoint contains ://
        if "://" in endpoint:
            prefix, _, rest = endpoint.partition("://")
            stem = prefix + "://" + rest.split(":", 1)[0]
        base = stem
        return base + suffix
    base = _format_template(base, project=proj, location=loc, model=model_id)
    is_google_host = "aiplatform.googleapis.com" in base or not base
    if not base:
        if not proj or not model_id:
            return ""
        base = f"https://{loc}-aiplatform.googleapis.com"
    parsed = urlparse(base)
    path = parsed.path.rstrip("/")
    if ":generateContent" in path or ":streamGenerateContent" in path:
        stem = path.split(":")[0].rstrip("/")
        return urlunparse(parsed._replace(path=stem + suffix))
    if "/models/" in path:
        if model_id and path.split("/models/")[-1] != model_id:
            path = path.rsplit("/models/", 1)[0] + "/models/" + quote(model_id, safe="-._~")
        return urlunparse(parsed._replace(path=path + suffix))
    if proj and model_id and (is_google_host or not path):
        path = (f"/v1/projects/{quote(proj, safe='-._~')}/locations/"
                f"{quote(loc, safe='-._~')}/publishers/google/models/"
                f"{quote(model_id, safe='-._~')}")
        return urlunparse(parsed._replace(path=path + suffix))
    if model_id:
        path = path + f"/models/{quote(model_id, safe='-._~')}"
        return urlunparse(parsed._replace(path=path + suffix))
    return base


def _coerce_timestamp(value: Any) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    try:
        n = float(value)
    except (TypeError, ValueError):
        # ISO-8601 timestamps are accepted for human-authored expiry metadata.
        try:
            text = str(value).strip().replace("Z", "+00:00")
            return _dt.datetime.fromisoformat(text).timestamp()
        except Exception:
            return None
    if n != n or n in (float("inf"), float("-inf")) or n <= 0:
        return None
    return n


def _token_expired(expires_at: Any, now: float | None = None) -> bool:
    exp = _coerce_timestamp(expires_at)
    if exp is None:
        return False
    cur = time.time() if now is None else float(now)
    return exp <= cur


def vertex_token_metadata(
    access_token: str = "",
    *,
    expires_at: Any = None,
    token_type: str = "Bearer",
    scope: str = "",
    now: float | None = None,
) -> dict[str, Any]:
    """OAuth bearer token-expiry metadata (never includes the raw token)."""
    exp = _coerce_timestamp(expires_at)
    cur = time.time() if now is None else float(now)
    expired = bool(exp is not None and exp <= cur)
    return {
        "provider": GOOGLE_VERTEX,
        "auth_mode": "oauth-bearer",
        "token_type": str(token_type or "Bearer"),
        "token_present": bool(str(access_token or "")),
        "expires_at": exp,
        "expired": expired,
        "expires_within_skew": bool(exp is not None and exp <= cur + 60.0),
        "scope": str(scope or ""),
        "now": cur,
    }


def vertex_validate_token(cfg: Any = None, *, token: str = "",
                          expires_at: Any = None, now: float | None = None) -> dict[str, Any]:
    """Return token metadata and raise ``ValueError`` when the token is expired."""
    tok = token or str(getattr(cfg, "vertex_access_token", "") or "") \
        or os.environ.get(str(getattr(cfg, "vertex_access_token_env", "")
                              or "VERTEX_ACCESS_TOKEN"), "") \
        or os.environ.get("GOOGLE_OAUTH_ACCESS_TOKEN", "")
    exp = expires_at if expires_at is not None else getattr(
        cfg, "vertex_token_expires_at", None)
    meta = vertex_token_metadata(tok, expires_at=exp, now=now)
    if meta["expired"]:
        raise ValueError(
            "Vertex AI OAuth access token has expired; refresh the token and "
            "update vertex_token_expires_at")
    return meta


def vertex_build_headers(
    access_token: str = "",
    *,
    token_type: str = "Bearer",
    token_expires_at: Any = None,
    api_key: str = "",
    cfg: Any = None,
    idempotency_key: str | None = None,
) -> dict[str, str]:
    """Build Vertex AI OAuth bearer headers (surrogate handles preserved)."""
    tok = str(access_token or getattr(cfg, "vertex_access_token", "") or "")
    mode = str(getattr(cfg, "vertex_auth_mode", "") or "oauth").strip().lower()
    headers: dict[str, str] = {"Content-Type": "application/json"}
    if mode in ("api-key", "api_key", "apikey") and (api_key or tok):
        headers["x-goog-api-key"] = str(api_key or tok)
    else:
        if tok:
            headers["Authorization"] = f"{token_type or 'Bearer'} {tok}"
    if token_expires_at is not None and _token_expired(token_expires_at):
        raise ValueError("Vertex AI OAuth access token has expired")
    if idempotency_key:
        headers["Idempotency-Key"] = str(idempotency_key)
    return headers


vertex_headers = vertex_build_headers


def vertex_build_request(
    cfg: Any,
    messages: list[dict],
    max_tokens: int,
    *,
    stream: bool = False,
    disable_thinking: bool | None = None,
    tools: list[dict] | None = None,
    tool_choice: Any = None,
    temperature: float | None = None,
    response_mime_type: str | None = None,
    response_schema: dict | None = None,
    cached_content: str | None = None,
    thinking_level: str | None = None,
    effective_effort: str | None = None,
) -> dict:
    """Build a Vertex AI ``generateContent`` request body."""
    # Reuse the pure Gemini translation (stdlib-only sibling module).
    from . import transport_gemini as _tg
    system_instruction, contents = _tg.translate_messages(messages)
    gen_config: dict[str, Any] = {}
    if int(max_tokens or 0) > 0:
        gen_config["maxOutputTokens"] = int(max_tokens)
    if temperature is not None and disable_thinking is not True:
        gen_config["temperature"] = temperature
    vertex_tools, tool_config = _tg.translate_tools(tools, tool_choice)
    if not vertex_tools:
        if response_schema is not None:
            gen_config["responseMimeType"] = response_mime_type or "application/json"
            gen_config["responseSchema"] = _tg._clean_schema(response_schema)
        elif response_mime_type:
            gen_config["responseMimeType"] = response_mime_type
    body: dict[str, Any] = {"contents": contents}
    if system_instruction is not None:
        body["systemInstruction"] = system_instruction
    if gen_config:
        body["generationConfig"] = gen_config
    if vertex_tools:
        body["tools"] = vertex_tools
    if tool_config:
        body["toolConfig"] = tool_config
    cached = str(cached_content or getattr(cfg, "vertex_cached_content", "")
                 or getattr(cfg, "gemini_cached_content", "") or "").strip()
    if cached:
        body["cachedContent"] = cached
    return body


vertex_build_payload = vertex_build_request
vertex_payload = vertex_build_request


def vertex_parse_response(data: dict) -> dict:
    """Normalize one buffered Vertex AI ``generateContent`` response."""
    data = data if isinstance(data, dict) else {}
    candidates = data.get("candidates") or []
    cand = candidates[0] if candidates and isinstance(candidates[0], dict) else {}
    parts = ((cand.get("content") or {}).get("parts") or [])
    text_parts: list[str] = []
    reasoning_parts: list[str] = []
    reasoning_items: list[dict] = []
    tool_calls: list[dict] = []
    for part in parts:
        if not isinstance(part, dict):
            continue
        if isinstance(part.get("functionCall"), dict):
            fc = part["functionCall"]
            args = fc.get("args") if fc.get("args") is not None else {}
            args_json = args if isinstance(args, str) else json.dumps(args)
            call = {
                "id": str(fc.get("id") or f"call_{len(tool_calls)}"),
                "name": str(fc.get("name") or ""),
                "arguments_json": args_json,
            }
            if part.get("thoughtSignature"):
                call["thoughtSignature"] = part["thoughtSignature"]
            tool_calls.append(call)
        elif "text" in part and isinstance(part.get("text"), str):
            if part.get("thought"):
                reasoning_parts.append(part["text"])
                item: dict[str, Any] = {"text": part["text"], "thought": True}
                if part.get("thoughtSignature"):
                    item["thoughtSignature"] = part["thoughtSignature"]
                reasoning_items.append(item)
            else:
                text_parts.append(part["text"])
    return {
        "text": "".join(text_parts),
        "reasoning": "".join(reasoning_parts),
        "reasoning_items": reasoning_items,
        "tool_calls": tool_calls,
        "finish_reason": _map_finish_reason(
            cand.get("finishReason"), has_tool_calls=bool(tool_calls)),
        "usage": _normalise_usage(data.get("usageMetadata"), GOOGLE_VERTEX),
    }


vertex_parse_json_response = vertex_parse_response


def vertex_parse_sse_stream(resp, *, on_text=None, on_reasoning=None,
                            cancel_check=None) -> dict:
    """Parse a Vertex AI ``streamGenerateContent?alt=sse`` stream."""
    text_parts: list[str] = []
    reasoning_parts: list[str] = []
    reasoning_items: list[dict] = []
    tool_calls: list[dict] = []
    last_usage: dict = {}
    raw_finish = ""
    from . import billing as _billing
    tracker = _billing.UsageStreamTracker(
        provider=GOOGLE_VERTEX, endpoint="streamGenerateContent")
    for raw in resp.iter_lines(decode_unicode=True):
        if cancel_check is not None and cancel_check():
            raise StreamCancelled()
        if not raw:
            continue
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", "replace")
        if raw.startswith(":"):
            continue
        if not raw.startswith("data:"):
            continue
        body = raw[5:].lstrip()
        if body.strip() == "[DONE]":
            break
        try:
            obj = json.loads(body)
        except (TypeError, ValueError):
            continue
        if not isinstance(obj, dict):
            continue
        if isinstance(obj.get("error"), dict):
            err = obj["error"]
            raise StreamError(
                str(err.get("status") or err.get("code") or ""),
                str(err.get("message") or ""))
        if isinstance(obj.get("usageMetadata"), dict):
            last_usage = obj["usageMetadata"]
            tracker.observe(dict(last_usage))
        candidates = obj.get("candidates") or []
        cand = candidates[0] if candidates and isinstance(candidates[0], dict) else None
        if cand is None:
            continue
        if cand.get("finishReason"):
            raw_finish = str(cand["finishReason"])
        for part in ((cand.get("content") or {}).get("parts") or []):
            if not isinstance(part, dict):
                continue
            if isinstance(part.get("functionCall"), dict):
                fc = part["functionCall"]
                args = fc.get("args") if fc.get("args") is not None else {}
                args_json = args if isinstance(args, str) else json.dumps(args)
                call = {
                    "id": str(fc.get("id") or f"call_{len(tool_calls)}"),
                    "name": str(fc.get("name") or ""),
                    "arguments_json": args_json,
                }
                if part.get("thoughtSignature"):
                    call["thoughtSignature"] = part["thoughtSignature"]
                tool_calls.append(call)
            elif "text" in part and isinstance(part.get("text"), str):
                delta = part["text"]
                if not delta:
                    continue
                if part.get("thought"):
                    reasoning_parts.append(delta)
                    item: dict[str, Any] = {"text": delta, "thought": True}
                    if part.get("thoughtSignature"):
                        item["thoughtSignature"] = part["thoughtSignature"]
                    reasoning_items.append(item)
                    if on_reasoning is not None:
                        on_reasoning(delta)
                else:
                    text_parts.append(delta)
                    if on_text is not None:
                        on_text(delta)
    if last_usage:
        tracker.observe(_normalise_usage(last_usage, GOOGLE_VERTEX), final=True)
    result = {
        "text": "".join(text_parts),
        "reasoning": "".join(reasoning_parts),
        "reasoning_items": reasoning_items,
        "tool_calls": tool_calls,
        "finish_reason": _map_finish_reason(
            raw_finish, has_tool_calls=bool(tool_calls)),
        "usage": _normalise_usage(last_usage, GOOGLE_VERTEX),
    }
    if tracker.observations:
        result["usage_tracking"] = tracker.settled_view()
    return result


vertex_parse_stream = vertex_parse_sse_stream


# ---------------------------------------------------------------------------
# Generic provider-dispatching convenience wrappers
# ---------------------------------------------------------------------------


def _provider_from_args(provider: Any = None, cfg: Any = None) -> str:
    prov = canonical_provider(provider)
    if not prov and cfg is not None:
        prov = canonical_provider(cfg)
    return prov


def enterprise_endpoint(cfg: Any = None, *, provider: Any = None,
                        stream: bool = False, model: str = "") -> str:
    """Provider-dispatching endpoint resolver for an enterprise config."""
    prov = _provider_from_args(provider, cfg)
    model_id = str(model or getattr(cfg, "model", "") or "")
    if prov == AZURE_OPENAI:
        dep = str(getattr(cfg, "azure_openai_deployment", "") or model_id)
        if dep and getattr(cfg, "azure_openai_deployment", ""):
            model_id = dep
        return azure_endpoint(cfg=cfg, deployment=dep or model_id)
    if prov == AWS_BEDROCK:
        return bedrock_endpoint(cfg=cfg, model=model_id, stream=stream)
    if prov == GOOGLE_VERTEX:
        return vertex_endpoint(cfg=cfg, model=model_id, stream=stream)
    return ""


def build_headers(provider: Any, api_key: str = "", **kwargs) -> dict:
    """Provider-dispatching header builder (``provider`` may be a cfg object)."""
    cfg = kwargs.pop("cfg", None)
    prov = _provider_from_args(provider, cfg)
    if prov == AZURE_OPENAI:
        return azure_build_headers(api_key, cfg=cfg, **kwargs)
    if prov == AWS_BEDROCK:
        return bedrock_build_headers(cfg=cfg, api_key=api_key, **kwargs)
    if prov == GOOGLE_VERTEX:
        return vertex_build_headers(api_key, cfg=cfg, **kwargs)
    raise ValueError(f"unknown enterprise provider {provider!r}")


def build_request(cfg: Any, messages: list[dict], max_tokens: int, **kwargs):
    """Provider-dispatching request body builder (detects ``cfg.provider``)."""
    explicit_provider = kwargs.pop("provider", None)
    prov = _provider_from_args(explicit_provider, cfg)
    if prov == AZURE_OPENAI:
        return azure_build_request(cfg, messages, max_tokens, **kwargs)
    if prov == AWS_BEDROCK:
        return bedrock_build_request(cfg, messages, max_tokens, **kwargs)
    if prov == GOOGLE_VERTEX:
        return vertex_build_request(cfg, messages, max_tokens, **kwargs)
    raise ValueError(
        f"unknown enterprise provider {getattr(cfg, 'provider', '')!r}")


build_payload = build_request


def parse_response(data: dict, *, provider: Any = None, cfg: Any = None,
                   deployment: str = "", region: str = "", location: str = "") -> dict:
    """Provider-dispatching buffered/payload response parser.

    With no explicit ``provider`` the shape is detected (Azure ``choices``,
    Bedrock ``output``/``stopReason``, Vertex ``candidates``/``usageMetadata``).
    """
    prov = _provider_from_args(provider, cfg)
    if not prov and isinstance(data, dict):
        if "output" in data or "stopReason" in data or "stop_reason" in data:
            prov = AWS_BEDROCK
        elif "candidates" in data or "usageMetadata" in data:
            prov = GOOGLE_VERTEX
        elif "choices" in data:
            prov = AZURE_OPENAI
    if prov == AZURE_OPENAI:
        return azure_parse_response(data)
    if prov == AWS_BEDROCK:
        return bedrock_parse_response(data)
    if prov == GOOGLE_VERTEX:
        return vertex_parse_response(data)
    raise ValueError("cannot determine enterprise provider for response")


parse_json_response = parse_response


def parse_sse_stream(resp, *, provider: Any = None, cfg: Any = None,
                     on_text=None, on_reasoning=None, cancel_check=None) -> dict:
    """Provider-dispatching stream parser (requires ``provider`` or ``cfg``)."""
    prov = _provider_from_args(provider, cfg)
    if prov == AZURE_OPENAI:
        return azure_parse_sse_stream(
            resp, on_text=on_text, on_reasoning=on_reasoning,
            cancel_check=cancel_check)
    if prov == AWS_BEDROCK:
        return bedrock_parse_converse_stream(
            resp, on_text=on_text, on_reasoning=on_reasoning,
            cancel_check=cancel_check)
    if prov == GOOGLE_VERTEX:
        return vertex_parse_sse_stream(
            resp, on_text=on_text, on_reasoning=on_reasoning,
            cancel_check=cancel_check)
    raise ValueError(f"unknown enterprise provider {provider!r}")


# ---------------------------------------------------------------------------
# Surrogate credential isolation helpers
# ---------------------------------------------------------------------------


def enterprise_approved_hosts(
    provider: Any,
    cfg: Any = None,
    *,
    resource: str = "",
    region: str = "",
    location: str = "",
    base_url: str = "",
    endpoint: str = "",
) -> tuple[str, ...]:
    """Approved destination hosts for an enterprise credential's surrogate.

    Includes the provider's canonical regional hosts plus any configured
    provider-specific endpoint (canonical field or GUI/TUI flat alias) and the
    generic base URL / explicit endpoint override.  Unapproved hosts still
    fail closed at :func:`resolve_enterprise_headers`.
    """
    prov = _provider_from_args(provider, cfg)
    hosts: list[str] = []

    def add_host(raw: str) -> None:
        text = str(raw or "").strip().lower().rstrip(".")
        if not text:
            return
        if "://" in text:
            parsed = urlparse(text)
            host = (parsed.hostname or "").strip().lower()
            port = parsed.port
            entry = f"{host}:{port}" if port else host
        else:
            if text.startswith("{") or "{" in text:
                return
            entry = text
        if entry and entry not in hosts:
            hosts.append(entry)

    def add_cfg_url(value: Any) -> None:
        if value and "://" in str(value):
            add_host(str(value))

    cfg_url = _configured_base_url(
        cfg, str(base_url or "").strip()).strip()
    add_cfg_url(cfg_url)
    add_cfg_url(endpoint)
    if prov == AZURE_OPENAI:
        res = str(resource or getattr(cfg, "azure_openai_resource", "") or "").strip()
        if res:
            if "://" in res:
                add_host(res)
            else:
                add_host(f"{res}.openai.azure.com")
        for val in (
            endpoint,
            getattr(cfg, "azure_openai_endpoint", "") if cfg else "",
            getattr(cfg, "azure_openai_base_url", "") if cfg else "",
            cfg_url,
        ):
            add_cfg_url(val)
        host = (urlparse(cfg_url).hostname or "").lower() if cfg_url else ""
        if host.endswith(".openai.azure.com") or host.endswith(
                ".cognitiveservices.azure.com"):
            add_host(cfg_url)
        if not hosts:
            add_host("*.openai.azure.com")
            add_host("*.cognitiveservices.azure.com")
    elif prov == AWS_BEDROCK:
        for val in (
            endpoint,
            getattr(cfg, "aws_bedrock_endpoint", "") if cfg else "",
            getattr(cfg, "bedrock_base_url", "") if cfg else "",
            cfg_url,
        ):
            add_cfg_url(val)
        reg = str(region or getattr(cfg, "aws_bedrock_region", "") or "").strip() \
            or DEFAULT_AWS_REGION
        add_host(f"bedrock-runtime.{reg}.amazonaws.com")
        add_host(f"bedrock.{reg}.amazonaws.com")
    elif prov == GOOGLE_VERTEX:
        for val in (
            endpoint,
            getattr(cfg, "vertex_endpoint", "") if cfg else "",
            getattr(cfg, "vertex_base_url", "") if cfg else "",
            cfg_url,
        ):
            add_cfg_url(val)
        loc = str(location or getattr(cfg, "vertex_location", "") or "").strip() \
            or DEFAULT_VERTEX_LOCATION
        add_host(f"{loc}-aiplatform.googleapis.com")
        add_host("aiplatform.googleapis.com")
    return tuple(hosts)


def _enterprise_header_template(provider: str, *, auth_mode: str = "api-key",
                                header: str = "", template: str = "") -> tuple[str, str]:
    if header:
        return header, template or "{secret}"
    if provider == AZURE_OPENAI:
        if str(auth_mode or "").strip().lower() in (
                "aad", "bearer", "entra", "azure-ad", "azure_ad", "token"):
            return "Authorization", template or "Bearer {secret}"
        return "api-key", template or "{secret}"
    if provider == GOOGLE_VERTEX:
        return "Authorization", template or "Bearer {secret}"
    return "Authorization", template or "Bearer {secret}"


def register_enterprise_credential(
    secret: str,
    provider: Any,
    *,
    cfg: Any = None,
    name: str = "",
    credential_id: str = "",
    auth_mode: str = "api-key",
    approved_hosts=None,
    header: str = "",
    template: str = "",
) -> str:
    """Register ``secret`` as a WP-9906 surrogate handle for an enterprise provider.

    The raw token is held only in the host-side surrogate registry keyed by the
    opaque ``pdc-surrogate-...`` handle; ``approved_hosts`` defaults to the
    provider's resolved regional hosts so unapproved destinations fail closed.
    """
    prov = _provider_from_args(provider, cfg)
    if not prov:
        raise ValueError(f"unknown enterprise provider {provider!r}")
    raw = str(secret or "")
    if not raw:
        return ""
    if raw.startswith("pdc-surrogate-"):
        return raw
    hosts = tuple(approved_hosts) if approved_hosts is not None else \
        enterprise_approved_hosts(prov, cfg)
    hdr, tmpl = _enterprise_header_template(
        prov, auth_mode=auth_mode, header=header, template=template)
    from . import surrogate_proxy
    return surrogate_proxy.register_surrogate(
        name or credential_id or f"enterprise:{prov}",
        raw,
        approved_hosts=hosts,
        header=hdr,
        template=tmpl,
    )


def resolve_enterprise_headers(url: str, headers: dict[str, str] | None,
                               *, approved_hosts=None,
                               strict: bool = True) -> dict[str, str]:
    """Resolve surrogate handles for ``url`` host-side; unapproved fails closed."""
    from . import surrogate_proxy
    return surrogate_proxy.apply_headers(
        url, headers or {}, approved_hosts=approved_hosts, strict=strict)


resolve_enterprise_headers_for_url = resolve_enterprise_headers


def _resolve_cfg_credential(cfg: Any, provider: str) -> str:
    """Resolve an enterprise credential via secrets_store / provider env."""
    from . import secrets_store
    try:
        value = secrets_store.resolve_provider_credential(
            cfg, provider,
            credential_id=str(getattr(cfg, "enterprise_credential_id", "") or ""),
        )
    except secrets_store.SecretStoreError:
        raise
    except Exception:
        value = ""
    if value:
        return value
    if cfg is None:
        return ""
    if provider == AZURE_OPENAI:
        for env_name in ("AZURE_OPENAI_ACCESS_TOKEN", "AZURE_OPENAI_API_KEY"):
            val = os.environ.get(env_name, "")
            if val:
                return val
    elif provider == GOOGLE_VERTEX:
        explicit = str(getattr(cfg, "vertex_access_token", "") or "")
        if explicit:
            return explicit
        env_name = str(getattr(cfg, "vertex_access_token_env", "") or "")
        for name in (env_name, "VERTEX_ACCESS_TOKEN", "GOOGLE_OAUTH_ACCESS_TOKEN"):
            if name:
                val = os.environ.get(name, "")
                if val:
                    return val
    elif provider == AWS_BEDROCK:
        for env_name in ("AWS_BEARER_TOKEN_BEDROCK",):
            val = os.environ.get(env_name, "")
            if val:
                return val
    return ""


def enterprise_auth_headers(
    cfg: Any,
    *,
    provider: Any = None,
    credential: str = "",
    auth_mode: str = "",
    approved_hosts=None,
    url: str = "",
) -> dict[str, str]:
    """Build provider auth headers carrying *surrogate handles* only.

    The raw enterprise credential is resolved host-side (env / keyring /
    encrypted headless store), registered as a WP-9906 surrogate for the
    provider's approved hosts, and never placed directly in the returned dict.
    """
    prov = _provider_from_args(provider, cfg)
    raw = str(credential or _resolve_cfg_credential(cfg, prov) or "")
    hosts = tuple(approved_hosts) if approved_hosts is not None else \
        enterprise_approved_hosts(prov, cfg)
    if prov == AZURE_OPENAI:
        mode = str(auth_mode or getattr(
            cfg, "azure_openai_auth_mode", "") or "api-key")
        handle = register_enterprise_credential(
            raw, prov, cfg=cfg, name=f"enterprise:{prov}:api",
            auth_mode=mode, approved_hosts=hosts)
        headers = azure_build_headers(handle, auth_mode=mode, cfg=cfg)
    elif prov == GOOGLE_VERTEX:
        mode = str(auth_mode or getattr(cfg, "vertex_auth_mode", "") or "oauth")
        handle = register_enterprise_credential(
            raw, prov, cfg=cfg, name=f"enterprise:{prov}:oauth",
            auth_mode=mode, approved_hosts=hosts,
            header=("x-goog-api-key" if mode in ("api-key", "api_key") else "Authorization"),
            template=("{secret}" if mode in ("api-key", "api_key") else "Bearer {secret}"))
        headers = vertex_build_headers(handle, cfg=cfg)
    elif prov == AWS_BEDROCK:
        handle = register_enterprise_credential(
            raw, prov, cfg=cfg, name=f"enterprise:{prov}:token",
            auth_mode=auth_mode or "bearer", approved_hosts=hosts)
        headers = bedrock_build_headers(cfg=cfg, api_key=handle)
    else:
        raise ValueError(f"unknown enterprise provider {prov!r}")
    # Headers always carry opaque surrogate handles here; the host boundary
    # (resolve_enterprise_headers / LLMClient._dispatch_post) resolves them for
    # approved destinations only and fails closed for anything else.
    return headers


# Backwards/ergonomic alias used by callers wiring the client boundary.
build_enterprise_auth_headers = enterprise_auth_headers


def enterprise_surrogate_env(cfg: Any, *, provider: Any = None,
                             base_env: dict | None = None,
                             env_names=()) -> dict[str, str]:
    """Return a child-safe environment with enterprise tokens replaced by handles."""
    prov = _provider_from_args(provider, cfg)
    raw = _resolve_cfg_credential(cfg, prov)
    hosts = enterprise_approved_hosts(prov, cfg)
    mapping: dict[str, Any] = {}
    names = list(env_names or ())
    for field in ("api_key_env",):
        env_name = str(getattr(cfg, field, "") or "").strip()
        if env_name and env_name not in names:
            names.append(env_name)
    provider_env = {
        AZURE_OPENAI: ("AZURE_OPENAI_API_KEY", "AZURE_OPENAI_ACCESS_TOKEN"),
        AWS_BEDROCK: ("AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"),
        GOOGLE_VERTEX: ("VERTEX_ACCESS_TOKEN", "GOOGLE_OAUTH_ACCESS_TOKEN"),
    }.get(prov, ())
    for name in provider_env:
        if name not in names:
            names.append(name)
    env_src = base_env if isinstance(base_env, dict) else os.environ
    auth_mode = str(getattr(cfg, "azure_openai_auth_mode", "") or "api-key") \
        if prov == AZURE_OPENAI else "api-key"
    for name in names:
        value = str(env_src.get(name, ""))
        secret_val = raw if (raw and (value == raw or name in provider_env)) else value
        if not secret_val:
            continue
        # Pre-register with the provider's real auth header/template so the
        # opaque handle resolves to the correct outbound header at the host
        # boundary (unapproved hosts fail closed).
        handle = register_enterprise_credential(
            secret_val, prov, cfg=cfg, name=name, auth_mode=auth_mode,
            approved_hosts=hosts)
        mapping[name] = {"secret": handle, "approved_hosts": hosts}
    from . import surrogate_proxy
    return surrogate_proxy.sanitize_env(
        dict(base_env if isinstance(base_env, dict) else os.environ),
        mapping=mapping,
        approved_hosts=hosts,
    )


# ---------------------------------------------------------------------------
# Deployment/model mapping, regional pricing + WP-9208 receipt metadata
# ---------------------------------------------------------------------------


def enterprise_deployment_mapping(cfg: Any = None, *, provider: Any = None,
                                  model: str = "") -> dict[str, Any]:
    """Resolve provider-specific deployment/model/region/location metadata."""
    prov = _provider_from_args(provider, cfg)
    wire_model = str(model or getattr(cfg, "model", "") or "")
    if prov == AZURE_OPENAI:
        deployment = str(getattr(cfg, "azure_openai_deployment", "") or wire_model)
        return {
            "provider": prov,
            "deployment": deployment,
            "model": wire_model or deployment,
            "resource": str(getattr(cfg, "azure_openai_resource", "") or ""),
            "api_version": str(getattr(
                cfg, "azure_openai_api_version", "") or DEFAULT_AZURE_API_VERSION),
            "auth_mode": str(getattr(cfg, "azure_openai_auth_mode", "") or "api-key"),
            "endpoint": enterprise_endpoint(cfg, provider=prov, model=wire_model),
            "region": "",
            "location": "",
            "service_tier": str(getattr(cfg, "service_tier", "") or "standard"),
            "cache_behavior": dict(CACHE_BEHAVIOR[AZURE_OPENAI]),
            "retention": dict(RETENTION_METADATA[AZURE_OPENAI]),
        }
    if prov == AWS_BEDROCK:
        region = str(getattr(cfg, "aws_bedrock_region", "") or "") \
            or os.environ.get("AWS_REGION", "") \
            or os.environ.get("AWS_DEFAULT_REGION", "") or DEFAULT_AWS_REGION
        return {
            "provider": prov,
            "deployment": "",
            "model": wire_model,
            "resource": "",
            "region": region,
            "location": "",
            "endpoint": enterprise_endpoint(cfg, provider=prov, model=wire_model),
            "service_tier": str(getattr(cfg, "service_tier", "") or "standard"),
            "cache_behavior": dict(CACHE_BEHAVIOR[AWS_BEDROCK]),
            "retention": dict(RETENTION_METADATA[AWS_BEDROCK]),
        }
    if prov == GOOGLE_VERTEX:
        location = str(getattr(cfg, "vertex_location", "") or "") \
            or DEFAULT_VERTEX_LOCATION
        return {
            "provider": prov,
            "deployment": "",
            "model": wire_model,
            "resource": "",
            "region": "",
            "location": location,
            "project": str(getattr(cfg, "vertex_project", "") or ""),
            "endpoint": enterprise_endpoint(cfg, provider=prov, model=wire_model),
            "service_tier": str(getattr(cfg, "service_tier", "") or "standard"),
            "cache_behavior": dict(CACHE_BEHAVIOR[GOOGLE_VERTEX]),
            "retention": dict(RETENTION_METADATA[GOOGLE_VERTEX]),
        }
    return {"provider": prov, "model": wire_model}


def _price_value(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    if n != n or n in (float("inf"), float("-inf")) or n < 0:
        return None
    return n


def resolve_enterprise_pricing(
    cfg: Any = None,
    *,
    provider: Any = None,
    model: str = "",
    deployment: str = "",
    region: str = "",
    location: str = "",
    service_tier: str = "",
    catalog: dict | None = None,
    explicit: dict | None = None,
    endpoint: str = "",
) -> dict[str, Any]:
    """Resolve enterprise/regional pricing without inheriting direct discounts.

    Resolution order:
      1. explicit ``explicit`` mapping or config ``enterprise_price_*`` fields;
      2. explicit config ``price_*`` fields when set (an explicit configured
         rate is the user's own ceiling choice);
      3. an explicit ``catalog`` / config ``enterprise_pricing_catalog`` entry
         keyed by provider+model+region/location (or provider+model);
      4. otherwise ``price_status = "unknown"`` and rates ``None``.

    Direct-provider price tables / model catalogs are NEVER consulted here, so
    Azure/OpenAI, Bedrock/Anthropic and Vertex/Gemini promotional discounts are
    never silently copied into an enterprise quote.
    """
    prov = _provider_from_args(provider, cfg)
    mapping = enterprise_deployment_mapping(cfg, provider=prov, model=model) \
        if cfg is not None else {"provider": prov, "model": str(model or "")}
    wire_model = str(model or mapping.get("model") or "")
    dep = str(deployment or mapping.get("deployment") or "")
    reg = str(region or mapping.get("region") or "")
    loc = str(location or mapping.get("location") or "")
    tier = str(service_tier or mapping.get("service_tier") or "standard")
    rate_source = "unknown"
    rates: dict[str, float | None] = {
        "input_per_mtok": None,
        "output_per_mtok": None,
        "cached_per_mtok": None,
        "cache_write_per_mtok": None,
        "reasoning_per_mtok": None,
    }
    status = "unknown"
    note = "enterprise pricing is unknown until explicitly configured or cataloged"

    def apply_rates(source: dict, src_label: str) -> bool:
        nonlocal rate_source, status, note
        if not isinstance(source, dict):
            return False
        inp = _price_value(source.get("input_per_mtok",
                                       source.get("price_input_per_mtok")))
        out = _price_value(source.get("output_per_mtok",
                                       source.get("price_output_per_mtok")))
        if inp is None and out is None:
            return False
        if inp is None:
            inp = 0.0
        if out is None:
            out = 0.0
        rates["input_per_mtok"] = inp
        rates["output_per_mtok"] = out
        rates["cached_per_mtok"] = _price_value(source.get(
            "cached_per_mtok", source.get("price_cached_per_mtok")))
        rates["cache_write_per_mtok"] = _price_value(source.get(
            "cache_write_per_mtok", source.get("price_cache_write_per_mtok")))
        rates["reasoning_per_mtok"] = _price_value(source.get(
            "reasoning_per_mtok", source.get("price_reasoning_per_mtok")))
        status = "explicit_zero" if (inp == 0.0 and out == 0.0) else "known"
        rate_source = src_label
        note = "explicit enterprise/regional pricing"
        return True

    def _cfg_explicit_prices(prefix: str) -> dict | None:
        if cfg is None:
            return None
        sources = getattr(cfg, "sources", None)
        sources = sources if isinstance(sources, dict) else {}
        base = prefix or "price_"
        fields = {
            "input_per_mtok": f"{base}input_per_mtok",
            "output_per_mtok": f"{base}output_per_mtok",
            "cached_per_mtok": f"{base}cached_per_mtok",
            "cache_write_per_mtok": f"{base}cache_write_per_mtok",
            "reasoning_per_mtok": f"{base}reasoning_per_mtok",
        }
        out: dict[str, Any] = {}
        any_explicit = False
        for key, field in fields.items():
            if not hasattr(cfg, field):
                continue
            val = getattr(cfg, field, None)
            src = str(sources.get(field, "default") or "default")
            if val is None:
                continue
            try:
                nonzero = float(val) != 0.0
            except (TypeError, ValueError):
                continue
            if nonzero or src not in ("default", ""):
                out[key] = val
                any_explicit = True
        return out if any_explicit else None

    if isinstance(explicit, dict) and apply_rates(explicit, "enterprise_explicit"):
        pass
    elif cfg is not None and apply_rates(
            _cfg_explicit_prices("enterprise_price_") or {},
            "enterprise_config"):
        pass
    elif cfg is not None and apply_rates(
            _cfg_explicit_prices("") or {}, "config"):
        pass
    else:
        cat = catalog
        if cat is None and cfg is not None:
            cat = getattr(cfg, "enterprise_pricing_catalog", None)
            if cat is None:
                cat = getattr(cfg, "enterprise_pricing", None)
        if isinstance(cat, dict) and cat:
            def _lookup_catalog(table: dict, identifier: str) -> Any:
                if not isinstance(table, dict):
                    return None
                suffixes = [identifier]
                if reg:
                    suffixes.append(f"{identifier}@{reg}")
                if loc:
                    suffixes.append(f"{identifier}@{loc}")
                for label in suffixes:
                    if label in table:
                        return table.get(label)
                return None

            keys = [
                (prov, wire_model, reg, loc),
                (prov, wire_model, reg),
                (prov, wire_model, loc),
                (prov, wire_model),
                (dep,) if dep else None,
                wire_model,
                prov,
            ]
            def _has_rates(d: Any) -> bool:
                return isinstance(d, dict) and any(
                    k in d for k in (
                        "input_per_mtok", "price_input_per_mtok",
                        "output_per_mtok", "price_output_per_mtok"))

            entry = None
            for key in keys:
                if key is None:
                    continue
                candidate = cat.get(key)
                if candidate is None and isinstance(key, tuple):
                    candidate = cat.get(":".join(
                        str(x) for x in key if str(x)))
                if _has_rates(candidate):
                    entry = candidate
                    break
            if entry is None:
                for ident in (wire_model, dep, prov):
                    if not ident:
                        continue
                    sub = _lookup_catalog(cat, ident)
                    if isinstance(sub, dict):
                        entry = sub
                        break
                    provider_table = cat.get(prov)
                    if isinstance(provider_table, dict):
                        sub2 = _lookup_catalog(provider_table, ident)
                        if isinstance(sub2, dict):
                            entry = sub2
                            break
                if entry is None and isinstance(cat.get(prov), dict):
                    # provider-level rate table (no model dimension)
                    pt = cat[prov]
                    if any(k in pt for k in ("input_per_mtok",
                                             "price_input_per_mtok")):
                        entry = pt
            if isinstance(entry, dict) and apply_rates(
                    entry, "enterprise_catalog"):
                if entry.get("verified") is False:
                    # Preserve explicit catalog marker but keep status.
                    status = "unknown"
                    rates = {k: None for k in rates}
                    rate_source = "enterprise_catalog_unverified"
                    note = "enterprise catalog entry is not verified"
    cache = dict(CACHE_BEHAVIOR.get(prov, {}))
    retention = dict(RETENTION_METADATA.get(prov, {}))
    configured_note = str(getattr(cfg, "retention", "") or "") if cfg is not None else ""
    if configured_note:
        retention["configured_note"] = configured_note
    return {
        "provider": prov,
        "model": wire_model,
        "deployment": dep,
        "region": reg,
        "location": loc,
        "service_tier": tier,
        "endpoint": str(endpoint or mapping.get("endpoint") or ""),
        "price_status": status,
        "input_per_mtok": rates["input_per_mtok"],
        "output_per_mtok": rates["output_per_mtok"],
        "cached_per_mtok": rates["cached_per_mtok"],
        "cache_write_per_mtok": rates["cache_write_per_mtok"],
        "reasoning_per_mtok": rates["reasoning_per_mtok"],
        "rate_source": rate_source,
        "unknown": status == "unknown",
        "verified": status in ("known", "explicit_zero"),
        "direct_discount_inherited": False,
        "direct_provider_discount_transferred": False,
        "cache_behavior": cache,
        "retention": retention,
        "service_tiers": list(SERVICE_TIERS.get(prov, ())),
        "note": note,
    }


resolve_regional_pricing = resolve_enterprise_pricing


def enterprise_usage_receipt(
    provider: Any = None,
    model: str = "",
    usage: dict | None = None,
    *,
    cfg: Any = None,
    deployment: str = "",
    region: str = "",
    location: str = "",
    service_tier: str = "",
    request_id: str = "",
    catalog: dict | None = None,
    explicit_pricing: dict | None = None,
    metadata: dict | None = None,
) -> dict[str, Any]:
    """Build WP-9208-compatible enterprise usage receipt metadata.

    The receipt carries the normalized usage, field-level WP-9619 usage
    evidence (via ``billing.normalize_usage_evidence``), explicit enterprise
    pricing resolution (unknown unless configured/cataloged), cache behaviour,
    service tier and retention metadata.  Direct-provider discounts are never
    inherited.
    """
    prov = _provider_from_args(provider, cfg)
    usage_dict = usage if isinstance(usage, dict) else {}
    norm_usage = _normalise_usage(usage_dict, prov or AZURE_OPENAI)
    mapping = enterprise_deployment_mapping(cfg, provider=prov, model=model) \
        if cfg is not None else {"provider": prov, "model": str(model or "")}
    pricing = resolve_enterprise_pricing(
        cfg, provider=prov, model=model or mapping.get("model", ""),
        deployment=deployment or mapping.get("deployment", ""),
        region=region or mapping.get("region", ""),
        location=location or mapping.get("location", ""),
        service_tier=service_tier or mapping.get("service_tier", "standard"),
        catalog=catalog, explicit=explicit_pricing)
    try:
        from . import billing as _billing
        evidence = _billing.normalize_usage_evidence(
            norm_usage, provider=prov, endpoint=mapping.get("endpoint", ""))
    except Exception:
        evidence = {}
    prov_meta = mapping.get("provider") or prov
    cache = dict(CACHE_BEHAVIOR.get(prov_meta, {}))
    retention = dict(RETENTION_METADATA.get(prov_meta, {}))
    configured_note = str(getattr(cfg, "retention", "") or "") if cfg is not None else ""
    if configured_note:
        retention["configured_note"] = configured_note
    return {
        "schema": "pedacito.enterprise-usage-receipt/1",
        "provider": prov_meta,
        "model": str(model or mapping.get("model") or ""),
        "deployment": str(deployment or mapping.get("deployment") or ""),
        "region": str(region or mapping.get("region") or ""),
        "location": str(location or mapping.get("location") or ""),
        "endpoint": mapping.get("endpoint", ""),
        "request_id": str(request_id or ""),
        "service_tier": pricing["service_tier"],
        "usage": norm_usage,
        "usage_evidence": evidence,
        "pricing": {
            "price_status": pricing["price_status"],
            "rate_source": pricing["rate_source"],
            "input_per_mtok": pricing["input_per_mtok"],
            "output_per_mtok": pricing["output_per_mtok"],
            "cached_per_mtok": pricing["cached_per_mtok"],
            "cache_write_per_mtok": pricing["cache_write_per_mtok"],
            "reasoning_per_mtok": pricing["reasoning_per_mtok"],
            "direct_discount_inherited": False,
            "direct_provider_discount_transferred": False,
            "verified": pricing["verified"],
        },
        "cache": cache,
        "retention": retention,
        "service_tiers": pricing["service_tiers"],
        "direct_discount_inherited": False,
        "metadata": dict(metadata or {}),
    }


usage_receipt_metadata = enterprise_usage_receipt
enterprise_usage_receipt_metadata = enterprise_usage_receipt
build_usage_receipt = enterprise_usage_receipt


def enterprise_metadata(cfg: Any = None, *, provider: Any = None,
                        model: str = "") -> dict[str, Any]:
    """Combined provider/deployment/pricing/retention metadata for inspection."""
    prov = _provider_from_args(provider, cfg)
    mapping = enterprise_deployment_mapping(cfg, provider=prov, model=model)
    pricing = resolve_enterprise_pricing(cfg, provider=prov, model=model)
    return {**mapping, "pricing": pricing}


# Ergonomic aliases for callers/tests that use the shorter names.
endpoint = enterprise_endpoint
deployment_mapping = enterprise_deployment_mapping
enterprise_pricing = resolve_enterprise_pricing
price_for_enterprise = resolve_enterprise_pricing
usage_receipt = enterprise_usage_receipt
make_usage_receipt = enterprise_usage_receipt
receipt_metadata = enterprise_usage_receipt
billing_usage_receipt = enterprise_usage_receipt
register_enterprise_surrogate = register_enterprise_credential
enterprise_surrogate_handle = register_enterprise_credential
bedrock_sign_request = sign_bedrock_request
aws_sigv4_sign_request = sigv4_sign_request


__all__ = [
    "AZURE_OPENAI",
    "AWS_BEDROCK",
    "GOOGLE_VERTEX",
    "ENTERPRISE_PROVIDER_IDS",
    "ENTERPRISE_LABELS",
    "CACHE_BEHAVIOR",
    "RETENTION_METADATA",
    "SERVICE_TIERS",
    "DEFAULT_AZURE_API_VERSION",
    "DEFAULT_AWS_REGION",
    "DEFAULT_VERTEX_LOCATION",
    "StreamCancelled",
    "StreamError",
    "canonical_provider",
    "normalize_enterprise_provider",
    "is_enterprise_provider",
    "enterprise_provider_label",
    # Azure OpenAI
    "azure_endpoint",
    "azure_build_headers",
    "azure_headers",
    "azure_token_metadata",
    "azure_build_request",
    "azure_build_payload",
    "azure_payload",
    "azure_parse_response",
    "azure_parse_json_response",
    "azure_parse_sse_stream",
    # Amazon Bedrock
    "bedrock_endpoint",
    "sigv4_sign_request",
    "boto3_sigv4_signer",
    "resolve_bedrock_signer",
    "sign_bedrock_request",
    "bedrock_build_headers",
    "bedrock_headers",
    "bedrock_build_request",
    "bedrock_build_payload",
    "bedrock_payload",
    "bedrock_parse_response",
    "bedrock_parse_json_response",
    "bedrock_parse_converse_stream",
    "bedrock_parse_stream",
    "parse_converse_stream",
    "encode_event_stream_event",
    "parse_event_stream",
    "decode_event_stream",
    # Vertex AI
    "vertex_endpoint",
    "vertex_token_metadata",
    "vertex_validate_token",
    "vertex_build_headers",
    "vertex_headers",
    "vertex_build_request",
    "vertex_build_payload",
    "vertex_payload",
    "vertex_parse_response",
    "vertex_parse_json_response",
    "vertex_parse_sse_stream",
    "vertex_parse_stream",
    # Generic dispatch
    "enterprise_endpoint",
    "build_headers",
    "build_request",
    "build_payload",
    "parse_response",
    "parse_json_response",
    "parse_sse_stream",
    # Credentials / surrogate isolation
    "enterprise_approved_hosts",
    "register_enterprise_credential",
    "resolve_enterprise_headers",
    "resolve_enterprise_headers_for_url",
    "enterprise_auth_headers",
    "build_enterprise_auth_headers",
    "enterprise_surrogate_env",
    # Metadata / pricing / billing receipts
    "enterprise_deployment_mapping",
    "resolve_enterprise_pricing",
    "resolve_regional_pricing",
    "enterprise_usage_receipt",
    "usage_receipt_metadata",
    "enterprise_usage_receipt_metadata",
    "build_usage_receipt",
    "enterprise_metadata",
    "endpoint",
    "deployment_mapping",
    "enterprise_pricing",
    "price_for_enterprise",
    "usage_receipt",
    "make_usage_receipt",
    "receipt_metadata",
    "billing_usage_receipt",
    "register_enterprise_surrogate",
    "enterprise_surrogate_handle",
    "bedrock_sign_request",
    "aws_sigv4_sign_request",
]
