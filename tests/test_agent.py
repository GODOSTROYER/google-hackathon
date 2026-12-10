# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""Tests of harness/agent.py: the shared tool loop, on the scripted model server."""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fakes  # noqa: E402  pylint: disable=wrong-import-position
import fake_model as fm  # noqa: E402  pylint: disable=wrong-import-position
import taskbridge  # noqa: E402  pylint: disable=wrong-import-position

from harness import agent as agent_mod  # noqa: E402  pylint: disable=wrong-import-position
from harness import context  # noqa: E402  pylint: disable=wrong-import-position
from harness import tooling  # noqa: E402  pylint: disable=wrong-import-position
from harness.agent import conversation, run_agent  # noqa: E402  pylint: disable=wrong-import-position
from harness.model import ModelClient  # noqa: E402  pylint: disable=wrong-import-position


def run(coro):
  return asyncio.run(coro)


@contextlib.asynccontextmanager
async def rig(tmp_path, policy, name="gemini-4-argon", timeout_sec=3600.0, **knobs):
  knobs.setdefault("retry_waits", (0.01, 0.02))
  async with fm.FakeModel(policy) as fake:
    client = fm.make_client(fake)
    ctx = fakes.make_ctx(tmp_path, timeout_sec=timeout_sec, **knobs)
    ctx.model = ModelClient(ctx.session, ctx.cfg, ctx.state, client=client, model_name=name)
    try:
      yield ctx, fake
    finally:
      await client.close()


def spec(name, handler, access=tooling.READ, clip=True):
  return tooling.ToolSpec(name=name, description=f"test tool {name}",
                          parameters=tooling.params(path="string: a path", text="string: some text"),
                          handler=handler, access=access, clip=clip)


async def echo(ctx, args):
  return f"echo {args.get('path', '')}"


def start():
  return conversation("You are a test engineer.", "Do the task.")


def set_left(ctx, seconds):
  """Restarts the fake task clock so that exactly `seconds` are left from now."""
  ctx.session.deadline = time.monotonic() + seconds


def tool_messages(messages):
  return [m for m in messages if m["role"] == "tool"]


def events(ctx, kind):
  path = ctx.state.dir / "events.jsonl"
  rows = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
  return [r for r in rows if r["kind"] == kind]


# ---------------------------------------------------------------------------
# the plain path
# ---------------------------------------------------------------------------
def test_conversation_and_plain_answer(tmp_path):
  assert conversation("S", "U") == [{"role": "system", "content": "S"}, {"role": "user", "content": "U"}]

  async def body():
    script = [fm.call("echo", path="/a"), fm.say("All done: /a is fine.")]
    async with rig(tmp_path, script) as (ctx, fake):
      messages = start()
      result = await run_agent(ctx, role="worker", messages=messages, tools=[spec("echo", echo)], until=600)
      assert (result.text, result.stop, result.turns) == ("All done: /a is fine.", "answer", 2)
      assert result.messages is messages
      assert [m["role"] for m in messages] == ["system", "user", "assistant", "tool", "assistant"]
      assert messages[3]["content"].startswith("echo /a\n[")
      assert fake.requests[0]["tools"][0]["function"]["name"] == "echo"
      assert fake.requests[0]["tool_choice"] == "auto"
      assert ctx.session.final_message == ""  # final=False leaves it alone
      assert ctx.state.counters["tool_calls"] == 1 and ctx.state.counters["model_calls"] == 2
      assert [s["tools"] for s in ctx.state.trajectory] == [["echo"], []]
      assert [s["stop"] for s in ctx.state.trajectory] == ["tools", "answer"]
      assert len(events(ctx, "turn")) == 2 and len(events(ctx, "tool")) == 1
  run(body())


def test_time_note_on_the_last_tool_result(tmp_path):
  async def body():
    script = [fm.calls([fm.call("echo", path="/a"), fm.call("echo", path="/b")]), fm.say("ok")]
    async with rig(tmp_path, script, timeout_sec=3600) as (ctx, _fake):
      messages = start()
      await run_agent(ctx, role="worker", messages=messages, tools=[spec("echo", echo)], until=600)
      first, last = tool_messages(messages)
      assert first["content"] == "echo /a"
      assert last["content"] == "echo /b\n[49 min left for this step; 59 min left on the task]"
    async with rig(tmp_path / "untimed", script, timeout_sec=None) as (ctx, _fake):
      messages = start()
      result = await run_agent(ctx, role="worker", messages=messages, tools=[spec("echo", echo)], until=0)
      assert result.stop == "answer" and tool_messages(messages)[-1]["content"] == "echo /b"
  run(body())


