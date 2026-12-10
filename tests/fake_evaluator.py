# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""A local evaluator that speaks serve protocol v1 from the EVALUATOR side.

It is a WebSocket client that connects to a running harness server, sends the
`task` frame and then executes the harness's requests against a LOCAL DIRECTORY
that plays the task container. It follows docs/protocol.md and the kit's
`kit/relay.py` closely, including the parts that bite:

* at most 8 requests run at once; while 8 run and a 9th request arrives the
  evaluator STOPS READING frames until a slot frees (so `log`, `usage` and
  `done` queue behind it);
* malformed frames are counted (and answered with `ok: false` when they carry
  a usable id); the 21st ends the task; a frame over 16 MiB ends the task;
* `exec` runs real `bash -c` in the workdir, with exit code 124 + `timed_out`
  on timeout and head+tail truncation past 100 KB (`truncated: true`);
* `read_file` returns at most 10 MB (`truncated`, full `size`), `ok: false`
  for anything that is not a regular file; `write_file` creates parents,
  appends on request and refuses payloads over 10 MB as malformed;
* `http` reaches only URLs under the declared `mcp_servers`, drops hop-by-hop
  headers and does not follow redirects;
* at the time limit it sends `{"type": "cancel", "reason": "timeout"}`,
  answers in-flight and later requests with `ok: false`
  `"cancelled: the time is up"`, and keeps the socket open up to 10 s for
  `done`.

