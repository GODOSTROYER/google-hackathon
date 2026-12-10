# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""OpenAI-compatible Chat Completions client for one task.

One ``ModelClient`` serves every role of a task. ``complete()``:

* streams (``cfg.stream``), assembling the assistant turn so provider fields
  survive the round trip: Gemini thought signatures (``extra_content`` on a
  tool call), Claude ``thinking_blocks`` / ``provider_specific_fields``, and
  ``reasoning_content``;
* sends only what every model accepts: model, messages, tools, tool_choice
  ("auto" or "none"), a token limit and, for families with levels, a mapped
  ``reasoning_effort``. Never temperature, top_p, top_k, a thinking budget or
  a forced tool choice;
* marks Claude cache breakpoints on a COPY of the messages;
* retries 408/409/429/5xx, dropped connections, in-stream errors and streams
  that end without a finish reason until the caller's ``timeout``; partial
  replies are discarded;
* turns a context-full 400 into ``ContextOverflow`` and walks a repair ladder
  for any other 400; a change the error named is kept for the task at once,
  any other change once it has helped twice;
* reports usage three ways (also for a failed attempt that the endpoint
  counted) and enforces the per-task turn and token caps;
* writes only status, error type/code and a digest of an endpoint error to
  the run log, never its text.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import random
import re
import time
from typing import Any

import openai
import taskbridge

from harness import context as context_mod
from harness.state import digest

# ---------------------------------------------------------------------------
# exceptions and the reply type
# ---------------------------------------------------------------------------
class ContextOverflow(Exception):
  """The endpoint said the conversation does not fit its context window."""


class BudgetExhausted(Exception):
  """The task's model-call cap or token cap is reached."""


class ModelGiveUp(Exception):
  """Retries are exhausted or the endpoint refuses the request for good."""


class CallTimeout(asyncio.TimeoutError):
  """``complete()`` ran out of its ``timeout``; carries the text streamed so far."""

  def __init__(self, message: str = "", partial_text: str = ""):
    super().__init__(message)
    self.partial_text = partial_text


@dataclasses.dataclass
class Reply:
  message: dict  # the assistant turn exactly as it must be appended to the conversation
  text: str  # visible text (inline <think> blocks removed)
  tool_calls: list  # [{"id", "type": "function", "function": {"name", "arguments"}}]
  finish_reason: str
  cut: bool  # stopped at the output limit
  usage: dict  # {"input_tokens", "output_tokens", "cache_read_tokens"} (+ "estimated": True)
  # call id -> "error: ..." for calls whose arguments were not a JSON object
  # (the stored arguments were rewritten to "{}"; the tool result must say so).
  arg_errors: dict = dataclasses.field(default_factory=dict)
  # True when the model produced neither text nor calls: `message` is then a
  # harmless placeholder and should not be appended.
  empty: bool = False


# ---------------------------------------------------------------------------
# per-family limits
# ---------------------------------------------------------------------------
@dataclasses.dataclass(frozen=True)
class Limits:
  context_window: int  # tokens
  max_output: int  # tokens one reply may ask for
  efforts: tuple  # accepted reasoning_effort values; () = send none
  vision: bool  # accepts image parts
  cache_marks: bool  # needs explicit cache_control breakpoints


# Numbers stated by the kit (docs/models.md, sample configs) where it states
# them: Gemini 4 Argon 1,048,576 / 65,536; gpt-oss 131,072; "32000 is a good
# default" for Claude's max_tokens. Everything else is a conservative default,
# overridable with PLE_CONTEXT_WINDOW and MAX_OUTPUT_TOKENS.
FAMILIES = {
    "claude": Limits(200_000, 32_000, ("low", "medium", "high", "max"), True, True),
    "gemini-4": Limits(1_048_576, 65_536, ("low", "medium", "high"), True, False),
    "gemini-3": Limits(1_048_576, 32_000, ("low", "medium", "high"), True, False),
    "gpt-oss": Limits(131_072, 32_000, ("low", "medium", "high"), False, False),
    "glm": Limits(128_000, 32_000, ("low", "medium", "high", "max"), False, False),
    "gemma": Limits(128_000, 8_192, (), False, False),
    "llama": Limits(128_000, 8_192, (), False, False),
    "other": Limits(128_000, 16_384, ("low", "medium", "high"), False, False),
}


def family_of(name: str) -> str:
  """Model family from the model name (never from the task)."""
  n = (name or "").lower()
  if "claude" in n:
    return "claude"
  if re.search(r"gemini-(?:[4-9]|[1-9]\d)", n):
    return "gemini-4"
  if "gemini" in n:
    return "gemini-3"
  if "gpt-oss" in n:
    return "gpt-oss"
  if "glm" in n:
    return "glm"
  if "gemma" in n:
    return "gemma"
  if "llama" in n:
    return "llama"
  return "other"


def limits_for(name: str) -> Limits:
  limits = FAMILIES[family_of(name)]
  if re.search(r"gemini-3\.1-pro", (name or "").lower()):
    limits = dataclasses.replace(limits, efforts=("low", "high"))  # no medium level
  return limits


def map_effort(requested: str | None, efforts: tuple) -> str | None:
  """The level to send for `requested`, or None to send no reasoning_effort."""
  if not efforts or not requested:
    return None
  if requested in efforts:
    return requested
  order = ("low", "medium", "high", "max")
  if requested not in order:
    return None
  rank = order.index(requested)
  above = [e for e in order[rank:] if e in efforts]
  if above:
    return above[0]
  below = [e for e in reversed(order[:rank]) if e in efforts]
  return below[0] if below else None


# ---------------------------------------------------------------------------
# error wording
# ---------------------------------------------------------------------------
# How endpoints word an error saying the conversation no longer fits.
CONTEXT_FULL = re.compile(
    r"context.?(length|window|size|limit)|maximum context|too many"
    r" tokens|prompt is too long|maximum prompt length"
    r"|(input|prompt|request|messages?)\b[^.]{0,40}(too long|exceed)"
    r"|exceed[^.]{0,40}(token|context)",
    re.I,
)
WINDOW_RE = re.compile(
    r"maximum context length (?:is |of )?(\d+)"
    r"|context (?:window|length|size)(?: limit)?(?: is| of)? (\d+)"
    r"|tokens? > (\d+) maximum|maximum number of tokens allowed \((\d+)\)"
    r"|maximum prompt length is (\d+)",
    re.I,
)
PROMPT_RE = re.compile(
    r"(\d+) input tokens|(\d+) in the messages|prompt is too long: (\d+)"
    r"|input token count \((\d+)\)|request contains (\d+) tokens",
    re.I,
)
# A limit on tokens per minute or a quota is not a full context window.
RATE_WORDING = re.compile(r"rate.?limit|per.minute|quota|overloaded|resource.?exhausted|too many requests", re.I)
# The request is too large in BYTES (or carries too many images): the fix is
# the same as for a full window (drop images, shrink), but it says nothing
# about the window's size in tokens.
PAYLOAD_WORDING = re.compile(
    r"payload|request (body|entity|size)|body (size|exceed)|\bbytes\b|\b\d+ ?[mk]i?b\b|too many images|request too"
    r" large", re.I)
