# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""Shared test doubles: a local stand-in for `taskbridge.Session` and a Ctx factory.

`FakeSession` plays the task container on the local machine: `exec` runs bash
in a temp "workdir", file reads and writes hit the local filesystem, and `http`
forwards to a localhost MCP server. Absolute paths therefore are real local
paths under the temp dir, which also proves that no module hard-codes `/app`.

The full wire-level evaluator (WebSocket, 8-in-flight limit, cancel) lives in
`tests/fake_evaluator.py`; use this class for unit tests of tools and phases.
"""

from __future__ import annotations

import asyncio
import base64
import os
import signal
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
  sys.path.insert(0, str(ROOT))

import taskbridge  # noqa: E402  pylint: disable=wrong-import-position

from harness import clock as clock_mod  # noqa: E402
from harness import config as config_mod  # noqa: E402
from harness import state as state_mod  # noqa: E402
from harness import tooling  # noqa: E402

MAX_OUTPUT = 100_000
MAX_READ = 10_000_000


class FakeSession:
  """Duck-types the parts of `taskbridge.Session` the harness uses."""

  def __init__(self, workdir, instruction="Test task.", timeout_sec=3600.0, mcp_servers=None):
    self.workdir = str(workdir)
    self.instruction = instruction
    self.limits = {
        "agent_timeout_sec": timeout_sec, "exec_timeout_sec": 600,
        "max_output_bytes": MAX_OUTPUT, "max_write_bytes": MAX_READ,
    }
    self.mcp_servers = list(mcp_servers or [])
    self.task = {"type": "task", "protocol": 1, "session": "fake", "instruction": instruction,
                 "workdir": self.workdir, "limits": self.limits, "mcp_servers": self.mcp_servers}
    self.deadline = None if timeout_sec is None else time.monotonic() + timeout_sec
    self.final_message = ""
    self.cancelled = asyncio.Event()
    self.logs: list = []
    self.usages: list = []
    self.calls: list = []  # (kind, key) of every request, for assertions
    self.inflight = 0
    self.max_inflight = 0
    self.fail_next: dict = {}  # kind -> number of upcoming requests to fail with TaskError

  def time_left(self):
    return None if self.deadline is None else self.deadline - time.monotonic()

  def _enter(self, kind, key):
    if self.cancelled.is_set():
      raise taskbridge.Cancelled()
    self.calls.append((kind, key))
    self.inflight += 1
    self.max_inflight = max(self.max_inflight, self.inflight)
    if self.fail_next.get(kind, 0) > 0:
      self.fail_next[kind] -= 1
      self.inflight -= 1
      raise taskbridge.TaskError(f"injected {kind} failure")

  def _abs(self, path):
    return path if os.path.isabs(path) else os.path.join(self.workdir, path)

  async def exec(self, command, timeout_sec=120):
    self._enter("exec", command[:80])
    try:
      proc = await asyncio.create_subprocess_exec(
          "bash", "-c", command, cwd=self.workdir, start_new_session=True,
          stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)

      def stop():  # the command and everything it started
        try:
          os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
          pass

      try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout_sec)
        timed_out, code = False, proc.returncode
      except asyncio.TimeoutError:
        stop()
        out, _ = await proc.communicate()
        timed_out, code = True, 124
      except BaseException:
        # cancelled: no command is left running behind the test
        stop()
        raise
      truncated = len(out) > MAX_OUTPUT
      if truncated:
        out = out[: MAX_OUTPUT // 2] + b"\n[...]\n" + out[-MAX_OUTPUT // 2:]
      return {"type": "result", "exit_code": code, "output": out.decode("utf-8", "replace"),
              "truncated": truncated, "timed_out": timed_out}
    finally:
      self.inflight -= 1

  async def read_result(self, path):
    self._enter("read_file", path)
    try:
      p = self._abs(path)
      if not os.path.isfile(p):
        return {"type": "result", "ok": False, "error": f"{path}: not a regular file"}
      size = os.path.getsize(p)
      with open(p, "rb") as f:
        data = f.read(MAX_READ)
      return {"type": "result", "ok": True, "content_b64": base64.b64encode(data).decode(),
              "size": size, "truncated": size > MAX_READ}
    finally:
      self.inflight -= 1

  async def read_file(self, path):
    result = await self.read_result(path)
    if not result.get("ok"):
      raise taskbridge.TaskError(result.get("error"))
    if result.get("truncated"):
      raise taskbridge.TaskError(f"{path} is over the 10 MB a read returns; read it in parts")
    return base64.b64decode(result["content_b64"])

  async def write_file(self, path, data, append=False):
    self._enter("write_file", path)
    try:
      data = data.encode() if isinstance(data, str) else bytes(data)
      if len(data) > 64 << 20:
        raise taskbridge.TaskError("write too large for the fake")
      p = self._abs(path)
      os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
      with open(p, "ab" if append else "wb") as f:
        f.write(data)
      return os.path.getsize(p)
    finally:
      self.inflight -= 1

  async def http(self, url, method="POST", headers=None, body=b"", timeout_sec=120):
    self._enter("http", url)
    try:
      if not taskbridge.mcp_allows(url, self.mcp_servers):
        raise taskbridge.TaskError(f"http: {url} is not one of the task's MCP servers")

      def call():
        req = urllib.request.Request(url, data=body or None, method=method, headers=headers or {})
        try:
          # like the evaluator (kit/relay.py): no proxy, and a 3xx comes back as it is
          class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args):  # pylint: disable=arguments-differ
              return None

          opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
          with opener.open(req, timeout=timeout_sec) as resp:
            return {"status": resp.status, "headers": dict(resp.headers.items()),
                    "body": resp.read(), "truncated": False}
        except urllib.error.HTTPError as exc:
          return {"status": exc.code, "headers": dict(exc.headers.items()),
                  "body": exc.read(), "truncated": False}

      return await asyncio.get_running_loop().run_in_executor(None, call)
    finally:
      self.inflight -= 1

  async def log(self, text):
    self.logs.append(text)

  async def usage(self, model, input_tokens=0, output_tokens=0, cache_read_tokens=0):
    self.usages.append({"model": model, "input_tokens": input_tokens,
                        "output_tokens": output_tokens, "cache_read_tokens": cache_read_tokens})

  async def send(self, message):
    self.logs.append(message)


def make_ctx(tmp_path, instruction="Test task.", timeout_sec=3600.0, mcp_servers=None, **knobs):
  """Builds a Ctx on a FakeSession rooted at `tmp_path/task` (state in `tmp_path/run`).

  `ctx.io` is attached when `harness.bridge` exists. `knobs` set Config fields.
  """
  task_dir = Path(tmp_path) / "task"
  task_dir.mkdir(parents=True, exist_ok=True)
  session = FakeSession(task_dir, instruction, timeout_sec, mcp_servers)
  cfg = config_mod.load(path=str(Path(tmp_path) / "no_such_config.json"), env={})
  cfg.run_root = str(Path(tmp_path) / "run")
  cfg.task_workdir = str(Path(tmp_path) / "task_tmp" / "ple")
  for k, v in knobs.items():
    setattr(cfg, k, v)
  clk = clock_mod.Clock(session.time_left, cfg.shares(), cfg.time_budget_min, cfg.freeze_sec, cfg.hard_stop_sec)
  st = state_mod.RunState("fake", cfg.run_root)
  ctx = tooling.Ctx(session=session, cfg=cfg, clock=clk, state=st)
  ctx.freeze = asyncio.Event()
  try:
    from harness import bridge  # pylint: disable=import-outside-toplevel
    ctx.io = bridge.TaskIO(session, cfg, st)
  except Exception:  # pylint: disable=broad-exception-caught
    ctx.io = None
  return ctx