# ---------------------------------------------------------------------------
# tool execution
# ---------------------------------------------------------------------------
def test_read_tools_run_concurrently_and_results_keep_call_order(tmp_path):
  running, peak, order = 0, 0, []

  async def slow_read(ctx, args):
    nonlocal running, peak
    running += 1
    peak = max(peak, running)
    await asyncio.sleep(float(args["text"]))
    running -= 1
    order.append(args["path"])
    return f"read {args['path']}"

  async def body():
    script = [fm.calls([fm.call("read", path="/slow", text="0.6"), fm.call("read", path="/fast", text="0.1"),
                        fm.call("read", path="/mid", text="0.3")]), fm.say("ok")]
    async with rig(tmp_path, script) as (ctx, fake):
      messages = start()
      started = time.monotonic()
      await run_agent(ctx, role="worker", messages=messages, tools=[spec("read", slow_read)], until=600)
      assert time.monotonic() - started < 0.95  # 1.0 s if they ran one after another
      assert peak == 3 and order == ["/fast", "/mid", "/slow"]
      results = tool_messages(messages)
      assert [m["content"].split("\n")[0] for m in results] == ["read /slow", "read /fast", "read /mid"]
      sent_ids = [c["id"] for c in fake.requests[1]["messages"][2]["tool_calls"]]
      assert [m["tool_call_id"] for m in results] == sent_ids
  run(body())


def test_changing_tools_run_alone_in_call_order(tmp_path):
  log, running, peak = [], 0, 0

  def make(name, delay):
    async def handler(ctx, args):
      nonlocal running, peak
      running += 1
      peak = max(peak, running)
      log.append(f"start {name} {args['path']}")
      await asyncio.sleep(delay)
      log.append(f"end {name} {args['path']}")
      running -= 1
      return f"{name} ok"
    return handler

  tools = [spec("write", make("write", 0.15), access=tooling.WRITE), spec("read", make("read", 0.02)),
           spec("compute", make("compute", 0.05), access=tooling.COMPUTE)]
  turn = fm.calls([fm.call("write", path="/out.txt"), fm.call("read", path="/out.txt"),
                   fm.call("read", path="/b"), fm.call("compute", path="/c")])

  async def body():
    async with rig(tmp_path, [turn, fm.say("ok")]) as (ctx, _fake):
      messages = start()
      await run_agent(ctx, role="worker", messages=messages, tools=tools, until=600)
      # the write finishes before the reads start; the compute waits for the reads
      assert log.index("end write /out.txt") < log.index("start read /out.txt")
      assert log.index("end read /b") < log.index("start compute /c")
      assert peak == 2  # only the two reads overlapped
      assert ctx.state.meta["files_written"] == ["/out.txt"]
    log.clear()
    async with rig(tmp_path / "all", [turn, fm.say("ok")]) as (ctx, _fake):
      ctx.cfg.parallel_tools = "all"  # the literal "everything at once" mode
      await run_agent(ctx, role="worker", messages=start(), tools=tools, until=600)
      assert log[:4] == ["start write /out.txt", "start read /out.txt", "start read /b", "start compute /c"]
  run(body())


def test_tool_errors_become_results(tmp_path):
  async def boom(ctx, args):
    raise ValueError("bad sheet name 'Loads'")

  async def soft(ctx, args):
    return tooling.ToolResult(text="could not parse the workbook", ok=False)

  async def body():
    script = [
        fm.calls([fm.call("boom", path="/a"), fm.call("nope", path="/b"), fm.call("soft", path="/c"),
                  {"name": "echo", "arguments": '{"path": "/unterminated'}]),
        fm.call("boom", path="/a"),
        fm.call("boom", path="/a"),
        fm.call("echo", path="/fine"),
        fm.say("gave up on boom"),
    ]
    async with rig(tmp_path, script) as (ctx, fake):
      messages = start()
      tools = [spec("boom", boom), spec("soft", soft), spec("echo", echo)]
      result = await run_agent(ctx, role="worker", messages=messages, tools=tools, until=600)
      assert result.stop == "answer"
      results = [m["content"] for m in tool_messages(messages)]
      assert results[0] == "error: ValueError: bad sheet name 'Loads'"
      assert results[1].startswith("error: there is no tool named 'nope'. Available tools: boom, soft, echo")
      assert results[2] == "could not parse the workbook"
      assert results[3].startswith("error: the arguments of this call were not a valid JSON object")
      assert "hint" not in results[4]
      assert "returned this same error 3 times in a row" in results[5]  # third identical error of `boom`
      assert results[6].startswith("echo /fine")
      assert ctx.state.counters["tool_errors"] == 6 and ctx.state.counters["tool_calls"] == 7
      # the stored call with broken arguments was rewritten to valid JSON
      assert messages[2]["tool_calls"][3]["function"]["arguments"] == "{}"
      assert context.is_valid(messages)
      assert context.is_valid(fake.requests[-1]["messages"])
  run(body())


def test_sync_handlers_and_odd_return_values_are_tolerated(tmp_path):
  def sync_tool(ctx, args):
    return {"rows": 3}

  async def nothing(ctx, args):
    return None

  async def body():
    script = [fm.calls([fm.call("sync_tool"), fm.call("nothing")]), fm.say("ok")]
    async with rig(tmp_path, script, timeout_sec=None) as (ctx, _fake):
      messages = start()
      result = await run_agent(ctx, role="worker", messages=messages, tools=[spec("sync_tool", sync_tool),
                                                                             spec("nothing", nothing)], until=0)
      assert result.stop == "answer"
      assert [m["content"] for m in tool_messages(messages)] == ["{'rows': 3}", "(no output)"]
  run(body())


