"""Token estimation, response text normalization, and JSON repair helpers."""
import json
import re

_REASONING_MESSAGE_KEYS = (
    "reasoning_content", "reasoning", "thinking", "analysis",
    "reasoning_details", "reasoning_items", "encrypted_reasoning",
)

CHARS_PER_TOKEN = 3.6
MESSAGE_OVERHEAD_TOKENS = 4
IMAGE_TOKENS_ESTIMATE = 1000

def _schema_example(schema: dict) -> str:
    """One well-formed dummy object for `schema`: the few-shot example shown
    when structured output degrades to plain JSON prompting."""
    ex = {}
    for k, p in (schema or {}).get("properties", {}).items():
        t = p.get("type")
        if p.get("enum"):
            ex[k] = p["enum"][0]
        elif t in ("integer", "number"):
            ex[k] = 0
        elif t == "boolean":
            ex[k] = False
        elif t == "array":
            ex[k] = []
        elif t == "object":
            ex[k] = {}
        else:
            ex[k] = ""
    return json.dumps(ex)

def schema_example_with(schema: dict, **overrides) -> str:
    """A well-formed object for `schema` with some fields filled in (used to
    build worked examples from the real project for servers without grammar
    support)."""
    ex = json.loads(_schema_example(schema))
    for k, v in overrides.items():
        if k in ex:
            ex[k] = v
    return json.dumps(ex)

_PROBE_SCHEMA = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": ["read", "done"]},
        "file": {"type": "string"},
        "reasoning": {"type": "string", "maxLength": 40},
    },
    "required": ["action", "file", "reasoning"],
    "additionalProperties": False,
}

_TOKENIZER_SAMPLE = (
    "def gather(self, task, verbose=True):\n"
    '    """Run the tool-calling loop until the model says done."""\n'
    "    budget = self.cfg.max_gathered_chars\n"
    "    while budget > 0:\n"
    "        step = self.client.chat_json(messages, schema, max_tokens=500)\n"
    "        if step.get('action') == 'read':\n"
    "            obs = tool_read(self.index, step['file'], step['start'])\n"
    "            budget -= len(obs)\n"
    "The quick brown fox jumps over the lazy dog. Structured output keeps "
    "tool calls parseable: a small model cannot emit unparseable JSON when "
    "the server constrains decoding with a grammar. Estimates matter too, "
    "because prompt plus reply must fit the context window or the server "
    "silently truncates the middle of the conversation.\n"
)

_THINK_PAIR_RE = re.compile(
    r"<(think|thinking|reasoning)>.*?</\1>", re.DOTALL | re.IGNORECASE)

_THINK_UNCLOSED_RE = re.compile(
    r"<(think|thinking|reasoning)>.*", re.DOTALL | re.IGNORECASE)

_STRAY_THINK_CLOSE_RE = re.compile(
    r"</(think|thinking|reasoning)>", re.IGNORECASE)

_BRACKET_THINK_PAIR_RE = re.compile(
    r"\[THINK\].*?\[/THINK\]", re.DOTALL | re.IGNORECASE)

_BRACKET_THINK_UNCLOSED_RE = re.compile(
    r"\[THINK\].*", re.DOTALL | re.IGNORECASE)

_BRACKET_THINK_CLOSE_RE = re.compile(r"\[/THINK\]", re.IGNORECASE)

_SEED_THINK_PAIR_RE = re.compile(
    r"<seed:think>.*?</seed:think>", re.DOTALL | re.IGNORECASE)

_SEED_THINK_UNCLOSED_RE = re.compile(
    r"<seed:think>.*", re.DOTALL | re.IGNORECASE)

_SEED_REFLECT_PAIR_RE = re.compile(
    r"<seed:cot_budget_reflect>.*?</seed:cot_budget_reflect>",
    re.DOTALL | re.IGNORECASE)

_SEED_REFLECT_CLOSE_RE = re.compile(
    r"</seed:cot_budget_reflect>", re.IGNORECASE)

_TOOL_CALL_BLOCK_RE = re.compile(
    r"<\|tool_call_start\|>.*?<\|tool_call_end\|>", re.DOTALL | re.IGNORECASE)

_TOOL_CALL_UNCLOSED_RE = re.compile(
    r"<\|tool_call_start\|>.*", re.DOTALL | re.IGNORECASE)

_TOOL_CALL_SENTINEL_RE = re.compile(r"<\|tool_call_[a-z_]*\|>", re.IGNORECASE)