API
---

    ev = FakeEvaluator(url, workdir, instruction, timeout_sec=600.0,
                       mcp_servers=None, exec_env=None, *, cancel_after=None,
                       session_id=None, max_output_bytes=100_000,
                       max_read_bytes=10_000_000, max_write_bytes=10_000_000,
                       exec_timeout_sec=600, cancel_grace_sec=10.0,
                       connect_timeout_sec=10.0)
    result = await ev.run(cancel_after=None)      # -> RunResult
    ev.cancel()                                   # inject the cancel now (from the loop)

    url          ws://127.0.0.1:<port> of the harness server
    workdir      local directory used as the task container's workdir (the
                 `task` frame's `workdir` is this path, so nothing may assume /app)
    timeout_sec  the task's time limit (None = untimed); `cancel_after` cancels
                 earlier, exactly like `kit check`'s cancel stage
    mcp_servers  [{"name", "url", "transport"}]: local HTTP servers (see McpStub)
    exec_env     environment of exec commands (default: this process's)

    RunResult fields
      status            "done"    the harness sent `done` before any cancel
                        "error"   the harness sent `error`, or more than 20
                                  malformed frames, or a frame over 16 MiB
                        "closed"  the socket closed before `done`/`error`
                        "timeout" the evaluator sent `cancel` (time limit or
                                  cancel_after); see `done_after_cancel`
      final_message     the `done` frame's text ("" when none arrived)
      error_message     why the status is error/closed, or the harness's text
      done_after_cancel True when `done` arrived within the grace after cancel
      cancel_to_done_sec seconds from the cancel frame to that `done`
      logs              texts of `log` frames, in order
      usage_frames      validated `usage` frames (dicts with model + 3 counts)
      malformed         number of malformed frames
      requests          [(type, summary)] of every request that ran, in order
                        (summary: the command, the path, or "METHOD url")
      steps             [{"type","id","summary","ok","seconds","bytes"}] likewise
      max_inflight      the most requests that ran at once (never above 8)
      stalls            times a request had to WAIT for a slot (the harness had
                        9+ in flight; 0 for a well-behaved harness)
      refused_after_cancel  requests answered "cancelled: the time is up"
      duration          seconds from connect to the end
      task              the `task` frame that was sent

    Helpers
      task, url = await start_harness(solve, port=0)   # taskbridge.serve_forever in this loop
      await stop_harness(task)
      async with harness(solve) as url: ...
      result = await run_task(solve, workdir, instruction="...", **evaluator_kwargs)
      stub = McpStub({"tool": fn}).start(); stub.server -> mcp_servers entry; stub.stop()

Every process an exec started is killed when the run ends, as the real
evaluator stops the task container's processes at the end of a trial.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import dataclasses
import http.server
import json
import math
import os
import re
import signal
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

import websockets

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
  sys.path.insert(0, str(ROOT))

import taskbridge  # noqa: E402  pylint: disable=wrong-import-position

PROTOCOL = 1
MAX_FRAME_BYTES = 16 << 20
MAX_MALFORMED = 20
MAX_IN_FLIGHT = 8
CANCEL_GRACE_SEC = 10
DEFAULT_EXEC_TIMEOUT_SEC = 120
EXEC_TIMEOUT_SEC = 600
MAX_ID_CHARS = 128
MAX_LOG_CHARS = 20_000
MAX_COUNT = 2**53 - 1
RECEIVE_QUEUE = 4  # frames websockets holds before the evaluator reads them
TIMEOUT_EXIT_CODE = 124
REQUESTS = ("exec", "read_file", "write_file", "http")
NOTES = ("log", "usage")
ENDS = ("done", "error")
HTTP_METHODS = ("GET", "POST", "DELETE", "PUT", "PATCH", "HEAD", "OPTIONS")
HOP_HEADERS = frozenset({
    "host", "content-length", "transfer-encoding", "connection", "keep-alive", "upgrade", "te",
    "trailer"})
CANCELLED = "cancelled: the time is up"
ENDED = "cancelled: the task ended"
OUTPUT_CUT = b"\n... [output cut] ...\n"
CUTTER_MARK = b"\n... [the middle of this output was cut] ...\n"


class ProtocolError(ValueError):
  """A malformed frame; `rid` is the id a result can answer, if any."""

  def __init__(self, message: str, rid: str | None = None):
    super().__init__(message)
    self.rid = rid


class RequestError(ValueError):
  """A request that could not be carried out in the "task container"."""


@dataclasses.dataclass
class RunResult:
  final_message: str = ""
  status: str = "closed"
  logs: list = dataclasses.field(default_factory=list)
  usage_frames: list = dataclasses.field(default_factory=list)
  malformed: int = 0
  requests: list = dataclasses.field(default_factory=list)
  max_inflight: int = 0
  duration: float = 0.0
  error_message: str = ""
  done_after_cancel: bool = False
  cancel_to_done_sec: float | None = None
  steps: list = dataclasses.field(default_factory=list)
  stalls: int = 0
  refused_after_cancel: int = 0
  task: dict = dataclasses.field(default_factory=dict)

  def commands(self) -> list:
    """The commands of the exec requests, in order."""
    return [summary for kind, summary in self.requests if kind == "exec"]


# ---------------------------------------------------------------- validation
def answerable_id(rid: Any) -> str | None:
  if not isinstance(rid, str) or not rid or len(rid) > MAX_ID_CHARS:
    return None
  try:
    rid.encode("utf-8")
  except UnicodeEncodeError:
    return None
  return rid


def _no_constant(name: str):
  raise ProtocolError(f"{name} is not valid JSON")


def parse_frame(frame: Any) -> dict:
  if not isinstance(frame, str):
    raise ProtocolError("frames are text, one JSON object each")
  try:
    message = json.loads(frame, parse_constant=_no_constant)
  except RecursionError:
    raise ProtocolError("the JSON nests too deeply") from None
  except ValueError as exc:
    raise ProtocolError(f"not JSON: {exc}") from None
  if not isinstance(message, dict):
    raise ProtocolError("a frame holds one JSON object")
  if message.get("type") not in REQUESTS + NOTES + ENDS:
    raise ProtocolError(f"unknown type {str(message.get('type'))[:100]!r}", answerable_id(message.get("id")))
  return message


def _number(value: Any) -> bool:
  return not isinstance(value, bool) and (
      isinstance(value, int) or isinstance(value, float) and math.isfinite(value))


def _int(message: dict, key: str, default: int, low: int, high: int) -> int:
  value = message.get(key, default)
  if value is None:
    return default
  if not _number(value):
    raise ProtocolError(f"{key}: a number")
  return min(max(int(value), low), high)


def _clean(key: str, value: str) -> str:
  if "\x00" in value:
    raise ProtocolError(f"{key}: contains a NUL byte")
  try:
    value.encode("utf-8")
  except UnicodeEncodeError:
    raise ProtocolError(f"{key}: not valid UTF-8 (an unpaired surrogate)") from None
  return value


def _text(message: dict, key: str) -> str:
  value = message.get(key)
  if not isinstance(value, str) or not value:
    raise ProtocolError(f"{key}: a non-empty string")
  return _clean(key, value)


def _b64(message: dict, key: str, cap: int, required: bool = False) -> bytes:
  value = message.get(key)
  if value is None:
    if required:
      raise ProtocolError(f'{key}: required, base64 text ("" for an empty file)')
    value = ""
  if not isinstance(value, str) or len(value) > (cap + 2) // 3 * 4 + 4:
    raise ProtocolError(f"{key}: base64 text of at most {cap} bytes")
  try:
    data = base64.b64decode(value, validate=True)
  except (binascii.Error, ValueError):
    raise ProtocolError(f"{key}: not valid base64") from None
  if len(data) > cap:
    raise ProtocolError(f"{key}: more than {cap} bytes")
  return data


def check_request(message: dict, max_write_bytes: int = 10_000_000) -> dict:
  """Validates a request frame; raises ProtocolError (with the id) when malformed."""
  rid = answerable_id(message.get("id"))
  if rid is None:
    raise ProtocolError(f"id: a non-empty string of at most {MAX_ID_CHARS} characters, valid UTF-8")
  try:
    kind = message["type"]
    out: dict = {"type": kind, "id": rid}
    if kind == "exec":
      out["command"] = _text(message, "command")
      out["timeout_sec"] = _int(message, "timeout_sec", DEFAULT_EXEC_TIMEOUT_SEC, 1, EXEC_TIMEOUT_SEC)
    elif kind == "read_file":
      out["path"] = _text(message, "path")
    elif kind == "write_file":
      out["path"] = _text(message, "path")
      out["content"] = _b64(message, "content_b64", max_write_bytes, required=True)
      append = message.get("append")
      if append is not None and not isinstance(append, bool):
        raise ProtocolError("append: true or false")
      out["append"] = bool(append)
    else:
      method = str(message.get("method") or "GET").upper()
      if method not in HTTP_METHODS:
        raise ProtocolError(f"method: one of {', '.join(HTTP_METHODS)}")
      headers = message.get("headers") or {}
      if not isinstance(headers, dict) or not all(
          isinstance(k, str) and isinstance(v, str) for k, v in headers.items()):
        raise ProtocolError("headers: an object of string values")
      for k, v in headers.items():
        _clean("headers", k + v)
      headers = {k: v for k, v in headers.items()
                 if k.strip().lower() not in HOP_HEADERS and not k.strip().lower().startswith("proxy-")}
      out.update(
          method=method, url=_text(message, "url"), headers=headers,
          body=_b64(message, "body_b64", 10_000_000),
          timeout_sec=_int(message, "timeout_sec", DEFAULT_EXEC_TIMEOUT_SEC, 1, EXEC_TIMEOUT_SEC))
    return out
  except ProtocolError as exc:
    raise ProtocolError(str(exc), rid) from None
  except Exception as exc:  # pylint: disable=broad-exception-caught
    raise ProtocolError(f"malformed frame ({type(exc).__name__})", rid) from None


def check_usage(message: dict) -> dict:
  rid = answerable_id(message.get("id"))
  model = message.get("model")
  if model is not None and not isinstance(model, str):
    raise ProtocolError("model: a string", rid)
  out: dict = {"model": (model or "")[:200]}
  for key in ("input_tokens", "output_tokens", "cache_read_tokens"):
    value = message.get(key)
    if value is None:
      value = 0
    whole = _number(value) and (isinstance(value, int) or value.is_integer())
    if not whole or not 0 <= value <= MAX_COUNT:
      raise ProtocolError(f"{key}: a whole number from 0 to {MAX_COUNT}", rid)
    out[key] = int(value)
  return out


def mcp_allows(url: str, servers: list) -> bool:
  try:
    path = urllib.parse.urlsplit(url).path
  except ValueError:
    return False
  decoded = urllib.parse.unquote(path)
  if (re.search(r"%2f|%5c|\\", path, re.IGNORECASE) or ";" in decoded
      or {".", ".."} & set(decoded.split("/"))):
    return False
  for server in servers:
    base = str(server.get("url") or "")
    if base and (url == base or ("?" not in base and url.startswith(base + "?"))
                 or url.startswith(base.rstrip("/") + "/")):
      return True
  return False


def error_result(rid: str, error: str) -> dict:
  return {"type": "result", "id": rid, "ok": False, "error": error}


def result_of(rid: str, payload: dict, ok: bool | None = True) -> dict:
  out = {**payload, "type": "result", "id": rid, "ok": ok}
  if ok is None:
    del out["ok"]
  return out


def fit_output(data: bytes, cap: int) -> bytes:
  """Trims valid UTF-8 `data` to `cap` bytes, keeping a head and a tail."""
  if len(data) <= cap:
    return data
  room = max(0, cap - len(OUTPUT_CUT))
  keep_head = room * 2 // 3
  keep_tail = room - keep_head
  return (data[:keep_head].decode("utf-8", errors="ignore").encode() + OUTPUT_CUT
          + data[len(data) - keep_tail:].decode("utf-8", errors="ignore").encode())


class _NoRedirect(urllib.request.HTTPRedirectHandler):

  def redirect_request(self, *args, **kwargs):
    return None


# ----------------------------------------------------------------- evaluator
class FakeEvaluator:
  """One task session against a harness server; see the module docstring."""

  def __init__(self, url, workdir, instruction, timeout_sec: float | None = 600.0,
               mcp_servers=None, exec_env=None, *, cancel_after: float | None = None,
               session_id: str | None = None, max_output_bytes: int = 100_000,
               max_read_bytes: int = 10_000_000, max_write_bytes: int = 10_000_000,
               exec_timeout_sec: int = EXEC_TIMEOUT_SEC, cancel_grace_sec: float = CANCEL_GRACE_SEC,
               connect_timeout_sec: float = 10.0):
    self.url = url
    self.workdir = str(workdir)
    self.instruction = instruction
    self.timeout_sec = timeout_sec
    self.mcp_servers = [dict(s) for s in (mcp_servers or [])]
    self.exec_env = dict(exec_env) if exec_env is not None else None
    self.cancel_after = cancel_after
    self.session_id = session_id or uuid.uuid4().hex[:16]
    self.max_output_bytes = int(max_output_bytes)
    self.max_read_bytes = int(max_read_bytes)
    self.max_write_bytes = int(max_write_bytes)
    self.exec_timeout_sec = int(exec_timeout_sec)
    self.cancel_grace_sec = float(cancel_grace_sec)
    self.connect_timeout_sec = float(connect_timeout_sec)
    self.result = RunResult()
    self._deadline: float | None = None
    self._cancel_now = asyncio.Event()
    self._cancel_sent: float | None = None
    self._grace_ends: float | None = None
    self._due: list = []
    self._stops: Any = None
    self._running = 0
    self._groups: set = set()

  # ---- public
  def cancel(self) -> None:
    """Sends the cancel now, as if the time limit had expired."""
    self._cancel_now.set()

  async def run(self, cancel_after: float | None = None) -> RunResult:
    res = self.result
    started = time.monotonic()
    if self.timeout_sec is not None:
      self._deadline = started + self.timeout_sec
    cancel_after = self.cancel_after if cancel_after is None else cancel_after
    try:
      ws = await self._connect()
    except Exception as exc:  # pylint: disable=broad-exception-caught
      res.status, res.error_message = "closed", f"no websocket at {self.url}: {type(exc).__name__}: {exc}"
      res.duration = time.monotonic() - started
      return res
    session = watcher = None
    try:
      left = self._left()
      limit = left if cancel_after is None else (cancel_after if left is None else min(left, cancel_after))
      res.task = {
          "type": "task", "protocol": PROTOCOL, "session": self.session_id,
          "instruction": self.instruction, "workdir": self.workdir,
          "limits": {
              "agent_timeout_sec": None if left is None else max(1, math.ceil(left)),
              "exec_timeout_sec": self.exec_timeout_sec,
              "max_output_bytes": self.max_output_bytes,
              "max_write_bytes": self.max_write_bytes,
          },
          "mcp_servers": self.mcp_servers,
      }
      await ws.send(json.dumps(res.task))
      session = asyncio.ensure_future(self._session(ws))
      watcher = asyncio.ensure_future(self._cancel_now.wait())
      await asyncio.wait({session, watcher}, timeout=limit, return_when=asyncio.FIRST_COMPLETED)
      if session.done():
        session.result()  # an evaluator bug surfaces in the test
      else:
        session.cancel()
        await asyncio.gather(session, return_exceptions=True)
        await self._cancel(ws, "timeout")
    except websockets.exceptions.ConnectionClosed as exc:
      res.status, res.error_message = "closed", f"the connection closed before the task was sent ({exc})"
    finally:
      for task in (session, watcher):
        if task is not None and not task.done():
          task.cancel()
      await asyncio.gather(*[t for t in (session, watcher) if t is not None], return_exceptions=True)
      await self._close(ws)
      if self._stops is not None:
        with contextlib.suppress(Exception):
          await asyncio.wait_for(asyncio.shield(self._stops), 30)
      self._kill_groups()
      res.duration = time.monotonic() - started
    return res

  # ---- plumbing
  def _left(self) -> float | None:
    return None if self._deadline is None else self._deadline - time.monotonic()

  async def _connect(self):
    start = time.monotonic()
    while True:
      try:
        return await websockets.connect(
            self.url, max_size=MAX_FRAME_BYTES, max_queue=RECEIVE_QUEUE, ping_interval=None,
            open_timeout=10, close_timeout=self.cancel_grace_sec, proxy=None)
      except (OSError, asyncio.TimeoutError, websockets.exceptions.WebSocketException):
        if time.monotonic() - start >= self.connect_timeout_sec:
          raise
        await asyncio.sleep(0.05)

  async def _close(self, ws) -> None:
    left = (self.cancel_grace_sec if self._grace_ends is None
            else self._grace_ends - time.monotonic())
    try:
      await asyncio.wait_for(ws.close(), max(left, 0.05))
    except asyncio.CancelledError:
      raise
    except Exception:  # pylint: disable=broad-exception-caught
      transport = getattr(ws, "transport", None)
      if transport is not None:
        transport.abort()

  def _kill_groups(self) -> None:
    for pgid in list(self._groups):
      with contextlib.suppress(OSError):
        os.killpg(pgid, signal.SIGKILL)
    self._groups.clear()

  def _note(self, message: dict) -> None:
    res = self.result
    if message["type"] == "log":
      res.logs.append(str(message.get("text") or "")[:MAX_LOG_CHARS])
      return
    res.usage_frames.append(check_usage(message))

  async def _cancel(self, ws, reason: str) -> None:
    """Sends `cancel`, answers what was cut short, and waits for `done`."""
    res = self.result
    self._cancel_sent = time.monotonic()
    self._grace_ends = self._cancel_sent + self.cancel_grace_sec
    res.status = "timeout"
    res.error_message = f"cancelled ({reason})"
    due, self._due = self._due, []

    async def tell() -> None:
      await ws.send(json.dumps({"type": "cancel", "reason": reason}))
      for rid, error in due:
        await ws.send(json.dumps(error_result(rid, error)))
      await self._drain(ws)

    try:
      await asyncio.wait_for(tell(), self.cancel_grace_sec)
    except Exception:  # pylint: disable=broad-exception-caught
      pass  # best effort while stopping, as the real evaluator

  async def _drain(self, ws) -> None:
    res = self.result
    async for frame in ws:
      try:
        message = parse_frame(frame)
      except ProtocolError as exc:
        if exc.rid:
          await ws.send(json.dumps(error_result(exc.rid, CANCELLED)))
        continue
      kind = message["type"]
      if kind == "done":
        res.final_message = str(message.get("final_message") or "")
        res.done_after_cancel = True
        res.cancel_to_done_sec = time.monotonic() - (self._cancel_sent or time.monotonic())
        return
      if kind == "error":
        res.error_message += "; then the harness gave up: " + str(message.get("message") or "")[:2000]
        return
      if kind in NOTES:
        try:
          self._note(message)
        except ProtocolError as exc:
          if exc.rid:
            await ws.send(json.dumps(error_result(exc.rid, CANCELLED)))
      elif kind in REQUESTS and answerable_id(message.get("id")):
        res.refused_after_cancel += 1
        await ws.send(json.dumps(error_result(message["id"], CANCELLED)))

  async def _session(self, ws) -> None:
    """Reads and dispatches frames until the session ends (kit/relay.py `_session`)."""
    res = self.result
    slots = asyncio.Semaphore(MAX_IN_FLIGHT)
    lock = asyncio.Lock()
    pending: set = set()
    inflight: dict = {}  # request task -> id, until its result is sent
    waiting: list = []  # ids read but not started (one waiting for a slot)
    owed: list = []  # (id, problem) of malformed requests, until answered
    closing = None
    cancelled = False

    async def reply(message: dict, task=None, debt=None) -> None:
      async with lock:
        inflight.pop(task, None)
        if debt in owed:
          owed.remove(debt)
        try:
          await ws.send(json.dumps(message))
        except websockets.exceptions.ConnectionClosed:
          pass

    async def relay(request: dict) -> None:
      try:
        started = time.monotonic()
        try:
          result = await self._dispatch(request)
        except RequestError as exc:
          result = error_result(request["id"], str(exc))
        except Exception as exc:  # pylint: disable=broad-exception-caught
          result = error_result(
              request["id"], f"the evaluator could not run this request ({type(exc).__name__}: {exc})")
        self._record(request, result, time.monotonic() - started)
        await reply(result, asyncio.current_task())
      finally:
        self._running -= 1
        slots.release()

    async def pay(debts: list) -> None:
      for debt in list(debts):
        await reply(error_result(*debt), debt=debt)

    async def slot() -> bool:
      """Takes an in-flight slot; False when the socket closes first."""
      nonlocal closing
      if not slots.locked():
        await slots.acquire()
        return True
      res.stalls += 1  # 8 are running: no frame is read until one finishes
      if closing is None:
        closing = asyncio.ensure_future(ws.wait_closed())
      acquire = asyncio.ensure_future(slots.acquire())
      try:
        await asyncio.wait({acquire, closing}, return_when=asyncio.FIRST_COMPLETED)
      finally:
        acquire.cancel()
        await asyncio.gather(acquire, return_exceptions=True)
      if not closing.done():
        return True
      if not acquire.cancelled():
        slots.release()
      return False

    def malformed(problem: str, rid: str | None = None) -> bool:
      res.malformed += 1
      res.steps.append({"type": "malformed", "id": rid, "summary": problem, "ok": False,
                        "seconds": 0.0, "bytes": 0})
      if rid:
        owed.append((rid, problem))
      if res.malformed > MAX_MALFORMED:
        res.status, res.error_message = "error", f"more than {MAX_MALFORMED} malformed frames"
        return True
      return False

    async def frames() -> None:
      try:
        async for frame in ws:
          try:
            message = parse_frame(frame)
          except ProtocolError as exc:
            ended = malformed(str(exc), exc.rid)
            await pay(owed)
            if ended:
              break
            continue
          kind = message["type"]
          if kind in REQUESTS:
            frame = None
            rid = answerable_id(message.get("id"))
            if rid:
              waiting.append(rid)
            if not await slot():
              continue
            if rid:
              waiting.pop()
            try:
              request = check_request(message, self.max_write_bytes)
              if kind == "http" and not mcp_allows(request["url"], self.mcp_servers):
                raise ProtocolError("http: only the task's MCP servers may be called", request["id"])
            except ProtocolError as exc:
              slots.release()
              ended = malformed(str(exc), exc.rid or rid)
              await pay(owed)
              if ended:
                break
              continue
            self._running += 1
            res.max_inflight = max(res.max_inflight, self._running)
            task = asyncio.ensure_future(relay(request))
            pending.add(task)
            inflight[task] = request["id"]
            task.add_done_callback(pending.discard)
          elif kind in NOTES:
            try:
              self._note(message)
            except ProtocolError as exc:
              ended = malformed(str(exc), exc.rid)
              await pay(owed)
              if ended:
                break
              continue
          elif kind == "done":
            res.final_message = str(message.get("final_message") or "")
            res.status, res.error_message = "done", ""
            break
          else:
            res.status = "error"
            res.error_message = "the harness gave up: " + str(message.get("message") or "")[:2000]
            break
        else:
          res.status = "closed"
          res.error_message = "the harness closed the connection before sending done"
      except websockets.exceptions.ConnectionClosed as exc:
        codes = {f.code for f in (exc.rcvd, exc.sent) if f is not None}
        if 1009 in codes:  # "message too big"
          res.status, res.error_message = "error", f"a frame over {MAX_FRAME_BYTES} bytes"
        else:
          res.status, res.error_message = "closed", f"the connection closed before done ({exc})"

    try:
      await frames()
    except asyncio.CancelledError:
      cancelled = True
      raise
    finally:
      watchers = () if closing is None else (closing,)
      for task in (*watchers, *pending):
        task.cancel()
      # requests cut short stop their commands; run() waits for that at the end
      self._stops = asyncio.gather(*pending, return_exceptions=True)
      ended = CANCELLED if cancelled else ENDED
      due = self._due = list(owed) + [(rid, ended) for rid in [*inflight.values(), *waiting]]
      owed.clear()
      inflight.clear()
      waiting.clear()

      async def settle() -> None:
        while due:
          await reply(error_result(*due.pop(0)))

      try:
        await asyncio.gather(*watchers, return_exceptions=True)
        if not cancelled:
          try:
            await asyncio.wait_for(settle(), self.cancel_grace_sec)
          except Exception:  # pylint: disable=broad-exception-caught
            pass
      except asyncio.CancelledError:
        self._due = [(rid, CANCELLED) if error == ENDED else (rid, error) for rid, error in due]
        raise

  def _record(self, request: dict, result: dict, seconds: float) -> None:
    kind = request["type"]
    if kind == "exec":
      summary, size = request["command"][:2000], len(str(result.get("output") or ""))
    elif kind == "write_file":
      summary, size = request["path"], len(request["content"])
    elif kind == "read_file":
      summary, size = request["path"], len(str(result.get("content_b64") or "")) * 3 // 4
    else:
      summary, size = f"{request['method']} {request['url']}", len(request["body"])
    self.result.requests.append((kind, summary))
    self.result.steps.append({
        "type": kind, "id": request["id"], "summary": summary, "ok": result.get("ok", True) is not False,
        "seconds": round(seconds, 3), "bytes": size})

  # ---- the "task container"
  def _path(self, path: str) -> str:
    return path if os.path.isabs(path) else os.path.join(self.workdir, path)

  def _timeout(self, requested: int) -> int:
    left = self._left()
    cap = self.exec_timeout_sec if left is None else min(self.exec_timeout_sec, int(left) - 2)
    return max(1, min(requested, cap))

  async def _dispatch(self, r: dict) -> dict:
    kind = r["type"]
    if kind == "exec":
      return await self._exec(r)
    if kind == "read_file":
      return await asyncio.to_thread(self._read, r)
    if kind == "write_file":
      return await asyncio.to_thread(self._write, r)
    return await self._http(r)

  async def _exec(self, r: dict) -> dict:
    timeout = self._timeout(r["timeout_sec"])
    cap = self.max_output_bytes
    head_max = cap * 2 // 3
    tail_max = max(0, cap - head_max - 144)
    read_fd, write_fd = os.pipe()
    try:
      proc = await asyncio.create_subprocess_exec(
          "bash", "-c", r["command"], cwd=self.workdir, env=self.exec_env,
          stdin=asyncio.subprocess.DEVNULL, stdout=write_fd, stderr=write_fd, start_new_session=True)
    except Exception as exc:
      os.close(read_fd)
      raise RequestError(f"could not start the command: {exc}") from None
    finally:
      os.close(write_fd)
    self._groups.add(proc.pid)
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=1 << 20)
    transport, _ = await loop.connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader), os.fdopen(read_fd, "rb", 0))
    head, tail, dropped = bytearray(), bytearray(), 0

    async def pump() -> None:
      nonlocal dropped
      while True:
        chunk = await reader.read(65536)
        if not chunk:
          return
        n = min(len(chunk), head_max - len(head))
        head.extend(chunk[:n])
        tail.extend(chunk[n:])
        if len(tail) > tail_max:
          dropped += len(tail) - tail_max
          del tail[: len(tail) - tail_max]

    pumping = asyncio.ensure_future(pump())
    timed_out = False
    try:
      try:
        await asyncio.wait_for(proc.wait(), timeout)
      except asyncio.TimeoutError:
        timed_out = True
        await self._stop_group(proc)
      # one second more, for what a background child still writes
      with contextlib.suppress(asyncio.TimeoutError):
        await asyncio.wait_for(asyncio.shield(pumping), 1.0)
    except asyncio.CancelledError:
      # the time limit cut the request short: its command stops in the container
      with contextlib.suppress(OSError):
        os.killpg(proc.pid, signal.SIGKILL)
      with contextlib.suppress(Exception):
        await asyncio.wait_for(proc.wait(), 5)  # reaped before the loop goes away
      raise
    finally:
      pumping.cancel()
      transport.close()
    data = bytes(head) + (CUTTER_MARK if dropped else b"") + bytes(tail)
    data = data.decode("utf-8", errors="replace").encode("utf-8")
    truncated = bool(dropped) or len(data) > cap
    code = proc.returncode if proc.returncode is not None else -9
    return result_of(r["id"], {
        "exit_code": TIMEOUT_EXIT_CODE if timed_out else (code if code >= 0 else 128 - code),
        "output": fit_output(data, cap).decode("utf-8", errors="replace"),
        "truncated": truncated, "timed_out": timed_out}, ok=None)

  async def _stop_group(self, proc) -> None:
    for sig, wait in ((signal.SIGTERM, 1.0), (signal.SIGKILL, 5.0)):
      with contextlib.suppress(OSError):
        os.killpg(proc.pid, sig)
      with contextlib.suppress(asyncio.TimeoutError):
        await asyncio.wait_for(proc.wait(), wait)
        return

  def _read(self, r: dict) -> dict:
    path = self._path(r["path"])
    why = None
    if not os.path.lexists(path) or not os.path.exists(path):
      why = "no such file or directory"
    elif os.path.isdir(path):
      why = "is a directory"
    elif not os.path.isfile(path):
      why = "not a regular file"
    elif not os.access(path, os.R_OK):
      why = "permission denied"
    if why:
      return error_result(r["id"], f"could not read {path}: {why}")
    try:
      size = os.stat(path).st_size
      with open(path, "rb") as f:
        data = f.read(self.max_read_bytes + 1)
    except OSError as exc:
      return error_result(r["id"], f"could not read {path}: {exc}")
    truncated = len(data) > self.max_read_bytes
    data = data[: self.max_read_bytes]
    return result_of(r["id"], {
        "content_b64": base64.b64encode(data).decode(), "size": max(size, len(data) + truncated),
        "truncated": truncated})

  def _write(self, r: dict) -> dict:
    path = self._path(r["path"])
    try:
      os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
      with open(path, "ab" if r["append"] else "wb") as f:
        f.write(r["content"])
      size = os.stat(path).st_size
    except OSError as exc:
      return error_result(r["id"], f"could not write {path}: {exc}")
    return result_of(r["id"], {"size": size})

  async def _http(self, r: dict) -> dict:
    timeout = self._timeout(r["timeout_sec"])

    def call() -> dict:
      opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
      request = urllib.request.Request(
          r["url"], data=r["body"] or None, method=r["method"], headers=r["headers"])
      try:
        try:
          resp = opener.open(request, timeout=timeout)
        except urllib.error.HTTPError as exc:
          resp = exc
        body = resp.read(10_000_000 + 1)
        return {
            "status": getattr(resp, "status", None) or resp.code,
            "headers": dict(resp.headers.items()),
            "body_b64": base64.b64encode(body[:10_000_000]).decode(),
            "truncated": len(body) > 10_000_000}
      except Exception as exc:  # pylint: disable=broad-exception-caught
        return {"error": f"{type(exc).__name__}: {exc}"}

    reply = await asyncio.to_thread(call)
    if "error" in reply:
      return error_result(r["id"], f"http: {reply['error']}")
    return result_of(r["id"], reply)


