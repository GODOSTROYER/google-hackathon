# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""python_run: execute model-written Python in the serve container.

The task container has no network and few libraries; the serve container has
the real ones. The model writes a script, this module runs it as a subprocess
of the harness (own process group, wall-clock timeout, address-space and
CPU-time limits, a minimal environment with no model credentials and no
proxy), and the script reaches the task container through a loopback HTTP
bridge that maps onto `ctx.io` (so every request shares the in-flight
semaphore, the mirror cache and the event log).

Bytes never travel over the bridge: both processes see the same filesystem,
so a download is "`ctx.io.local_copy`, here is the local path" and an upload
is "read this local file and `ctx.io.write_bytes` it".

Layout under `ctx.state.work` (the subprocess's cwd):
  scripts/NNN_<name>.py   every script ever run (the numbers ledger's provenance)
  logs/NNN_<name>.out     its merged stdout+stderr (capped)
  out/                    files the script means to publish
  tmp/                    TMPDIR; emptied by `cleanup_tmp`

Public API: `start(ctx)`, `stop(ctx)`, `specs(ctx)`, `cleanup_tmp(ctx)`,
`published(ctx)`, `set_read_only(ctx, flag)`, `child_env(ctx=None)`.

Optional `ctx.step_until` (seconds LEFT on the task clock at which the current
agent step must wrap up, the `until` of the agent loop): when set, a script's
time limit is capped to it, so the script's own result (its output so far and
its upload receipts) comes back instead of the loop's generic timeout.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import hashlib
import hmac
import json
import os
import posixpath
import re
import secrets
import shutil
import signal
import sys
import time
from pathlib import Path

from harness import tooling

RUNTIME_DIR = Path(__file__).resolve().parent.parent / "runtime"

MAX_PARALLEL = 2  # the serve container has 2 CPUs
THREAD_CAP = "2"
MIN_FREE_MB = 50  # below this (after cleaning tmp/) only short scripts run
TIDY_FREE_MB = 200  # below this tmp/ is emptied before a run
SMALL_SCRIPT_CHARS = 1500  # a script this short runs even when the disk is low
MAX_CODE_CHARS = 400_000
LOG_CAP = 16 << 20  # bytes of output written to the .out file before dropping the middle
LOGS_TOTAL_CAP = 200 << 20  # logs/*.out kept in all; the oldest go first
HEAD_KEEP = 64 << 10  # bytes of output kept in memory from the start ...
TAIL_KEEP = 256 << 10  # ... and from the end (holds the last traceback)
FILE_CAP = 512 << 20  # RLIMIT_FSIZE: one file a script writes
PUBLISH_CAP = 300 << 20  # largest file the bridge uploads
REQUEST_HEAD = 64 << 10
REQUEST_BODY = 8 << 20
CLOCK_MARGIN_SEC = 15.0
STEP_MARGIN_SEC = 5.0  # a script ends this long before its agent step does
READ_ONLY_ATTR = "_pyrun_read_only"  # on ctx, so an engine created later honours it
CHILD_NICE = 5  # scripts yield the CPU to the harness's event loop
# Make the harness process non-dumpable when the engine starts, so a script
# (same uid) cannot read the model credentials out of /proc/<harness>/environ
# or the harness's memory. Costs: no core dumps, no debugger attach.
HIDE_HARNESS_SECRETS = True
TRACEBACK = "Traceback (most recent call last):"

LIBRARIES = (
    "numpy, scipy, pandas, sympy, pint, networkx, shapely, matplotlib, openpyxl, "
    "python-docx, python-pptx, reportlab, pymupdf, ezdxf, ifcopenshell, lxml")

# Never handed to a script: model credentials and endpoints, and every proxy
# variable (no proxy = no network at all from the serve container).
_SECRET_ENV = re.compile(r"^(MODEL_|OPENAI_|ANTHROPIC_|GEMINI|GOOGLE_|VERTEX|AZURE_|AWS_)|PROXY|API_KEY|TOKEN|SECRET",
                         re.IGNORECASE)


# ------------------------------------------------------------------ helpers


def _session_cancelled_type():
  try:
    import taskbridge  # pylint: disable=import-outside-toplevel
    return taskbridge.Cancelled
  except Exception:  # pylint: disable=broad-exception-caught
    return None


def _is_session_cancel(exc) -> bool:
  kind = _session_cancelled_type()
  return kind is not None and isinstance(exc, kind)


def _session_is_cancelled(ctx) -> bool:
  event = getattr(ctx.session, "cancelled", None)
  try:
    return bool(event is not None and event.is_set())
  except Exception:  # pylint: disable=broad-exception-caught
    return False


def _free_mb(path) -> float:
  """Free megabytes on the filesystem holding `path` (a large number when unknown)."""
  try:
    return shutil.disk_usage(str(path)).free / (1 << 20)
  except OSError:
    return 1e9


def _size(n: int) -> str:
  if n < 1000:
    return f"{n} B"
  if n < 1_000_000:
    return f"{n / 1000:.1f} kB"
  return f"{n / 1_000_000:.1f} MB"


def _safe_name(value) -> str:
  name = re.sub(r"[^a-z0-9]+", "_", str(value or "").lower()).strip("_")[:40].strip("_")
  return name or "script"


def _positive_int(value, default: int, cap: int) -> int:
  number = 0.0
  if not isinstance(value, bool):
    with contextlib.suppress(TypeError, ValueError, OverflowError):
      number = float(value)
  if not 0 < number < float("inf"):
    number = default
  return int(max(1, min(number, cap)))


def _strip_fences(code: str) -> str:
  """Drops a markdown code fence wrapped around the whole script."""
  text = code.lstrip("﻿")
  stripped = text.strip()
  if stripped.startswith("```"):
    lines = stripped.split("\n")
    lines = lines[1:]
    if lines and lines[-1].strip() == "```":
      lines = lines[:-1]
    text = "\n".join(lines)
  return text if text.endswith("\n") else text + "\n"


def _kill_group(pid: int) -> None:
  """SIGKILLs the process group led by `pid` (the child and everything it spawned)."""
  if not pid or pid <= 1:
    return
  try:
    if pid == os.getpgrp():
      return
    os.killpg(pid, signal.SIGKILL)
  except OSError:
    pass


_hidden = False


def _hide_harness_secrets() -> bool:
  """Marks this process non-dumpable (Linux `prctl(PR_SET_DUMPABLE, 0)`), once.

  The whitelisted environment keeps credentials out of a script's own
  environment; this keeps a script from reading them from its parent instead
  (/proc/<pid>/environ and /proc/<pid>/mem then belong to root). Best effort.
  """
  global _hidden  # pylint: disable=global-statement
  if _hidden or not HIDE_HARNESS_SECRETS or not sys.platform.startswith("linux"):
    return _hidden
  try:
    import ctypes  # pylint: disable=import-outside-toplevel
    if ctypes.CDLL(None, use_errno=True).prctl(4, 0, 0, 0, 0) == 0:  # 4 = PR_SET_DUMPABLE
      _hidden = True
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  return _hidden


def child_env(ctx=None) -> dict:
  """The whitelisted environment for ANY child process of the harness.

  Never a copy of ours: no model credentials or endpoints and no proxy
  variables, so a child (and whoever can read its /proc entry) learns nothing
  and has no network. With `ctx`, HOME falls back to the run's working dir and
  TMPDIR points into it.
  """
  here = os.environ
  path = here.get("PATH") or "/usr/local/bin:/usr/bin:/bin"
  exe_dir = os.path.dirname(sys.executable)
  if exe_dir and exe_dir not in path.split(os.pathsep):
    path = exe_dir + os.pathsep + path
  work = ""
  with contextlib.suppress(Exception):
    work = str(ctx.state.work) if ctx is not None else ""
  home = here.get("HOME") or ""
  if not (home and os.path.isdir(home) and os.access(home, os.W_OK)):
    home = work or home or "/tmp"
  env = {
      "PATH": path,
      "HOME": home,
      "LANG": "C.UTF-8",
      "LC_ALL": "C.UTF-8",
      "PYTHONIOENCODING": "utf-8",
      "PYTHONDONTWRITEBYTECODE": "1",
      "PYTHONUNBUFFERED": "1",
      "PYTHONFAULTHANDLER": "1",
      "MPLBACKEND": "Agg",
      "OMP_NUM_THREADS": THREAD_CAP,
      "OPENBLAS_NUM_THREADS": THREAD_CAP,
      "MKL_NUM_THREADS": THREAD_CAP,
      "NUMEXPR_NUM_THREADS": THREAD_CAP,
  }
  if work:
    env["TMPDIR"] = os.path.join(work, "tmp")
  # Belt and braces: nothing that looks like a credential or a proxy gets out,
  # whatever the whitelist becomes later.
  return {k: v for k, v in env.items() if not _SECRET_ENV.search(k)}


async def _exited(proc) -> int:
  """Waits for the child itself to exit and returns its exit code.

  Not `proc.wait()`: asyncio completes that only once the output pipe is
  closed too, and anything the script left running keeps the pipe open.
  """
  delay = 0.005
  while proc.returncode is None:
    await asyncio.sleep(delay)
    delay = min(0.05, delay * 1.5)
  return proc.returncode


def _group_members(pgid: int) -> list:
  """Pids in process group `pgid`, the leader excluded (Linux /proc; else [])."""
  found = []
  try:
    names = os.listdir("/proc")
  except OSError:
    return found
  for name in names:
    if not name.isdigit() or int(name) == pgid:
      continue
    try:
      with open(f"/proc/{name}/stat", "rb") as f:
        fields = f.read().rsplit(b")", 1)[1].split()
      if int(fields[2]) == pgid:
        found.append(int(name))
    except (OSError, IndexError, ValueError):
      continue
  return found


def _run_processes(pid: int, run_id: str) -> list:
  """Every live pid that belongs to one script run, its leader excluded (Linux /proc).

  Three ways to belong: being in the leader's process group, descending from
  the leader, or carrying the run's `PLE_RUN_ID` in its environment (which
  still finds a process that left the group AND lost its parent).
  """
  if not sys.platform.startswith("linux"):
    return []
  try:
    names = [n for n in os.listdir("/proc") if n.isdigit()]
  except OSError:
    return []
  me = os.getpid()
  parents: dict = {}
  found: set = set()
  marker = f"PLE_RUN_ID={run_id}".encode() if run_id else b""
  for name in names:
    other = int(name)
    if other in (pid, me) or other <= 1:
      continue
    try:
      with open(f"/proc/{name}/stat", "rb") as f:
        fields = f.read().rsplit(b")", 1)[1].split()
      parents[other] = int(fields[1])
      if pid and int(fields[2]) == pid:
        found.add(other)
    except (OSError, IndexError, ValueError):
      continue
    if marker:
      try:
        with open(f"/proc/{name}/environ", "rb") as f:
          if marker in f.read(1 << 20).split(b"\0"):
            found.add(other)
      except OSError:
        pass
  grew = True
  while grew:  # descendants of the leader and of everything found so far
    grew = False
    for other, parent in parents.items():
      if other not in found and (parent == pid or parent in found):
        found.add(other)
        grew = True
  return sorted(found)


def _apply_limits(pid: int, memory_mb: int, cpu_sec: int) -> None:
  """Sets resource limits on the child from the parent side.

  Done with `prlimit` right after the spawn instead of a `preexec_fn`: Python
  code between fork and exec can deadlock in a process that has worker threads,
  and the harness has them (`asyncio.to_thread`). The limits are inherited by
  everything the script spawns.
  """
  try:
    import resource  # pylint: disable=import-outside-toplevel
  except ImportError:
    return
  if not hasattr(resource, "prlimit"):
    return
  wanted = [
      (resource.RLIMIT_AS, max(64, int(memory_mb)) << 20, max(64, int(memory_mb)) << 20),
      (resource.RLIMIT_CPU, int(cpu_sec), int(cpu_sec) + 5),
      (resource.RLIMIT_CORE, 0, 0),
      (resource.RLIMIT_FSIZE, FILE_CAP, FILE_CAP),
  ]
  for res, soft, hard in wanted:
    try:
      resource.prlimit(pid, res, (soft, hard))
    except (OSError, ValueError):
      pass
  # If the container runs out of memory, the kernel should pick the script,
  # never the harness.
  try:
    with open(f"/proc/{pid}/oom_score_adj", "w", encoding="ascii") as f:
      f.write("1000")
  except OSError:
    pass
  try:
    os.setpriority(os.PRIO_PROCESS, pid, CHILD_NICE)
  except (OSError, AttributeError):
    pass


def _snapshot(folder: Path, limit: int = 4000) -> dict:
  """{relative path: (size, mtime_ns)} of the files under `folder`."""
  seen: dict = {}
  try:
    for root, dirs, files in os.walk(folder):
      dirs.sort()
      for name in files:
        p = os.path.join(root, name)
        try:
          st = os.stat(p)
        except OSError:
          continue
        seen[os.path.relpath(p, folder)] = (st.st_size, st.st_mtime_ns)
        if len(seen) >= limit:
          return seen
  except OSError:
    pass
  return seen


def _largest(folder: Path, n: int = 6) -> list:
  """The `n` largest files under `folder`: [(relative path, bytes)]."""
  rows = [(rel, size) for rel, (size, _) in _snapshot(folder, 20000).items()]
  rows.sort(key=lambda r: -r[1])
  return rows[:n]


def _signal_name(code: int) -> str:
  try:
    return signal.Signals(-code).name
  except (ValueError, TypeError):
    return f"signal {-code}"


def clip_output(text: str, limit: int, note: str = "") -> str:
  """Clips `text` to about `limit` characters, keeping the LAST traceback whole.

  Without a traceback: head 60 %, tail 40 %. With one: as much of the head as
  fits, then the complete last traceback (its own middle is cut only when the
  traceback alone is longer than three quarters of the limit).
  """
  if limit <= 0 or len(text) <= limit:
    return text
  hint = f"; {note}" if note else ""

  def marker(cut: int) -> str:
    return f"\n[... {cut} characters cut{hint} ...]\n"

  # the markers count against the limit too
  room = max(200, limit - len(marker(len(text))))
  at = text.rfind(TRACEBACK)
  if at < 0:
    head = int(room * 0.6)
    tail = room - head
    return text[:head] + marker(len(text) - room) + text[-tail:]
  trace = text[at:]
  most = int(room * 0.75)
  if len(trace) > most:
    first = int(most * 0.3)
    last = most - first - len(marker(len(trace)))
    trace = trace[:first] + marker(len(trace) - first - last) + trace[-last:]
  head = max(0, room - len(trace))
  cut = at - head
  if cut <= 0:
    return text[:at] + trace
  return text[:head] + marker(cut) + trace


def _field(obj, name: str, default=None):
  if isinstance(obj, dict):
    return obj.get(name, default)
  return getattr(obj, name, default)


# ------------------------------------------------------------------- engine


@dataclasses.dataclass
class _Run:
  """One script execution."""
  run_id: str
  number: int
  name: str
  script: Path
  log: Path
  pid: int = 0
  proc: object = None
  reason: str = ""  # "", "timeout", "clock", "stopped", "cancelled"
  out_bytes: int = 0
  members: list = dataclasses.field(default_factory=list)  # what the script spawned, noted at the kill
  head: bytearray = dataclasses.field(default_factory=bytearray)
  tail: bytearray = dataclasses.field(default_factory=bytearray)
  published: list = dataclasses.field(default_factory=list)
  handlers: set = dataclasses.field(default_factory=set)  # bridge requests of this run still in flight
  saved: bool = True  # False: the disk was full, the script ran from memory


class Engine:
  """Per-task python_run engine: the bridge server, the slots and the children."""

  def __init__(self, ctx):
    self.ctx = ctx
    self.work = Path(ctx.state.work)
    self.scripts = self.work / "scripts"
    self.logs = self.work / "logs"
    self.out = self.work / "out"
    self.tmp = self.work / "tmp"
    self.mpl = self.work / ".mpl"
    self.token = secrets.token_urlsafe(24)
    self.url = ""
    self.published: list = []  # every upload of the task: {"path","size","sha256","script"}
    self._server = None
    self._handlers: set = set()
    self._slots = asyncio.Semaphore(MAX_PARALLEL)
    self._uploads = asyncio.Semaphore(2)
    self._active: dict = {}  # run_id -> _Run
    self._counter = 0
    self._session_cancelled = False

  @property
  def read_only(self) -> bool:
    """Kept on ctx, not here: an engine created after `set_read_only` honours it."""
    return bool(getattr(self.ctx, READ_ONLY_ATTR, False))

  @read_only.setter
  def read_only(self, flag) -> None:
    setattr(self.ctx, READ_ONLY_ATTR, bool(flag))

  # ---- lifecycle ----

  async def open(self) -> None:
    _hide_harness_secrets()
    for d in (self.scripts, self.logs, self.out, self.tmp, self.mpl):
      with contextlib.suppress(OSError):
        d.mkdir(parents=True, exist_ok=True)
    self._counter = max(self._counter, self._highest_number())
    if self._server is None:
      self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0, limit=REQUEST_HEAD)
      port = self._server.sockets[0].getsockname()[1]
      self.url = f"http://127.0.0.1:{port}"

  async def close(self) -> None:
    """Kills every running child and closes the bridge. Safe to call twice."""
    runs = list(self._active.values())
    for run in runs:
      run.reason = run.reason or "stopped"
      self._kill(run)
    server, self._server, self.url = self._server, None, ""
    if server is not None:
      with contextlib.suppress(Exception):
        server.close()
      for task in list(self._handlers):
        task.cancel()
      with contextlib.suppress(Exception):
        await asyncio.wait_for(server.wait_closed(), 2)
    for run in runs:
      if run.proc is not None:
        with contextlib.suppress(Exception):
          await asyncio.wait_for(_exited(run.proc), 3)

  def _highest_number(self) -> int:
    top = 0
    try:
      for entry in os.scandir(self.scripts):
        m = re.match(r"(\d+)_", entry.name)
        if m:
          top = max(top, int(m.group(1)))
    except OSError:
      pass
    return top

  def active(self) -> int:
    return len(self._active)

  @staticmethod
  def _kill(run: "_Run") -> None:
    """Kills everything a run started, noting the pids so they can be reaped.

    The process group first (one signal, no race), then whatever left the
    group: descendants and processes that carry the run's id.
    """
    if not run.pid:
      return
    strays = _run_processes(run.pid, run.run_id)
    for pid in _group_members(run.pid) + strays:
      if pid not in run.members:
        run.members.append(pid)
    _kill_group(run.pid)
    me = os.getpid()
    for pid in strays:
      if pid > 1 and pid != me:
        with contextlib.suppress(OSError):
          os.kill(pid, signal.SIGKILL)

  # ---- the bridge: loopback HTTP -> ctx.io ----

  async def _handle(self, reader, writer) -> None:
    task = asyncio.current_task()
    self._handlers.add(task)
    try:
      status, reply = await self._serve(reader)
      payload = json.dumps(reply, default=str).encode("utf-8")
      reason = {200: "OK", 400: "Bad Request", 401: "Unauthorized", 404: "Not Found",
                413: "Payload Too Large"}.get(status, "Error")
      head = (f"HTTP/1.1 {status} {reason}\r\nContent-Type: application/json\r\n"
              f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n")
      writer.write(head.encode("latin-1") + payload)
      await writer.drain()
    except asyncio.CancelledError:
      raise
    except Exception:  # pylint: disable=broad-exception-caught
      pass  # the script went away mid-request: nothing to tell it
    finally:
      self._handlers.discard(task)
      with contextlib.suppress(Exception):
        writer.close()

  async def _serve(self, reader) -> tuple:
    try:
      head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 30)
    except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError):
      return 400, {"ok": False, "error": "malformed request"}
    lines = head[:-4].decode("latin-1").split("\r\n")
    parts = lines[0].split(" ")
    if len(parts) != 3 or parts[0].upper() != "POST" or not parts[1].startswith("/v1/"):
      return 404, {"ok": False, "error": "unknown route"}
    headers = {}
    for line in lines[1:]:
      key, sep, value = line.partition(":")
      if sep:
        headers[key.strip().lower()] = value.strip()
    given = headers.get("authorization", "")
    if not hmac.compare_digest(given.encode("latin-1", "replace"), f"Bearer {self.token}".encode()):
      return 401, {"ok": False, "error": "bad token"}
    length = headers.get("content-length", "0")
    if not length.isdigit() or int(length) > REQUEST_BODY:
      return 413, {"ok": False, "error": "request body missing or too large"}
    try:
      body = await asyncio.wait_for(reader.readexactly(int(length)), 60)
      fields = json.loads(body or b"{}")
    except (asyncio.IncompleteReadError, asyncio.TimeoutError, ValueError):
      return 400, {"ok": False, "error": "the body is not a JSON object"}
    if not isinstance(fields, dict):
      return 400, {"ok": False, "error": "the body is not a JSON object"}
    # A request belongs to the script that made it and ends with that script.
    run = self._active.get(str(fields.get("run") or ""))
    if run is None:
      return 200, {"ok": False, "kind": "error", "error": "the script this request came from is no longer running"}
    task = asyncio.current_task()
    run.handlers.add(task)
    try:
      return 200, await self._operate(parts[1][4:], fields)
    finally:
      run.handlers.discard(task)

  def _abs(self, path) -> str:
    """A task-container path as the bridge accepts it: absolute and normalised."""
    if not isinstance(path, str) or not path.strip():
      raise ValueError("a path is a non-empty string")
    path = path.strip()
    if not path.startswith("/"):
      path = posixpath.join(self.ctx.workdir or "/", path)
    return posixpath.normpath(path)

  async def _operate(self, op: str, f: dict) -> dict:
    io = self.ctx.io
    if io is None:
      return {"ok": False, "kind": "error", "error": "the task bridge is not available in this run"}
    try:
      if op == "sh":
        if self.read_only:
          return {"ok": False, "kind": "read_only",
                  "error": "this step may not run commands in the task container from a script: inspect it with "
                           "T.local, T.find, T.ls, T.stat and T.read_text / T.read_bytes instead"}
        command = f.get("command")
        if not isinstance(command, str) or not command.strip():
          raise ValueError("command must be a non-empty string")
        timeout = _positive_int(f.get("timeout"), 120, 600)
        res = await io.sh(command, timeout=timeout)
        return {"ok": True, "exit_code": int(_field(res, "exit_code", -1)),
                "output": str(_field(res, "output", "") or ""),
                "truncated": bool(_field(res, "truncated", False)),
                "timed_out": bool(_field(res, "timed_out", False))}
      if op == "stat":
        info = await io.stat(self._abs(f.get("path")))
        keep = ("size", "mtime", "is_file", "is_dir", "is_link")
        return {"ok": True, "stat": {k: info.get(k) for k in keep} if isinstance(info, dict) else None}
      if op == "find":
        rows = await io.find(self._abs(f.get("root")), max_depth=_positive_int(f.get("max_depth"), 6, 32))
        keep = ("path", "size", "mtime", "type")
        return {"ok": True, "truncated": bool(getattr(rows, "truncated", False)),
                "entries": [{k: r.get(k) for k in keep} for r in rows or [] if isinstance(r, dict)]}
      if op == "local":
        return await self._local(io, self._abs(f.get("path")), bool(f.get("refresh")))
      if op == "publish":
        return await self._publish(io, f)
      return {"ok": False, "kind": "error", "error": f"unknown operation {op!r}"}
    except asyncio.CancelledError:
      raise
    except Exception as exc:  # pylint: disable=broad-exception-caught
      if _is_session_cancel(exc):
        self._on_session_cancel()
        return {"ok": False, "kind": "cancelled", "error": "the task was cancelled"}
      return {"ok": False, "kind": "error", "error": f"{type(exc).__name__}: {exc}"[:2000]}

  async def _local(self, io, path: str, refresh: bool) -> dict:
    try:
      local = await io.local_copy(path, refresh=refresh)
    except asyncio.CancelledError:
      raise
    except Exception as exc:  # pylint: disable=broad-exception-caught
      if _is_session_cancel(exc):
        raise
      # Say precisely what is wrong with the path; the copy error is the fallback.
      info = None
      with contextlib.suppress(Exception):
        info = await io.stat(path)
      if info is None:
        return {"ok": False, "kind": "not_found", "error": f"{path}: no such file in the task container"}
      if info.get("is_dir"):
        return {"ok": False, "kind": "is_dir", "error": f"{path} is a folder: list it with T.ls or T.find"}
      return {"ok": False, "kind": "error", "error": f"{type(exc).__name__}: {exc}"[:2000]}
    size = -1
    with contextlib.suppress(OSError):
      size = os.path.getsize(local)
    # The copy is the harness's cache too: an accidental open(path, "w") fails
    # instead of making the cache differ from the task container.
    with contextlib.suppress(OSError):
      os.chmod(local, 0o444)
    return {"ok": True, "local": str(local), "size": size}

  async def _publish(self, io, f: dict) -> dict:
    if self.read_only:
      return {"ok": False, "kind": "read_only",
              "error": "this step may not change the task container: report what should change instead"}
    remote = self._abs(f.get("remote"))
    local = f.get("local")
    if not isinstance(local, str) or not os.path.isfile(local):
      return {"ok": False, "kind": "error", "error": f"no local file {local!r} to publish"}
    size = os.path.getsize(local)
    if size > PUBLISH_CAP:
      return {"ok": False, "kind": "error",
              "error": f"{_size(size)} is over the {_size(PUBLISH_CAP)} one upload carries: split or compress it"}

    def load():
      data = Path(local).read_bytes()
      return data, hashlib.sha256(data).hexdigest()

    async with self._uploads:
      data, sha = await asyncio.to_thread(load)
      res = await io.write_bytes(remote, data, verify=True)
    landed = _field(res, "size", None)
    if isinstance(landed, int) and landed != len(data):
      return {"ok": False, "kind": "error",
              "error": f"{remote} holds {landed} bytes after the upload, expected {len(data)}"}
    there = _field(res, "sha256", None)
    if isinstance(there, str) and there and there != sha:
      return {"ok": False, "kind": "error", "error": f"{remote}: content differs after the upload (hash mismatch)"}
    receipt = {"path": remote, "size": len(data), "sha256": sha}
    run = self._active.get(str(f.get("run") or ""))
    row = {**receipt, "script": run.script.name if run else ""}
    self.published.append(row)
    del self.published[:-2000]
    if run is not None:
      run.published.append(receipt)
    return {"ok": True, **receipt}

  def _on_session_cancel(self) -> None:
    self._session_cancelled = True
    for run in list(self._active.values()):
      run.reason = run.reason or "cancelled"
      self._kill(run)

  # ---- running one script ----

  def env(self, run: _Run) -> dict:
    """The complete environment of a script: a whitelist, never a copy of ours."""
    env = child_env(self.ctx)
    env.update({
        "TMPDIR": str(self.tmp),
        "PYTHONPATH": os.pathsep.join([str(RUNTIME_DIR), str(self.work)]),
        "MPLCONFIGDIR": str(self.mpl),
        "PLE_WORK": str(self.work),
        "PLE_MIRROR": str(self.ctx.state.mirror),
        "PLE_TASK_WORKDIR": str(self.ctx.workdir or ""),
        "PLE_RUN_ID": run.run_id,
    })
    if self.url:
      env["PLE_BRIDGE_URL"] = self.url
      env["PLE_BRIDGE_TOKEN"] = self.token
    # (The bridge token is ours; everything else passes the secret filter again.)
    return {k: v for k, v in env.items() if k == "PLE_BRIDGE_TOKEN" or not _SECRET_ENV.search(k)}

  async def _pump(self, run: _Run) -> None:
    """Drains the child's output into the log file and the in-memory head and tail."""
    stream = run.proc.stdout
    written = 0
    dropped_tail = bytearray()  # what did not fit in the file, newest LOG tail
    f = None
    with contextlib.suppress(OSError):
      f = open(run.log, "wb")  # pylint: disable=consider-using-with
    try:
      while True:
        chunk = await stream.read(65536)
        if not chunk:
          break
        run.out_bytes += len(chunk)
        if len(run.head) < HEAD_KEEP:
          take = HEAD_KEEP - len(run.head)
          run.head += chunk[:take]
          rest = chunk[take:]
        else:
          rest = chunk
        if rest:
          run.tail += rest
          if len(run.tail) > TAIL_KEEP:
            del run.tail[:-TAIL_KEEP]
        if f is not None:
          part = chunk[:max(0, LOG_CAP - written)]
          if part:
            try:
              f.write(part)
              written += len(part)
            except OSError:
              with contextlib.suppress(OSError):
                f.close()
              f = None
          if len(part) < len(chunk):
            dropped_tail += chunk[len(part):]
            if len(dropped_tail) > TAIL_KEEP:
              del dropped_tail[:-TAIL_KEEP]
    finally:
      if f is not None:
        with contextlib.suppress(OSError):
          if run.out_bytes > written:
            gone = run.out_bytes - written - len(dropped_tail)
            f.write(f"\n[... {gone} bytes of output dropped ...]\n".encode() + bytes(dropped_tail))
          f.close()

  def _captured(self, run: _Run) -> str:
    """The output as text: all of it when small, else head + gap note + tail."""
    gap = run.out_bytes - len(run.head) - len(run.tail)
    head = bytes(run.head).decode("utf-8", "replace")
    tail = bytes(run.tail).decode("utf-8", "replace")
    if gap > 0:
      return f"{head}\n[... {gap} bytes of output not shown ...]\n{tail}"
    return head + tail

  async def run(self, code: str, name: str, timeout: int, clock_capped: bool) -> tooling.ToolResult:
    ctx = self.ctx
    self._counter += 1
    number = self._counter
    stem = f"{number:03d}_{name}"
    run = _Run(run_id=secrets.token_hex(8), number=number, name=name,
               script=self.scripts / f"{stem}.py", log=self.logs / f"{stem}.out")
    self._prune_logs()
    problem = self._save(run, code)
    if problem is not None:
      # The disk is full, most likely. Free what is ours to free and try again;
      # then a SHORT script still runs, from memory, so the model can delete files.
      cleanup_tmp(ctx)
      self._prune_logs(keep=0)
      problem = self._save(run, code)
    if problem is not None:
      run.saved = False
      with contextlib.suppress(OSError):
        run.script.unlink()
      if len(code) > SMALL_SCRIPT_CHARS:
        rows = ", ".join(f"{rel} ({_size(size)})" for rel, size in _largest(self.work)) or "none"
        return tooling.ToolResult(
            f"error: could not save the script in the sandbox ({type(problem).__name__}: {problem}): the sandbox "
            f"disk is full, so it was not run. Largest files in the working dir: {rows}. First call python_run "
            f"with a short script (under {SMALL_SCRIPT_CHARS} characters, it runs without being saved) that "
            "deletes the files you no longer need (os.remove / shutil.rmtree), then run this one again.", ok=False)
    before = _snapshot(self.out)
    started = time.monotonic()
    target = [str(run.script)] if run.saved else ["-c", code]
    try:
      proc = await asyncio.create_subprocess_exec(
          sys.executable, "-u", *target,
          cwd=str(self.work), env=self.env(run),
          stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
          stderr=asyncio.subprocess.STDOUT, start_new_session=True)
    except OSError as exc:
      return tooling.ToolResult(f"error: could not start Python ({type(exc).__name__}: {exc})", ok=False)
    run.proc, run.pid = proc, proc.pid
    _apply_limits(proc.pid, ctx.cfg.python_memory_mb, timeout * int(THREAD_CAP) + 30)
    self._active[run.run_id] = run
    pump = asyncio.ensure_future(self._pump(run))
    waiter = asyncio.ensure_future(_exited(proc))
    watch = None
    cancelled_event = getattr(ctx.session, "cancelled", None)
    if isinstance(cancelled_event, asyncio.Event):
      watch = asyncio.ensure_future(cancelled_event.wait())
    seconds = 0.0
    try:
      done, _ = await asyncio.wait(
          {t for t in (waiter, watch) if t is not None}, timeout=timeout,
          return_when=asyncio.FIRST_COMPLETED)
      seconds = time.monotonic() - started
      if waiter not in done:
        if watch is not None and watch in done:
          run.reason = run.reason or "cancelled"
        else:
          run.reason = run.reason or ("clock" if clock_capped else "timeout")
    finally:
      # Runs on every path, cancellation included: nothing the script started
      # survives it. The kill is synchronous; the reaping is shielded.
      self._kill(run)
      if watch is not None:
        watch.cancel()
      finish = asyncio.ensure_future(self._finish(run, waiter, pump))
      with contextlib.suppress(asyncio.TimeoutError):
        await asyncio.wait_for(asyncio.shield(finish), 10)
    code_exit = proc.returncode
    if self._session_cancelled or run.reason == "cancelled" or _session_is_cancelled(ctx):
      kind = _session_cancelled_type()
      if kind is not None:
        raise kind()
    return self._result(run, code, code_exit, seconds, timeout, before)

  def _save(self, run: _Run, code: str):
    """Writes the script file; returns None, or the OSError that stopped it."""
    try:
      for d in (self.scripts, self.logs, self.tmp, self.out):
        d.mkdir(parents=True, exist_ok=True)
      run.script.write_text(code, encoding="utf-8", errors="replace")
    except OSError as exc:
      return exc
    return None

  def _prune_logs(self, keep: int | None = None) -> int:
    """Deletes the oldest logs/*.out until at most `keep` bytes (default LOGS_TOTAL_CAP) stay.

    Returns the bytes freed. The log of a script that is still running is never touched.
    """
    keep = LOGS_TOTAL_CAP if keep is None else keep
    busy = {str(r.log) for r in self._active.values()}
    rows = []
    try:
      for entry in os.scandir(self.logs):
        if entry.name.endswith(".out") and entry.path not in busy and entry.is_file(follow_symlinks=False):
          st = entry.stat(follow_symlinks=False)
          rows.append((st.st_mtime_ns, entry.name, st.st_size, entry.path))
    except OSError:
      return 0
    total = sum(r[2] for r in rows)
    freed = 0
    for _, _, size, path in sorted(rows):
      if total - freed <= keep:
        break
      with contextlib.suppress(OSError):
        os.unlink(path)
        freed += size
    return freed

  async def _finish(self, run: _Run, waiter, pump) -> None:
    """Reaps the child, completes the log, releases the run. Never raises."""
    try:
      # What the script asked of the task container ends with it: nothing it
      # queued may start, or go on in steps, after its result was returned.
      for task in list(run.handlers):
        task.cancel()
      with contextlib.suppress(Exception):
        await asyncio.wait_for(asyncio.shield(waiter), 5)
      # The group is dead, so the pipe is at EOF unless something left the
      # group and kept it open: what the script wrote is drained in moments,
      # and nobody waits for the stranger.
      try:
        await asyncio.wait_for(pump, 2)
      except (asyncio.TimeoutError, Exception):  # pylint: disable=broad-exception-caught
        pump.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
          await pump
        with contextlib.suppress(Exception):
          run.proc._transport.close()  # pylint: disable=protected-access
      # once more: what was mid-fork at the kill, or left the group in between
      late = [pid for pid in _run_processes(run.pid, run.run_id) if pid not in run.members]
      me = os.getpid()
      for pid in late:
        if pid > 1 and pid != me:
          with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)
      run.members.extend(late)
      await self._reap(run.members)
    finally:
      self._active.pop(run.run_id, None)
      if not waiter.done():
        waiter.cancel()

  @staticmethod
  async def _reap(pids: list) -> None:
    """Collects killed processes the script left behind, when they became ours.

    When the harness is PID 1 of its container (or a subreaper), orphans are
    re-parented to it and would stay zombies, each holding one of the
    container's few pids. Waiting for these exact pids cannot take an exit
    status away from asyncio's own child watcher.
    """
    left = [(pid, 0) for pid in pids]
    for _ in range(6):
      if not left:
        return
      again = []
      for pid, misses in left:
        try:
          if os.waitpid(pid, os.WNOHANG)[0] == 0:
            again.append((pid, misses))  # ours, still dying
        except ChildProcessError:
          if misses < 1:
            again.append((pid, misses + 1))  # not ours (yet): look once more
        except OSError:
          pass
      left = again
      if left:
        await asyncio.sleep(0.05)

  def _result(self, run: _Run, code: str, exit_code, seconds: float, timeout: int, before: dict) -> tooling.ToolResult:
    ctx = self.ctx
    cfg = ctx.cfg
    text = self._captured(run).replace(str(self.work) + os.sep, "")
    ref = f"scripts/{run.script.name}" if run.saved else "script not saved (the sandbox disk is full)"
    log_ref = f"logs/{run.log.name}"
    max_sec = cfg.python_max_timeout_sec
    hints = []
    if run.reason == "timeout":
      head = f"timeout: killed after {seconds:.0f} s (limit {timeout} s) · {ref}"
      hints.append(f"hint: split the work, save intermediate results under the working dir, or raise "
                   f"timeout_sec (max {max_sec}).")
    elif run.reason == "clock":
      head = f"stopped after {seconds:.0f} s: no more time is left for this script in this step · {ref}"
    elif run.reason == "stopped":
      head = f"stopped after {seconds:.0f} s: the step ended and the script was killed · {ref}"
    elif exit_code is None:
      head = f"killed after {seconds:.1f} s: the script did not exit · {ref}"
    elif exit_code < 0:
      sig = _signal_name(exit_code)
      head = f"exit code {exit_code} ({seconds:.1f} s) killed by {sig} · {ref}"
      if sig == "SIGKILL":
        hints.append("hint: the sandbox ran short of memory, most likely: process the data in smaller pieces.")
      elif sig == "SIGXCPU":
        hints.append("hint: the CPU-time limit was reached: make the computation cheaper.")
      elif sig in ("SIGSEGV", "SIGBUS", "SIGABRT"):
        hints.append("hint: a native library crashed: try a different call or library for this step.")
    else:
      head = f"exit code {exit_code} ({seconds:.1f} s) · {ref}"
    lowered_tail = text[-3000:]
    if "MemoryError" in lowered_tail:
      hints.append(f"hint: the script hit the {cfg.python_memory_mb} MB memory limit: use smaller arrays or chunks.")
    missing = re.search(r"ModuleNotFoundError: No module named '([^']+)'", lowered_tail)
    if missing:
      hints.append(f"hint: {missing.group(1)} is not installed and nothing can be installed (no network). "
                   f"Available: {LIBRARIES}.")
    footer = list(hints)
    after = _snapshot(self.out)
    changed = sorted(rel for rel, sig in after.items() if before.get(rel) != sig)
    if changed:
      shown = ", ".join(f"{rel} ({_size(after[rel][0])})" for rel in changed[:12])
      more = f", +{len(changed) - 12} more" if len(changed) > 12 else ""
      local_only = "" if run.published else " [sandbox only: T.publish(local, remote) puts a file in the task container]"
      footer.append(f"out/: {shown}{more}{local_only}")
    if run.published:
      latest = {}
      for r in run.published:
        latest[r["path"]] = r
      rows = list(latest.values())
      shown = ", ".join(f"{r['path']} ({_size(r['size'])})" for r in rows[:12])
      more = f", +{len(rows) - 12} more" if len(rows) > 12 else ""
      footer.append(f"published: {shown}{more}")
    limit = cfg.raw_result_chars if cfg.context_policy == "raw" else cfg.tool_result_chars
    fixed = len(head) + sum(len(x) + 1 for x in footer) + 1
    body = clip_output(text.rstrip("\n"), max(800, limit - fixed),
                       f"full output saved at {log_ref}: grep or slice it with python_run")
    if not body.strip():
      body = "(no output: print the values you need)" if exit_code == 0 else "(no output)"
    ok = exit_code == 0 and not run.reason
    with contextlib.suppress(Exception):
      ctx.state.event(
          "python_run", n=run.number, name=run.name, exit=exit_code, reason=run.reason,
          sec=round(seconds, 1), out_bytes=run.out_bytes, code_chars=len(code),
          code_digest=hashlib.sha256(code.encode("utf-8", "replace")).hexdigest()[:12],
          files=len(changed), published=len(run.published))
    return tooling.ToolResult("\n".join([head, body, *footer]), ok=ok, full_path=str(run.log))