_HARMONY_CHANNEL_RE = re.compile(
    r"<\|channel\|>(analysis|commentary|final)<\|message\|>"
    r"(.*?)(?=<\|end\|>|$)", re.DOTALL | re.IGNORECASE)

_HARMONY_TOKEN_RE = re.compile(r"<\|[^|>]{1,40}\|>")

_GEMMA_THOUGHT_RE = re.compile(
    r"<\|channel>\s*thought\b.*?<channel\|>", re.DOTALL | re.IGNORECASE)

_GEMMA_THOUGHT_OPEN_RE = re.compile(
    r"<\|channel>\s*thought\b.*", re.DOTALL | re.IGNORECASE)

_GEMMA_ROLE_RE = re.compile(
    r"<\|turn>\s*(?:model|assistant|user|system)\s*", re.IGNORECASE)

_GEMMA_TOKEN_RE = re.compile(
    r"<\|(?:turn|channel|think)\|?>"
    r"|<(?:turn|channel)\|>|<eos>|<bos>", re.IGNORECASE)

def _strip_harmony(text: str) -> str:
    """Text of the last `final` harmony channel, or "" when the reply contains
    only analysis/commentary. Plain text passes through unchanged."""
    if "<|channel|>" not in text.lower():
        return text
    finals = [m.group(2) for m in _HARMONY_CHANNEL_RE.finditer(text)
              if m.group(1).lower() == "final"]
    if not finals:
        return ""
    return _HARMONY_TOKEN_RE.sub("", finals[-1])

def _strip_gemma4(text: str) -> str:
    """Remove Gemma 4's `<|channel>thought ... <channel|>` block and the
    structural turn/channel tokens a raw server may leave behind."""
    out = _GEMMA_ROLE_RE.sub("", text)
    out = _GEMMA_THOUGHT_RE.sub("", out)
    out = _GEMMA_THOUGHT_OPEN_RE.sub("", out)
    return _GEMMA_TOKEN_RE.sub("", out)

def strip_reasoning(text: str) -> str:
    """Remove reasoning blocks from model output, whatever their family
    spelling. Text that is only an unterminated opening tag (cut mid-thought)
    becomes ""."""
    if not text:
        return ""
    out = _strip_harmony(text)
    out = _strip_gemma4(out)
    out = _THINK_PAIR_RE.sub("", out)
    out = _THINK_UNCLOSED_RE.sub("", out)
    out = _STRAY_THINK_CLOSE_RE.sub("", out)
    out = _BRACKET_THINK_PAIR_RE.sub("", out)
    out = _BRACKET_THINK_UNCLOSED_RE.sub("", out)
    out = _BRACKET_THINK_CLOSE_RE.sub("", out)
    out = _SEED_THINK_PAIR_RE.sub("", out)
    out = _SEED_THINK_UNCLOSED_RE.sub("", out)
    out = _SEED_REFLECT_PAIR_RE.sub("", out)
    out = _SEED_REFLECT_CLOSE_RE.sub("", out)
    out = _TOOL_CALL_BLOCK_RE.sub("", out)
    out = _TOOL_CALL_UNCLOSED_RE.sub("", out)
    out = _TOOL_CALL_SENTINEL_RE.sub("", out)
    return out.strip()

def _reasoning_text(message: dict) -> str:
    """Reasoning text from the separate fields providers use (a string or a
    list of `{text: ...}` parts)."""
    for key in ("reasoning_content", "reasoning", "thinking",
                "analysis", "reasoning_details"):
        value = message.get(key)
        if isinstance(value, str) and value.strip():
            return value
        if isinstance(value, list):
            parts = [p.get("text") for p in value
                     if isinstance(p, dict) and isinstance(p.get("text"), str)]
            if parts:
                return "".join(parts)
    return ""

def _reasoning_payload_texts(messages) -> list[str]:
    def item_text(item) -> str:
        inner = _reasoning_text(item)
        if inner:
            return inner
        direct = item.get("text")
        if isinstance(direct, str) and direct:
            return direct
        summary = item.get("summary")
        if isinstance(summary, list):
            parts = [part.get("text") for part in summary
                     if isinstance(part, dict)
                     and isinstance(part.get("text"), str)]
            if parts:
                return "".join(parts)
        return ""

    texts: list[str] = []
    for message in messages or ():
        if not isinstance(message, dict):
            continue
        for key in _REASONING_MESSAGE_KEYS:
            value = message.get(key)
            text = _reasoning_text({key: value})
            if text:
                texts.append(text)
            elif isinstance(value, list):
                for item in value:
                    if isinstance(item, dict):
                        inner = item_text(item)
                        if inner:
                            texts.append(inner)
    return texts