# ------------------------------------------------------------------- helpers
def free_port() -> int:
  with socket.socket() as s:
    s.bind(("0.0.0.0", 0))
    return s.getsockname()[1]


async def start_harness(solve, port: int = 0):
  """Runs `taskbridge.serve_forever(solve, port)` in this loop: (task, url).

  `port=0` picks a free port. The evaluator retries its connection for a few
  seconds, so the server need not be listening when this returns.
  """
  port = port or free_port()
  task = asyncio.ensure_future(taskbridge.serve_forever(solve, port))
  for _ in range(5):
    await asyncio.sleep(0)
  if task.done():
    task.result()
    raise RuntimeError("the harness server stopped at once")
  return task, f"ws://127.0.0.1:{port}"


async def stop_harness(task) -> None:
  task.cancel()
  await asyncio.gather(task, return_exceptions=True)


@contextlib.asynccontextmanager
async def harness(solve, port: int = 0):
  task, url = await start_harness(solve, port)
  try:
    yield url
  finally:
    await stop_harness(task)


async def run_task(solve, workdir, instruction: str = "Test task.", **kwargs) -> RunResult:
  """Starts a harness on `solve`, runs one task against `workdir`, stops it."""
  async with harness(solve) as url:
    return await FakeEvaluator(url, workdir, instruction, **kwargs).run()