def test_results_are_clipped_and_images_follow_the_tool_results(tmp_path):
  async def big(ctx, args):
    return tooling.ToolResult(text="HEAD" + "z" * 30_000 + "TAIL", full_path="/tmp/run/x/work/big.txt")

  async def own_clip(ctx, args):
    return "q" * 20_000

  async def page(ctx, args):
    return tooling.ToolResult(text="page 3 rendered", images=[{"mime": "image/png", "data_b64": "QUJD"}])

  tools = [spec("big", big), spec("own_clip", own_clip, clip=False), spec("page", page)]
  turn = fm.calls([fm.call("big"), fm.call("page", path="/d.pdf"), fm.call("own_clip")])

  async def body():
    async with rig(tmp_path, [turn, fm.say("ok")], name="claude-opus-5-5") as (ctx, fake):
      messages = start()
      await run_agent(ctx, role="worker", messages=messages, tools=tools, until=600)
      big_result, page_result, own = [m["content"] for m in tool_messages(messages)]
      assert len(big_result) < ctx.cfg.tool_result_chars + 200
      assert "full output saved at /tmp/run/x/work/big.txt: grep or slice it with python_run" in big_result
      assert page_result == "page 3 rendered"
      assert own.startswith("q" * 20_000)  # clip=False: passed through
      assert [m["role"] for m in messages[2:]] == ["assistant", "tool", "tool", "tool", "user", "assistant"]
      shown = messages[6]["content"]
      assert shown[0]["type"] == "text" and "page" in shown[0]["text"]
      assert shown[1] == {"type": "image_url", "image_url": {"url": "data:image/png;base64,QUJD"}}
      assert fake.requests[1]["messages"][6]["content"][1]["type"] == "image_url"
    async with rig(tmp_path / "blind", [turn, fm.say("ok")], name="gpt-oss-120b") as (ctx, _fake):
      messages = start()
      await run_agent(ctx, role="worker", messages=messages, tools=tools, until=600)
      assert all(isinstance(m["content"], str) for m in messages if m["role"] != "assistant")
      assert "1 image(s) not shown" in tool_messages(messages)[1]["content"]
  run(body())


def test_handler_deadline_is_the_wrap_up_threshold(tmp_path):
  cancelled = []

  async def hang(ctx, args):
    try:
      await asyncio.sleep(30)
    except asyncio.CancelledError:
      cancelled.append(True)
      raise
    return "never"

  async def body():
    script = [fm.call("hang", path="/x"), fm.say("wrapped up")]
    async with rig(tmp_path, script, timeout_sec=1000) as (ctx, fake):
      messages = start()
      started = time.monotonic()
      set_left(ctx, 1000)
      result = await run_agent(ctx, role="worker", messages=messages, tools=[spec("hang", hang)], until=997.0)
      assert time.monotonic() - started < 8
      assert cancelled == [True]
      assert tool_messages(messages)[0]["content"].startswith("error: timed out")
      assert result.stop == "wrap_up" and result.text == "wrapped up"
      assert fake.requests[-1]["tool_choice"] == "none"
  run(body())


def test_logs_carry_names_and_sizes_not_content(tmp_path):
  secret = "TOP-SECRET-DOCUMENT-TEXT " * 5

  async def body():
    script = [fm.call("echo", path="/app/data/loads.xlsx", text=secret), fm.say("ok " + secret)]
    async with rig(tmp_path, script) as (ctx, _fake):
      await run_agent(ctx, role="worker", messages=start(), tools=[spec("echo", echo)], until=600)
      lines = [ln for ln in ctx.session.logs if isinstance(ln, str)]
      tool_lines = [ln for ln in lines if "tool echo(" in ln]
      assert len(tool_lines) == 1 and "path=<.xlsx 20 chars #" in tool_lines[0] and "-> " in tool_lines[0]
      assert not any("loads" in ln for ln in lines)  # file names are task content too
      assert not any("TOP-SECRET" in ln for ln in lines)
      assert "TOP-SECRET" not in (ctx.state.dir / "events.jsonl").read_text()
      assert "TOP-SECRET" not in json.dumps(ctx.state.trajectory)
  run(body())


# ---------------------------------------------------------------------------
# closing a step
# ---------------------------------------------------------------------------
def test_wrap_up_when_time_is_already_up(tmp_path):
  async def body():
    async with rig(tmp_path, [fm.say("Summary of what exists.")], timeout_sec=3600) as (ctx, fake):
      messages = start()
      result = await run_agent(ctx, role="worker", messages=messages, tools=[spec("echo", echo)], until=3700,
                               final=True)
      assert (result.text, result.stop, result.turns) == ("Summary of what exists.", "wrap_up", 1)
      request = fake.requests[0]
      assert request["tool_choice"] == "none" and request["tools"]  # same tools, none allowed
      assert request["messages"][-1] == {"role": "user", "content": agent_mod.WRAP_UP_TEXT}
      assert request["reasoning_effort"] == "low"  # the wrap-up level (not Claude: free to change)
      assert ctx.session.final_message == "Summary of what exists."
      assert messages[-1] == {"role": "assistant", "content": "Summary of what exists."}
      # asked once: a second run on the same conversation does not repeat the question
      del messages[-1]
      await run_agent(ctx, role="worker", messages=messages, tools=[spec("echo", echo)], until=3700)
      assert [m for m in messages if m.get("content") == agent_mod.WRAP_UP_TEXT].__len__() == 1
  run(body())