def _strip_reasoning_payload(messages) -> list[dict]:
    out: list[dict] = []
    for message in messages or ():
        if not isinstance(message, dict):
            out.append(message)
            continue
        copy_msg = dict(message)
        for key in _REASONING_MESSAGE_KEYS:
            copy_msg.pop(key, None)
        out.append(copy_msg)
    return out

def extract_content(message: dict) -> str:
    """Answer text of a response message (from `content`, else a reasoning
    field), with any thinking block stripped."""
    content = message.get("content") or ""
    if not content.strip():
        # Some runtimes put everything in a reasoning field; better than none.
        content = _reasoning_text(message)
    return strip_reasoning(content)

def _tool_call_arguments(message: dict) -> str:
    """The JSON arguments of the first native tool call in a response message
    ('' when the model answered in plain content)."""
    for call in message.get("tool_calls") or []:
        fn = (call or {}).get("function") or {}
        args = fn.get("arguments")
        if isinstance(args, dict):
            return json.dumps(args)
        if isinstance(args, str) and args.strip():
            return args
    return ""

def _cut_field(text: str, obj: dict, schema: dict | None) -> str:
    """Which schema field a truncated reply died inside, or "" when benign.

    With `reasoning` last (the default step schema) the last opened key is the
    answer; callers treat "reasoning" as benign and refuse to run steps whose
    payload field was cut. With `reasoning` first, a reply can also die between
    arguments, inside a half-typed key that `_last_key_cut` never sees, so the
    first required argument missing from the salvage is the cut field.
    """
    field = _last_key_cut(text, obj, schema)
    props = (schema or {}).get("properties") or {}
    if field or next(iter(props), "") != "reasoning":
        return field
    required = set((schema or {}).get("required") or [])
    for key in props:
        if key in required and key != "reasoning" and key not in obj:
            return key
    return ""

def _last_key_cut(text: str, obj: dict, schema: dict | None) -> str:
    """The field the LAST opened `"key":` of a truncated reply names, when the
    salvage dropped it whole or kept an unterminated string fragment.

    An unescaped `"key":` in the raw reply is a real key opening, never payload
    text (quotes inside string values are escaped). The LAST opened key is where
    generation stopped; it counts as cut when repair_truncated_json dropped it
    whole (absent from obj) or kept an unterminated string fragment.
    """
    props = sorted((schema or {}).get("properties") or {})
    if not props:
        return ""
    rx = re.compile(r'(?<!\\)"(' + "|".join(re.escape(p) for p in props)
                    + r')"\s*:')
    matches = list(rx.finditer(text))
    if not matches:
        return ""
    last = matches[-1]
    if last.group(1) not in obj:
        return last.group(1)         # dropped whole by the salvage
    # Fragment-kept case: no closing quote before EOF means a partial payload.
    k = last.end()
    while k < len(text) and text[k] in " \t\r\n":
        k += 1
    if k < len(text) and text[k] == '"':
        j = k + 1
        while j < len(text):
            if text[j] == "\\":
                j += 2
                continue
            if text[j] == '"':
                return ""            # value completed; the cut landed later
            j += 1
        return last.group(1)         # unterminated: kept as a fragment
    return ""                        # number/bool present in obj: complete