# --------------------------------------------------------------- public API


def _engine(ctx) -> Engine | None:
  if isinstance(ctx.relay, Engine):
    return ctx.relay
  other = getattr(ctx, "_pyrun_engine", None)
  return other if isinstance(other, Engine) else None


async def _ensure(ctx) -> Engine:
  eng = _engine(ctx)
  if eng is None:
    eng = Engine(ctx)
    if ctx.relay is None:
      ctx.relay = eng
    else:  # something else lives on ctx.relay: keep ours beside it
      setattr(ctx, "_pyrun_engine", eng)
  await eng.open()
  return eng


async def start(ctx) -> None:
  """Prepares the engine for a task: folders and the bridge. Idempotent, never raises."""
  try:
    await _ensure(ctx)
  except Exception as exc:  # pylint: disable=broad-exception-caught
    if _is_session_cancel(exc):
      raise
    with contextlib.suppress(Exception):
      ctx.state.event("python_run_start_failed", error=type(exc).__name__)


async def stop(ctx) -> None:
  """Kills running scripts, closes the bridge, empties tmp/. Idempotent, never raises."""
  eng = _engine(ctx)
  if eng is None:
    return
  try:
    await eng.close()
  except Exception as exc:  # pylint: disable=broad-exception-caught
    if _is_session_cancel(exc):
      raise
  with contextlib.suppress(Exception):
    cleanup_tmp(ctx, force=True)