def test_wrap_up_on_deadline_mid_call_uses_tool_choice_none(tmp_path):
  async def body():
    # the working call is still streaming when the step's time is up
    script = [fm.slow(8, fm.call("echo", path="/late")), fm.call("echo", path="/ignored")]
    async with rig(tmp_path, script, name="claude-opus-5-5", timeout_sec=1000) as (ctx, fake):
      messages = start()
      started = time.monotonic()
      set_left(ctx, 1000)
      result = await run_agent(ctx, role="worker", messages=messages, tools=[spec("echo", echo)], until=998.8)
      assert time.monotonic() - started < 6
      assert result.stop == "wrap_up" and result.turns == 1
      assert [r["tool_choice"] for r in fake.requests] == ["auto", "none"]
      assert fake.requests[1]["reasoning_effort"] == fake.requests[0]["reasoning_effort"] == "medium"  # Claude: unchanged
      # calls made at the wrap-up are not run and not stored
      assert tool_messages(messages) == [] and context.is_valid(messages)
      assert messages[-1] == {"role": "user", "content": agent_mod.WRAP_UP_TEXT}
  run(body())


def test_wrap_up_timeout_returns_the_partial_text(tmp_path):
  text = "Deliverable D1 is at /app/out/calc.xlsx. " * 8

  async def body():
    script = [fm.call("echo", path="/a"), fm.slow(8, fm.say(text), mid_stream=True)]
    async with rig(tmp_path, script, timeout_sec=3600, wrap_up_sec=1.2) as (ctx, _fake):
      messages = start()
      stop = asyncio.Event()

      async def tool(ctx, args):
        stop.set()
        return "done"

      started = time.monotonic()
      result = await run_agent(ctx, role="worker", messages=messages, tools=[spec("echo", tool)], until=600,
                               final=True, stop_event=stop)
      assert time.monotonic() - started < 4
      assert result.stop == "wrap_up"
      assert len(result.text) > 20 and text.startswith(result.text)
      assert ctx.session.final_message == result.text
  run(body())


def test_freeze_and_hard_stop(tmp_path):
  async def body():
    async with rig(tmp_path, [fm.say("frozen answer")]) as (ctx, fake):
      ctx.freeze.set()
      result = await run_agent(ctx, role="worker", messages=start(), tools=[spec("echo", echo)], until=600)
      assert (result.stop, result.text) == ("frozen", "frozen answer")
      assert fake.requests[0]["tool_choice"] == "none"
    # past the hard stop there is no time for a model call at all
    async with rig(tmp_path / "late", [fm.say("never asked")], timeout_sec=1000) as (ctx, fake):
      ctx.session.deadline = time.monotonic() + 10  # hard stop is 50 s for this clock
      result = await run_agent(ctx, role="worker", messages=start(), tools=[spec("echo", echo)], until=0)
      assert result.stop == "wrap_up" and result.text == "" and fake.requests == []
  run(body())


def test_stop_event_ends_tools_and_the_call_in_flight(tmp_path, monkeypatch):
  monkeypatch.setattr(agent_mod, "EVENT_GRACE_SEC", 0.2)

  async def body():
    stop = asyncio.Event()
    ran = []

    async def first(ctx, args):
      ran.append(args["path"])
      stop.set()
      return "first ok"

    tools = [spec("write", first, access=tooling.WRITE)]
    script = [fm.calls([fm.call("write", path="/1"), fm.call("write", path="/2")]), fm.say("closing answer")]
    async with rig(tmp_path, script) as (ctx, fake):
      messages = start()
      result = await run_agent(ctx, role="worker", messages=messages, tools=tools, until=600, stop_event=stop)
      assert ran == ["/1"]  # the second call was not started
      results = tool_messages(messages)
      assert results[0]["content"].startswith("first ok") and results[1]["content"].startswith("error: not run")
      assert result.stop == "wrap_up" and result.text == "closing answer"
      assert context.is_valid(fake.requests[-1]["messages"])
    # a model call in flight gets a short grace, then is dropped
    stop2 = asyncio.Event()
    async with rig(tmp_path / "b", [fm.slow(8, fm.say("too slow")), fm.say("quick close")]) as (ctx, fake):
      agent_task = asyncio.ensure_future(run_agent(
          ctx, role="worker", messages=start(), tools=tools, until=600, stop_event=stop2))
      await asyncio.sleep(0.3)
      started = time.monotonic()
      stop2.set()
      result = await agent_task
      assert time.monotonic() - started < 3
      assert (result.stop, result.text) == ("wrap_up", "quick close")
  run(body())