def repair_truncated_json(text: str) -> str | None:
    """Salvage the complete top-level keys of a JSON object cut off mid-
    generation.

    Everything from the first incomplete token onward (unterminated string,
    bare key, dangling colon/comma, half-typed number) is dropped and the
    surviving pairs are closed into an object; nothing partial is guessed at,
    except that an unterminated string VALUE is kept as a fragment (see
    `_cut_field`). The default step schema puts `action` and its arguments
    before `reasoning`, so a cut inside the trailing explanation still yields a
    usable step; with `reasoning` first, a cut inside it yields no action and
    chat_json re-asks.

    Returns the repaired JSON text, or None if nothing salvageable survived.
    """
    start = text.find("{")
    if start == -1:
        return None
    buf = text[start:]
    n = len(buf)

    def _complete_value_end(i: int) -> int | None:
        """Index just after the value starting at i, or None if it is missing
        or cut off."""
        while i < n and buf[i] in " \t\r\n":
            i += 1
        if i >= n:
            return None
        ch = buf[i]
        if ch == '"':
            j = i + 1
            while j < n:
                if buf[j] == "\\":
                    j += 2
                    continue
                if buf[j] == '"':
                    return j + 1
                j += 1
            return None                      # string never closed
        if ch in "{[":
            depth, k, instr, esc = 0, i, False, False
            while k < n:
                c = buf[k]
                if esc:
                    esc = False
                elif instr:
                    if c == "\\":
                        esc = True
                    elif c == '"':
                        instr = False
                elif c == '"':
                    instr = True
                elif c in "{[":
                    depth += 1
                elif c in "}]":
                    depth -= 1
                    if depth == 0:
                        return k + 1         # nested structure survived whole
                    if depth < 0:
                        return None
                k += 1
            return None                      # container left open
        m = re.match(r"-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?", buf[i:])
        if m:
            tok = m.group(0)
            j = i + len(tok)
            # A digit followed by '.', 'e', or an exponent sign was cut
            # mid-token; '.' or '-' can never legally follow a complete number.
            if j < n and (buf[j] == "." or (tok[-1].isdigit() and buf[j] in "eE+-")):
                return None
            # A bare integer at the very end of the buffer may be unfinished.
            if j == n and tok[-1].isdigit():
                return None
            return j
        for lit in ("true", "false", "null"):
            if buf.startswith(lit, i):
                return i + len(lit)
        return None

    # Keep only key:value pairs that arrived complete; stop at the first
    # fragment, the object's own close, or the end of the buffer.
    kept: list[str] = []
    i = 1                                      # past the opening brace
    while True:
        while i < n and buf[i] in " \t\r\n,":
            i += 1
        if i >= n or buf[i] == "}":
            break
        if buf[i] != '"':
            break                              # malformed; salvage what we have
        kend = _complete_value_end(i)
        if kend is None:
            break                              # dangling key
        j = kend
        while j < n and buf[j] in " \t\r\n":
            j += 1
        if j >= n or buf[j] != ":":
            break                              # key with no colon yet
        vend = _complete_value_end(j + 1)
        if vend is None:
            # An unterminated string value (reply hit max_tokens inside e.g. a
            # 'content' block) is kept as a fragment so callers can salvage
            # partial content; the quote and object are closed below.
            k = j + 1
            while k < n and buf[k] in " \t\r\n":
                k += 1
            if k < n and buf[k] == '"' and _complete_value_end(k) is None:
                # Keep the opening quote; preserve valid JSON escapes while
                # escaping any stray backslashes, unescaped quotes, or raw
                # control characters in the surviving fragment.
                frag = buf[k + 1:]
                out_chars: list[str] = []
                idx = 0
                flen = len(frag)
                while idx < flen:
                    c = frag[idx]
                    if c == "\\":
                        if idx + 1 < flen:
                            nxt = frag[idx + 1]
                            if nxt in '"\\/bfnrt':
                                out_chars.append(c + nxt)
                                idx += 2
                                continue
                            if nxt == "u" and idx + 6 <= flen and all(
                                    h in "0123456789abcdefABCDEF"
                                    for h in frag[idx + 2:idx + 6]):
                                out_chars.append(frag[idx:idx + 6])
                                idx += 6
                                continue
                        # Trailing lone backslash or incomplete/invalid escape.
                        out_chars.append("\\\\")
                        idx += 1
                    elif c == '"':
                        out_chars.append('\\"')
                        idx += 1
                    elif c == "\n":
                        out_chars.append("\\n")
                        idx += 1
                    elif c == "\r":
                        out_chars.append("\\r")
                        idx += 1
                    elif c == "\t":
                        out_chars.append("\\t")
                        idx += 1
                    elif ord(c) < 0x20:
                        out_chars.append(f"\\u{ord(c):04x}")
                        idx += 1
                    else:
                        out_chars.append(c)
                        idx += 1
                kept.append(buf[i:k] + '"' + "".join(out_chars) + '"')
                break                          # nothing after the cut survives
            break                              # value missing or cut off
        kept.append(buf[i:vend])
        i = vend
    if not kept:
        return None
    return "{" + ",".join(kept) + "}"

def _content_parts(content) -> list[dict]:
    """Normalize str or list content into a shallow-copied list of part dicts."""
    if isinstance(content, list):
        return [dict(p) if isinstance(p, dict) else {"type": "text", "text": str(p)}
                for p in content]
    text = str(content or "")
    return [{"type": "text", "text": text}] if text else []