def cleanup_tmp(ctx, force: bool = False) -> int:
  """Empties `work/tmp`; returns the bytes freed. Skipped while a script runs unless `force`."""
  eng = _engine(ctx)
  tmp = Path(ctx.state.work) / "tmp"
  if eng is not None and eng.active() and not force:
    return 0
  freed = 0
  try:
    entries = list(os.scandir(tmp))
  except OSError:
    return 0
  for entry in entries:
    try:
      if entry.is_dir(follow_symlinks=False):
        freed += sum(size for size, _ in _snapshot(Path(entry.path), 100000).values())
        shutil.rmtree(entry.path, ignore_errors=True)
      else:
        freed += entry.stat(follow_symlinks=False).st_size
        os.unlink(entry.path)
    except OSError:
      pass
  return freed


def published(ctx) -> list:
  """Every file scripts uploaded in this task: [{"path","size","sha256","script"}], oldest first."""
  eng = _engine(ctx)
  return list(eng.published) if eng is not None else []


def set_read_only(ctx, flag: bool = True) -> None:
  """While set, scripts cannot change the task container.

  Uploads (T.publish, T.write_*, T.publish_dir) and T.sh are refused with
  PermissionError; T.local, T.read_*, T.stat, T.exists, T.ls and T.find work.
  The flag lives on `ctx`, so it also binds an engine created afterwards.
  """
  setattr(ctx, READ_ONLY_ATTR, bool(flag))