UNSUPPORTED = re.compile(
    r"unsupported|unrecogni[sz]ed|unknown|not supported|does not support|not"
    r" (allowed|permitted)|extra (inputs|fields)|unexpected",
    re.I,
)
# `type` or `code` values of an in-stream error that mark a bad request.
BAD_REQUEST = frozenset({
    "invalid_request_error", "context_length_exceeded", "invalid_value", "invalid_prompt",
})
MIN_OUTPUT = 1024
CONTEXT_MARGIN = 1024

# Standard fields of a streamed tool call, of its function, and of a delta or
# message. Anything else an endpoint sends is a provider field and goes back
# with the stored turn at the level it arrived.
CALL_FIELDS = {"index", "id", "type", "function"}
FUNCTION_FIELDS = {"name", "arguments"}
DELTA_FIELDS = {
    "role", "content", "tool_calls", "function_call", "refusal", "audio",
    "annotations", "reasoning_content", "reasoning",
}
CACHE = {"type": "ephemeral"}
ANCHOR_STEP = 12  # messages between stable cache anchors
ANCHOR_MIN_MESSAGES = 16  # a conversation shorter than this needs no anchor


def visible(text: str | None, strip: bool = True) -> str:
  """`text` without inline ``<think>...</think>`` blocks (also unterminated)."""
  if not isinstance(text, str):
    return ""
  out = re.sub(r"<think>.*?(</think>|$)", "", text, flags=re.S)
  return out.strip() if strip else out


def _get(obj: Any, name: str) -> Any:
  """Field `name` of a dict or SDK object (declared or extra), else None."""
  if obj is None:
    return None
  if isinstance(obj, dict):
    return obj.get(name)
  value = getattr(obj, name, None)
  if value is None:
    extra = getattr(obj, "model_extra", None)
    if isinstance(extra, dict):
      value = extra.get(name)
  return value


def _int(value: Any) -> int:
  try:
    return max(0, int(value or 0))
  except (TypeError, ValueError):
    return 0


def read_usage(usage: Any) -> dict | None:
  """Normalises a usage object to input (total prompt), output and cache-read tokens.

  ``prompt_tokens`` (Chat Completions) already includes cached tokens. The
  Anthropic-style ``input_tokens`` excludes cache reads and writes, which are
  added back, because the evaluator's ``input_tokens`` is the whole prompt.
  """
  if usage is None:
    return None
  details = _get(usage, "prompt_tokens_details") or _get(usage, "input_tokens_details")
  cached = (
      _int(_get(details, "cached_tokens"))
      or _int(_get(usage, "cache_read_input_tokens"))
      or _int(_get(usage, "cached_tokens"))
      or _int(_get(usage, "prompt_cache_hit_tokens"))
      or _int(_get(usage, "cached_content_token_count"))
  )
  prompt = _get(usage, "prompt_tokens")
  if prompt is not None:
    total = _int(prompt)
  elif _get(usage, "input_tokens") is not None:
    total = _int(_get(usage, "input_tokens"))
    if _get(usage, "input_tokens_details") is None:
      total += _int(_get(usage, "cache_read_input_tokens")) + _int(_get(usage, "cache_creation_input_tokens"))
  elif _get(usage, "prompt_token_count") is not None:
    total = _int(_get(usage, "prompt_token_count"))
  else:
    total = 0
  output = _get(usage, "completion_tokens")
  if output is None:
    output = _get(usage, "output_tokens")
  if output is None:
    output = _get(usage, "candidates_token_count")
  output = _int(output)
  if total == 0 and output == 0 and cached == 0:
    return None
  if cached > total:
    total += cached  # the prompt count left the cached part out
  return {"input_tokens": total, "output_tokens": output, "cache_read_tokens": cached}


# ---------------------------------------------------------------------------
# assembling a reply
# ---------------------------------------------------------------------------
def extra_fields(part: Any, known: set) -> dict:
  """Non-null provider fields of an SDK object or dict (those not in `known`)."""
  if isinstance(part, dict):
    fields = part
  else:
    fields = getattr(part, "model_extra", None) or {}
  return {k: v for k, v in fields.items() if k not in known and v is not None}


def _join_thinking(blocks: list, new: list) -> list:
  """Accumulates streamed Claude ``thinking_blocks`` deltas.

  Consecutive deltas extend the current block until a ``signature`` closes it;
  redacted blocks (``data``) arrive whole and stay separate.
  """
  out = [dict(b) for b in blocks if isinstance(b, dict)]
  for b in new:
    if not isinstance(b, dict):
      continue
    last = out[-1] if out else None
    if (last is None or last.get("signature") or last.get("data") or b.get("data")
        or last.get("type") != b.get("type")):
      out.append(dict(b))
      continue
    last["thinking"] = (last.get("thinking") or "") + (b.get("thinking") or "")
    if b.get("signature"):
      last["signature"] = b["signature"]
  return out


def merged(old: Any, new: Any, key: str = "") -> Any:
  """Merges one delta's provider field into the accumulated value.

  Dicts merge key by key, lists concatenate, scalars are replaced (a signature
  arrives whole); ``thinking_blocks`` lists are joined block by block.
  """
  if key == "thinking_blocks" and isinstance(new, list):
    return _join_thinking(old if isinstance(old, list) else [], new)
  if isinstance(old, dict) and isinstance(new, dict):
    return {**old, **{k: merged(old.get(k), v, k) for k, v in new.items()}}
  if isinstance(old, list) and isinstance(new, list):
    return old + new
  return new


def _signed(block: Any) -> bool:
  return isinstance(block, dict) and bool(block.get("signature") or block.get("data"))