def _merge_content(left, right):
    """Join two message contents with a blank line, preserving multimodal parts."""
    if isinstance(left, str) and isinstance(right, str):
        return f"{left}\n\n{right}"
    if left is None:
        return right
    if right is None:
        return left
    parts = _content_parts(left)
    rparts = _content_parts(right)
    if (parts and rparts
            and parts[-1].get("type") == "text"
            and rparts[0].get("type") == "text"):
        parts[-1] = dict(parts[-1])
        parts[-1]["text"] = f"{parts[-1].get('text') or ''}\n\n{rparts[0].get('text') or ''}"
        parts.extend(rparts[1:])
    else:
        parts.extend(rparts)
    return parts

def _content_plain_text(content) -> str:
    """Extract plain text from str or multimodal list content."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(p.get("text") or "") for p in content
            if isinstance(p, dict) and p.get("type") == "text"
        )
    return str(content or "")

def merge_consecutive(messages: list[dict]) -> list[dict]:
    """Collapse adjacent same-role messages into one; a stray repeat would
    otherwise surface as an opaque Jinja error from the server."""
    out: list[dict] = []
    for m in messages:
        if out and out[-1]["role"] == m["role"]:
            merged = dict(out[-1])
            merged["content"] = _merge_content(out[-1].get("content", ""),
                                               m.get("content", ""))
            out[-1] = merged
        else:
            out.append(dict(m))
    return out

def fold_system(messages: list[dict]) -> list[dict]:
    """Move system content into the first user turn, for templates without a
    system role (Gemma being the common one)."""
    system = "\n\n".join(
        _content_plain_text(m.get("content", ""))
        for m in messages if m.get("role") == "system"
    )
    rest = [dict(m) for m in messages if m.get("role") != "system"]
    if not system:
        return rest
    if rest and rest[0].get("role") == "user":
        rest[0]["content"] = _merge_content(system, rest[0].get("content", ""))
    else:
        rest.insert(0, {"role": "user", "content": system})
    return merge_consecutive(rest)

def estimate_tokens(text: str) -> int:
    """Rough token estimate (~3.6 chars/token for source code)."""
    return int(len(text) / CHARS_PER_TOKEN) + 1

def _estimate_content(content, est) -> int:
    if isinstance(content, list):
        total = 0
        for part in content:
            if isinstance(part, dict):
                ptype = part.get("type")
                if ptype == "text":
                    total += est(str(part.get("text") or ""))
                elif ptype in ("image_url", "image"):
                    total += IMAGE_TOKENS_ESTIMATE
            elif isinstance(part, str):
                total += est(part)
        return total
    return est(str(content or ""))

def estimate_messages(messages: list[dict], est=None) -> int:
    """Token estimate for a whole conversation, including per-message framing
    overhead and ~1,000 tokens per attached image. `est` is a text estimator
    (a client's calibrated one)."""
    est = est or estimate_tokens
    return sum(_estimate_content(m.get("content") or "", est)
               + MESSAGE_OVERHEAD_TOKENS
               for m in messages) + 3

__all__ = ['CHARS_PER_TOKEN', 'IMAGE_TOKENS_ESTIMATE', 'MESSAGE_OVERHEAD_TOKENS', '_BRACKET_THINK_CLOSE_RE', '_BRACKET_THINK_PAIR_RE', '_BRACKET_THINK_UNCLOSED_RE', '_GEMMA_ROLE_RE', '_GEMMA_THOUGHT_OPEN_RE', '_GEMMA_THOUGHT_RE', '_GEMMA_TOKEN_RE', '_HARMONY_CHANNEL_RE', '_HARMONY_TOKEN_RE', '_PROBE_SCHEMA', '_REASONING_MESSAGE_KEYS', '_SEED_REFLECT_CLOSE_RE', '_SEED_REFLECT_PAIR_RE', '_SEED_THINK_PAIR_RE', '_SEED_THINK_UNCLOSED_RE', '_STRAY_THINK_CLOSE_RE', '_THINK_PAIR_RE', '_THINK_UNCLOSED_RE', '_TOKENIZER_SAMPLE', '_TOOL_CALL_BLOCK_RE', '_TOOL_CALL_SENTINEL_RE', '_TOOL_CALL_UNCLOSED_RE', '_content_parts', '_content_plain_text', '_cut_field', '_estimate_content', '_last_key_cut', '_merge_content', '_reasoning_payload_texts', '_reasoning_text', '_schema_example', '_strip_gemma4', '_strip_harmony', '_strip_reasoning_payload', '_tool_call_arguments', 'estimate_messages', 'estimate_tokens', 'extract_content', 'fold_system', 'merge_consecutive', 'repair_truncated_json', 'schema_example_with', 'strip_reasoning']
