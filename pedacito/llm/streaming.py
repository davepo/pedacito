"""Streaming, timing, and retry helpers."""
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING
from .tokens import estimate_tokens

if TYPE_CHECKING:
    from .client import LLMClient
_NATIVE_TOOL_OPEN_RE = re.compile(
    r"<(?:tool_call|invoke|read)\b|<function\s*=", re.IGNORECASE)

_MAX_STREAM_TOOL_OPENS = 6

_STREAM_REPEAT_WINDOW = 4000        # chars of tail the cycle test inspects

_STREAM_REPEAT_MIN_CYCLE = 80       # shorter repeats may be real style

_STREAM_REPEAT_MIN_TIMES = 3        # 2 copies is quoting; 3 is a loop

_STREAM_REPEAT_CHECK_CHARS = 512    # re-test only after this much new text

_STREAM_LIVE_BUFFER = 200_000

_STREAM_BLOCK_WINDOW = 24000        # chars of tail kept for the block census

_STREAM_BLOCK_MIN_CHARS = 80        # normalized body floor; short blocks may repeat

_MAX_STREAM_DUP_BLOCKS = 3          # 2 copies can be real; 3 is a loop

_STREAM_BLOCK_DONE_RE = re.compile(
    r"<{5,}[ \t]*SEARCH\b.*?^[ \t]*>{5,}[ \t]*REPLACE"
    r"|<{5,}[ \t]*(?:AFTER_|INSERT_AFTER_)?SYMBOL\b.*?"
    r"^[ \t]*>{5,}[ \t]*(?:END_SYMBOL|INSERT_AFTER_SYMBOL|AFTER_SYMBOL|SYMBOL)",
    re.DOTALL | re.MULTILINE,
)

# BUG-004: a local model with thinking disabled sometimes emits its literal
# EOS / chat-stop token as VISIBLE text, over and over (DaisyRose-27B printed
# ~200 `</s>` lines). The cycle detector above needs an 80+ char cycle, so a
# short special-token loop slipped past it to the token cap. These are protocol
# tokens, not prose: five back to back is unambiguously degenerate, while one
# or two can be a legitimate mention in HTML/XML/a prompt document and must
# never abort the reply.
_STREAM_SPECIAL_STOP_TOKENS = ("</s>", "<|im_end|>", "<|eot_id|>",
                               "<|endoftext|>", "<|end|>", "<eos>")

_STREAM_SPECIAL_STOP_ALT = "|".join(
    re.escape(tok) for tok in _STREAM_SPECIAL_STOP_TOKENS)

_STREAM_SPECIAL_STOP_ANY_RE = re.compile(
    _STREAM_SPECIAL_STOP_ALT, re.IGNORECASE)

# A whitespace/newline-separated run of five or more stop tokens.
_STREAM_SPECIAL_STOP_RUN_RE = re.compile(
    rf"(?:\s*(?:{_STREAM_SPECIAL_STOP_ALT})){{5,}}", re.IGNORECASE)

# Two or more stop tokens trailing the reply, as left behind by the loop above.
_STREAM_SPECIAL_STOP_TAIL_RE = re.compile(
    rf"(?:\s*(?:{_STREAM_SPECIAL_STOP_ALT})){{2,}}\s*$", re.IGNORECASE)

_STREAM_SPECIAL_STOP_WINDOW = 1024   # chars of tail inspected for the run


def strip_trailing_stop_token_spam(text: str) -> str:
    """Drop a trailing run of repeated EOS/chat stop tokens emitted as text.

    Only a run of two or more tokens is removed: a single token at the end (or
    anywhere else) may be a legitimate mention in prose, HTML or a prompt doc,
    and is left untouched. Companion of ``_StreamLoopGuard``'s special-token
    check (BUG-004), so an aborted reply does not hand the loop a wall of
    `</s>` junk.
    """
    if not text:
        return text
    return _STREAM_SPECIAL_STOP_TAIL_RE.sub("", text)