def test_turn_cap_and_task_budget(tmp_path):
  async def body():
    def policy(request, index):
      return fm.say("capped summary") if request["tool_choice"] == "none" else fm.call("echo", path=f"/{index}")

    async with rig(tmp_path, policy) as (ctx, fake):
      messages = start()
      result = await run_agent(ctx, role="worker", messages=messages, tools=[spec("echo", echo)], until=600,
                               max_turns=3)
      assert (result.stop, result.text, result.turns) == ("turn_cap", "capped summary", 4)
      assert [r["tool_choice"] for r in fake.requests] == ["auto", "auto", "auto", "none"]
      assert "tool turns left" in tool_messages(messages)[0]["content"]
      assert messages[-2]["content"] == agent_mod.TURN_CAP_TEXT
    async with rig(tmp_path / "budget", policy) as (ctx, fake):
      ctx.cfg.max_turns = 2  # the task's cap on model calls
      result = await run_agent(ctx, role="worker", messages=start(), tools=[spec("echo", echo)], until=600)
      assert (result.stop, result.text) == ("budget", "capped summary")
      assert [r["tool_choice"] for r in fake.requests] == ["auto", "auto", "none"]  # the reserve pays the wrap-up
  run(body())


# ---------------------------------------------------------------------------
# nudges
# ---------------------------------------------------------------------------
def test_empty_and_cut_replies_are_nudged(tmp_path):
  async def body():
    script = [fm.say(None), fm.say("<think>only thinking</think>"), fm.say("real answer")]
    async with rig(tmp_path, script) as (ctx, fake):
      messages = start()
      result = await run_agent(ctx, role="worker", messages=messages, tools=[spec("echo", echo)], until=600)
      assert (result.text, result.stop, result.turns) == ("real answer", "answer", 3)
      assert [m["content"] for m in messages if m["role"] == "user"][1:] == [agent_mod.CONTINUE_TEXT] * 2
      assert all(m.get("content") for m in messages)  # no null assistant turn was stored
    script = [fm.say("The first half of ", finish_reason="length"), fm.say("the answer.")]
    async with rig(tmp_path / "cut", script) as (ctx, fake):
      messages = start()
      result = await run_agent(ctx, role="worker", messages=messages, tools=[spec("echo", echo)], until=600,
                               final=True)
      assert result.text == "The first half of the answer." and result.stop == "answer"
      assert messages[3]["content"] == agent_mod.CUT_TEXT
      assert ctx.session.final_message == "The first half of the answer."
    async with rig(tmp_path / "mute", lambda req, i: fm.say(None)) as (ctx, fake):
      result = await run_agent(ctx, role="worker", messages=start(), tools=[spec("echo", echo)], until=600)
      assert (result.stop, result.text) == ("error", "")
      assert len(fake.requests) == agent_mod.MAX_NUDGES + 1
  run(body())


# ---------------------------------------------------------------------------
# final message, hook, errors, cancellation
# ---------------------------------------------------------------------------
def test_final_message_follows_every_non_empty_text(tmp_path):
  seen = []

  async def peek(ctx, args):
    seen.append(ctx.session.final_message)
    return "ok"

  async def body():
    script = [fm.calls([fm.call("peek")], content="Draft: files written, checking totals."), fm.say("Final summary.")]
    async with rig(tmp_path, script) as (ctx, _fake):
      result = await run_agent(ctx, role="worker", messages=start(), tools=[spec("peek", peek)], until=600, final=True)
      assert seen == ["Draft: files written, checking totals."]
      assert ctx.session.final_message == result.text == "Final summary."
  run(body())


def test_on_turn_hook_injects_a_user_message(tmp_path):
  async def body():
    calls_seen = []

    def hook(ctx, n, messages):
      calls_seen.append((n, len(messages)))
      if n == 1:
        return "[reminder] update the notebook"
      if n == 2:
        raise RuntimeError("hook bug")  # must not break the loop
      return None

    async def async_hook(ctx, n, messages):
      return "async note" if n == 0 else ""

    script = [fm.call("echo", path="/a"), fm.call("echo", path="/b"), fm.say("ok")]
    async with rig(tmp_path, script) as (ctx, fake):
      messages = start()
      result = await run_agent(ctx, role="worker", messages=messages, tools=[spec("echo", echo)], until=600,
                               on_turn=hook)
      assert result.stop == "answer" and [n for n, _ in calls_seen] == [0, 1, 2]
      assert fake.requests[1]["messages"][-1] == {"role": "user", "content": "[reminder] update the notebook"}
      assert fake.requests[1]["messages"][-2]["role"] == "tool"
      assert sum(1 for m in messages if m.get("content") == "[reminder] update the notebook") == 1
      assert context.is_valid(messages)
    async with rig(tmp_path / "async", [fm.say("ok")]) as (ctx, fake):
      await run_agent(ctx, role="worker", messages=start(), tools=[spec("echo", echo)], until=600, on_turn=async_hook)
      assert fake.requests[0]["messages"][-1]["content"] == "async note"
  run(body())