def _drop_unsigned_thinking(message: dict) -> dict:
  """Claude refuses a thinking block that comes back without its signature."""
  if isinstance(message.get("thinking_blocks"), list):
    message["thinking_blocks"] = [b for b in message["thinking_blocks"] if _signed(b)]
    if not message["thinking_blocks"]:
      del message["thinking_blocks"]
  fields = message.get("provider_specific_fields")
  if isinstance(fields, dict) and isinstance(fields.get("thinking_blocks"), list):
    kept = [b for b in fields["thinking_blocks"] if _signed(b)]
    fields = {k: v for k, v in fields.items() if k != "thinking_blocks"}
    if kept:
      fields["thinking_blocks"] = kept
    if fields:
      message["provider_specific_fields"] = fields
    else:
      del message["provider_specific_fields"]
  return message


def canonical_arguments(raw: Any) -> tuple[str, str | None]:
  """(canonical JSON object text, error or None) for a tool call's arguments.

  Endpoints reject a conversation whose stored tool-call arguments are not
  valid JSON, so anything else becomes "{}" and the model is told.
  """
  def reject(constant):
    raise ValueError(f"{constant} is not valid JSON")

  try:
    if isinstance(raw, dict):
      args = raw
    else:
      args = json.loads(raw or "{}", parse_constant=reject)
    if not isinstance(args, dict):
      raise ValueError("the arguments must be a JSON object")
    text = json.dumps(args, ensure_ascii=False).encode("utf-8", "replace").decode("utf-8")
    return text, None
  except (ValueError, TypeError, RecursionError) as exc:
    return "{}", (
        f"error: the arguments of this call were not a valid JSON object ({str(exc)[:160]}); "
        "nothing was run. Send the call again with valid JSON arguments.")


class _Assembler:
  """Accumulates one reply, streamed or whole, the way the kit's reference does."""

  def __init__(self):
    self.text = ""
    self.reasoning = ""
    self.calls: dict = {}
    self.usage: Any = None
    self.finish: str | None = None
    self.extra: dict = {}
    self._by_index: dict = {}
    self._by_id: dict = {}
    self._last: int | None = None

  # ---- streaming ----
  def add_chunk(self, chunk: Any) -> None:
    usage = getattr(chunk, "usage", None)
    if usage is not None:
      self.usage = usage
    choices = getattr(chunk, "choices", None) or []
    if not choices:
      return
    choice = choices[0]
    self.finish = getattr(choice, "finish_reason", None) or self.finish
    delta = getattr(choice, "delta", None)
    if delta is None:
      return
    content = getattr(delta, "content", None)
    if isinstance(content, str):
      self.text += content
    reasoning = _get(delta, "reasoning_content") or _get(delta, "reasoning")
    if isinstance(reasoning, str):
      self.reasoning += reasoning
    self.extra = merged(self.extra, extra_fields(delta, DELTA_FIELDS))
    for part in getattr(delta, "tool_calls", None) or []:
      self.add_call(part)

  def add_call(self, part: Any) -> None:
    """Adds one tool-call fragment: grouped by index, then by id.

    An endpoint may omit the index (Gemini), reuse it for a second call, or
    omit the id on later fragments; a fragment with neither continues the
    latest call unless it clearly starts another one.
    """
    index = _get(part, "index")
    call_id = _get(part, "id") or ""
    function = _get(part, "function")
    name = (_get(function, "name") or "") if function is not None else ""
    key = self._by_index.get(index) if index is not None else None
    if not call_id and name:
      # a trailing fragment that only repeats the name of a call whose
      # arguments are already complete adds nothing and starts no new call
      current = key if key is not None else (self._last if index is None else None)
      fragment_args = _get(function, "arguments")
      if (current is not None and fragment_args in (None, "") and self.calls[current]["name"] == name
          and self._another_call(self.calls[current], name)
          and not extra_fields(part, CALL_FIELDS) and not extra_fields(function, FUNCTION_FIELDS)):
        return
    if key is not None and call_id and self.calls[key]["id"] not in ("", call_id):
      key = None
    if key is not None and not call_id and name and self._another_call(self.calls[key], name):
      key = None
    if key is None and call_id:
      key = self._by_id.get(call_id)
    if (key is None and index is None and not call_id and self._last is not None
        and not (name and self._another_call(self.calls[self._last], name))):
      key = self._last
    if key is None:
      key = len(self.calls)
      self.calls[key] = {"id": "", "name": "", "arguments": "", "extra": {}, "function_extra": {}}
    if index is not None:
      self._by_index[index] = key
    if call_id:
      self._by_id[call_id] = key
    call = self.calls[key]
    call["id"] = call["id"] or call_id
    call["name"] = call["name"] or name
    arguments = _get(function, "arguments") if function is not None else None
    if isinstance(arguments, str):
      call["arguments"] += arguments
    elif isinstance(arguments, dict):  # some servers send the object itself
      call["arguments"] += json.dumps(arguments)
    call["extra"] = merged(call["extra"], extra_fields(part, CALL_FIELDS))
    if function is not None:
      call["function_extra"] = merged(call["function_extra"], extra_fields(function, FUNCTION_FIELDS))
    self._last = key

  @staticmethod
  def _another_call(call: dict, name: str) -> bool:
    if not call["name"]:
      return False
    if name != call["name"]:
      return True
    try:
      return isinstance(json.loads(call["arguments"]), dict)
    except ValueError:
      return False

  # ---- non-streaming ----
  def add_completion(self, completion: Any) -> None:
    self.usage = getattr(completion, "usage", None)
    choices = getattr(completion, "choices", None) or []
    if not choices:
      return
    choice = choices[0]
    self.finish = getattr(choice, "finish_reason", None)
    message = getattr(choice, "message", None)
    if message is None:
      return
    content = getattr(message, "content", None)
    if isinstance(content, str):
      self.text = content
    reasoning = _get(message, "reasoning_content") or _get(message, "reasoning")
    if isinstance(reasoning, str):
      self.reasoning = reasoning
    self.extra = merged(self.extra, extra_fields(message, DELTA_FIELDS))
    for part in getattr(message, "tool_calls", None) or []:
      self.add_call(part)


def _clean_name(name: str) -> str:
  """A tool name safe to store: no leaked chat-template tokens, legal characters."""
  name = (name or "").split("<|")[0].strip()
  name = re.sub(r"[^A-Za-z0-9_.-]", "_", name)[:64]
  return name or "unknown_tool"


