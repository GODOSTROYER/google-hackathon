# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""TaskIO: the only door to the task container.

Every request to the task container (exec, read_file, write_file, http) goes
through one in-flight gate of ``cfg.max_inflight`` slots. The evaluator runs at
most 8 requests at once and stops READING frames (a pending ``done`` included)
when a 9th arrives, so the gate keeps headroom below 8.

Where the gate sits:

* on a real ``taskbridge.Session`` the session's own ``request`` method is
  wrapped, so EVERY request is counted: TaskIO's, and those of code that
  talks to the session directly (``taskbridge.Relay`` for python_run
  children, ``taskbridge.MCPClient``);
* on a session without that wire layer (the test double) each TaskIO call
  takes the slot itself.

A slot is held until the evaluator's result arrives, even when the caller gave
up waiting (``asyncio.wait_for`` around a slow command): the evaluator is still
running that request, so it still counts against the 8.

Everything here works with plain coreutils and bash in the task container (no
python assumed there): ``stat -c``, ``find``, ``dd``/``tail``/``head``,
``sha256sum`` when present. Every public call appends one ``io`` event
(operation, path digest, bytes, duration, ok); no file content is logged.

``taskbridge.Cancelled`` and ``asyncio.CancelledError`` always propagate.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import dataclasses
import hashlib
import itertools
import os
import pathlib
import posixpath
import re
import secrets
import shlex
import shutil
import time
from typing import Any

import taskbridge

from harness import state as state_mod

MARK = "@@ple-io@@"  # precedes the answer line of every helper command
# Files over the evaluator's single-read limit are cut into parts of this size
# inside the task container and read part by part (a read returns <= 10 MB).
PART_BYTES = 8_000_000
PART_PARALLEL = 2  # parts in transfer at once (memory: ~3x PART_BYTES each)
# Without a hashing tool in the task container a write is verified by reading
# the file back, up to this size; larger files are verified by size alone.
VERIFY_REREAD_MAX = 8_000_000
# `sha256()` falls back to reading the file when the container cannot hash.
HASH_REREAD_MAX = 64_000_000
# A write over one write_file part is staged in the task workdir first, so an
# interrupted transfer never leaves a cut file at the destination.
STAGE_OVER = taskbridge.WRITE_CHUNK
EXEC_MARGIN_SEC = 5  # an exec never asks for more than the time left minus this
# Before the harness's hard stop an exec is also cut to end ahead of it, but is
# never given less than this; from the hard stop on only the task clock binds
# (the close phase passes its own short timeouts).
HARD_STOP_FLOOR_SEC = 30
# `read_bytes` holds a whole file in memory (twice, while it is assembled): a
# larger file is refused unless the caller names its own `max_bytes`.
READ_BYTES_MAX = 256_000_000
READ_HEAD_MAX = 10_000_000  # the most `read_head` returns (one read_file)
INFRA_REFUSAL = "application/evaluation infrastructure: not a project file"
FIND_INLINE_BYTES = 60_000  # listings up to this size come back in the exec reply
FIND_MAX_BYTES = 8_000_000  # the largest listing fetched through a temp file
WORKDIR_FALLBACK = "/var/tmp/ple"  # third choice for the harness's task-side dir
_HEX64 = re.compile(r"\b[0-9a-f]{64}\b")

# Shell: sets $h to the sha256 of "$p" (or "none" without a hashing tool).
_SH_HASH = (
    'h=none; if command -v sha256sum >/dev/null 2>&1; then h=$(sha256sum < "$p");'
    ' elif command -v shasum >/dev/null 2>&1; then h=$(shasum -a 256 < "$p");'
    ' elif command -v openssl >/dev/null 2>&1; then h=$(openssl dgst -sha256 -r < "$p"); fi;'
    ' h=${h%% *}; [ -n "$h" ] || h=none'
)
# Shell: sets $s to "<size> <mtime> <opaque change stamp>" of "$p" (links followed).
_SH_SIZE = (
    "s=$(stat -L -c '%s %Y %y %z' -- \"$p\" 2>/dev/null) || {"
    ' sz=$(wc -c < "$p" 2>/dev/null | tr -d \' \'); mt=$(date -r "$p" +%s 2>/dev/null);'
    ' s="${sz:-0} ${mt:-0} -"; }'
)


class TaskIOError(Exception):
  """A request to the task container failed (missing file, refused, mismatch)."""


class _TooBig(TaskIOError):
  """A file over the size the caller allows; `size` is the file's."""

  def __init__(self, message: str, size: int):
    super().__init__(message)
    self.size = size


@dataclasses.dataclass
class ExecResult:
  exit_code: int
  output: str
  truncated: bool
  timed_out: bool

  @property
  def ok(self) -> bool:
    return self.exit_code == 0 and not self.timed_out


class FindResult(list):
  """`find()`'s list of entries; `truncated` tells that the listing was capped."""

  truncated: bool = False
  error: str = ""  # e.g. "no such directory"; the list is then empty


def quote(text: Any) -> str:
  """Shell-quotes one word for a bash command line."""
  return shlex.quote(str(text))


def _as_bytes(data: Any) -> bytes:
  if isinstance(data, str):
    return data.encode("utf-8", errors="replace")  # a lone surrogate becomes "?"
  if isinstance(data, (bytes, bytearray, memoryview)):
    return bytes(data)
  raise TaskIOError("the data to write is bytes or text")


def _marked(output: str) -> str | None:
  """The text after the last MARK in a helper command's output (one line)."""
  _, found, rest = (output or "").rpartition(MARK)
  if not found:
    return None
  return rest.split("\n", 1)[0].strip()


class _Gate:
  """The in-flight limit of one session, shared by every TaskIO built on it."""

  def __init__(self, limit: int):
    self.limit = limit
    self.sem = asyncio.Semaphore(limit)
    self.wraps_request = False  # True: the session's `request` goes through `run`
    self.inflight = 0
    self.peak = 0

  async def run(self, factory):
    """Runs one request in a slot; the slot is freed when its RESULT arrives.

    The request runs in its own task, shielded from the caller: a caller that
    is cancelled stops waiting, but the evaluator goes on running the request,
    so the slot stays taken until the answer (or the session's cancel) comes.
    """
    await self.sem.acquire()
    try:
      inner = asyncio.ensure_future(factory())
    except BaseException:
      self.sem.release()
      raise
    self.inflight += 1
    self.peak = max(self.peak, self.inflight)
    inner.add_done_callback(self._finished)
    return await asyncio.shield(inner)

  def _finished(self, inner) -> None:
    self.inflight -= 1
    self.sem.release()
    if not inner.cancelled():
      inner.exception()  # read here: a caller that left must not leave it "never retrieved"