def test_model_trouble_returns_error_with_the_best_text(tmp_path):
  async def body():
    script = [fm.calls([fm.call("echo", path="/a")], content="Interim: half of the work is done.")]
    script += [fm.http_error(403, {"error": {"message": "forbidden"}})] * 5
    async with rig(tmp_path, script) as (ctx, _fake):
      messages = start()
      result = await run_agent(ctx, role="worker", messages=messages, tools=[spec("echo", echo)], until=600)
      assert (result.stop, result.text, result.turns) == ("error", "Interim: half of the work is done.", 1)
      assert context.is_valid(messages)
    # a bug inside the loop's own machinery is also contained
    async with rig(tmp_path / "bug", [fm.say("x")]) as (ctx, _fake):
      ctx.model = None
      result = await run_agent(ctx, role="worker", messages=start(), tools=[spec("echo", echo)], until=600)
      assert result.stop == "error" and result.text == ""
  run(body())


def test_cancellation_propagates(tmp_path):
  async def cancelled_tool(ctx, args):
    raise taskbridge.Cancelled()

  async def body():
    async with rig(tmp_path, [fm.call("gone", path="/a"), fm.say("unreachable")]) as (ctx, fake):
      with pytest.raises(taskbridge.Cancelled):
        await run_agent(ctx, role="worker", messages=start(), tools=[spec("gone", cancelled_tool)], until=600)
      assert len(fake.requests) == 1
    # asyncio cancellation while the model is answering
    async with rig(tmp_path / "b", [fm.slow(10, fm.say("late"))]) as (ctx, _fake):
      task = asyncio.ensure_future(run_agent(ctx, role="worker", messages=start(), tools=[spec("echo", echo)], until=600))
      await asyncio.sleep(0.3)
      task.cancel()
      with pytest.raises(asyncio.CancelledError):
        await task
    # ... and while a tool is running
    async def hang(ctx, args):
      await asyncio.sleep(30)

    async with rig(tmp_path / "c", [fm.call("hang", path="/a")]) as (ctx, _fake):
      task = asyncio.ensure_future(run_agent(ctx, role="worker", messages=start(), tools=[spec("hang", hang)], until=600))
      await asyncio.sleep(0.4)
      task.cancel()
      with pytest.raises(asyncio.CancelledError):
        await task
  run(body())


# ---------------------------------------------------------------------------
# context: compaction and overflow inside the loop
# ---------------------------------------------------------------------------
def test_application_calls_get_the_limit_of_the_step(tmp_path):
  """`ctx.mcp.until` carries the step's threshold while the step runs, and goes back afterwards."""
  seen = []

  class Router:
    until = 7.0

  async def look(ctx, args):
    seen.append(ctx.mcp.until)
    return "ok"

  async def body():
    async with rig(tmp_path, [fm.call("look", path="/a"), fm.say("done")]) as (ctx, _):
      ctx.mcp = Router()
      result = await run_agent(ctx, role="worker", messages=start(), tools=[spec("look", look)], until=432.0)
      assert result.stop == "answer" and seen == [432.0]
      assert ctx.mcp.until == 7.0
      ctx.mcp = None  # a task without applications
      result = await run_agent(ctx, role="worker", messages=start(), tools=[spec("look", look)], until=100.0)
      assert result.stop == "answer"
  run(body())


def test_long_run_compacts_and_every_request_stays_valid(tmp_path):
  """60 tool turns with a small trigger: several compactions, never an orphan tool message."""
  problems, sizes = [], []

  def policy(request, index):
    messages = request["messages"]
    if not context.is_valid(messages):
      problems.append(index)
    if messages[0]["role"] != "system" or messages[1] != {"role": "user", "content": "Do the task."}:
      problems.append(("head", index))
    sizes.append(context.estimate_tokens(messages))
    if request["tool_choice"] == "none" or index >= 60:
      return fm.say("finished after a long run")
    n = 1 + index % 3
    return fm.calls([fm.call("fetch", path=f"/data/{index}_{k}.csv") for k in range(n)],
                    content="Reading more." if index % 4 == 0 else None)

  async def fetch(ctx, args):
    return f"rows of {args['path']}\n" + "0123456789 " * 250  # about 2.8k chars

  async def body():
    async with rig(tmp_path, policy, compact_at_tokens=20_000, compact_keep_tokens=6_000) as (ctx, fake):
      ctx.state.set_notebook("FACT: 12 feeders\nTODO: voltage drop table")
      messages = start()
      result = await run_agent(ctx, role="worker", messages=messages, tools=[spec("fetch", fetch)], until=600)
      assert result.stop == "answer" and result.text == "finished after a long run"
      assert problems == []
      assert ctx.state.counters["compactions"] >= 3
      tiers = {e["tier"] for e in events(ctx, "compaction")}
      assert tiers == {1, 2}
      assert max(sizes) < 26_000  # the prompt stays bounded (120 results would be ~85k tokens)
      assert any(isinstance(m.get("content"), str) and m["content"].startswith(context.SUMMARY_MARK)
                 for m in fake.requests[-1]["messages"])
      assert "FACT: 12 feeders" in json.dumps(fake.requests[-1]["messages"])
      # compaction is rare: far fewer rewrites of the prefix than turns
      assert ctx.state.counters["compactions"] <= 12
      print("compactions", [(e["tier"], e["tokens_before"], e["tokens_after"]) for e in events(ctx, "compaction")])
  run(body())


