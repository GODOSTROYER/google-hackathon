# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""Self-test of tests/fake_evaluator.py with tiny hand-written harnesses (no model)."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import http.server
import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest
import websockets

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fake_evaluator as fe  # noqa: E402  pylint: disable=wrong-import-position
import taskbridge  # noqa: E402  pylint: disable=wrong-import-position


def run(coro):
  return asyncio.run(coro)


@pytest.fixture
def work(tmp_path):
  d = tmp_path / "task dir"
  d.mkdir()
  return d


@contextlib.asynccontextmanager
async def raw_server(handler):
  """A bare WebSocket server, for frames taskbridge would never send."""
  port = fe.free_port()
  async with websockets.serve(handler, "127.0.0.1", port, max_size=None, ping_interval=None):
    yield f"ws://127.0.0.1:{port}"


async def run_raw(handler, workdir, **kwargs):
  async with raw_server(handler) as url:
    return await fe.FakeEvaluator(url, workdir, "raw", **kwargs).run()


async def ask(ws, message: dict) -> dict:
  """Sends one request on a raw socket and returns its result."""
  await ws.send(json.dumps(message))
  while True:
    reply = json.loads(await ws.recv())
    if reply.get("type") == "result" and reply.get("id") == message.get("id"):
      return reply


# ---------------------------------------------------------------- normal
def test_normal_task_ends_with_done(work):
  (work / "input.txt").write_text("forty-two\n")
  seen = {}

  async def solve(session):
    seen["task"] = dict(session.task)
    seen["left"] = session.time_left()
    listing = await session.exec("ls; pwd")
    seen["listing"] = listing
    text = (await session.read_file("input.txt")).decode()
    size = await session.write_file("out/sub/report.md", f"# Report\n{text}")
    await session.write_file(str(work / "out/sub/report.md"), "more\n", append=True)
    await session.log("a log line")
    await session.usage("model-x", input_tokens=1200, output_tokens=300, cache_read_tokens=100)
    await session.usage("model-x", input_tokens=5)
    return f"Wrote out/sub/report.md ({size} bytes)."

  result = run(fe.run_task(solve, work, "Do the thing.", timeout_sec=90))
  assert result.status == "done" and result.error_message == ""
  assert result.final_message == "Wrote out/sub/report.md (19 bytes)."
  assert (work / "out/sub/report.md").read_text() == "# Report\nforty-two\nmore\n"
  task = seen["task"]
  assert task["type"] == "task" and task["protocol"] == 1 and task["instruction"] == "Do the thing."
  assert task["workdir"] == str(work) and len(task["session"]) == 16 and task["mcp_servers"] == []
  assert task["limits"] == {"agent_timeout_sec": 90, "exec_timeout_sec": 600,
                            "max_output_bytes": 100000, "max_write_bytes": 10000000}
  assert result.task == task and 85 < seen["left"] <= 90
  assert seen["listing"]["output"] == f"input.txt\n{work}\n" and seen["listing"]["exit_code"] == 0
  assert "ok" not in seen["listing"]  # exec results carry no ok key, as on the real wire
  assert result.logs == ["a log line"]
  assert result.usage_frames == [
      {"model": "model-x", "input_tokens": 1200, "output_tokens": 300, "cache_read_tokens": 100},
      {"model": "model-x", "input_tokens": 5, "output_tokens": 0, "cache_read_tokens": 0}]
  assert [kind for kind, _ in result.requests] == ["exec", "read_file", "write_file", "write_file"]
  assert result.requests[0] == ("exec", "ls; pwd") and result.commands() == ["ls; pwd"]
  assert result.requests[2] == ("write_file", "out/sub/report.md")
  assert all(step["ok"] for step in result.steps) and result.steps[2]["bytes"] == 19
  assert result.malformed == 0 and result.max_inflight == 1 and result.stalls == 0
  assert 0 < result.duration < 10


def test_untimed_task_and_helpers(work):
  seen = {}

  async def solve(session):
    seen["limit"] = session.task["limits"]["agent_timeout_sec"]
    seen["left"] = session.time_left()
    return "fine"

  async def main():
    task, url = await fe.start_harness(solve)
    try:
      assert url.startswith("ws://127.0.0.1:")
      first = await fe.FakeEvaluator(url, work, "one", timeout_sec=None).run()
      second = await fe.FakeEvaluator(url, work, "two", timeout_sec=0.4).run()  # same server, next task
    finally:
      await fe.stop_harness(task)
    assert task.done()
    async with fe.harness(solve) as other:
      third = await fe.FakeEvaluator(other, work, "three").run()
    return first, second, third

  first, second, third = run(main())
  assert first.status == second.status == third.status == "done"
  assert first.task["limits"]["agent_timeout_sec"] is None
  assert second.task["limits"]["agent_timeout_sec"] == 1  # rounded up to whole seconds
  assert seen["limit"] == 600


