# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""A scripted OpenAI-compatible model server for tests (standard library only).

Quick start (tests put the ``tests`` folder on ``sys.path``, as for ``fakes``)::

    from fake_model import FakeModel, make_client, say, call, calls

    async with FakeModel([call("bash", command="ls"), say("done")]) as fake:
      client = make_client(fake)                # openai.AsyncOpenAI pointed at the fake
      model = ModelClient(session, cfg, state, client=client, model_name="claude-opus-5-5")
      ...
      assert fake.requests[0]["tool_choice"] == "auto"

API
---
``FakeModel(policy, port=0)``: async context manager serving, on 127.0.0.1,
``POST /v1/chat/completions`` (streaming SSE when the request says
``"stream": true``, plain JSON otherwise) and ``GET /v1/models``.

``policy`` is either

* a callable ``policy(request_json, call_index) -> reply`` (sync or async;
  ``call_index`` counts chat requests from 0), or
* a list of replies used in order; once it is exhausted every further request
  gets ``say("(script exhausted)")``.

A reply is an assistant-message dict
``{"content": str | None, "tool_calls": [{"name": ..., "arguments": {...}}]}``
with optional keys:

* ``finish_reason``: default "tool_calls" when there are calls, else "stop";
* ``usage``: a usage dict sent as is; ``None`` sends no usage at all; when the
  key is absent a usage is computed from the sizes (cached_tokens 0; an image
  part counts as a flat ``IMAGE_TOKENS``, never by its base64 length);
* ``reasoning``: text streamed as ``reasoning_content``;
* ``extra``: message-level provider fields (e.g. ``{"thinking_blocks": [...]}``);
  a ``thinking_blocks`` list is streamed in fragments (text, then signature);