def _repeat_run(text: str) -> tuple[int, int]:
    """(cycle, copies) when the whitespace-collapsed tail of `text` is one
    exact cycle repeated >= ``_STREAM_REPEAT_MIN_TIMES`` times back to back;
    (0, 0) otherwise.

    The cycle length is the KMP failure-function period of the whole tail
    window, so varied prose (even verbose prose) reports no run: only a
    loop that has FILLED the window trips the guard.
    """
    s = " ".join(text.split())[-_STREAM_REPEAT_WINDOW:]
    n = len(s)
    if n < _STREAM_REPEAT_MIN_CYCLE * _STREAM_REPEAT_MIN_TIMES:
        return 0, 0
    pi = [0] * n
    for i in range(1, n):
        j = pi[i - 1]
        while j and s[i] != s[j]:
            j = pi[j - 1]
        if s[i] == s[j]:
            j += 1
        pi[i] = j
    cycle = n - pi[-1]
    if cycle < _STREAM_REPEAT_MIN_CYCLE or cycle > n // _STREAM_REPEAT_MIN_TIMES:
        return 0, 0
    return cycle, n // cycle

_STREAM_THINK_OPEN = ("<think>", "<thinking>", "<reasoning>",
                      "[think]", "<seed:think>")

_STREAM_THINK_CLOSE = ("</think>", "</thinking>", "</reasoning>",
                       "[/think]", "</seed:think>")

_STREAM_THINK_OPEN_RE = re.compile(
    "|".join(re.escape(t) for t in _STREAM_THINK_OPEN), re.IGNORECASE)

_STREAM_THINK_CLOSE_RE = re.compile(
    "|".join(re.escape(t) for t in _STREAM_THINK_CLOSE), re.IGNORECASE)

_STREAM_THINK_TAGS = _STREAM_THINK_OPEN + _STREAM_THINK_CLOSE

_STREAM_THINK_MAX_TAG = max(len(t) for t in _STREAM_THINK_TAGS)

class _StreamThinkSplitter:
    """Incrementally separate inline reasoning tags from answer content.

    `feed(text)` returns `(reasoning_delta, content_delta)`; `flush()` returns
    whatever remains when the stream ends. Text that merely looks like the
    beginning of a tag is held until the next chunk decides it.
    """

    def __init__(self):
        self._pending = ""
        self._inside = False

    def _hold_len(self, tags) -> int:
        text = self._pending
        low = text.lower()
        for n in range(min(len(text), _STREAM_THINK_MAX_TAG - 1), 0, -1):
            suffix = low[-n:]
            if any(tag.startswith(suffix) for tag in tags):
                return n
        return 0

    def feed(self, text: str) -> tuple[str, str]:
        self._pending += text or ""
        reasoning: list[str] = []
        content: list[str] = []
        while self._pending:
            if self._inside:
                match = _STREAM_THINK_CLOSE_RE.search(self._pending)
                if match:
                    if match.start():
                        reasoning.append(self._pending[:match.start()])
                    self._pending = self._pending[match.end():]
                    self._inside = False
                    continue
                hold = self._hold_len(_STREAM_THINK_CLOSE)
                if hold:
                    reasoning.append(self._pending[:-hold])
                    self._pending = self._pending[-hold:]
                else:
                    reasoning.append(self._pending)
                    self._pending = ""
                break
            opening = _STREAM_THINK_OPEN_RE.search(self._pending)
            closing = _STREAM_THINK_CLOSE_RE.search(self._pending)
            if closing and (opening is None or closing.start() < opening.start()):
                # A stray close marker when the runtime already moved the
                # thinking to a separate field: drop it, keep the answer.
                if closing.start():
                    content.append(self._pending[:closing.start()])
                self._pending = self._pending[closing.end():]
                continue
            if opening:
                if opening.start():
                    content.append(self._pending[:opening.start()])
                self._pending = self._pending[opening.end():]
                self._inside = True
                continue
            hold = self._hold_len(_STREAM_THINK_TAGS)
            if hold:
                content.append(self._pending[:-hold])
                self._pending = self._pending[-hold:]
            else:
                content.append(self._pending)
                self._pending = ""
            break
        return "".join(reasoning), "".join(content)

    def flush(self) -> tuple[str, str]:
        text, self._pending = self._pending, ""
        if not text:
            return "", ""
        return (text, "") if self._inside else ("", text)