def test_no_server_is_reported_as_closed(work):
  url = f"ws://127.0.0.1:{fe.free_port()}"
  result = run(fe.FakeEvaluator(url, work, "x", connect_timeout_sec=0.2).run())
  assert result.status == "closed" and "no websocket" in result.error_message


# ------------------------------------------------------- handler failures
def test_handler_raising_without_summary_is_an_error(work):
  async def solve(session):
    await session.exec("true")
    raise ValueError("boom in the harness")

  result = run(fe.run_task(solve, work))
  assert result.status == "error"
  assert result.error_message == "the harness gave up: ValueError: boom in the harness"
  assert result.final_message == ""


def test_handler_raising_after_a_summary_still_ends_with_done(work):
  async def solve(session):
    session.final_message = "Deliverable written before the crash."
    raise RuntimeError("late failure")

  result = run(fe.run_task(solve, work))
  assert result.status == "done" and result.final_message == "Deliverable written before the crash."
  assert any("harness error after its summary" in line for line in result.logs)


def test_task_error_from_a_refused_request(work):
  seen = {}

  async def solve(session):
    for path in ("missing.txt", ".", "pipe"):
      try:
        await session.read_file(path)
      except taskbridge.TaskError as exc:
        seen[path] = str(exc)
    return "done"

  os.mkfifo(work / "pipe")
  result = run(fe.run_task(solve, work))
  assert result.status == "done"
  assert "no such file or directory" in seen["missing.txt"]
  assert "is a directory" in seen["."] and "not a regular file" in seen["pipe"]
  assert [step["ok"] for step in result.steps] == [False, False, False]


def test_socket_closed_before_done(work):
  async def handler(ws):
    await ws.recv()
    await ask(ws, {"type": "exec", "id": "1", "command": "true"})
    await ws.close()

  result = run(run_raw(handler, work))
  assert result.status == "closed" and "before sending done" in result.error_message
  assert result.requests == [("exec", "true")]


# ----------------------------------------------------------------- cancel
def test_cancel_yields_done_within_the_grace(work):
  async def solve(session):
    session.final_message = "Summary so far."
    await session.log("working")
    await session.exec("(sleep 1.2; touch late.txt) & sleep 30")
    return "finished normally"

  async def main():
    result = await fe.run_task(solve, work, timeout_sec=60, cancel_after=0.5)
    await asyncio.sleep(1.3)
    return result

  result = run(main())
  assert result.status == "timeout" and result.error_message == "cancelled (timeout)"
  assert result.done_after_cancel and result.final_message == "Summary so far."
  assert result.cancel_to_done_sec is not None and result.cancel_to_done_sec < 10
  assert 0.4 < result.duration < 6
  assert result.logs == ["working"]
  assert not (work / "late.txt").exists()  # what the cut-short command started was stopped


def test_time_limit_cancels_like_cancel_after(work):
  got = {}

  async def solve(session):
    try:
      await session.exec("sleep 30")
    except taskbridge.Cancelled:
      got["cancelled_at"] = session.time_left()
      await session.log("flushing after the cancel")
      return "Stopped at the limit; summary."

  result = run(fe.run_task(solve, work, timeout_sec=1.0))
  assert result.status == "timeout" and result.done_after_cancel
  assert result.final_message == "Stopped at the limit; summary."
  assert result.logs == ["flushing after the cancel"]  # notes are still recorded in the grace
  assert abs(got["cancelled_at"]) < 0.5


def test_injected_cancel_and_a_harness_that_never_answers(work):
  async def solve(session):
    try:
      await asyncio.sleep(100)
    except asyncio.CancelledError:
      await asyncio.sleep(1.0)  # still not answering when the grace is over

  async def main():
    async with fe.harness(solve) as url:
      ev = fe.FakeEvaluator(url, work, "x", timeout_sec=60, cancel_grace_sec=0.5)
      asyncio.get_running_loop().call_later(0.3, ev.cancel)
      return await ev.run()

  result = run(main())
  assert result.status == "timeout" and not result.done_after_cancel
  assert result.final_message == "" and result.cancel_to_done_sec is None
  assert result.duration < 5