def test_context_overflow_is_compacted_and_retried(tmp_path):
  async def fetch(ctx, args):
    return "DATA " * 2000  # 10k chars

  async def body():
    state = {"overflows": 0}

    def policy(request, index):
      total = sum(len(json.dumps(m)) for m in request["messages"])
      if total > 60_000:
        state["overflows"] += 1
        return fm.context_overflow()
      if index >= 14:
        return fm.say("done after overflow")
      return fm.call("fetch", path=f"/d/{index}")

    async with rig(tmp_path, policy, context_policy="raw") as (ctx, fake):
      messages = start()
      result = await run_agent(ctx, role="worker", messages=messages, tools=[spec("fetch", fetch)], until=600)
      assert result.stop == "answer" and result.text == "done after overflow"
      assert state["overflows"] >= 1 and context.is_valid(messages)
      assert [f["category"] for f in ctx.state.failures] == ["context_overflow"]
      assert ctx.state.failures[0]["recovered"] is True
    # an overflow nothing can cure ends the step with stop="error", after three retries
    async with rig(tmp_path / "hopeless", lambda req, i: fm.context_overflow()) as (ctx, fake):
      result = await run_agent(ctx, role="worker", messages=start(), tools=[spec("fetch", fetch)], until=600)
      assert result.stop == "error"
      assert len(fake.requests) == agent_mod.MAX_OVERFLOW_RETRIES + 1
  run(body())


# ---------------------------------------------------------------------------
# regressions from the independent review
# ---------------------------------------------------------------------------
def test_images_in_the_conversation_stay_bounded(tmp_path):
  picture = "A" * 1_900_000  # about 1.4 MB of PNG as base64

  async def view(ctx, args):
    return tooling.ToolResult(text="page", images=[{"mime": "image/png", "data_b64": picture}] * 2)

  seen = []

  def policy(request, index):
    body = json.dumps(request["messages"])
    seen.append((body.count('"image_url": {'), len(body)))
    return fm.call("view", path=f"/p/{index}") if index < 20 else fm.say("done")

  async def body():
    async with rig(tmp_path, policy, name="claude-opus-5-5") as (ctx, fake):
      messages = start()
      result = await run_agent(ctx, role="worker", messages=messages, tools=[spec("view", view)], until=600)
      assert result.stop == "answer" and len(seen) == 21
      # the prompt never came near the token trigger, so only the image bound can have acted
      assert ctx.state.counters.get("compactions", 0) == 0
      assert max(n for n, _ in seen) <= 2 * context.IMAGE_MESSAGES_HIGH
      assert max(size for _, size in seen) <= context.IMAGE_B64_BUDGET + 1_000_000
      assert seen[-1][0] >= 2 and context.is_valid(messages)  # the newest pages are still shown
      stripped = [m for m in messages if m["role"] == "user" and isinstance(m["content"], str)
                  and "image(s) removed to save context" in m["content"]]
      assert len(stripped) >= 14 and events(ctx, "images_pruned")
  run(body())


def test_one_turn_shows_a_bounded_amount_of_image_bytes(tmp_path):
  big = "B" * 4_000_000

  async def view(ctx, args):
    return tooling.ToolResult(text="pages", images=[{"mime": "image/png", "data_b64": big}] * 5)

  async def body():
    async with rig(tmp_path, [fm.call("view", path="/p"), fm.say("done")], name="claude-opus-5-5") as (ctx, fake):
      messages = start()
      await run_agent(ctx, role="worker", messages=messages, tools=[spec("view", view)], until=600)
      shown = [m for m in messages if m["role"] == "user" and isinstance(m["content"], list)][0]["content"]
      assert len([p for p in shown if p["type"] == "image_url"]) == 2  # 8 MB of the 10 MB allowance
      assert "3 more were left out" in shown[0]["text"]
  run(body())


def test_compaction_waits_for_regrowth_when_the_fixed_part_is_large(tmp_path):
  overhead = 115_000  # tokens the provider counts beyond the messages (tool definitions)

  async def read(ctx, args):
    return "x" * 5000

  def policy(request, index):
    prompt = len(json.dumps(request["messages"])) // 4 + overhead
    reply = fm.call("read", path=f"/d/{index}") if index < 60 else fm.say("done")
    reply["usage"] = {"prompt_tokens": prompt, "completion_tokens": 50, "total_tokens": prompt + 50}
    return reply

  async def body():
    async with rig(tmp_path, policy, name="claude-opus-5-5") as (ctx, fake):
      messages = conversation("s" * 8000, "u" * 8000)
      result = await run_agent(ctx, role="worker", messages=messages, tools=[spec("read", read)], until=600)
      assert result.stop == "answer" and result.turns == 61
      # before the fix: a tier-2 rewrite about every second turn (28 in this run)
      assert 1 <= ctx.state.counters["compactions"] <= 4
      assert context.is_valid(messages)
  run(body())