@dataclass(frozen=True)
class CallTiming:
    """Public timing record for one completion request.

    Get one from :meth:`LLMClient.timing_record` (or the module-level
    :func:`timing_record`) after a call. All timestamps are monotonic seconds
    from `time.monotonic()`; they are only meaningful as differences inside
    this process, never as wall-clock dates.

    Attributes
    ----------
    request_started_at:
        Monotonic time immediately before the HTTP request was sent. None
        before the first request or when no request was made.
    first_token_at:
        Monotonic time of the first streamed content or reasoning delta.
        None when the reply was buffered or no token arrived.
    last_timings:
        The last server-reported ``timings`` block, when the endpoint sends
        one (llama.cpp/LM Studio style: ``prompt_per_second``,
        ``predicted_per_second``, ...). Empty otherwise.
    prompt_tokens:
        Prompt tokens reported by the server, or the client's estimate when
        the server reported none.
    completion_tokens:
        Completion tokens reported by the server, or the client's estimate.
    elapsed_s:
        Wall-clock seconds spent in the last request.
    stream_tok_per_s:
        The last streamed reply's token rate, as surfaced by telemetry.
    chars_per_token:
        Calibrated characters per token for this model; 0.0 means the
        package heuristic (~3.6) is used by :meth:`estimate_tokens`.
    """

    request_started_at: float | None = None
    first_token_at: float | None = None
    last_timings: dict = field(default_factory=dict)
    prompt_tokens: int = 0
    completion_tokens: int = 0
    elapsed_s: float = 0.0
    stream_tok_per_s: float = 0.0
    chars_per_token: float = 0.0

    @property
    def prefill_s(self) -> float | None:
        """Seconds from request start to first token, or None when either
        anchor is missing (a buffered reply has no first-token anchor)."""
        if self.first_token_at is None or not self.request_started_at:
            return None
        return max(0.0, float(self.first_token_at)
                   - float(self.request_started_at))

    def estimate_tokens(self, text: str) -> int:
        """Token count for `text` using this model's calibrated ratio, else
        the package heuristic."""
        if self.chars_per_token:
            return int(len(text) / self.chars_per_token) + 1
        return estimate_tokens(text)

def timing_record(client) -> CallTiming:
    """The public timing record for `client`'s last completion.

    `LLMClient` supplies it directly; duck-typed test doubles that expose the
    same timing fields are accepted so callers never read stream internals.
    """
    getter = getattr(client, "timing_record", None)
    if callable(getter):
        return getter()
    started = getattr(client, "request_started_at", None)
    return CallTiming(
        request_started_at=float(started) if started else None,
        first_token_at=getattr(client, "first_token_at", None),
        last_timings=dict(getattr(client, "last_timings", {}) or {}),
        prompt_tokens=int(getattr(client, "last_prompt_tokens", 0) or 0),
        completion_tokens=int(
            getattr(client, "last_completion_tokens", 0) or 0),
        elapsed_s=float(getattr(client, "last_elapsed_s", 0.0) or 0.0),
        stream_tok_per_s=float(
            getattr(client, "last_stream_tok_per_s", 0.0) or 0.0),
        chars_per_token=float(getattr(client, "chars_per_token", 0.0) or 0.0),
    )