def _time_budget(ctx, requested) -> tuple:
  """(seconds this script may run, whether the task clock shortened it). 0 = no time."""
  cfg = ctx.cfg
  timeout = _positive_int(requested, cfg.python_timeout_sec, cfg.python_max_timeout_sec)
  left = None
  with contextlib.suppress(Exception):
    left = ctx.clock.left()
  if left is None:
    return timeout, False
  room = left - float(getattr(ctx.clock, "hard_stop_sec", 0.0) or 0.0) - CLOCK_MARGIN_SEC
  until = getattr(ctx, "step_until", None)  # seconds LEFT at which the agent step wraps up
  if isinstance(until, (int, float)) and not isinstance(until, bool) and until == until:
    room = min(room, left - float(until) - STEP_MARGIN_SEC)
  if room < 3:
    return 0, True
  if room < timeout:
    return int(room), True
  return timeout, False


def _disk_gate(ctx, eng: Engine, code: str) -> str | None:
  """None when the script may run, else the error to return."""
  free = _free_mb(ctx.state.dir)
  if free < TIDY_FREE_MB:
    cleanup_tmp(ctx)
    free = _free_mb(ctx.state.dir)
  if free >= MIN_FREE_MB or len(code) <= SMALL_SCRIPT_CHARS:
    return None
  rows = ", ".join(f"{rel} ({_size(size)})" for rel, size in _largest(eng.work)) or "none"
  return (f"error: the sandbox disk is nearly full ({free:.0f} MB free), so this script was not run. "
          f"Largest files in the working dir: {rows}. First call python_run with a short script "
          f"(under {SMALL_SCRIPT_CHARS} characters) that deletes the files you no longer need "
          "(os.remove / shutil.rmtree), then run this one again.")