* per tool call: ``id`` (default ``call_<request>_<n>``; "" sends none),
  ``extra`` (call-level provider fields such as Gemini's ``extra_content``),
  ``function_extra``, and ``arguments`` as a dict or as a raw string (to send
  malformed JSON);
* ``no_index``: True streams each tool call whole and without ``index``
  (the Gemini style).

Helpers that build replies:

* ``say(text, **keys) -> dict``
* ``call(name, **arguments) -> dict``             one tool call
* ``calls(items, content=None, **keys) -> dict``  several; each item is a
  ``call(...)`` reply, a ``(name, arguments)`` pair or a ``{"name", "arguments"}`` dict

Fault injection (return one of these from the policy instead of a reply):

* ``http_error(status, body=None, headers=None)``  an HTTP error answer
* ``context_overflow()``                           400 with a "prompt is too long" body
* ``drop_mid_stream(reply=None, after_chunks=2)``  the connection dies mid-answer
* ``no_finish_reason(reply=None)``                 the stream ends without a finish reason
  (a usage chunk is still sent when the reply carries an explicit ``usage``)
* ``stream_error(message, type=None, code=None, after_chunks=1)``  an error event inside the stream
* ``slow(seconds, reply=None, mid_stream=False)``  waits before answering, or
  (``mid_stream=True``) after sending the first half of the text

Recorded for assertions: ``fake.requests`` (JSON body of every chat request, in
order), ``fake.headers`` (their headers, lower-case names), ``fake.paths``
(every path requested), ``fake.errors`` (exceptions raised by the policy).
``fake.base_url`` is ``http://127.0.0.1:<port>/v1``.

``make_client(fake_or_url, **options)`` returns an ``openai.AsyncOpenAI`` for it
(no SDK retries, no proxy from the environment).

``ThreadedFakeModel(policy, port=0)`` is the same server on its own thread and
event loop, as a plain ``with`` context manager, for tests that start the
harness in another process or block the test's own loop.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import threading
from typing import Any, Callable

FAULT = "_fault"
IMAGE_TOKENS = 1500  # what the default usage counts for one image part


# ---------------------------------------------------------------------------
# reply builders
# ---------------------------------------------------------------------------
def say(text: str | None, **keys: Any) -> dict:
  """A plain text answer."""
  return {"content": text, "tool_calls": [], **keys}


def call(name: str, **arguments: Any) -> dict:
  """A reply that makes one tool call with `arguments`."""
  return {"content": None, "tool_calls": [{"name": name, "arguments": arguments}]}


def calls(items: list, content: str | None = None, **keys: Any) -> dict:
  """A reply that makes several tool calls in one turn."""
  out = []
  for item in items:
    if isinstance(item, dict) and "tool_calls" in item:
      out.extend(item["tool_calls"])
    elif isinstance(item, dict):
      out.append(dict(item))
    else:
      name, arguments = item
      out.append({"name": name, "arguments": arguments})
  return {"content": content, "tool_calls": out, **keys}


# ---------------------------------------------------------------------------
# fault specs
# ---------------------------------------------------------------------------
def http_error(status: int, body: Any = None, headers: dict | None = None) -> dict:
  """An HTTP error answer; `body` is a dict (sent as JSON), a string, or None."""
  return {FAULT: "http_error", "status": int(status), "body": body, "headers": headers or {}}


def context_overflow() -> dict:
  """A 400 worded the way Claude's endpoint words a full context."""
  return http_error(400, {"error": {
      "message": "litellm.BadRequestError: AnthropicException - prompt is too long: 215032 tokens > 200000 maximum",
      "type": "invalid_request_error", "param": None, "code": "400"}})


def drop_mid_stream(reply: dict | None = None, after_chunks: int = 2) -> dict:
  """The connection is cut after `after_chunks` stream chunks (or mid-body when not streaming)."""
  return {FAULT: "drop", "reply": reply, "after_chunks": after_chunks}


def no_finish_reason(reply: dict | None = None) -> dict:
  """The stream delivers the reply but never sends a finish reason."""
  return {FAULT: "no_finish", "reply": reply}


def stream_error(message: str, type: str | None = None, code: str | None = None,  # pylint: disable=redefined-builtin
                 after_chunks: int = 1) -> dict:
  """An error object sent inside the stream after `after_chunks` chunks."""
  return {FAULT: "stream_error", "message": message, "type": type, "code": code, "after_chunks": after_chunks}


def slow(seconds: float, reply: dict | None = None, mid_stream: bool = False) -> dict:
  """Waits `seconds` before answering, or in the middle of the stream."""
  return {FAULT: "slow", "seconds": float(seconds), "reply": reply, "mid_stream": mid_stream}


def _pieces(text: str, size: int) -> list:
  return [text[i:i + size] for i in range(0, len(text), size)] or []


# ---------------------------------------------------------------------------
# the server
# ---------------------------------------------------------------------------
class FakeModel:
  """Scripted chat-completions server; see the module docstring."""

  def __init__(self, policy: Callable | list | None = None, port: int = 0, chunk_chars: int = 12):
    self.policy = policy if policy is not None else []
    self.port = port
    self.chunk_chars = max(1, chunk_chars)
    self.requests: list = []
    self.headers: list = []
    self.paths: list = []
    self.errors: list = []
    self._server: asyncio.AbstractServer | None = None
    self._writers: set = set()

  @property
  def base_url(self) -> str:
    return f"http://127.0.0.1:{self.port}/v1"

  async def start(self) -> "FakeModel":
    self._server = await asyncio.start_server(self._handle, "127.0.0.1", self.port)
    self.port = self._server.sockets[0].getsockname()[1]
    return self

  async def stop(self) -> None:
    if self._server is not None:
      self._server.close()
      for writer in list(self._writers):
        try:
          writer.transport.abort()
        except Exception:  # pylint: disable=broad-exception-caught
          pass
      try:
        await asyncio.wait_for(self._server.wait_closed(), 2)
      except (asyncio.TimeoutError, Exception):  # pylint: disable=broad-exception-caught
        pass
      self._server = None

  async def __aenter__(self) -> "FakeModel":
    return await self.start()

  async def __aexit__(self, *exc: Any) -> None:
    await self.stop()

  # ---- policy ----
  async def _decide(self, request: dict, index: int) -> dict:
    try:
      if callable(self.policy):
        result = self.policy(request, index)
        if inspect.isawaitable(result):
          result = await result
      else:
        result = self.policy[index] if index < len(self.policy) else say("(script exhausted)")
    except Exception as exc:  # pylint: disable=broad-exception-caught
      self.errors.append(exc)
      return http_error(500, {"error": {"message": f"fake policy raised {type(exc).__name__}: {exc}",
                                        "type": "server_error"}})
    if isinstance(result, BaseException):
      return http_error(500, {"error": {"message": str(result), "type": "server_error"}})
    if isinstance(result, str):
      return say(result)
    return result

  # ---- http plumbing ----
  async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    self._writers.add(writer)
    try:
      line = await reader.readline()
      if not line:
        return
      try:
        method, path, _ = line.decode("latin1").split(" ", 2)
      except ValueError:
        return
      headers: dict = {}
      while True:
        line = await reader.readline()
        if line in (b"\r\n", b"\n", b""):
          break
        key, _, value = line.decode("latin1").partition(":")
        headers[key.strip().lower()] = value.strip()
      length = int(headers.get("content-length") or 0)
      body = await reader.readexactly(length) if length else b""
      path = path.split("?")[0]
      self.paths.append(path)
      if method == "GET" and path.rstrip("/").endswith("/models"):
        await self._json(writer, 200, {"object": "list", "data": [
            {"id": "fake-model", "object": "model", "owned_by": "tests"}]})
        return
      if method != "POST" or not path.rstrip("/").endswith("/chat/completions"):
        await self._json(writer, 404, {"error": {"message": f"no route {method} {path}", "type": "not_found"}})
        return
      try:
        request = json.loads(body.decode("utf-8") or "{}")
      except ValueError:
        await self._json(writer, 400, {"error": {"message": "the body is not JSON", "type": "invalid_request_error"}})
        return
      index = len(self.requests)
      self.requests.append(request)
      self.headers.append(headers)
      await self._answer(writer, request, index, await self._decide(request, index))
    except (ConnectionError, asyncio.IncompleteReadError):
      pass
    finally:
      self._writers.discard(writer)
      try:
        writer.close()
      except Exception:  # pylint: disable=broad-exception-caught
        pass

  async def _json(self, writer: asyncio.StreamWriter, status: int, payload: Any, headers: dict | None = None) -> None:
    if isinstance(payload, (dict, list)):
      data, kind = json.dumps(payload).encode(), "application/json"
    else:
      data, kind = str(payload or "").encode(), "text/plain"
    head = [f"HTTP/1.1 {status} {'OK' if status < 400 else 'Error'}", f"Content-Type: {kind}",
            f"Content-Length: {len(data)}", "Connection: close"]
    head += [f"{k}: {v}" for k, v in (headers or {}).items()]
    writer.write(("\r\n".join(head) + "\r\n\r\n").encode() + data)
    await writer.drain()

  @staticmethod
  async def _sse_head(writer: asyncio.StreamWriter) -> None:
    writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nCache-Control: no-cache\r\n"
                 b"Transfer-Encoding: chunked\r\nConnection: close\r\n\r\n")
    await writer.drain()

  @staticmethod
  async def _sse(writer: asyncio.StreamWriter, payload: Any) -> None:
    text = payload if isinstance(payload, str) else json.dumps(payload)
    data = f"data: {text}\n\n".encode()
    writer.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
    await writer.drain()

  @staticmethod
  async def _sse_end(writer: asyncio.StreamWriter) -> None:
    writer.write(b"0\r\n\r\n")
    await writer.drain()

  # ---- building the answer ----
  @staticmethod
  def _normalise(reply: Any, index: int) -> dict:
    reply = dict(reply or say("ok"))
    out_calls = []
    for n, tc in enumerate(reply.get("tool_calls") or []):
      arguments = tc.get("arguments", {})
      out_calls.append({
          "id": tc["id"] if "id" in tc else f"call_{index}_{n}",
          "name": tc.get("name", ""),
          "arguments": arguments if isinstance(arguments, str) else json.dumps(arguments),
          "extra": dict(tc.get("extra") or {}),
          "function_extra": dict(tc.get("function_extra") or {}),
      })
    reply["tool_calls"] = out_calls
    reply.setdefault("finish_reason", "tool_calls" if out_calls else "stop")
    return reply

  @staticmethod
  def _prompt_tokens(request: dict) -> int:
    """Prompt tokens the way a provider counts them: text at 4 characters per
    token, an image at a flat ``IMAGE_TOKENS`` whatever its base64 size."""
    images = 0

    def strip(value: Any) -> Any:
      nonlocal images
      if isinstance(value, dict):
        if value.get("type") in ("image_url", "image", "input_image"):
          images += 1
          return {"type": value.get("type")}
        return {k: strip(v) for k, v in value.items()}
      if isinstance(value, list):
        return [strip(v) for v in value]
      return value

    text = json.dumps(strip(request.get("messages") or []))
    return len(text) // 4 + images * IMAGE_TOKENS

  @staticmethod
  def _usage(reply: dict, request: dict) -> dict | None:
    if "usage" in reply:
      return reply["usage"]
    prompt = FakeModel._prompt_tokens(request)
    output = (len(reply.get("content") or "") + len(reply.get("reasoning") or "")
              + sum(len(c["arguments"]) for c in reply["tool_calls"])) // 4
    return {"prompt_tokens": prompt, "completion_tokens": output, "total_tokens": prompt + output,
            "prompt_tokens_details": {"cached_tokens": 0}}

  def _chunks(self, reply: dict, request: dict, index: int) -> list:
    """The SSE chunk payloads of `reply`, the final finish chunk included."""
    base = {"id": f"chatcmpl-fake-{index}", "object": "chat.completion.chunk", "created": 0,
            "model": request.get("model")}

    def chunk(delta: dict, finish: str | None = None) -> dict:
      return {**base, "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}

    out = [chunk({"role": "assistant", "content": ""})]
    for piece in _pieces(reply.get("reasoning") or "", self.chunk_chars):
      out.append(chunk({"reasoning_content": piece}))
    for key, value in (reply.get("extra") or {}).items():
      if key == "thinking_blocks" and isinstance(value, list):
        for block in value:
          if block.get("data") is not None or not block.get("thinking"):
            out.append(chunk({key: [block]}))
            continue
          for piece in _pieces(block["thinking"], self.chunk_chars):
            out.append(chunk({key: [{"type": block.get("type", "thinking"), "thinking": piece}]}))
          if block.get("signature"):
            out.append(chunk({key: [{"type": block.get("type", "thinking"), "signature": block["signature"]}]}))
      else:
        out.append(chunk({key: value}))
    for piece in _pieces(reply.get("content") or "", self.chunk_chars):
      out.append(chunk({"content": piece}))
    for n, tc in enumerate(reply["tool_calls"]):
      function = {**tc["function_extra"], "name": tc["name"]}
      if reply.get("no_index"):
        first = {**tc["extra"], "type": "function", "function": {**function, "arguments": tc["arguments"]}}
        if tc["id"]:
          first["id"] = tc["id"]
        out.append(chunk({"tool_calls": [first]}))
        continue
      first = {**tc["extra"], "index": n, "type": "function", "function": {**function, "arguments": ""}}
      if tc["id"]:
        first["id"] = tc["id"]
      out.append(chunk({"tool_calls": [first]}))
      size = max(1, (len(tc["arguments"]) + 2) // 3)
      for piece in _pieces(tc["arguments"], size):
        out.append(chunk({"tool_calls": [{"index": n, "function": {"arguments": piece}}]}))
    out.append(chunk({}, reply["finish_reason"]))
    return out

  @staticmethod
  def _message(reply: dict) -> dict:
    message: dict = {**(reply.get("extra") or {}), "role": "assistant", "content": reply.get("content")}
    if reply.get("reasoning"):
      message["reasoning_content"] = reply["reasoning"]
    if reply["tool_calls"]:
      message["tool_calls"] = [{
          **tc["extra"], "id": tc["id"], "type": "function",
          "function": {**tc["function_extra"], "name": tc["name"], "arguments": tc["arguments"]},
      } for tc in reply["tool_calls"]]
    return message

  async def _answer(self, writer: asyncio.StreamWriter, request: dict, index: int, spec: dict) -> None:
    fault = spec.get(FAULT) if isinstance(spec, dict) else None
    if fault == "http_error":
      body = spec["body"]
      if body is None:
        body = {"error": {"message": f"fake error {spec['status']}", "type": "server_error"}}
      await self._json(writer, spec["status"], body, spec.get("headers"))
      return
    mid_wait = 0.0
    if fault == "slow":
      if spec["mid_stream"]:
        mid_wait = spec["seconds"]
      else:
        await asyncio.sleep(spec["seconds"])
    reply = self._normalise(spec.get("reply") if fault else spec, index)
    streaming = bool(request.get("stream"))
    if not streaming:
      if fault == "drop":
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 5000\r\n\r\n{\"id\":")
        await writer.drain()
        writer.transport.abort()
        return
      if fault == "stream_error":
        await self._json(writer, 500, {"error": {"message": spec["message"], "type": spec["type"], "code": spec["code"]}})
        return
      if mid_wait:
        await asyncio.sleep(mid_wait)
      payload: dict = {
          "id": f"chatcmpl-fake-{index}", "object": "chat.completion", "created": 0, "model": request.get("model"),
          "choices": [{"index": 0, "message": self._message(reply),
                       "finish_reason": None if fault == "no_finish" else reply["finish_reason"]}],
      }
      usage = self._usage(reply, request)
      if usage is not None:
        payload["usage"] = usage
      await self._json(writer, 200, payload)
      return
    chunks = self._chunks(reply, request, index)
    await self._sse_head(writer)
    body_chunks, final = chunks[:-1], chunks[-1]
    pause_at = 1 + max(1, (len(body_chunks) - 1) // 2) if mid_wait else -1
    for n, payload in enumerate(body_chunks):
      if fault == "drop" and n >= spec["after_chunks"]:
        writer.transport.abort()
        return
      if fault == "stream_error" and n >= spec["after_chunks"]:
        await self._sse(writer, {"error": {"message": spec["message"], "type": spec["type"], "code": spec["code"]}})
        await self._sse_end(writer)
        return
      if n == pause_at:
        await asyncio.sleep(mid_wait)
      await self._sse(writer, payload)
    if fault == "drop":
      writer.transport.abort()
      return
    if fault == "stream_error":
      await self._sse(writer, {"error": {"message": spec["message"], "type": spec["type"], "code": spec["code"]}})
      await self._sse_end(writer)
      return
    if fault != "no_finish":
      await self._sse(writer, final)
    # a stream without a finish reason still reports usage when the reply sets one explicitly
    if fault != "no_finish" or reply.get("usage") is not None:
      usage = self._usage(reply, request)
      include = (request.get("stream_options") or {}).get("include_usage")
      if usage is not None and include:
        await self._sse(writer, {"id": f"chatcmpl-fake-{index}", "object": "chat.completion.chunk", "created": 0,
                                 "model": request.get("model"), "choices": [], "usage": usage})
    await self._sse(writer, "[DONE]")
    await self._sse_end(writer)


class ThreadedFakeModel:
  """`FakeModel` on its own thread and event loop (a plain ``with`` block)."""

  def __init__(self, policy: Callable | list | None = None, port: int = 0, chunk_chars: int = 12):
    self.fake = FakeModel(policy, port, chunk_chars)
    self._loop: asyncio.AbstractEventLoop | None = None
    self._thread: threading.Thread | None = None

  def __enter__(self) -> FakeModel:
    ready = threading.Event()

    def run() -> None:
      self._loop = asyncio.new_event_loop()
      asyncio.set_event_loop(self._loop)
      self._loop.run_until_complete(self.fake.start())
      ready.set()
      self._loop.run_forever()
      self._loop.run_until_complete(self.fake.stop())
      self._loop.close()

    self._thread = threading.Thread(target=run, name="fake-model", daemon=True)
    self._thread.start()
    if not ready.wait(10):
      raise RuntimeError("the fake model server did not start")
    return self.fake

  def __exit__(self, *exc: Any) -> None:
    if self._loop is not None:
      self._loop.call_soon_threadsafe(self._loop.stop)
    if self._thread is not None:
      self._thread.join(5)


def make_client(fake: Any, **options: Any) -> Any:
  """An ``openai.AsyncOpenAI`` pointed at `fake` (a FakeModel or a base URL)."""
  import openai  # pylint: disable=import-outside-toplevel

  base_url = fake if isinstance(fake, str) else fake.base_url
  options.setdefault("max_retries", 0)
  options.setdefault("timeout", 30)
  if "http_client" not in options:
    # no proxy from the environment: the fake is on localhost
    options["http_client"] = openai.DefaultAsyncHttpxClient(trust_env=False)
  return openai.AsyncOpenAI(base_url=base_url, api_key="test-key", **options)