class _StreamLoopGuard:
    """Detect degenerate tool-syntax, verbatim, and duplicate-edit loops."""

    def __init__(self):
        self.tool_opens = 0
        self.probe_tail = ""
        self.rep_acc = ""
        self.rep_since = 0
        self.block_acc = ""
        self.block_tail = ""
        self.stop_acc = ""

    def feed(self, client: "LLMClient", delta: str) -> bool:
        """Feed one content delta; return True when the stream must stop."""
        probe = self.probe_tail + delta
        self.tool_opens += len(_NATIVE_TOOL_OPEN_RE.findall(probe))
        self.probe_tail = probe[-4:]
        if self.tool_opens >= _MAX_STREAM_TOOL_OPENS:
            print("\n[stopped the reply: the model is repeating "
                  "tool-call syntax instead of answering; no tools "
                  "can run in this phase]", file=sys.stderr)
            return True
        # BUG-004: a short loop of literal EOS/chat-stop tokens (`</s>`,
        # `<|im_end|>`, ...) is too short for the cycle detector below, so
        # catch it directly. Only a run of five (whitespace-separated) tokens
        # trips it: one or two mentions in docs/code are legitimate.
        self.stop_acc += delta
        if len(self.stop_acc) > _STREAM_SPECIAL_STOP_WINDOW:
            self.stop_acc = self.stop_acc[-_STREAM_SPECIAL_STOP_WINDOW:]
        if ">" in delta and _STREAM_SPECIAL_STOP_ANY_RE.search(self.stop_acc) \
                and _STREAM_SPECIAL_STOP_RUN_RE.search(self.stop_acc):
            client.stream_repetition = True
            client._nudge_presence = True
            client.stream_truncated = True
            print("\n[stopped the reply: the model is repeating its "
                  "end-of-sequence token as text -- a degenerate loop; "
                  "treating the answer as cut off]", file=sys.stderr)
            return True
        self.rep_acc += delta
        self.rep_since += len(delta)
        if self.rep_since >= _STREAM_REPEAT_CHECK_CHARS:
            self.rep_since = 0
            self.rep_acc = self.rep_acc[-_STREAM_REPEAT_WINDOW:]
            if _repeat_run(self.rep_acc)[0]:
                client.stream_repetition = True
                client._nudge_presence = True
                client.stream_truncated = True
                print("\n[stopped the reply: the model is "
                      "repeating the same text verbatim -- a "
                      "degenerate loop; treating the answer as "
                      "cut off]", file=sys.stderr)
                return True
        self.block_acc += delta
        if len(self.block_acc) > _STREAM_BLOCK_WINDOW:
            self.block_acc = self.block_acc[-_STREAM_BLOCK_WINDOW:]
        block_probe = self.block_tail + delta
        self.block_tail = block_probe[-20:]
        if ">>>>>" in block_probe:
            counts: dict[str, int] = {}
            for m in _STREAM_BLOCK_DONE_RE.finditer(self.block_acc):
                body = " ".join(m.group(0).split())
                if len(body) < _STREAM_BLOCK_MIN_CHARS:
                    continue
                counts[body] = counts.get(body, 0) + 1
            if max(counts.values(), default=0) >= _MAX_STREAM_DUP_BLOCKS:
                client.stream_repetition = True
                client._nudge_presence = True
                client.stream_truncated = True
                print("\n[stopped the reply: the model is "
                      "re-emitting the same edit block over and "
                      "over -- a degenerate loop; treating the "
                      "answer as cut off]", file=sys.stderr)
                return True
        return False

def _retry_after(response) -> float | None:
    """Seconds from a `Retry-After` header, clamped.

    Parses both the delta-seconds form (``"3"``) and the HTTP-date form
    (``"Wed, 21 Oct 2015 07:28:00 GMT"``); an unparseable or absent value
    returns None."""
    try:
        raw = (getattr(response, "headers", None) or {}).get("Retry-After")
    except (TypeError, AttributeError):
        raw = None
    if raw is None:
        return None
    parsed = parse_retry_after(raw)
    if parsed is None:
        return None
    return min(parsed, 120.0)