async def _python_run(ctx, args: dict):
  args = args if isinstance(args, dict) else {}
  if _session_is_cancelled(ctx):
    kind = _session_cancelled_type()
    if kind is not None:
      raise kind()
  code = args.get("code")
  if not isinstance(code, str) or not code.strip():
    return tooling.ToolResult("error: `code` must be a non-empty string holding a complete Python script", ok=False)
  if len(code) > MAX_CODE_CHARS:
    return tooling.ToolResult(
        f"error: the script is {len(code)} characters, over the {MAX_CODE_CHARS} limit: put data in a file "
        "under the working dir and read it from a shorter script", ok=False)
  code = _strip_fences(code)
  name = _safe_name(args.get("name"))
  try:
    eng = await _ensure(ctx)
  except Exception as exc:  # pylint: disable=broad-exception-caught
    if _is_session_cancel(exc):
      raise
    return tooling.ToolResult(f"error: the Python sandbox could not start ({type(exc).__name__}: {exc})", ok=False)
  async with eng._slots:  # pylint: disable=protected-access
    timeout, capped = _time_budget(ctx, args.get("timeout_sec"))
    if timeout <= 0:
      return tooling.ToolResult(
          "error: no time is left in this step to run a script: finish with what is already written", ok=False)
    refusal = _disk_gate(ctx, eng, code)
    if refusal:
      return tooling.ToolResult(refusal, ok=False)
    return await eng.run(code, name, timeout, capped)