def test_requests_after_cancel_are_refused(work):
  got = {}

  async def handler(ws):
    await ws.recv()
    await ws.send(json.dumps({"type": "exec", "id": "slow", "command": "sleep 30"}))
    frames = [json.loads(await ws.recv()), json.loads(await ws.recv())]
    got["frames"] = frames
    got["late"] = await ask(ws, {"type": "exec", "id": "late", "command": "touch never.txt"})
    await ws.send(json.dumps({"type": "usage", "model": "m", "input_tokens": 7}))
    await ws.send(json.dumps({"type": "done", "final_message": "after cancel"}))

  result = run(run_raw(handler, work, timeout_sec=30, cancel_after=0.4))
  assert got["frames"][0] == {"type": "cancel", "reason": "timeout"}
  assert got["frames"][1] == {"type": "result", "id": "slow", "ok": False, "error": "cancelled: the time is up"}
  assert got["late"]["ok"] is False and got["late"]["error"] == "cancelled: the time is up"
  assert result.status == "timeout" and result.done_after_cancel and result.final_message == "after cancel"
  assert result.refused_after_cancel == 1 and not (work / "never.txt").exists()
  assert result.usage_frames[0]["input_tokens"] == 7


# -------------------------------------------------------------- in flight
def test_twelve_concurrent_execs_never_exceed_eight(work):
  async def solve(session):
    results = await asyncio.gather(*[session.exec(f"sleep 0.4; echo n{i}") for i in range(12)])
    assert [r["output"] for r in results] == [f"n{i}\n" for i in range(12)]
    return "all twelve"

  result = run(fe.run_task(solve, work))
  assert result.status == "done" and result.final_message == "all twelve"
  assert result.max_inflight == 8 and result.stalls >= 1
  assert len(result.requests) == 12 and result.duration >= 0.75  # two waves


def test_done_queues_behind_a_ninth_request(work):
  """While 8 run, the evaluator stops reading: `done` waits for a slot."""

  def flood(n):
    async def handler(ws):
      await ws.recv()
      for i in range(n):
        await ws.send(json.dumps({"type": "exec", "id": str(i), "command": "sleep 1; echo x"}))
      await ws.send(json.dumps({"type": "log", "text": "queued"}))
      await ws.send(json.dumps({"type": "done", "final_message": "sent at once"}))
      with contextlib.suppress(websockets.exceptions.ConnectionClosed):
        async for _ in ws:
          pass
    return handler

  eight = run(run_raw(flood(8), work))
  assert eight.status == "done" and eight.duration < 0.8 and eight.stalls == 0
  nine = run(run_raw(flood(9), work))
  assert nine.status == "done" and nine.final_message == "sent at once"
  assert nine.duration >= 0.95 and nine.stalls == 1 and nine.max_inflight == 8
  assert nine.logs == ["queued"]