class _Op:
  """Times one public call and appends its `io` event."""

  def __init__(self, io: "TaskIO", op: str, path: Any):
    self.io, self.op, self.path = io, op, path
    self.bytes = 0
    self.ok: bool | None = None
    self.extra: dict = {}
    self.t0 = time.monotonic()

  def __enter__(self) -> "_Op":
    return self

  def __exit__(self, exc_type, exc, tb) -> None:
    ok = exc_type is None if self.ok is None else bool(self.ok) and exc_type is None
    try:
      self.io.state.event(
          "io", op=self.op, path=state_mod.digest(str(self.path)), bytes=int(self.bytes),
          dur=round(time.monotonic() - self.t0, 3), ok=ok, **self.extra)
    except Exception:  # pylint: disable=broad-exception-caught
      pass  # logging never fails a call


class TaskIO:
  """File and command access to the task container for one task session."""

  def __init__(self, session, cfg, state):
    self.session, self.cfg, self.state = session, cfg, state
    limit = min(7, max(1, int(getattr(cfg, "max_inflight", 6) or 6)))
    gate = getattr(session, "_ple_gate", None)
    if not isinstance(gate, _Gate):
      gate = _Gate(limit)
      try:
        session._ple_gate = gate  # pylint: disable=protected-access
      except Exception:  # pylint: disable=broad-exception-caught
        pass
      self._limit_session(session, gate)
    self._gate = gate
    # set by the orchestrator (`io.clock = ctx.clock`): execs then end before the hard stop
    self.clock = None
    self._strays: set = set()  # best-effort cleanups still running
    self.task_workdir_writable = False
    self._workdir_lock = asyncio.Lock()
    self._find_printf: bool | None = None  # None: probe in the container
    self._mirror: dict = {}  # abs path -> {"key", "size", "local", "used"}
    self._mirror_locks: dict = {}
    self._tick = itertools.count(1)

  # ------------------------------------------------------------------ gate
  @staticmethod
  def _limit_session(session, gate: _Gate) -> None:
    """Routes a real Session's `request` through the gate (Relay, MCPClient)."""
    request = getattr(session, "request", None)
    if not callable(request):
      return  # a test double without the wire layer: `_call` takes the slot

    async def limited(kind, **fields):
      return await gate.run(lambda: request(kind, **fields))

    try:
      session.request = limited
      gate.wraps_request = True
    except Exception:  # pylint: disable=broad-exception-caught
      pass

  async def _call(self, factory):
    """One session call, counted once: by the wrapped `request`, or here."""
    if self._gate.wraps_request:
      return await factory()
    return await self._gate.run(factory)

  @property
  def inflight(self) -> int:
    return self._gate.inflight

  @property
  def peak_inflight(self) -> int:
    return self._gate.peak

  # ------------------------------------------------------------- raw calls
  def abspath(self, path: str) -> str:
    """`path` as the task container resolves it (relative to the workdir)."""
    path = str(path)
    if path.startswith("/"):
      return path
    return posixpath.join(getattr(self.session, "workdir", "/") or "/", path)

  def _timeout(self, timeout: Any) -> int:
    limits = getattr(self.session, "limits", None) or {}
    cap = taskbridge.positive_int(limits.get("exec_timeout_sec"), 600, taskbridge.MAX_TIMEOUT_SEC)
    want = taskbridge.positive_int(
        timeout, taskbridge.positive_int(getattr(self.cfg, "exec_timeout_sec", 120), 120), cap)
    left = None
    try:
      left = self.session.time_left()
    except Exception:  # pylint: disable=broad-exception-caught
      left = None
    if left is not None:
      want = min(want, int(left - EXEC_MARGIN_SEC))
    want = min(want, self._until_hard_stop(want))
    return max(1, want)

  def _until_hard_stop(self, want: int) -> int:
    """`want` cut to end before the harness's hard stop, when a clock is set.

    From the hard stop on (and without a clock) `want` comes back unchanged.
    """
    clock = getattr(self, "clock", None)
    if clock is None:
      return want
    try:
      left = clock.left()
      room = None if left is None else int(left - float(clock.hard_stop_sec) - EXEC_MARGIN_SEC)
    except Exception:  # pylint: disable=broad-exception-caught
      return want
    if room is None or room <= 0:
      return want
    return min(want, max(HARD_STOP_FLOOR_SEC, room))

  def _guard(self, apath: str) -> None:
    """Refuses a read under one of `state.meta["infra_guard_dirs"]`."""
    try:
      dirs = (getattr(self.state, "meta", None) or {}).get("infra_guard_dirs") or []
      if isinstance(dirs, str):
        dirs = [dirs]
      dirs = [posixpath.normpath(self.abspath(d)) for d in dirs if isinstance(d, str) and d.strip()]
    except Exception:  # pylint: disable=broad-exception-caught
      return
    here = posixpath.normpath(apath)
    for d in dirs:
      if here == d or here.startswith(d.rstrip("/") + "/"):
        raise TaskIOError(f"{apath}: {INFRA_REFUSAL}")

  def _later(self, coro) -> None:
    """Runs a best-effort cleanup on its own, so a cancelled caller is not held up."""
    async def quiet():
      try:
        await coro
      except (taskbridge.Cancelled, Exception):  # pylint: disable=broad-exception-caught
        pass
    try:
      task = asyncio.ensure_future(quiet())
    except RuntimeError:  # no running loop
      coro.close()
      return
    self._strays.add(task)
    task.add_done_callback(self._strays.discard)

  async def _exec(self, command: str, timeout: Any = None) -> ExecResult:
    """One exec under the gate. Never raises TaskError; Cancelled propagates."""
    try:
      seconds = self._timeout(timeout)
      result = await self._call(lambda: self.session.exec(command, timeout_sec=seconds))
    except taskbridge.Cancelled:
      raise
    except taskbridge.TaskError as exc:
      return ExecResult(-1, f"error: {exc}", False, False)
    except Exception as exc:  # pylint: disable=broad-exception-caught
      return ExecResult(-1, f"error: {type(exc).__name__}: {exc}", False, False)
    if not isinstance(result, dict):
      return ExecResult(-1, "error: the evaluator's answer was not a result", False, False)
    code = result.get("exit_code")
    if isinstance(code, bool) or not isinstance(code, int):
      code = -1
    output = result.get("output")
    return ExecResult(
        code, output if isinstance(output, str) else "",
        bool(result.get("truncated")), bool(result.get("timed_out")))

  async def _read_result(self, path: str) -> dict:
    """One read_file under the gate; raises TaskIOError unless it is ok."""
    try:
      result = await self._call(lambda: self.session.read_result(path))
    except taskbridge.Cancelled:
      raise
    except taskbridge.TaskError as exc:
      raise TaskIOError(f"could not read {path}: {exc}") from None
    if not isinstance(result, dict) or not result.get("ok"):
      why = result.get("error") if isinstance(result, dict) else None
      why = str(why or "the read failed")
      raise TaskIOError(why if path in why else f"could not read {path}: {why}")
    return result

  @staticmethod
  def _content(result: dict) -> bytes:
    try:
      return base64.b64decode(result.get("content_b64") or "")
    except (ValueError, TypeError):
      raise TaskIOError("the evaluator returned content that is not base64") from None

  async def _write(self, path: str, data: bytes, append: bool = False) -> int:
    """One write_file (taskbridge sends 4 MiB parts) under the gate."""
    size = await self._call(lambda: self.session.write_file(path, data, append=append))
    return size if isinstance(size, int) and not isinstance(size, bool) else -1

  # ------------------------------------------------------------------ exec
  async def sh(self, command: str, timeout: Any = None) -> ExecResult:
    """Runs `bash -c command` in the task workdir.

    `timeout` defaults to `cfg.exec_timeout_sec` and is clamped to the
    evaluator's limit and to the time left. A request the evaluator refuses
    comes back as `ExecResult(-1, "error: ...", False, False)`.
    """
    with _Op(self, "exec", command) as op:
      result = await self._exec(command, timeout)
      op.bytes = len(result.output)
      op.ok = result.exit_code == 0
      op.extra["code"] = result.exit_code
      return result

  async def sh_ok(self, command: str, timeout: Any = None) -> str:
    """`sh` that returns the output and raises TaskIOError on a non-zero exit."""
    result = await self.sh(command, timeout)
    if result.exit_code != 0 or result.timed_out:
      what = "timed out" if result.timed_out else f"exit {result.exit_code}"
      tail = result.output.strip()[-600:]
      raise TaskIOError(f"command failed ({what}): {tail}" if tail else f"command failed ({what})")
    return result.output

  # ------------------------------------------------------------------ read
  async def read_bytes(self, path: str, max_bytes: int | None = None) -> bytes:
    """Reads a whole file into memory. `max_bytes` refuses larger files.

    With `max_bytes` the size is checked before anything is transferred.
    Without it, files over READ_BYTES_MAX (256 MB) are refused: use
    `local_copy` for those (it streams to disk), or `read_head` for the start.
    """
    apath = self.abspath(path)
    with _Op(self, "read", path) as op:
      self._guard(apath)
      if max_bytes is not None:
        try:
          info = await self._stat(apath)
        except TaskIOError:
          info = None  # no answer: the read itself reports what is wrong
        if info is not None and info["is_file"] and info["size"] > max_bytes:
          raise TaskIOError(self._too_big(apath, info["size"], max_bytes))
        data = await self._fetch(apath, max_bytes=max_bytes)
      else:
        try:
          data = await self._fetch(apath, max_bytes=READ_BYTES_MAX)
        except _TooBig as exc:
          raise TaskIOError(
              f"{apath} is {exc.size} bytes, over the {READ_BYTES_MAX} bytes read into memory at once;"
              " use local_copy() for a copy on disk, or read_head() for its start") from None
      op.bytes = len(data)
      return data

  @staticmethod
  def _too_big(apath: str, size: int, max_bytes: int) -> str:
    return (f"{apath} is {size} bytes, over the {int(max_bytes)} bytes allowed here;"
            " read a part of it in the task container instead (head, tail, grep, sed -n)")

  async def read_head(self, path: str, n: int) -> bytes:
    """The first `n` bytes of a file (the whole file when it is shorter).

    `n` is at most READ_HEAD_MAX (10 MB). Only about `n` bytes are transferred.
    """
    apath = self.abspath(path)
    n = max(0, min(int(n), READ_HEAD_MAX))
    with _Op(self, "head", path) as op:
      self._guard(apath)
      info = await self._stat(apath)
      if info is None:
        raise TaskIOError(f"could not read {apath}: no such file or directory")
      if not info["is_file"]:
        raise TaskIOError(f"could not read {apath}: {'is a directory' if info['is_dir'] else 'not a regular file'}")
      if n == 0:
        return b""
      q = quote(apath)
      data = None
      if info["size"] <= n:
        data = (await self._fetch(apath, head_bytes=n))[:n]
      elif n <= FIND_INLINE_BYTES:
        result = await self._exec(
            f"echo {quote(MARK)}; head -c {n} -- {q} | base64 | tr -d '\\n'", 120)
        found = (result.output or "").rpartition(MARK)
        if found[1] and result.exit_code == 0 and not result.truncated:
          try:
            data = base64.b64decode("".join(found[2].split()), validate=True)
          except ValueError:
            data = None
      else:
        workdir = await self.ensure_task_workdir()
        if self.task_workdir_writable:
          name = f"{workdir}/.parts/{secrets.token_hex(6)}.head"
          qn = quote(name)
          try:
            made = await self._exec(
                f"mkdir -p -- {quote(posixpath.dirname(name))} && head -c {n} -- {q} > {qn}; wc -c < {qn}", 120)
            try:
              size = int(made.output.strip().splitlines()[-1])
            except (ValueError, IndexError):
              size = -1
            if size == n:
              data = self._content(await self._read_result(name))
          except TaskIOError:
            data = None
          except BaseException:
            self._later(self._exec(f"rm -f -- {qn}", 60))
            raise
          await self._exec(f"rm -f -- {qn}", 60)
      if data is None or len(data) != min(n, info["size"]):
        # the short way did not work: one plain read carries the first 10 MB
        data = self._content(await self._read_result(apath))[:n]
      op.bytes = len(data)
      return data

  async def read_text(self, path: str, max_chars: int | None = None) -> str:
    """Reads a file as UTF-8 (invalid bytes replaced), cut to `max_chars`."""
    apath = self.abspath(path)
    with _Op(self, "read", path) as op:
      self._guard(apath)
      head = None if max_chars is None else max(0, int(max_chars)) * 4 + 4
      try:
        data = await self._fetch(apath, head_bytes=head, cap_bytes=READ_BYTES_MAX)
      except _TooBig as exc:
        raise TaskIOError(
            f"{apath} is {exc.size} bytes, over the {READ_BYTES_MAX} bytes read into memory at once;"
            " use local_copy() for a copy on disk, or read_head() for its start") from None
      op.bytes = len(data)
      text = data.decode("utf-8", errors="replace")
      return text if max_chars is None else text[: max(0, int(max_chars))]

  async def _fetch(self, apath: str, dest: pathlib.Path | None = None,
                   max_bytes: int | None = None, head_bytes: int | None = None,
                   cap_bytes: int | None = None):
    """Fetches `apath` into memory (returns bytes) or into `dest` (returns size).

    `max_bytes` refuses a larger file outright; `cap_bytes` refuses it only
    when the whole of it would have to be assembled in memory.
    """
    first = await self._read_result(apath)
    content = self._content(first)
    size = first.get("size")
    if isinstance(size, bool) or not isinstance(size, int) or size < len(content):
      size = len(content)
    if max_bytes is not None and size > max_bytes:
      raise _TooBig(self._too_big(apath, size, max_bytes), size)
    if not first.get("truncated"):
      if dest is None:
        return content
      await asyncio.to_thread(dest.write_bytes, content)
      return len(content)
    if dest is None and head_bytes is not None and len(content) >= head_bytes:
      return content  # the caller wants only the start of the file
    if dest is None and cap_bytes is not None and size > cap_bytes:
      raise _TooBig(self._too_big(apath, size, cap_bytes), size)
    return await self._fetch_parts(apath, content, size, dest)

  async def _fetch_parts(self, apath: str, head: bytes, size: int, dest):
    """Reads the rest of a file past the single-read limit, part by part."""
    part = max(1, int(PART_BYTES))
    start = len(head) // part  # parts before this index are in `head` already
    count = -(-size // part)
    workdir = await self.ensure_task_workdir()
    if not self.task_workdir_writable:
      raise TaskIOError(
          f"{apath} is {size} bytes, over what one read returns, and no directory in the"
          " task container is writable for reading it in parts")
    stem = f"{workdir}/.parts/{secrets.token_hex(6)}"
    buf = bytearray(size) if dest is None else None
    fd = None if dest is None else os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    got = 0

    async def put(offset: int, data: bytes) -> None:
      nonlocal got
      if buf is not None:
        buf[offset:offset + len(data)] = data
      else:
        await asyncio.to_thread(os.pwrite, fd, data, offset)
      got += len(data)

    todo = iter(range(start, count))

    async def lane() -> None:
      prev = None
      for i in todo:
        name = f"{stem}.{i}"
        data = await self._read_part(apath, name, prev, i, part, min(part, size - i * part))
        prev = name
        await put(i * part, data)

    try:
      await put(0, head[: start * part])
      del head
      await _together([lane() for _ in range(max(1, min(PART_PARALLEL, count - start)))])
      if got != size:
        raise TaskIOError(f"{apath}: read {got} of {size} bytes (did the file change?)")
    finally:
      if fd is not None:
        os.close(fd)
      try:
        await self._exec(f"rm -f -- {quote(stem)}.*", 60)
      except taskbridge.Cancelled:
        pass  # nothing can be cleaned up after the cancel; the parts sit in the workdir
    return bytes(buf) if buf is not None else size

  async def _read_part(self, apath: str, name: str, prev: str | None, index: int,
                       part: int, expect: int) -> bytes:
    """Cuts part `index` of `apath` into `name` in the task container and reads it."""
    src, out = quote(apath), quote(name)
    command = (
        f"mkdir -p -- {quote(posixpath.dirname(name))} && "
        + (f"rm -f -- {quote(prev)} && " if prev else "")
        + f"dd if={src} of={out} bs={part} skip={index} count=1 2>/dev/null"
        f" || tail -c +{index * part + 1} -- {src} | head -c {part} > {out}; wc -c < {out}")
    problem = ""
    for _ in range(2):
      result = await self._exec(command)
      try:
        made = int(result.output.strip().splitlines()[-1])
      except (ValueError, IndexError):
        made = -1
      if made != expect:
        problem = (result.output.strip()[-200:] if result.exit_code == -1
                   else f"part {index} is {made} bytes, expected {expect}")
        continue
      reply = await self._read_result(name)
      data = self._content(reply)
      if len(data) == expect and not reply.get("truncated"):
        return data
      problem = f"part {index} came back as {len(data)} bytes, expected {expect}"
    raise TaskIOError(f"could not read {apath} in parts: {problem} (did the file change?)")

  # ----------------------------------------------------------------- write
  async def write_bytes(self, path: str, data: Any, verify: bool = True) -> dict:
    """Writes a whole file and checks what landed.

    Returns `{"size", "sha256", "verified"}` where `verified` is "sha256",
    "size" (no hashing tool and too large to read back) or "none"
    (`verify=False`). A failed write or a mismatch is retried once from the
    start; after that TaskIOError is raised, so a cut file is never silent.
    """
    data = _as_bytes(data)
    apath = self.abspath(path)
    with _Op(self, "write", path) as op:
      op.bytes = len(data)
      want = (hashlib.sha256(data).hexdigest() if len(data) < (4 << 20)
              else await asyncio.to_thread(lambda: hashlib.sha256(data).hexdigest()))
      problem = ""
      for attempt in (1, 2):
        op.extra["attempts"] = attempt
        self._mirror_drop(apath)
        try:
          reported = await self._put(apath, data)
        except taskbridge.Cancelled:
          raise
        except taskbridge.TaskError as exc:
          problem = f"the write failed: {exc}"
          continue
        if not verify:
          if reported in (-1, len(data)):
            return {"size": len(data), "sha256": want, "verified": "none"}
          problem = f"{reported} bytes landed, {len(data)} were sent"
          continue
        problem, how, stamp = await self._verify(apath, data, want)
        if not problem:
          if how == "sha256" and stamp:
            await self._mirror_seed(apath, data, stamp)
          return {"size": len(data), "sha256": want, "verified": how}
      raise TaskIOError(f"could not write {path}: {problem} (tried twice); the file there is not valid")

  async def _put(self, apath: str, data: bytes) -> int:
    """Transfers `data` to `apath`; large files go through a staging file."""
    if len(data) > STAGE_OVER:
      workdir = await self.ensure_task_workdir()
      if self.task_workdir_writable:
        stage = f"{workdir}/.stage/{secrets.token_hex(6)}"
        q, qs = quote(apath), quote(stage)
        try:
          await self._write(stage, data)
        except taskbridge.Cancelled:
          raise  # the session is over: nothing can be cleaned up
        except taskbridge.TaskError:
          await self._exec(f"rm -f -- {qs}", 60)  # no cut staging file left behind
          raise
        except BaseException:
          # the caller was cancelled (or something broke): the part still in
          # transfer lands first (the gate orders it), then the file goes
          self._later(self._exec(f"rm -f -- {qs}", 60))
          raise
        # `cat >` like the evaluator's own write: follows links, keeps the inode
        moved = await self._exec(
            f'mkdir -p -- "$(dirname -- {q})" && cat -- {qs} > {q}; rc=$?; rm -f -- {qs};'
            f' [ $rc = 0 ] && {{ stat -L -c %s -- {q} 2>/dev/null || echo -1; }}', 300)
        if moved.exit_code == 0:
          try:
            return int(moved.output.strip().splitlines()[-1])
          except (ValueError, IndexError):
            return -1
        if moved.timed_out or moved.exit_code == -1:
          self._later(self._exec(f"rm -f -- {qs}", 60))  # the command's own rm may not have run
        if moved.exit_code == -1:
          raise taskbridge.TaskError(moved.output)
        # the copy into place failed (odd permissions): write the path directly
    return await self._write(apath, data)

  async def _verify(self, apath: str, data: bytes, want: str):
    """Checks the file at `apath` against `data`: (problem, how, change stamp)."""
    result = await self._exec(
        f'p={quote(apath)}; {_SH_SIZE}; {_SH_HASH}; printf \'%s %s %s\\n\' {quote(MARK)} "$h" "$s"')
    line = _marked(result.output)
    fields = (line or "").split(None, 3)
    if result.exit_code != 0 or len(fields) < 3:
      return f"could not check the written file: {result.output.strip()[-200:]}", "", None
    digest, size_text, mtime = fields[0], fields[1], fields[2]
    stamp = f"{mtime} {fields[3] if len(fields) > 3 else '-'}"
    try:
      size = int(size_text)
    except ValueError:
      size = -1
    if size != len(data):
      return f"{size} bytes landed, {len(data)} were sent", "", None
    if _HEX64.fullmatch(digest):
      if digest != want:
        return "the content that landed differs from what was sent (sha256)", "", None
      return "", "sha256", stamp
    if len(data) > VERIFY_REREAD_MAX:
      return "", "size", stamp
    try:
      back = await self._fetch(apath)
    except TaskIOError as exc:
      return f"could not read the written file back: {exc}", "", None
    if back != data:
      return "the content that landed differs from what was sent", "", None
    return "", "sha256", stamp

  async def write_text(self, path: str, text: str, verify: bool = True) -> dict:
    return await self.write_bytes(path, str(text).encode("utf-8", errors="replace"), verify=verify)

  async def cleanup_staging(self) -> bool:
    """Clears the harness's transfer leftovers (`.stage`, `.parts`, listings).

    For the close phase. Never raises but for Cancelled; True when they are gone.
    """
    workdir = (self.state.task_workdir or "").rstrip("/")
    with _Op(self, "cleanup", workdir) as op:
      if self._strays:
        await asyncio.wait(list(self._strays), timeout=5)
      if not workdir or not self.task_workdir_writable:
        return True  # nothing was ever staged
      w = quote(workdir)
      result = await self._exec(
          f"w={w}; rm -rf -- \"$w/.stage\" \"$w/.parts\" \"$w\"/.find-* 2>/dev/null;"
          f" [ ! -e \"$w/.stage\" ] && [ ! -e \"$w/.parts\" ]", 60)
      op.ok = result.exit_code == 0
      return result.exit_code == 0

  async def append_text(self, path: str, text: str) -> int:
    """Appends UTF-8 text to a file; returns the file's new size (-1 unknown)."""
    data = str(text).encode("utf-8", errors="replace")
    apath = self.abspath(path)
    with _Op(self, "append", path) as op:
      op.bytes = len(data)
      self._mirror_drop(apath)
      try:
        return await self._write(apath, data, append=True)
      except taskbridge.Cancelled:
        raise
      except taskbridge.TaskError as exc:
        raise TaskIOError(f"could not append to {path}: {exc}") from None

  async def remove(self, path: str, recursive: bool = False) -> bool:
    """Removes one explicit path (no globbing). Returns True when it is gone.

    `recursive=True` is honoured only inside the harness's task workdir; a
    directory elsewhere is never removed. The check is made twice: on the
    path as written, and in the task container with links resolved, so a link
    inside the workdir cannot lead a recursive removal out of it.
    """
    apath = posixpath.normpath(self.abspath(path))
    with _Op(self, "remove", path) as op:
      workdir = (self.state.task_workdir or "").rstrip("/")
      task_root = posixpath.normpath(getattr(self.session, "workdir", "/") or "/")
      if apath in ("/", task_root) or (workdir and apath == workdir):
        raise TaskIOError(f"refusing to remove {apath}")
      if recursive and not (workdir and apath.startswith(workdir + "/")):
        raise TaskIOError(f"refusing to remove {apath} recursively: it is outside {workdir or 'the task workdir'}")
      self._mirror_drop(apath)
      q = quote(apath)
      if not recursive:
        result = await self._exec(f"rm -f -- {q} 2>&1; [ ! -e {q} ] && [ ! -L {q} ]", 60)
        op.ok = result.exit_code == 0
        return result.exit_code == 0
      # the parent directory with links resolved must lie in the resolved
      # workdir; the last name is removed as it is (a link goes, not its target)
      result = await self._exec(
          f'p={q}; w={quote(workdir)}; [ -e "$p" ] || [ -L "$p" ] || {{ echo {quote(MARK + " gone")}; exit 0; }};'
          ' rw=$(cd -P -- "$w" 2>/dev/null && pwd -P) || rw=;'
          ' rd=$(cd -P -- "$(dirname -- "$p")" 2>/dev/null && pwd -P) || rd=;'
          f' if [ -z "$rw" ] || [ -z "$rd" ]; then echo {quote(MARK + " unknown")}; exit 0; fi;'
          ' case "$rd/" in "$rw"/*) ;; *)'
          f' echo {quote(MARK + " outside")}; exit 0;; esac;'
          ' t="$rd/$(basename -- "$p")"; rm -rf -- "$t" 2>&1;'
          f' if [ ! -e "$t" ] && [ ! -L "$t" ]; then echo {quote(MARK + " gone")}; else echo {quote(MARK + " left")}; fi',
          60)
      verdict = _marked(result.output)
      if verdict in ("outside", "unknown"):
        op.ok = False
        raise TaskIOError(
            f"refusing to remove {apath} recursively: "
            + (f"with links resolved it is outside {workdir}" if verdict == "outside"
               else "its real location could not be checked"))
      op.ok = verdict == "gone"
      return verdict == "gone"

  # ------------------------------------------------------------------ stat
  async def _stat(self, apath: str) -> dict | None:
    """Stats a path; None when it does not exist; TaskIOError when unknown."""
    command = (
        f'p={quote(apath)}; l=0; [ -L "$p" ] && l=1; if [ -e "$p" ]; then'
        ' if [ -d "$p" ]; then t=d; elif [ -f "$p" ]; then t=f; else t=o; fi;'
        f' {_SH_SIZE}; printf \'%s %s %s %s\\n\' {quote(MARK)} "$t" "$l" "$s";'
        f" else printf '%s - %s\\n' {quote(MARK)} \"$l\"; fi")
    result = ExecResult(-1, "", False, False)
    for _ in range(2):  # one retry: a hiccup must not read as "missing"
      result = await self._exec(command, 60)
      line = _marked(result.output)
      if line is None:
        continue
      fields = line.split(None, 4)
      if fields and fields[0] == "-":
        return None
      if len(fields) >= 4:
        try:
          size, mtime = int(fields[2]), int(float(fields[3]))
        except ValueError:
          continue
        return {
            "size": size, "mtime": mtime, "is_file": fields[0] == "f", "is_dir": fields[0] == "d",
            "is_link": fields[1] == "1",
            # opaque change stamp (sub-second where the container's stat has it)
            "stamp": f"{fields[3]} {fields[4] if len(fields) > 4 else '-'}",
        }
    raise TaskIOError(f"could not stat {apath}: {result.output.strip()[-200:] or 'no answer'}")

  async def stat(self, path: str) -> dict | None:
    """`{"size","mtime","is_file","is_dir","is_link","stamp"}`, links followed.

    None when the path does not exist (a dangling link included) or when the
    task container gave no usable answer after one retry.
    """
    with _Op(self, "stat", path) as op:
      try:
        return await self._stat(self.abspath(path))
      except TaskIOError:
        op.ok = False
        return None

  async def exists(self, path: str) -> bool:
    return await self.stat(path) is not None

  async def sha256(self, path: str) -> str | None:
    """sha256 of a regular file, or None when it is missing or unreadable."""
    apath = self.abspath(path)
    with _Op(self, "sha256", path) as op:
      result = await self._exec(
          f'p={quote(apath)}; if [ ! -f "$p" ] || [ ! -r "$p" ]; then echo {quote(MARK + " missing")};'
          f' else {_SH_HASH}; echo {quote(MARK)} "$h"; fi')
      word = (_marked(result.output) or "").strip()
      if _HEX64.fullmatch(word):
        return word
      if word == "none":  # no hashing tool there: hash a copy here
        try:
          data = await self._fetch(apath, max_bytes=HASH_REREAD_MAX)
        except TaskIOError:
          op.ok = False
          return None
        op.bytes = len(data)
        return await asyncio.to_thread(lambda: hashlib.sha256(data).hexdigest())
      op.ok = False
      return None

  # ------------------------------------------------------------------ find
  async def find(self, root: str, max_depth: int = 6, limit: int = 5000,
                 prune: tuple | list = ()) -> FindResult:
    """Lists what is under `root`: `{"path","size","mtime","type"}` per entry.

    Paths are absolute; `root` itself is not listed; `max_depth=1` lists its
    direct children only.

    `type` is "f", "d", "l" (a link, not followed) or "o" (anything else).
    Entries are sorted by path; when more than `limit` exist the shallowest
    are kept and `result.truncated` is True. Directories named in `prune` are
    listed but not entered. Names with spaces, tabs or newlines are safe.
    Raises TaskIOError when the task container does not answer.
    """
    aroot = posixpath.normpath(self.abspath(root))
    limit = max(1, int(limit))
    with _Op(self, "find", root) as op:
      out = FindResult()
      depth = max(0, int(max_depth))
      names = [str(n) for n in (prune or ()) if str(n)]
      skip = ""
      if names:
        skip = " \\( " + " -o ".join(f"-name {quote(n)}" for n in names) + " \\) -prune"
      loop = (
          'for f do if [ -L "$f" ]; then t=l; elif [ -d "$f" ]; then t=d; elif [ -f "$f" ]; then t=f;'
          ' else t=o; fi; s=$(stat -c "%s %Y" -- "$f" 2>/dev/null) || s="0 0";'
          ' printf "%s\\t%s\\t%s\\t%s\\0" "$t" "${s% *}" "${s#* }" "$f"; done')
      probe = {None: "find \"$r\" -maxdepth 0 -printf '' >/dev/null 2>&1", True: "true",
               False: "false"}[self._find_printf]
      setup = (
          f"r={quote(aroot)}; [ -e \"$r\" ] || {{ echo {quote(MARK + ' nodir')}; exit 0; }};"
          f" if {probe}; then pf=1;"
          f" lst() {{ find -H \"$r\" -mindepth 1 -maxdepth {depth} -printf '%y\\t%s\\t%T@\\t%p\\0'{skip} 2>/dev/null; }};"
          f" else pf=0; lst() {{ find -H \"$r\" -mindepth 1 -maxdepth {depth} -exec sh -c {quote(loop)} sh {{}} +{skip}"
          " 2>/dev/null; }; fi; ")
      result = await self._exec(
          setup + f"x=$(lst | head -c {FIND_INLINE_BYTES + 1} | base64 | tr -d '\\n');"
          f" echo {quote(MARK)} ok $pf; echo \"$x\"")
      line = _marked(result.output)
      if line is None:
        raise TaskIOError(f"could not list {root}: {result.output.strip()[-200:] or 'no answer'}")
      if line.startswith("nodir"):
        out.error = "no such directory"
        op.ok = False
        return out
      if line.endswith(" 1") or line.endswith(" 0"):
        self._find_printf = line.endswith(" 1")
      payload = result.output.rpartition(MARK)[2].split("\n", 2)
      try:
        raw = base64.b64decode("".join(payload[1].split()) if len(payload) > 1 else "")
      except ValueError:
        raise TaskIOError(f"could not list {root}: the listing came back damaged") from None
      cut = False
      if len(raw) > FIND_INLINE_BYTES:  # a long listing: through a file, not the 100 KB exec reply
        cap = min(FIND_MAX_BYTES, max(FIND_INLINE_BYTES * 2, limit * 512))
        workdir = await self.ensure_task_workdir()
        if self.task_workdir_writable:
          name = f"{workdir}/.find-{secrets.token_hex(6)}"
          made = await self._exec(setup + f"lst | head -c {cap + 1} > {quote(name)}; echo {quote(MARK)} done")
          try:
            if _marked(made.output) is None:
              raise TaskIOError(f"could not list {root}: {made.output.strip()[-200:] or 'no answer'}")
            raw = await self._fetch(name)
          finally:
            try:
              await self._exec(f"rm -f -- {quote(name)}", 60)
            except taskbridge.Cancelled:
              pass
          cut = len(raw) > cap
        else:
          cut = True  # nowhere to put the long listing: keep the start of it
      op.bytes = len(raw)
      records = raw.split(b"\0")
      if records and records[-1]:
        cut = True  # the last record was cut in two
      entries = []
      for record in records[:-1]:
        fields = record.split(b"\t", 3)
        if len(fields) != 4:
          continue
        try:
          size, mtime = int(fields[1]), int(float(fields[2]))
        except ValueError:
          size, mtime = 0, 0
        kind = fields[0].decode("ascii", "replace")
        entries.append({
            "path": fields[3].decode("utf-8", errors="replace"), "size": size, "mtime": mtime,
            "type": kind if kind in ("f", "d", "l") else "o"})
      if len(entries) > limit:
        entries.sort(key=lambda e: (e["path"].count("/"), e["path"]))
        del entries[limit:]
        cut = True
      entries.sort(key=lambda e: e["path"])
      out.extend(entries)
      out.truncated = cut
      op.extra["entries"] = len(out)
      return out

  # ---------------------------------------------------------------- mirror
  def _mirror_local(self, apath: str) -> pathlib.Path:
    rel = posixpath.normpath("/" + apath).lstrip("/")
    return pathlib.Path(self.state.mirror) / rel if rel else pathlib.Path(self.state.mirror) / "_root"

  def _mirror_drop(self, apath: str) -> None:
    entry = self._mirror.pop(posixpath.normpath(apath), None)
    if entry:
      with contextlib.suppress(OSError):
        entry["local"].unlink()

  @staticmethod
  def _mirror_seal(local: pathlib.Path) -> int:
    """Makes a cached copy read-only; returns its mtime (ns) for the hit check."""
    with contextlib.suppress(OSError):
      os.chmod(local, 0o444)
    return local.stat().st_mtime_ns

  def _mirror_room(self, need: int, keep: str) -> None:
    """Evicts least-recently-used copies until `need` more bytes fit the cap."""
    cap = max(0, int(getattr(self.cfg, "mirror_cap_mb", 400))) << 20
    for key in [k for k, e in self._mirror.items() if not e["local"].is_file()]:
      del self._mirror[key]
    total = sum(e["size"] for k, e in self._mirror.items() if k != keep)
    for key, entry in sorted(self._mirror.items(), key=lambda kv: kv[1]["used"]):
      if total + need <= cap:
        break
      if key == keep:
        continue
      total -= entry["size"]
      self._mirror_drop(key)
      self.state.event("io", op="mirror_evict", path=state_mod.digest(key), bytes=entry["size"], dur=0, ok=True)

  def _mirror_place(self, local: pathlib.Path) -> None:
    """Makes room in the mirror tree for a file at `local`."""
    root = pathlib.Path(self.state.mirror)
    for parent in reversed(local.relative_to(root).parents):
      p = root / parent
      if p.is_symlink() or p.is_file():
        p.unlink()  # a file cached earlier where a directory is now
    if local.is_dir() and not local.is_symlink():
      shutil.rmtree(local, ignore_errors=True)
    local.parent.mkdir(parents=True, exist_ok=True)

  async def _mirror_seed(self, apath: str, data: bytes, stamp: str) -> None:
    """Keeps a verified write as the cached copy, so reading it back is free."""
    cap = max(0, int(getattr(self.cfg, "mirror_cap_mb", 400))) << 20
    if len(data) > cap:
      return
    key = posixpath.normpath(apath)
    local = self._mirror_local(key)
    try:
      self._mirror_room(len(data), key)
      self._mirror_place(local)
      with contextlib.suppress(OSError):
        local.unlink()  # an older copy is read-only
      await asyncio.to_thread(local.write_bytes, data)
      mtime_ns = self._mirror_seal(local)
    except OSError:
      return
    self._mirror[key] = {"key": (len(data), stamp), "size": len(data), "local": local,
                         "used": next(self._tick), "mtime_ns": mtime_ns}

  async def local_copy(self, path: str, refresh: bool = False) -> pathlib.Path:
    """A local copy of a task-container file, cached under `state.mirror`.

    The copy is reused while the file's size and change stamp stay the same.
    Files larger than `cfg.mirror_cap_mb` are refused with TaskIOError; the
    least recently used copies are evicted to stay under that cap.
    """
    key = posixpath.normpath(self.abspath(path))
    self._guard(key)
    lock = self._mirror_locks.setdefault(key, asyncio.Lock())
    async with lock:
      with _Op(self, "mirror", path) as op:
        info = await self._stat(key)
        if info is None:
          raise TaskIOError(f"{path}: no such file")
        if not info["is_file"]:
          raise TaskIOError(f"{path}: {'is a directory' if info['is_dir'] else 'not a regular file'}")
        cap_mb = max(0, int(getattr(self.cfg, "mirror_cap_mb", 400)))
        if info["size"] > cap_mb << 20:
          raise TaskIOError(
              f"{path} is {info['size']} bytes, over the {cap_mb} MB local cache;"
              " work on it inside the task container")
        want = (info["size"], info["stamp"])
        entry = self._mirror.get(key)
        local = self._mirror_local(key)
        if entry and not refresh and entry["key"] == want and entry["local"] == local:
          try:
            had = local.stat()
            # the local copy is as it was cached (nothing here rewrote it)
            hit = (local.is_file() and had.st_size == info["size"]
                   and had.st_mtime_ns == entry.get("mtime_ns"))
          except OSError:
            hit = False
          if hit:
            entry["used"] = next(self._tick)
            op.extra["hit"] = True
            return local
        op.extra["hit"] = False
        self._mirror.pop(key, None)
        part = local.with_name(local.name + ".part")
        try:
          self._mirror_room(info["size"], key)
          self._mirror_place(local)
          with contextlib.suppress(OSError):
            part.unlink()
          size = await self._fetch(key, dest=part)
          os.replace(part, local)
          mtime_ns = self._mirror_seal(local)
        except OSError as exc:
          raise TaskIOError(f"could not cache {path} locally: {exc}") from None
        finally:
          with contextlib.suppress(OSError):
            part.unlink()
        op.bytes = size
        # the file may have changed between the stat and the read: key by what was read
        stamp = info["stamp"] if size == info["size"] else ""
        self._mirror[key] = {"key": (size, stamp), "size": size, "local": local, "used": next(self._tick),
                             "mtime_ns": mtime_ns}
        return local

  # ------------------------------------------------------------------ http
  async def http(self, url: str, method: str = "POST", headers: dict | None = None,
                 body: bytes = b"", timeout_sec: Any = 120) -> dict:
    """An HTTP request from inside the task container to one of its MCP servers.

    Returns `{"status", "headers", "body" (bytes), "truncated"}`.
    """
    with _Op(self, "http", url) as op:
      body = bytes(body or b"")
      op.bytes = len(body)
      try:
        seconds = taskbridge.positive_int(timeout_sec, 120, taskbridge.MAX_TIMEOUT_SEC)
        reply = await self._call(lambda: self.session.http(
            url, method=method, headers=headers, body=body, timeout_sec=seconds))
      except taskbridge.Cancelled:
        raise
      except taskbridge.TaskError as exc:
        raise TaskIOError(f"http {method} failed: {exc}") from None
      op.extra["status"] = reply.get("status") if isinstance(reply, dict) else None
      return reply

  # --------------------------------------------------------------- workdir
  async def ensure_task_workdir(self) -> str:
    """Picks the harness's own directory inside the task container.

    Tries `cfg.task_workdir`, `$HOME/.ple-work`, `/var/tmp/ple`, then
    `<workdir>/.ple-work`; the first where `mkdir -p` and a write test succeed
    wins and is stored in `state.task_workdir`. Never raises for a container
    without a writable place: the configured directory is returned and
    `task_workdir_writable` stays False (the next call tries again).
    """
    async with self._workdir_lock:
      if self.task_workdir_writable and self.state.task_workdir:
        return self.state.task_workdir
      with _Op(self, "workdir", "") as op:
        root = getattr(self.session, "workdir", "/") or "/"
        first = self.abspath(str(getattr(self.cfg, "task_workdir", "") or "/tmp/ple"))
        last = posixpath.join(root, ".ple-work")
        command = (
            'try_dir() { [ -n "$2" ] || return 1; mkdir -p -- "$2" 2>/dev/null || return 1;'
            ' t="$2/.ple-write-test-$$"; { echo ok > "$t"; } 2>/dev/null || return 1; rm -f -- "$t";'
            f" printf '%s %s %s\\n' {quote(MARK)} \"$1\" \"$2\"; exit 0; }};"
            f" try_dir 0 {quote(first)}; [ -n \"$HOME\" ] && try_dir 1 \"$HOME/.ple-work\";"
            f" try_dir 2 {quote(WORKDIR_FALLBACK)}; try_dir 3 {quote(last)}; echo {quote(MARK + ' none')}")
        result = await self._exec(command, 60)
        line = _marked(result.output) or "none"
        index, _, shown = line.partition(" ")
        chosen = {"0": first, "1": shown.strip(), "2": WORKDIR_FALLBACK, "3": last}.get(index)
        if chosen:
          self.task_workdir_writable = True
          self.state.task_workdir = chosen.rstrip("/") or "/"
          op.extra["choice"] = int(index)
        else:
          op.ok = False
          if not self.state.task_workdir:
            self.state.task_workdir = first
        return self.state.task_workdir


async def _together(coros: list) -> None:
  """Runs coroutines concurrently; the first failure cancels the rest and is raised."""
  tasks = [asyncio.ensure_future(c) for c in coros]
  try:
    done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
    failed = [t.exception() for t in done if not t.cancelled() and t.exception() is not None]
    for exc in failed:
      if isinstance(exc, taskbridge.Cancelled):
        raise exc
    if failed:
      raise failed[0]
  finally:
    for t in tasks:
      if not t.done():
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