def specs(ctx) -> list:
  cfg = ctx.cfg
  description = (
      "Run a Python 3.12 script in the harness's own sandbox (2 CPUs, real libraries, no network). "
      "It does NOT run in the task container. "
      f"Available: {LIBRARIES}. "
      "Reach task files with `import task_io as T`: `T.local(path)` downloads a task file and returns a "
      "local path, `T.find(root, \"*.xlsx\")` and `T.sh(cmd)` look inside the task container, "
      "`T.publish(local, remote)` uploads and verifies a result (`T.out(name)` gives a local output path). "
      "A file is in the task container only after T.publish / T.write_text. "
      "The working dir, earlier scripts and their outputs persist between calls. "
      "Print the results you need, with units. Long output is saved to a log and clipped.")
  parameters = tooling.params(
      required=["code"],
      code="string: the complete Python script to run",
      timeout_sec={"type": "integer",
                   "description": f"wall-clock limit in seconds (default {cfg.python_timeout_sec}, "
                                  f"max {cfg.python_max_timeout_sec})"},
      name='string: short snake_case name for the script, e.g. "voltage_drop"',
  )
  return [tooling.ToolSpec(
      name="python_run", description=description, parameters=parameters,
      handler=_python_run, access=tooling.COMPUTE, clip=False)]