# -------------------------------------------------------------- malformed
def test_malformed_frames_are_counted_and_answered(work):
  replies = {}
  bad_with_id = [
      {"type": "bogus", "id": "u1"},  # unknown type
      {"type": "exec", "id": "e1"},  # missing command
      {"type": "exec", "id": "e2", "command": ""},  # empty command
      {"type": "exec", "id": "e3", "command": None},
      {"type": "exec", "id": "e4", "command": "echo a\u0000b"},  # NUL byte
      {"type": "exec", "id": "e5", "command": "true", "timeout_sec": "60"},  # not a number
      {"type": "read_file", "id": "r1", "path": ""},
      {"type": "write_file", "id": "w1", "path": "x.txt"},  # content_b64 missing
      {"type": "write_file", "id": "w2", "path": "x.txt", "content_b64": "not base64!"},
      {"type": "write_file", "id": "w3", "path": "x.txt", "content_b64": base64.b64encode(b"x" * 1500).decode()},
      {"type": "write_file", "id": "w4", "path": "x.txt", "content_b64": "", "append": "yes"},
      {"type": "http", "id": "h1", "url": "http://127.0.0.1:1/not-an-mcp-server"},
      {"type": "http", "id": "h2", "url": "http://127.0.0.1:1/mcp/", "method": "BREW"},
      {"type": "usage", "id": "g1", "model": 5},
  ]
  bad_without_id = [
      "this is not json", '{"type": "exec", "command": "true"}',  # no id
      '{"type": "exec", "id": "", "command": "true"}',
      '{"type": "usage", "model": "m", "input_tokens": -1}',
      '{"type": "usage", "model": "m", "output_tokens": 1.5}',
      '{"type": "usage", "model": "m", "cache_read_tokens": 9007199254740992}',
  ]

  async def handler(ws):
    await ws.recv()
    for message in bad_with_id:
      replies[message["id"]] = await ask(ws, message)
    for frame in bad_without_id:
      await ws.send(frame)
    # all of these are fine: optional fields null or missing, an empty file, whole floats
    replies["ok1"] = await ask(ws, {"type": "write_file", "id": "ok1", "path": "empty.txt", "content_b64": ""})
    replies["ok2"] = await ask(ws, {"type": "exec", "id": "ok2", "command": "echo fine", "timeout_sec": None})
    await ws.send(json.dumps({"type": "usage", "model": None, "input_tokens": 3.0, "output_tokens": None}))
    await ws.send(json.dumps({"type": "log", "text": "still here"}))
    await ws.send(json.dumps({"type": "done", "final_message": "survived"}))

  mcp = [{"name": "apps", "url": "http://127.0.0.1:1/mcp/", "transport": "streamable-http"}]
  result = run(run_raw(handler, work, mcp_servers=mcp, max_write_bytes=1000))
  assert result.status == "done" and result.final_message == "survived"
  assert result.malformed == len(bad_with_id) + len(bad_without_id) == 20  # the most a task survives
  for message in bad_with_id:
    reply = replies[message["id"]]
    assert reply["ok"] is False and reply["error"], message
  assert "MCP servers" in replies["h1"]["error"] and "at most 1000 bytes" in replies["w3"]["error"]
  assert replies["ok1"]["ok"] is True and replies["ok1"]["size"] == 0
  assert replies["ok2"]["output"] == "fine\n"
  assert result.usage_frames == [{"model": "", "input_tokens": 3, "output_tokens": 0, "cache_read_tokens": 0}]
  assert result.requests == [("write_file", "empty.txt"), ("exec", "echo fine")]  # no malformed one ran
  assert not (work / "x.txt").exists()


def test_more_malformed_shapes(work):
  frames = [
      "[1, 2, 3]", '"text"', "", '{"type": "exec", "id": 7, "command": "true"}',
      json.dumps({"type": "exec", "id": "x" * 129, "command": "true"}),
      '{"type": "usage", "model": "m", "input_tokens": NaN}',
      '{"type": "usage", "model": "m", "input_tokens": true}',
      '{"type": "read_file", "id": "r", "path": null}', '{"id": "t"}',
      '{"type": "http", "id": "h", "url": "http://127.0.0.1:1/mcp/", "headers": {"A": 1}}',
      '{"type": "http", "id": "b", "url": "http://127.0.0.1:1/mcp/", "body_b64": 5}',
  ]

  async def handler(ws):
    await ws.recv()
    for frame in frames:
      await ws.send(frame)
    await ws.send(b"binary frames are not text")
    await ws.send(json.dumps({"type": "exec", "id": "x" * 128, "command": "echo longest id"}))
    reply = json.loads(await ws.recv())
    while reply.get("id") != "x" * 128:
      reply = json.loads(await ws.recv())
    await ws.send(json.dumps({"type": "done", "final_message": reply["output"]}))

  mcp = [{"name": "apps", "url": "http://127.0.0.1:1/mcp/", "transport": "streamable-http"}]
  result = run(run_raw(handler, work, mcp_servers=mcp))
  assert result.status == "done" and result.final_message == "longest id\n"
  assert result.malformed == len(frames) + 1 and len(result.requests) == 1


def test_more_than_twenty_malformed_frames_fail_the_task(work):
  got = {"sent": 0}

  async def handler(ws):
    await ws.recv()
    with contextlib.suppress(websockets.exceptions.ConnectionClosed):
      for i in range(40):
        await ws.send(json.dumps({"type": "nonsense", "id": f"n{i}"}))
        got["sent"] += 1
        await ws.recv()
      await ws.send(json.dumps({"type": "done", "final_message": "too late"}))

  def twenty(ws_handler_count):
    async def handler20(ws):
      await ws.recv()
      for i in range(ws_handler_count):
        await ask(ws, {"type": "nonsense", "id": f"n{i}"})
      await ws.send(json.dumps({"type": "done", "final_message": "just under"}))
    return handler20

  result = run(run_raw(handler, work))
  assert result.status == "error" and result.error_message == "more than 20 malformed frames"
  assert result.malformed == 21 and result.final_message == ""
  under = run(run_raw(twenty(20), work))
  assert under.status == "done" and under.malformed == 20 and under.final_message == "just under"