# ---------------------------------------------------------------------------
# cache breakpoints
# ---------------------------------------------------------------------------
def _mark(message: dict) -> dict:
  """A copy of `message` carrying a cache breakpoint."""
  content = message.get("content")
  if isinstance(content, str) and content:
    return {**message, "content": [{"type": "text", "text": content, "cache_control": dict(CACHE)}]}
  if isinstance(content, list):
    # the breakpoint goes on the last text part (the form every endpoint reads)
    for i in range(len(content) - 1, -1, -1):
      part = content[i]
      if isinstance(part, dict) and part.get("type") == "text" and part.get("text"):
        parts = list(content)
        parts[i] = {**part, "cache_control": dict(CACHE)}
        return {**message, "content": parts}
  return {**message, "cache_control": dict(CACHE)}


def cache_points(messages: list) -> list:
  """Indices that get a breakpoint: system prompt, newest message, stable anchors.

  The anchors sit on older messages at positions that move only every
  ``ANCHOR_STEP`` messages. A turn with many parallel tool calls can push the
  previous newest-message breakpoint out of the provider's look-back range; an
  anchor that was already written on earlier calls still gives a cache hit up
  to that point. At most 4 breakpoints in all.
  """
  n = len(messages)
  if n == 0:
    return []
  points = {0, n - 1}
  if n >= ANCHOR_MIN_MESSAGES:
    newest = ((n - 3) // ANCHOR_STEP) * ANCHOR_STEP
    for base in (newest, newest - ANCHOR_STEP):
      if base < 2:
        continue
      # prefer a message with text content near the base (always the same one)
      for i in range(base, max(1, base - 3), -1):
        content = messages[i].get("content") if isinstance(messages[i], dict) else None
        if isinstance(content, str) and content:
          points.add(i)
          break
  return sorted(points)[:1] + sorted(points)[1:][-3:]


MCP_ROUTER_TOOLS = ("search_tools", "describe_tool", "call_tool")


def _router_tools() -> tuple:
  try:
    from harness.tools import mcp as mcp_mod  # pylint: disable=import-outside-toplevel
    return tuple(mcp_mod.ROUTER_TOOLS)
  except Exception:  # pylint: disable=broad-exception-caught
    return MCP_ROUTER_TOOLS


def mcp_prefixes(servers: Any) -> tuple:
  """The ``<server>__`` name prefixes of a task's MCP servers (as the router qualifies names)."""
  out = []
  for server in servers or []:
    name = server.get("name") if isinstance(server, dict) else getattr(server, "name", None)
    if isinstance(name, str) and name:
      out.append(re.sub(r"[^A-Za-z0-9_-]", "_", f"{name}__"))
  return tuple(dict.fromkeys(out))


def is_direct_mcp_tool(tool: Any, prefixes: tuple = ()) -> bool:
  """True for one application (MCP) tool offered as a function of its own.

  A ToolSpec is recognised by its access class. A bare schema dict (what the
  agent loop passes) is recognised by its function name: not one of the router
  tools, and carrying the ``<server>__`` prefix of one of the task's servers.
  """
  if isinstance(tool, dict):
    function = tool.get("function")
    name = (function.get("name") if isinstance(function, dict) else None) or tool.get("name") or ""
    if not isinstance(name, str) or not name or name in _router_tools():
      return False
    return any(name.startswith(prefix) for prefix in prefixes)
  if getattr(tool, "access", None) not in ("mcp_read", "mcp_call"):
    return False
  return getattr(tool, "name", "") not in _router_tools()


def marked(messages: list) -> list:
  """A copy of `messages` with Claude cache breakpoints; the input is not touched."""
  out = list(messages)
  for i in cache_points(out):
    if isinstance(out[i], dict):
      out[i] = _mark(out[i])
  return out


# ---------------------------------------------------------------------------
# internal failure signals
# ---------------------------------------------------------------------------
class _Transient(Exception):
  """A failed attempt that is worth retrying unchanged."""

  def __init__(self, message: str, kind: str = "transient", status: int | None = None,
               retry_after: float | None = None):
    super().__init__(message)
    self.kind, self.status, self.retry_after = kind, status, retry_after


class _BadRequest(Exception):
  """A 400-class refusal: the request must change before it is sent again."""


class _Fatal(Exception):
  """A status that retrying cannot fix (401, 403, 404...)."""

  def __init__(self, message: str, status: int | None = None):
    super().__init__(message)
    self.status = status


_TRANSPORT_MODULES = ("httpx", "httpcore", "anyio", "h11", "h2", "ssl", "socket")


def _is_transport_error(exc: BaseException) -> bool:
  if isinstance(exc, (OSError, EOFError, ConnectionError)):
    return True
  base = (type(exc).__module__ or "").split(".")[0]
  return base in _TRANSPORT_MODULES or base.rstrip("0123456789") in _TRANSPORT_MODULES


def _error_text(exc: BaseException) -> str:
  """The endpoint's wording of an error (the SDK's message quotes the body)."""
  return str(getattr(exc, "message", None) or exc or type(exc).__name__)


def _label(value: Any) -> str:
  """An identifier-like value (error type or code) made safe for a log line."""
  return re.sub(r"[^A-Za-z0-9_.-]", "_", str(value))[:40] if value not in (None, "") else "-"


def _error_tag(exc: BaseException) -> str:
  """Status, error type and code of a failure, and a digest of its text.

  This is all a log line carries about an endpoint error: the text itself may
  quote the request, and logs are published.
  """
  status = getattr(exc, "status_code", None) or getattr(exc, "status", None)
  kind = getattr(exc, "type", None) or getattr(exc, "kind", None) or type(exc).__name__
  return (f"status {_label(status)}, type {_label(kind)}, code {_label(getattr(exc, 'code', None))},"
          f" digest {digest(_error_text(exc))}")


def _retry_after(exc: BaseException) -> float | None:
  response = getattr(exc, "response", None)
  headers = getattr(response, "headers", None)
  try:
    value = headers.get("retry-after") if headers is not None else None
    return float(value) if value is not None else None
  except (TypeError, ValueError, AttributeError):
    return None


# ---------------------------------------------------------------------------
# the client
# ---------------------------------------------------------------------------
class ModelClient:
  """The model for one task: request shaping, retries, usage and caps."""

  IDLE_SEC = 1500.0  # no chunk for 25 minutes: the connection is dead (the proxy cuts at 30)
  RESERVE_CALLS = 6  # wrap-up calls (tool_choice "none") allowed past a cap
  UNTIMED_GIVE_UP_SEC = 2 * 3600.0  # only when the caller set no timeout
  MAX_UNEXPECTED = 3  # consecutive attempts failing with a non-transport exception
  MAX_FATAL = 2  # retries of a 401/403/404 before giving up
  MIN_LEARNED_WINDOW = 16_000  # floor for a window inferred from an overflow error
  MIN_LAST_TRY_SEC = 10.0  # with less than this left, a failed call is not retried
  UNSTATED_WINDOW_SHARE = 0.5  # an unstated overflow lowers the window only from this share of it up
  ADOPT_UNNAMED_AFTER = 2  # times an unnamed ladder change must help before it is kept

  def __init__(self, session: Any, cfg: Any, state: Any, client: Any = None, model_name: str | None = None):
    self.session, self.cfg, self.state = session, cfg, state
    self.name = model_name or os.environ.get("MODEL_NAME", "") or ""
    self.family = family_of(self.name)
    self.limits = limits_for(self.name)
    self.supports_vision = bool(self.limits.vision and getattr(cfg, "vision", True))
    self.context_window = self.limits.context_window
    try:
      override = int(float(os.environ.get("PLE_CONTEXT_WINDOW") or 0))
    except ValueError:
      override = 0
    if override > 0:
      self.context_window = override
    # MAX_OUTPUT_TOKENS (or PLE_MAX_OUTPUT_TOKENS) set by the operator wins
    # over the family table; otherwise the smaller of the knob and the table.
    explicit = os.environ.get("MAX_OUTPUT_TOKENS") or os.environ.get("PLE_MAX_OUTPUT_TOKENS")
    knob = int(getattr(cfg, "max_output_tokens", 32000) or 32000)
    self.max_output = max(MIN_OUTPUT, knob if explicit else min(knob, self.limits.max_output))
    # Claude on the Google Cloud route is reported to refuse a change of
    # effort inside one conversation: callers keep one level per conversation.
    self.pin_effort = self.family == "claude"
    self.last_prompt_tokens = 0
    self.partial_text = ""
    self.calls = 0  # successful model calls of this task
    self.total_tokens = 0  # input + output tokens as reported
    self.idle_sec = self.IDLE_SEC
    self._client = client
    # the request shape; the repair ladder changes it and it then stays changed
    self._send_effort = True
    self._send_direct_mcp = True  # False once a 400 was repaired by leaving the per-tool MCP functions out
    self._send_cache = bool(self.limits.cache_marks and getattr(cfg, "cache", True))
    self._token_param = "max_completion_tokens"
    self._stream = bool(getattr(cfg, "stream", True))
    self.repairs: list = []  # ladder rungs adopted so far
    self._reserve_used = 0
    self._protocol_failure_logged = False
    self._no_finish_streak = 0
    self._seq = 0
    # ladder rungs that repaired a 400 the error did not name: name -> times.
    # Such a change is kept for the task only once it has helped twice.
    self._unnamed_fixes: dict = {}
    self._unstated_overflows = 0
    try:
      self._mcp_prefixes = mcp_prefixes(getattr(session, "mcp_servers", None))
    except Exception:  # pylint: disable=broad-exception-caught
      self._mcp_prefixes = ()

  # ---- budget ----
  def turns_left(self) -> int:
    return max(0, int(self.cfg.max_turns) - self.calls)

  def budget_ok(self) -> bool:
    if self.calls >= int(self.cfg.max_turns):
      return False
    cap = int(getattr(self.cfg, "max_total_tokens", 0) or 0)
    return not (cap > 0 and self.total_tokens >= cap)

  # ---- helpers for callers ----
  def effort_for(self, role: str, effort: str | None = None) -> str | None:
    """The reasoning_effort that a call of `role` sends (None: none is sent)."""
    requested = effort or self.cfg.effort_for(role)
    return map_effort(requested, self.limits.efforts)

  def image_message(self, images: list, note: str = "") -> dict:
    """An OpenAI-format user message showing `images` ({"mime", "data_b64"})."""
    parts: list = [{"type": "text", "text": note or "Images:"}]
    for image in images or []:
      if not isinstance(image, dict) or not image.get("data_b64"):
        continue
      mime = image.get("mime") or "image/png"
      parts.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{image['data_b64']}"}})
    return {"role": "user", "content": parts}

  @property
  def client(self) -> Any:
    if self._client is None:
      self._client = openai.AsyncOpenAI(
          base_url=os.environ.get("OPENAI_BASE_URL") or os.environ.get("MODEL_BASE_URL"),
          api_key=os.environ.get("OPENAI_API_KEY") or os.environ.get("MODEL_API_KEY") or "none",
          max_retries=0,  # retries are owned here
          timeout=openai.Timeout(self.IDLE_SEC + 300.0, connect=30.0),
      )
    return self._client

  # ---- request building ----
  def _output_limit(self, messages: list) -> int:
    """Output tokens to ask for: the ceiling, or what the window leaves."""
    room = self.context_window - int(context_mod.estimate_tokens(messages) * 1.15) - CONTEXT_MARGIN
    return max(MIN_OUTPUT, min(self.max_output, room))

  def _request(self, messages: list, tools: list | None, tool_choice: str, effort: str | None) -> dict:
    offered = [t for t in (tools or [])
               if self._send_direct_mcp or not is_direct_mcp_tool(t, self._mcp_prefixes)]
    schemas = [t.schema() if hasattr(t, "schema") else t for t in offered]
    kwargs: dict = {
        "model": self.name,
        "messages": marked(messages) if self._send_cache else list(messages),
    }
    if schemas:
      kwargs["tools"] = schemas
      kwargs["tool_choice"] = "none" if tool_choice == "none" else "auto"
    if self._stream:
      kwargs["stream"] = True
      kwargs["stream_options"] = {"include_usage": True}
    if effort and self._send_effort:
      kwargs["reasoning_effort"] = effort
    kwargs[self._token_param] = self._output_limit(messages)
    return kwargs

  # ---- one attempt ----
  async def _attempt(self, kwargs: dict, acc: _Assembler | None = None) -> _Assembler:
    acc = _Assembler() if acc is None else acc
    create = self.client.chat.completions.create
    if not kwargs.get("stream"):
      try:
        async with asyncio.timeout(self.idle_sec):
          completion = await create(**kwargs)
      except TimeoutError:
        raise _Transient(f"no answer for {self.idle_sec:.0f} s", kind="idle") from None
      acc.add_completion(completion)
      self.partial_text = visible(acc.text)
      if acc.finish is None and not (acc.text or acc.calls):
        raise _Transient("the answer carried no choice", kind="no_finish")
      acc.finish = acc.finish or "stop"
      return acc
    stream = None
    loop = asyncio.get_running_loop()
    try:
      async with asyncio.timeout(self.idle_sec) as guard:
        stream = await create(**kwargs)
        guard.reschedule(loop.time() + self.idle_sec)
        async for chunk in stream:
          guard.reschedule(loop.time() + self.idle_sec)
          acc.add_chunk(chunk)
          if acc.text:
            self.partial_text = visible(acc.text)
    except TimeoutError:
      raise _Transient(f"the stream sent nothing for {self.idle_sec:.0f} s", kind="idle") from None
    finally:
      close = getattr(stream, "close", None)
      if close is not None:
        try:
          await close()
        except Exception:  # pylint: disable=broad-exception-caught
          pass
    if acc.finish is None:
      raise _Transient("the stream ended without a finish reason", kind="no_finish")
    return acc

  def _classify(self, exc: BaseException) -> Exception:
    """Maps any failure of an attempt to _Transient, _BadRequest or _Fatal."""
    if isinstance(exc, (_Transient, _BadRequest, _Fatal)):
      return exc
    text = _error_text(exc)
    if isinstance(exc, openai.APIStatusError):
      status = exc.status_code
      if status in (400, 413, 422):
        return _BadRequest(text if status != 413 else f"request too large: prompt is too long. {text}")
      if status in (408, 409, 429) or status >= 500:
        return _Transient(text, kind=f"http_{status}", status=status, retry_after=_retry_after(exc))
      return _Fatal(text, status=status)
    if isinstance(exc, openai.APIConnectionError):  # includes APITimeoutError
      return _Transient(text or type(exc).__name__, kind="connection")
    if isinstance(exc, openai.APIError):
      # an error object sent inside the stream
      named = {str(getattr(exc, "type", None)), str(getattr(exc, "code", None))} & BAD_REQUEST
      if named or (CONTEXT_FULL.search(text) and not RATE_WORDING.search(text)):
        return _BadRequest(text)
      return _Transient(text, kind="stream_error")
    if isinstance(exc, openai.OpenAIError):
      return _Transient(text, kind="sdk_error")
    if _is_transport_error(exc):
      return _Transient(f"{type(exc).__name__}: {text}", kind="connection")
    return _Transient(f"{type(exc).__name__}: {text}", kind="unexpected")

  # ---- the repair ladder ----
  def _ladder(self, error: str, kwargs: dict, tools: list | None = None) -> list:
    """Rungs applicable to this request, those the error names first.

    Each rung is (name, apply, revert, named): `named` says the error's own
    wording points at that part of the request.
    """
    rungs = []
    if "reasoning_effort" in kwargs:
      rungs.append(("drop_effort", r"reasoning[._ ]?effort|thinking",
                    lambda: setattr(self, "_send_effort", False), lambda: setattr(self, "_send_effort", True)))
    if self._send_cache:
      rungs.append(("drop_cache_marks", r"cache.?control|ephemeral",
                    lambda: setattr(self, "_send_cache", False), lambda: setattr(self, "_send_cache", True)))
    old_param = self._token_param
    new_param = "max_tokens" if old_param == "max_completion_tokens" else "max_completion_tokens"
    unsupported = bool(UNSUPPORTED.search(error))
    rungs.append(("swap_token_param", r"max_completion_tokens|max_tokens" if unsupported else r"$^",
                  lambda: setattr(self, "_token_param", new_param), lambda: setattr(self, "_token_param", old_param)))
    old_out = self.max_output
    if old_out > MIN_OUTPUT:
      sent = int(kwargs.get(old_param) or old_out)
      new_out = self._stated_output_limit(error, sent) or max(MIN_OUTPUT, min(old_out, sent) // 2)
      rungs.append(("halve_output", r"$^" if unsupported else r"max_?(completion_)?tokens|maxOutputTokens|output tokens",
                    lambda: setattr(self, "max_output", new_out), lambda: setattr(self, "max_output", old_out)))
    if self._stream:
      rungs.append(("no_stream", r"\bstream",
                    lambda: setattr(self, "_stream", False), lambda: setattr(self, "_stream", True)))
    if self._send_direct_mcp and any(is_direct_mcp_tool(t, self._mcp_prefixes) for t in (tools or [])):
      # schemas written by an application's server are the ones a provider may
      # refuse; without them every such tool is still reachable through call_tool
      rungs.append(("drop_direct_mcp_tools", r"\btools?\b|function|schema|parameters|properties|\$ref|\$defs",
                    lambda: setattr(self, "_send_direct_mcp", False),
                    lambda: setattr(self, "_send_direct_mcp", True)))
    named = [r for r in rungs if re.search(r[1], error, re.I)]
    rest = [r for r in rungs if r not in named]
    # among the rungs the error does not name, one that already helped comes first
    rest.sort(key=lambda r: -self._unnamed_fixes.get(r[0], 0))
    ordered = [(r[0], r[2], r[3], r in named) for r in named + rest]
    if len(ordered) > 1:
      # last resort: every change at once (two things can be wrong together)
      def apply_all(steps=tuple(ordered)):
        for step in steps:
          step[1]()

      def revert_all(steps=tuple(ordered)):
        for step in steps:
          step[2]()

      ordered.append(("all_changes", apply_all, revert_all, False))
    return ordered

  @staticmethod
  def _stated_output_limit(error: str, sent: int) -> int | None:
    """An output-token maximum the error states, when it is lower than `sent`."""
    limit = re.search(r"(\d+)\s*\(exclusive\)", error)
    stated = re.search(
        r"at most (\d+)|(\d+), which is the maximum|maximum (?:allowed )?(?:number of )?(?:output|completion)"
        r" tokens (?:is |of )?(\d+)", error, re.I)
    if limit:
      new = int(limit.group(1)) - 1
    elif stated:
      new = int(next(g for g in stated.groups() if g))
    else:
      return None
    return new if MIN_OUTPUT <= new < sent else None

  def _learn_context(self, error: str, messages: list) -> None:
    """Takes the window and prompt size an overflow error states.

    When the error names no window, the prompt size it states becomes the
    window (never under ``MIN_LEARNED_WINDOW``), so the compaction trigger
    moves below it and the same overflow is not met again. An error that states
    neither lowers the window when the estimate is already near it or when it
    is the second such error of the task, and one about the request's size in
    bytes or its number of images never does: the caller's forced compaction
    (which drops old images) handles those.
    """
    window, prompt = WINDOW_RE.search(error), PROMPT_RE.search(error)
    if prompt:
      self.last_prompt_tokens = int(next(g for g in prompt.groups() if g))
    if window:
      size = int(next(g for g in window.groups() if g))
    elif PAYLOAD_WORDING.search(error):
      return  # too many bytes or images: says nothing about the window in tokens
    elif prompt:
      size = max(self.last_prompt_tokens, self.MIN_LEARNED_WINDOW)  # the endpoint's own count did not fit
    else:
      # No number at all. The character estimate leaves out tool definitions
      # and counts an image as a flat amount, so a small estimate proves
      # little: it is believed at once only when it is near the window
      # already, and otherwise from the second such error of the task on.
      size = max(context_mod.estimate_tokens(messages), self.MIN_LEARNED_WINDOW)
      self._unstated_overflows += 1
      if size < self.UNSTATED_WINDOW_SHARE * self.context_window and self._unstated_overflows < 2:
        return
    if 4096 <= size < self.context_window:
      self._event("model_window", old=self.context_window, new=size, stated=bool(window))
      self.context_window = size

  def _protocol_failure(self, recovered: bool, note: str) -> None:
    if self._protocol_failure_logged:
      return
    self._protocol_failure_logged = True
    try:
      self.state.failure("protocol", "protocol_error", detected_by="model_api", recovered=recovered, note=note)
    except Exception:  # pylint: disable=broad-exception-caught
      pass

  async def _log(self, text: str) -> None:
    try:
      await self.session.log(text[:600])
    except taskbridge.Cancelled:
      raise
    except Exception:  # pylint: disable=broad-exception-caught
      pass

  def _event(self, name: str, **fields: Any) -> None:
    try:
      self.state.event(name, **fields)
    except Exception:  # pylint: disable=broad-exception-caught
      pass

  # ---- the public call ----
  async def complete(self, messages: list, tools: list | None = None, *, role: str,
                     tool_choice: str = "auto", timeout: float | None = None,
                     effort: str | None = None) -> Reply:
    """One model call with retries; see the module docstring.

    Raises:
      BudgetExhausted: a cap is reached (wrap-up calls get a small reserve).
      ContextOverflow: the endpoint says the conversation does not fit.
      ModelGiveUp: the request is refused for good.
      asyncio.TimeoutError (CallTimeout): `timeout` seconds have passed; the
        text streamed so far is in ``.partial_text`` of the exception and of
        this client.
    """
    reserve_call = False
    if not self.budget_ok():
      if tool_choice != "none" or self._reserve_used >= self.RESERVE_CALLS:
        raise BudgetExhausted(
            f"model budget used up: {self.calls} calls of {self.cfg.max_turns}, {self.total_tokens} tokens")
      reserve_call = True
    self.partial_text = ""
    started = time.monotonic()
    deadline = None if timeout is None else started + max(0.0, float(timeout))
    sent_effort = self.effort_for(role, effort)
    waits = tuple(float(w) for w in (getattr(self.cfg, "retry_waits", None) or (5, 15, 30, 60, 120)))
    retries = unexpected = fatal = attempts = 0
    ladder: list | None = None
    rung: tuple | None = None  # the ladder change being tried now

    def out_of_time() -> CallTimeout:
      return CallTimeout(f"model call exceeded its {timeout} s", self.partial_text)

    try:
      while True:
        remaining = None if deadline is None else deadline - time.monotonic()
        if remaining is not None and remaining <= 0:
          raise out_of_time()
        kwargs = self._request(messages, tools, tool_choice, sent_effort)
        attempts += 1
        attempt_started = time.monotonic()
        acc = _Assembler()
        tag = ""
        try:
          try:
            await asyncio.wait_for(self._attempt(kwargs, acc), remaining)
          except asyncio.TimeoutError:
            if deadline is not None and deadline - time.monotonic() <= 0.5:
              await self._bill_failed(acc, kwargs, role, attempts, time.monotonic() - attempt_started, "timeout")
              raise out_of_time() from None
            raise _Transient("timed out", kind="connection") from None
          except (asyncio.CancelledError, taskbridge.Cancelled, CallTimeout):
            raise
          except Exception as exc:  # pylint: disable=broad-exception-caught
            tag = _error_tag(exc)
            classified = self._classify(exc)
            if classified is exc:
              raise
            raise classified from exc
        except _BadRequest as exc:
          error = str(exc)
          tag = tag or _error_tag(exc)
          self._event("model_400", role=role, error=error[:300], rung=rung[0] if rung else None)
          if CONTEXT_FULL.search(error) and not RATE_WORDING.search(error):
            self._learn_context(error, messages)
            await self._log(f"model: context overflow ({tag})")
            raise ContextOverflow(error[:500]) from None
          if RATE_WORDING.search(error):
            # a limit on rate or quota worded as a bad request: wait, then retry unchanged
            failure: _Transient = _Transient(error, kind="rate_limit", status=400)
          else:
            if ladder is None:
              ladder = self._ladder(error, kwargs, tools)
              await self._log(f"model: 400 from the endpoint ({tag}); trying a changed request")
            if rung:
              rung[2]()  # that change did not help: undo it
              rung = None
            if not ladder:
              self._protocol_failure(False, "http 400 not repaired by any change of the request")
              raise ModelGiveUp(f"the endpoint refuses the request: {error[:500]}") from None
            rung = ladder.pop(0)
            rung[1]()
            continue
        except _Fatal as exc:
          fatal += 1
          if fatal > self.MAX_FATAL:
            self._protocol_failure(False, f"http {exc.status} from the model endpoint")
            raise ModelGiveUp(f"http {exc.status}: {str(exc)[:500]}") from None
          failure = _Transient(str(exc), kind=f"http_{exc.status}", status=exc.status)
        except _Transient as exc:
          failure = exc
          tag = tag or _error_tag(exc)
          if exc.kind == "unexpected":
            unexpected += 1
            if unexpected > self.MAX_UNEXPECTED:
              raise ModelGiveUp(f"the model call keeps failing: {str(exc)[:500]}") from None
          if exc.kind == "no_finish" and kwargs.get("stream"):
            self._no_finish_streak += 1
            if self._no_finish_streak >= 3:
              # this endpoint's streams never close properly: stop streaming
              self._stream = False
              self._event("model_no_stream", reason="no_finish_reason")
        else:
          if rung:
            helped = self._unnamed_fixes.get(rung[0], 0) + 1
            if rung[3] or helped >= self.ADOPT_UNNAMED_AFTER:
              self.repairs.append(rung[0])
              self._protocol_failure(True, f"http 400 repaired by {rung[0]}")
              self._event("model_repair", rung=rung[0], kept=True)
              await self._log(f"model: request repaired by {rung[0]}; kept for the rest of the task")
            else:
              # The error did not name this change, so the 400 may have been a
              # passing fault: the change served this call only. If the next
              # 400 is repaired by it again, it is kept.
              self._unnamed_fixes[rung[0]] = helped
              rung[2]()
              self._event("model_repair", rung=rung[0], kept=False)
              await self._log(f"model: request accepted after {rung[0]}; used for this call only")
            rung = None  # settled: nothing to undo from here on
          if kwargs.get("stream"):
            self._no_finish_streak = 0
          if reserve_call:
            self._reserve_used += 1
          return await self._finish(acc, kwargs, role, sent_effort if "reasoning_effort" in kwargs else None,
                                    attempts, time.monotonic() - attempt_started, time.monotonic() - started)
        # ---- a transient failure: wait, then try the same request again ----
        await self._bill_failed(acc, kwargs, role, attempts, time.monotonic() - attempt_started, failure.kind)
        wait = waits[min(retries, len(waits) - 1)] if waits else 5.0
        retries += 1
        if failure.retry_after:
          wait = max(wait, min(float(failure.retry_after), 300.0))
        wait *= 1.0 + 0.1 * random.random()
        self._event("model_retry", role=role, failure=failure.kind, status=failure.status, attempt=attempts,
                    wait=round(wait, 1), error=str(failure)[:200])
        if retries <= 5 or retries % 10 == 0:
          await self._log(
              f"model call failed ({failure.kind}: {tag or _error_tag(failure)}); attempt {attempts},"
              f" again in {wait:.0f} s")
        if deadline is not None:
          remaining = deadline - time.monotonic()
          if remaining <= wait:
            if remaining <= self.MIN_LAST_TRY_SEC:
              raise out_of_time()
            wait = remaining / 2  # a shorter wait that still leaves time for one more try
        elif time.monotonic() - started + wait > self.UNTIMED_GIVE_UP_SEC:
          raise ModelGiveUp(f"the model has not answered for {self.UNTIMED_GIVE_UP_SEC:.0f} s: {str(failure)[:300]}")
        await asyncio.sleep(wait)
    except BaseException:
      if rung:
        rung[2]()  # a change still on trial was never confirmed: undo it
      raise

  # ---- usage ----
  async def _report_usage(self, usage: dict, row: dict, counted_call: bool) -> None:
    """One protocol ``usage`` frame, the counters, the usage row and the USAGE line."""
    self.total_tokens += usage["input_tokens"] + usage["output_tokens"]
    counters = getattr(self.state, "counters", None)
    if isinstance(counters, dict):
      if counted_call:
        counters["model_calls"] = counters.get("model_calls", 0) + 1
      for key in ("input_tokens", "output_tokens", "cache_read_tokens"):
        counters[key] = counters.get(key, 0) + usage[key]
    try:
      await self.session.usage(self.name, usage["input_tokens"], usage["output_tokens"], usage["cache_read_tokens"])
    except taskbridge.Cancelled:
      raise
    except Exception:  # pylint: disable=broad-exception-caught
      pass
    try:
      self.state.usage_row(row)
    except Exception:  # pylint: disable=broad-exception-caught
      pass
    try:
      print("USAGE " + json.dumps(row, default=str), flush=True)
    except (OSError, ValueError):
      pass

  async def _bill_failed(self, acc: _Assembler, kwargs: dict, role: str, attempts: int, latency: float,
                         kind: str) -> None:
    """Reports the usage of an attempt that failed after the endpoint counted it.

    A stream that ends without a finish reason, or is cut by the deadline, may
    already have delivered its usage: those tokens were billed, so they get
    their own ``usage`` frame and count toward the token cap. An attempt that
    reported no usage is not estimated (most failures are not billed).
    """
    usage = read_usage(acc.usage)
    acc.usage = None  # at most one frame per attempt
    if usage is None:
      return
    row = {
        "role": role, "model": self.name, **usage, "latency_s": round(latency, 2), "attempts": attempts,
        "stream": bool(kwargs.get("stream")), "failed": _label(kind),
    }
    await self._report_usage(usage, row, counted_call=False)

  # ---- turning an assembled reply into a Reply, with usage ----
  async def _finish(self, acc: _Assembler, kwargs: dict, role: str, effort: str | None,
                    attempts: int, latency: float, wall: float) -> Reply:
    self._seq += 1
    arg_errors: dict = {}
    calls, seen = [], set()
    for n, call in acc.calls.items():
      call_id = call["id"] or f"call_{self._seq}_{n}"
      while call_id in seen:
        call_id = f"{call_id}_{n}"
      seen.add(call_id)
      arguments, error = canonical_arguments(call["arguments"])
      if error:
        arg_errors[call_id] = error
      calls.append({
          **call["extra"], "id": call_id, "type": "function",
          "function": {**call["function_extra"], "name": _clean_name(call["name"]), "arguments": arguments},
      })
    finish = str(acc.finish or "stop").lower()
    finish = {"max_tokens": "length", "end_turn": "stop", "tool_use": "tool_calls"}.get(finish, finish)
    empty = not (acc.text or calls)
    message: dict = {**acc.extra, "role": "assistant", "content": acc.text or None}
    if calls:
      message["tool_calls"] = calls
    if acc.reasoning:
      message["reasoning_content"] = acc.reasoning
    message = _drop_unsigned_thinking(message)
    if empty:
      # an assistant turn with null content and no calls is refused everywhere
      message = {"role": "assistant", "content": "(empty reply)"}

    usage = read_usage(acc.usage)
    estimated = usage is None
    if usage is None:
      sent_chars = sum(context_mod.message_chars(m) for m in kwargs.get("messages") or [] if isinstance(m, dict))
      sent_chars += len(json.dumps(kwargs.get("tools") or [], default=str))
      got_chars = len(acc.text) + len(acc.reasoning) + sum(len(c["function"]["arguments"]) for c in calls)
      usage = {"input_tokens": sent_chars // 4, "output_tokens": got_chars // 4, "cache_read_tokens": 0}
    self.last_prompt_tokens = usage["input_tokens"]
    self.calls += 1
    row = {
        "role": role, "model": self.name, **usage, "latency_s": round(latency, 2), "wall_s": round(wall, 2),
        "effort": effort, "finish_reason": finish, "attempts": attempts, "stream": bool(kwargs.get("stream")),
        "tool_calls": len(calls),
    }
    if estimated:
      row["estimated"] = True
    await self._report_usage(usage, row, counted_call=True)
    if estimated:
      usage = {**usage, "estimated": True}
    return Reply(
        message=message, text=visible(acc.text), tool_calls=calls, finish_reason=finish,
        cut=finish == "length", usage=usage, arg_errors=arg_errors, empty=empty)