class McpStub:
  """A tiny streamable-HTTP MCP server on 127.0.0.1 for tests.

  `tools` maps a tool name to `fn(arguments: dict) -> str | dict` (a dict is
  returned as the `tools/call` result as it is) or to
  `{"fn": fn, "description": str, "inputSchema": dict}`. Answers come as
  server-sent events, as FastMCP sends them. `stub.calls` lists
  (method, tool name or None) of every JSON-RPC request.
  """

  def __init__(self, tools: dict | None = None, name: str = "apps"):
    self.tools = dict(tools or {})
    self.name = name
    self.calls: list = []
    self._server: Any = None
    self._thread: Any = None

  @property
  def url(self) -> str:
    return f"http://127.0.0.1:{self._server.server_address[1]}/mcp/"

  @property
  def server(self) -> dict:
    return {"name": self.name, "url": self.url, "transport": "streamable-http"}

  def _listing(self) -> list:
    out = []
    for name, spec in self.tools.items():
      spec = spec if isinstance(spec, dict) else {}
      out.append({"name": name, "description": spec.get("description", f"The {name} tool."),
                  "inputSchema": spec.get("inputSchema", {"type": "object", "properties": {}})})
    return out

  def _answer(self, message: dict) -> dict:
    method, params = message.get("method"), message.get("params") or {}
    self.calls.append((method, params.get("name") if method == "tools/call" else None))
    result: Any = None
    if method == "initialize":
      result = {"protocolVersion": params.get("protocolVersion", "2025-06-18"),
                "capabilities": {"tools": {}}, "serverInfo": {"name": self.name, "version": "1"}}
    elif method == "ping":
      result = {}
    elif method == "tools/list":
      result = {"tools": self._listing()}
    elif method == "tools/call" and params.get("name") in self.tools:
      spec = self.tools[params["name"]]
      fn = spec["fn"] if isinstance(spec, dict) else spec
      try:
        value = fn(params.get("arguments") or {})
        result = value if isinstance(value, dict) else {
            "content": [{"type": "text", "text": str(value)}], "isError": False}
      except Exception as exc:  # pylint: disable=broad-exception-caught
        result = {"content": [{"type": "text", "text": f"{type(exc).__name__}: {exc}"}], "isError": True}
    if result is None:
      return {"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32601, "message": "unknown"}}
    return {"jsonrpc": "2.0", "id": message["id"], "result": result}

  def start(self) -> "McpStub":
    stub = self

    class Handler(http.server.BaseHTTPRequestHandler):

      def do_POST(self):  # pylint: disable=invalid-name
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        try:
          body = json.loads(raw or b"{}")
        except ValueError:
          return self._reply(400)
        batch = body if isinstance(body, list) else [body]
        answers = [stub._answer(m) for m in batch if isinstance(m, dict) and "id" in m]  # pylint: disable=protected-access
        if not answers:
          return self._reply(202)
        data = answers if isinstance(body, list) else answers[0]
        return self._reply(200, b"event: message\ndata: " + json.dumps(data).encode() + b"\n\n")

      def do_GET(self):  # pylint: disable=invalid-name
        self._reply(405)

      def do_DELETE(self):  # pylint: disable=invalid-name
        self._reply(200)

      def _reply(self, code, body=b""):
        self.send_response(code)
        self.send_header("Content-Type", "text/event-stream" if body else "application/json")
        self.send_header("Mcp-Session-Id", "fake-evaluator")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

      def log_message(self, *args):
        pass

    self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
    self._thread.start()
    return self

  def stop(self) -> None:
    if self._server is not None:
      self._server.shutdown()
      self._server.server_close()
      self._server = None