def test_frame_over_16_mib_ends_the_task(work):
  async def handler(ws):
    await ws.recv()
    with contextlib.suppress(websockets.exceptions.ConnectionClosed):
      await ws.send(json.dumps({"type": "log", "text": "x" * ((16 << 20) + 10)}))
      await ws.send(json.dumps({"type": "done", "final_message": "unseen"}))

  result = run(run_raw(handler, work))
  assert result.status == "error" and "a frame over 16777216 bytes" in result.error_message
  assert result.final_message == ""


# ------------------------------------------------------------------- exec
def test_exec_semantics(work):
  seen = {}

  async def solve(session):
    seen["codes"] = [(await session.exec(c))["exit_code"] for c in ("true", "exit 3", "kill -9 $$")]
    seen["merged"] = (await session.exec("echo out; echo err >&2"))["output"]
    seen["timeout"] = await session.exec("echo before; sleep 20; echo after", timeout_sec=1)
    seen["big"] = await session.exec("head -c 300000 /dev/zero | tr '\\0' 'a'; echo; echo THE-END")
    seen["exact"] = await session.exec("head -c 99000 /dev/zero | tr '\\0' 'b'")
    t0 = time.monotonic()
    seen["background"] = await session.exec("nohup sleep 20 >/dev/null 2>&1 & echo started")
    seen["chatty"] = await session.exec("(sleep 0.3; echo late) & echo early")
    seen["background_sec"] = time.monotonic() - t0
    seen["env"] = (await session.exec("echo $PLE_TEST_MARK; cd /; pwd"))["output"]
    seen["cwd"] = (await session.exec("pwd"))["output"]  # no shell state carries over
    seen["utf8"] = (await session.exec("printf 'caf\\xc3\\xa9 \\xff\\n'"))["output"]
    return "ok"

  env = dict(os.environ, PLE_TEST_MARK="from-exec-env")
  result = run(fe.run_task(solve, work, exec_env=env))
  assert result.status == "done"
  assert seen["codes"] == [0, 3, 137]
  assert seen["merged"] == "out\nerr\n"
  assert seen["timeout"]["timed_out"] and seen["timeout"]["exit_code"] == 124
  assert seen["timeout"]["output"] == "before\n"
  big = seen["big"]
  assert big["truncated"] and len(big["output"].encode()) <= 100_000
  assert big["output"].startswith("aaaa") and big["output"].endswith("THE-END\n")
  assert "the middle of this output was cut" in big["output"]
  assert not seen["exact"]["truncated"] and len(seen["exact"]["output"]) == 99_000
  assert seen["background"]["output"] == "started\n" and seen["background"]["exit_code"] == 0
  assert seen["chatty"]["output"] == "early\nlate\n"  # one second more for a background child
  assert seen["background_sec"] < 4
  assert seen["env"] == "from-exec-env\n/\n" and seen["cwd"] == f"{work}\n"
  assert seen["utf8"] == "café �\n"


def test_exec_timeout_is_clamped_to_the_time_left(work):
  seen = {}

  async def solve(session):
    t0 = time.monotonic()
    seen["result"] = await session.exec("sleep 30", timeout_sec=600)
    seen["took"] = time.monotonic() - t0
    return "ok"

  result = run(fe.run_task(solve, work, timeout_sec=5))
  assert result.status == "done"  # int(time left) - 2 s: the command gets 2 s here
  assert seen["result"]["timed_out"] and 1.8 < seen["took"] < 3.6