def test_a_tool_timeout_is_not_reported_as_the_step_deadline(tmp_path):
  async def flaky(ctx, args):
    raise TimeoutError("socket read timed out")

  async def body():
    async with rig(tmp_path, [fm.call("flaky", path="/a"), fm.say("done")]) as (ctx, fake):
      messages = start()
      result = await run_agent(ctx, role="worker", messages=messages, tools=[spec("flaky", flaky)], until=600)
      text = tool_messages(messages)[0]["content"]
      assert result.stop == "answer" and text.startswith("error: TimeoutError: socket read timed out")
      assert "time for this step" not in text and "cancelled" not in text
  run(body())


def test_a_handler_that_exits_the_process_becomes_an_error_result(tmp_path):
  async def leaver(ctx, args):
    raise SystemExit(3)

  def sync_leaver(ctx, args):
    raise SystemExit("bye")

  async def body():
    script = [fm.calls([("leaver", {"path": "/a"}), ("sync_leaver", {"path": "/b"})]), fm.say("still here")]
    async with rig(tmp_path, script) as (ctx, fake):
      messages = start()
      result = await run_agent(ctx, role="worker", messages=messages,
                               tools=[spec("leaver", leaver), spec("sync_leaver", sync_leaver)], until=600)
      assert result.stop == "answer" and result.text == "still here"
      results = [m["content"] for m in tool_messages(messages)]
      assert all(r.startswith("error: the tool tried to exit the process") for r in results) and len(results) == 2
  run(body())


def test_step_until_is_set_for_the_step_and_restored(tmp_path):
  seen = []

  async def peek(ctx, args):
    seen.append(getattr(ctx, "step_until", "unset"))
    return "ok"

  async def body():
    async with rig(tmp_path, [fm.call("peek", path="/a"), fm.say("done")] * 2) as (ctx, fake):
      assert not hasattr(ctx, "step_until")
      await run_agent(ctx, role="worker", messages=start(), tools=[spec("peek", peek)], until=432)
      assert seen == [432.0] and not hasattr(ctx, "step_until")
      ctx.step_until = 77.0  # an outer step's value comes back, also when the step fails
      await run_agent(ctx, role="worker", messages=start(), tools=[spec("peek", peek)], until=99)
      assert seen == [432.0, 99.0] and ctx.step_until == 77.0
      ctx.model = None
      result = await run_agent(ctx, role="worker", messages=start(), tools=[spec("peek", peek)], until=5)
      assert result.stop == "error" and ctx.step_until == 77.0
  run(body())


def test_config_knobs_for_the_loop_and_the_inventory(tmp_path):
  from harness import config as config_mod  # pylint: disable=import-outside-toplevel
  cfg = config_mod.Config()
  assert cfg.parallel_tools == "safe" and cfg.inventory_chars == 9000
  ctx = fakes.make_ctx(tmp_path, parallel_tools="off")
  assert agent_mod._Run(ctx, "worker", start(), [], 0, False, None, None, None).mode == "off"  # pylint: disable=protected-access


def test_exclusive_tools_run_alone_and_a_later_read_waits(tmp_path):
  """bash keeps the READ access class (role access) but runs alone: two bash
  calls of one turn run in call order, and a read_file after them waits."""
  log, running, peak = [], 0, 0

  def make(name, delay):
    async def handler(ctx, args):
      nonlocal running, peak
      running += 1
      peak = max(peak, running)
      log.append(f"start {name} {args['path']}")
      await asyncio.sleep(delay)
      log.append(f"end {name} {args['path']}")
      running -= 1
      return f"{name} ok"
    return handler

  shell = spec("shell", make("shell", 0.15))
  shell.exclusive = True
  assert shell.access == tooling.READ and spec("read", echo).exclusive is False
  tools = [shell, spec("read", make("read", 0.02))]
  turn = fm.calls([fm.call("shell", path="/gen"), fm.call("shell", path="/cat"), fm.call("read", path="/gen"),
                   fm.call("read", path="/b")])

  async def body():
    async with rig(tmp_path, [turn, fm.say("ok")]) as (ctx, _fake):
      await run_agent(ctx, role="worker", messages=start(), tools=tools, until=600)
      assert log.index("end shell /gen") < log.index("start shell /cat")
      assert log.index("end shell /cat") < log.index("start read /gen")
      assert peak == 2  # only the two reads overlapped
  run(body())


def test_grace_and_wrap_up_allowance_scale_with_a_short_task(tmp_path):
  async def body():
    async with rig(tmp_path, [fm.say("ok")], timeout_sec=600) as (ctx, _fake):
      assert ctx.clock.short_scale() == pytest.approx(600 / 3600, rel=0.01)
      assert ctx.clock.scaled(agent_mod.EVENT_GRACE_SEC, agent_mod.GRACE_FLOOR_SEC) == agent_mod.GRACE_FLOOR_SEC
      assert ctx.clock.scaled(240.0, agent_mod.WRAP_UP_FLOOR_SEC) == pytest.approx(40.0, rel=0.01)
    async with rig(tmp_path / "long", [fm.say("ok")], timeout_sec=7200) as (ctx, _fake):
      assert ctx.clock.scaled(agent_mod.EVENT_GRACE_SEC, agent_mod.GRACE_FLOOR_SEC) == agent_mod.EVENT_GRACE_SEC
  run(body())