def parse_retry_after(value, *, now_utc: datetime | None = None) -> float | None:
    """Parse a ``Retry-After`` value into a non-negative delay in seconds.

    Accepts the delta-seconds form (an integer/float string) and the HTTP-date
    form (RFC 1123, as produced by ``email.utils``). Returns None for a blank
    or unparseable value; an HTTP-date in the past yields 0.0.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    # Delta-seconds form first: a bare numeric string.
    try:
        return max(0.0, min(float(text), 86400.0))
    except ValueError:
        pass
    # HTTP-date form.
    try:
        date = parsedate_to_datetime(text)
    except (TypeError, ValueError, OverflowError):
        return None
    if date is None:
        return None
    if date.tzinfo is None:
        date = date.replace(tzinfo=timezone.utc)
    now = now_utc if now_utc is not None else datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return max(0.0, min((date - now).total_seconds(), 86400.0))

@dataclass(frozen=True)
class RetryPolicy:
    """Bounded exponential backoff with ``Retry-After`` (delta or HTTP-date).

    Frozen, so a policy is a small, shareable, hashable value object. A
    ``Retry-After`` value from the server is honoured as a floor; otherwise the
    delay is ``base_s * 2**(attempt-1)`` (plus rng jitter) capped at ``cap_s``.
    ``sleep`` applies the delay cancellably, clamped to a remaining deadline.
    """

    max_attempts: int = 5
    base_s: float = 2.0
    cap_s: float = 120.0

    def retry_delay(self, attempt: int, retry_after: str | None, *,
                    now_utc: datetime | None = None, rng=None) -> float:
        """Delay in seconds before the next attempt (1-based `attempt`).

        ``retry_after`` is the raw ``Retry-After`` header (delta-seconds or
        HTTP-date); when present and parseable it is the whole delay (clamped
        to ``cap_s``). Otherwise an exponential backoff with bounded jitter is
        returned. ``rng`` must expose ``uniform(a, b)`` (``random.Random`` or a
        deterministic fake); a missing rng skips jitter for full determinism.
        """
        cap = max(0.0, float(self.cap_s or 0.0))
        if retry_after:
            server = parse_retry_after(retry_after, now_utc=now_utc)
            if server is not None:
                return min(max(0.0, float(server)), cap) if cap else \
                    max(0.0, float(server))
        backoff = float(self.base_s or 0.0) * (2 ** max(0, int(attempt) - 1))
        delay = min(backoff, cap) if cap else backoff
        if rng is not None:
            try:
                jitter = float(rng.uniform(0.0, 0.25 * max(delay, 1.0)))
            except Exception:
                jitter = 0.0
            delay = min(delay + jitter, cap) if cap else delay + jitter
        return max(0.0, delay)

    def sleep(self, delay: float, *, cancel_event=None,
              deadline_monotonic: float | None = None) -> float:
        """Sleep ``delay`` seconds cancellably, clamped to a remaining deadline.

        Sleeps in small slices; aborts early when ``cancel_event`` is set or the
        ``deadline_monotonic`` (a ``time.monotonic()`` timestamp) arrives.
        Returns the seconds actually slept (>= 0), so the caller can re-check
        cancellation/deadline and decide whether to retry. Never raises.
        """
        remaining = max(0.0, float(delay or 0.0))
        if deadline_monotonic is not None:
            remaining = min(remaining,
                            max(0.0, float(deadline_monotonic) - time.monotonic()))
        slept = 0.0
        while remaining > 0:
            if cancel_event is not None and getattr(cancel_event, "is_set", lambda: False)():
                break
            chunk = min(0.25, remaining)
            time.sleep(chunk)
            slept += chunk
            remaining -= chunk
            if deadline_monotonic is not None \
                    and time.monotonic() >= float(deadline_monotonic):
                break
        return slept

def dedupe_stream_chunks(chunks, seen_ids=None):
    """Drop already-seen stream chunks by opaque resume cursor/event id.

    ``chunks`` is an iterable of ``(id, text)`` tuples; ``id`` is the opaque
    resume cursor/event ID the adapter exposes (``""`` for a chunk that carries
    none -- such chunks are always kept, since they cannot be deduplicated).
    Returns ``(new_chunks, seen_ids)`` where ``seen_ids`` is the updated set, so
    a resumed stream replays no already-delivered chunk and each distinct chunk
    is accounted once. Purely functional and transport-agnostic.
    """
    seen = set(seen_ids or ())
    new: list[tuple[str, str]] = []
    for cid, text in chunks or ():
        key = str(cid or "")
        if key and key in seen:
            continue
        if key:
            seen.add(key)
        new.append((key, text))
    return new, seen

__all__ = ['CallTiming', 'RetryPolicy', '_MAX_STREAM_DUP_BLOCKS', '_MAX_STREAM_TOOL_OPENS', '_NATIVE_TOOL_OPEN_RE', '_STREAM_BLOCK_DONE_RE', '_STREAM_BLOCK_MIN_CHARS', '_STREAM_BLOCK_WINDOW', '_STREAM_LIVE_BUFFER', '_STREAM_REPEAT_CHECK_CHARS', '_STREAM_REPEAT_MIN_CYCLE', '_STREAM_REPEAT_MIN_TIMES', '_STREAM_REPEAT_WINDOW', '_STREAM_SPECIAL_STOP_ANY_RE', '_STREAM_SPECIAL_STOP_RUN_RE', '_STREAM_SPECIAL_STOP_TAIL_RE', '_STREAM_SPECIAL_STOP_TOKENS', '_STREAM_SPECIAL_STOP_WINDOW', '_STREAM_THINK_CLOSE', '_STREAM_THINK_CLOSE_RE', '_STREAM_THINK_MAX_TAG', '_STREAM_THINK_OPEN', '_STREAM_THINK_OPEN_RE', '_STREAM_THINK_TAGS', '_StreamLoopGuard', '_StreamThinkSplitter', '_repeat_run', '_retry_after', 'dedupe_stream_chunks', 'parse_retry_after', 'strip_trailing_stop_token_spam', 'timing_record']