# ------------------------------------------------------------------ files
def test_read_and_write_limits(work):
  (work / "big.bin").write_bytes(bytes(range(256)) * 10)  # 2560 bytes
  seen = {}

  async def handler(ws):
    await ws.recv()
    seen["cut"] = await ask(ws, {"type": "read_file", "id": "1", "path": "big.bin"})
    seen["abs"] = await ask(ws, {"type": "read_file", "id": "2", "path": str(work / "big.bin")})
    seen["w"] = await ask(ws, {"type": "write_file", "id": "3", "path": "a/b/c.bin",
                               "content_b64": base64.b64encode(b"x" * 1000).decode()})
    seen["a"] = await ask(ws, {"type": "write_file", "id": "4", "path": "a/b/c.bin", "append": True,
                               "content_b64": base64.b64encode(b"y" * 5).decode()})
    seen["over"] = await ask(ws, {"type": "write_file", "id": "5", "path": "a/b/c.bin",
                                  "content_b64": base64.b64encode(b"z" * 1001).decode()})
    seen["dir"] = await ask(ws, {"type": "write_file", "id": "6", "path": "a/b", "content_b64": ""})
    await ws.send(json.dumps({"type": "done", "final_message": "ok"}))

  result = run(run_raw(handler, work, max_read_bytes=1000, max_write_bytes=1000))
  cut = seen["cut"]
  assert cut["ok"] and cut["truncated"] and cut["size"] == 2560
  assert base64.b64decode(cut["content_b64"]) == (bytes(range(256)) * 10)[:1000]
  assert seen["abs"]["content_b64"] == cut["content_b64"]
  assert seen["w"] == {"type": "result", "id": "3", "ok": True, "size": 1000}
  assert seen["a"]["size"] == 1005 and (work / "a/b/c.bin").read_bytes() == b"x" * 1000 + b"y" * 5
  assert seen["over"]["ok"] is False and result.malformed == 1  # over the write cap: malformed
  assert seen["dir"]["ok"] is False and "could not write" in seen["dir"]["error"]  # not malformed
  assert result.status == "done" and result.malformed == 1


def test_taskbridge_read_file_refuses_a_truncated_read(work):
  (work / "big.bin").write_bytes(b"q" * 5000)
  seen = {}

  async def solve(session):
    raw = await session.read_result("big.bin")
    seen["raw"] = (raw["size"], raw["truncated"], len(base64.b64decode(raw["content_b64"])))
    try:
      await session.read_file("big.bin")
    except taskbridge.TaskError as exc:
      seen["error"] = str(exc)
    return "ok"

  result = run(fe.run_task(solve, work, max_read_bytes=2000))
  assert result.status == "done" and seen["raw"] == (5000, True, 2000)
  assert "read it in parts" in seen["error"]


# ------------------------------------------------------------------- http
class _Echo(http.server.BaseHTTPRequestHandler):
  """Echoes the request it got; /redirect answers 302; /big answers 11 MB."""

  def _serve(self):
    body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
    if self.path.endswith("/redirect"):
      self.send_response(302)
      self.send_header("Location", "http://127.0.0.1:1/elsewhere")
      self.send_header("Content-Length", "0")
      self.end_headers()
      return
    if self.path.endswith("/missing"):
      self.send_response(404)
      out = b"nothing here"
    else:
      self.send_response(200)
      out = json.dumps({"method": self.command, "path": self.path, "body": body.decode(),
                        "headers": {k.lower(): v for k, v in self.headers.items()}}).encode()
    self.send_header("Content-Type", "application/json")
    self.send_header("Content-Length", str(len(out)))
    self.end_headers()
    self.wfile.write(out)

  do_GET = do_POST = do_PUT = do_DELETE = _serve  # pylint: disable=invalid-name

  def log_message(self, *args):
    pass


@pytest.fixture
def echo():
  server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Echo)
  threading.Thread(target=server.serve_forever, daemon=True).start()
  yield f"http://127.0.0.1:{server.server_address[1]}/mcp/"
  server.shutdown()
  server.server_close()


def test_http_reaches_only_the_declared_servers(work, echo):
  seen = {}
  servers = [{"name": "apps", "url": echo, "transport": "streamable-http"}]

  async def solve(session):
    reply = await session.http(
        echo + "tools?x=1", method="POST", body=b'{"q": 1}',
        headers={"X-Custom": "kept", "Keep-Alive": "dropped", "Proxy-Authorization": "dropped",
                 "Connection": "close, x-custom", "Content-Type": "application/json"})
    seen["echo"] = json.loads(reply["body"])
    seen["status"] = reply["status"]
    seen["get"] = json.loads((await session.http(echo, method="GET"))["body"])
    redirect = await session.http(echo + "redirect", method="GET")
    seen["redirect"] = (redirect["status"], redirect["headers"].get("Location"))
    seen["missing"] = (await session.http(echo + "missing", method="GET"))["status"]
    try:
      await session.http("http://127.0.0.1:1/other")
    except taskbridge.TaskError as exc:
      seen["refused_locally"] = str(exc)
    return "ok"

  result = run(fe.run_task(solve, work, mcp_servers=servers))
  assert result.status == "done" and result.malformed == 0
  assert seen["status"] == 200 and seen["echo"]["method"] == "POST" and seen["echo"]["path"] == "/mcp/tools?x=1"
  assert seen["echo"]["body"] == '{"q": 1}' and seen["echo"]["headers"]["x-custom"] == "kept"
  assert "keep-alive" not in seen["echo"]["headers"] and "proxy-authorization" not in seen["echo"]["headers"]
  assert seen["get"]["method"] == "GET"
  assert seen["redirect"] == (302, "http://127.0.0.1:1/elsewhere")  # not followed
  assert seen["missing"] == 404  # an HTTP error status is a normal answer
  assert "not one of the task's MCP servers" in seen["refused_locally"]
  assert result.requests[0] == ("http", f"POST {echo}tools?x=1")


def test_http_outside_the_servers_is_malformed_on_the_wire(work, echo):
  seen = {}
  servers = [{"name": "apps", "url": echo, "transport": "streamable-http"}]

  async def handler(ws):
    task = json.loads(await ws.recv())
    seen["servers"] = task["mcp_servers"]
    base = echo.rstrip("/")
    for i, url in enumerate(["http://127.0.0.1:1/other", base + "/../secret", base + "/a%2Fb",
                             base + "/a;b", echo.replace("/mcp/", "/mcpx/")]):
      seen[i] = await ask(ws, {"type": "http", "id": f"h{i}", "url": url, "method": "GET"})
    seen["down"] = await ask(ws, {"type": "http", "id": "d", "url": echo + "missing", "method": "GET"})
    await ws.send(json.dumps({"type": "done", "final_message": "ok"}))

  result = run(run_raw(handler, work, mcp_servers=servers))
  assert seen["servers"] == servers and result.malformed == 5
  assert all(seen[i]["ok"] is False for i in range(5))
  assert seen["down"]["ok"] is True and seen["down"]["status"] == 404
  assert base64.b64decode(seen["down"]["body_b64"]) == b"nothing here"


def test_http_to_a_dead_server_is_an_error_result(work):
  dead = f"http://127.0.0.1:{fe.free_port()}/mcp/"
  seen = {}

  async def solve(session):
    try:
      await session.http(dead, body=b"{}")
    except taskbridge.TaskError as exc:
      seen["error"] = str(exc)
    return "ok"

  result = run(fe.run_task(solve, work, mcp_servers=[{"name": "apps", "url": dead}]))
  assert result.status == "done" and seen["error"].startswith("http: ") and result.malformed == 0


def test_mcp_stub_with_taskbridge_client(work):
  stub = fe.McpStub({
      "add": {"fn": lambda a: a["x"] + a["y"], "description": "Adds two numbers.",
              "inputSchema": {"type": "object", "properties": {"x": {"type": "number"}, "y": {"type": "number"}}}},
      "fail": lambda a: 1 / 0,
  }).start()
  seen = {}

  async def solve(session):
    client = taskbridge.MCPClient(session, session.mcp_servers[0]["url"])
    seen["init"] = await client.initialize()
    seen["tools"] = await client.list_tools()
    seen["sum"] = await client.call_tool("add", {"x": 2, "y": 40})
    seen["fail"] = await client.call_tool("fail", {})
    try:
      await client.call_tool("nope", {})
    except taskbridge.MCPError as exc:
      seen["unknown"] = str(exc)
    return "ok"

  try:
    result = run(fe.run_task(solve, work, mcp_servers=[stub.server]))
  finally:
    stub.stop()
  assert result.status == "done" and result.malformed == 0
  assert seen["init"]["serverInfo"]["name"] == "apps"
  assert [t["name"] for t in seen["tools"]] == ["add", "fail"]
  assert seen["tools"][0]["description"] == "Adds two numbers."
  assert seen["sum"] == {"content": [{"type": "text", "text": "42"}], "isError": False}
  assert seen["fail"]["isError"] is True and "unknown" in seen["unknown"]
  assert ("tools/call", "add") in stub.calls and ("tools/list", None) in stub.calls
