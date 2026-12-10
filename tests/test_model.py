# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""Tests of harness/model.py against the scripted server in tests/fake_model.py."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fakes  # noqa: E402  pylint: disable=wrong-import-position
import fake_model as fm  # noqa: E402  pylint: disable=wrong-import-position

from harness import model as model_mod  # noqa: E402  pylint: disable=wrong-import-position
from harness.model import (  # noqa: E402  pylint: disable=wrong-import-position
    BudgetExhausted, ContextOverflow, ModelClient, ModelGiveUp)

TOOLS = [
    {"type": "function", "function": {"name": "bash", "description": "run", "parameters": {
        "type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}}},
    {"type": "function", "function": {"name": "read_file", "description": "read", "parameters": {
        "type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}}},
]
ALLOWED_KEYS = {"model", "messages", "tools", "tool_choice", "stream", "stream_options",
                "reasoning_effort", "max_completion_tokens", "max_tokens"}


def run(coro):
  return asyncio.run(coro)


def convo():
  return [{"role": "system", "content": "You are a test."}, {"role": "user", "content": "Do the task."}]


@contextlib.asynccontextmanager
async def rig(tmp_path, policy, name="claude-opus-5-5", **knobs):
  """(ctx, model, fake) with a ModelClient pointed at a FakeModel."""
  knobs.setdefault("retry_waits", (0.01, 0.02))
  async with fm.FakeModel(policy) as fake:
    client = fm.make_client(fake)
    ctx = fakes.make_ctx(tmp_path, **knobs)
    ctx.model = ModelClient(ctx.session, ctx.cfg, ctx.state, client=client, model_name=name)
    try:
      yield ctx, ctx.model, fake
    finally:
      await client.close()


def marks(obj) -> int:
  """Number of cache_control marks anywhere in a JSON value."""
  if isinstance(obj, dict):
    return int("cache_control" in obj) + sum(marks(v) for v in obj.values())
  if isinstance(obj, list):
    return sum(marks(v) for v in obj)
  return 0


RICH = fm.calls(
    [fm.call("bash", command="ls -la /data"),
     {"name": "read_file", "arguments": {"path": "/data/a.txt"},
      "extra": {"extra_content": {"google": {"thought_signature": "SIG-123"}}}}],
    content="Looking at the files.",
    reasoning="I should list the folder first.",
    extra={"thinking_blocks": [
        {"type": "thinking", "thinking": "Step one: look. Step two: read the file.", "signature": "sig-A"},
        {"type": "redacted_thinking", "data": "opaque"}]},
)
RICH_MESSAGE = {
    "thinking_blocks": [
        {"type": "thinking", "thinking": "Step one: look. Step two: read the file.", "signature": "sig-A"},
        {"type": "redacted_thinking", "data": "opaque"}],
    "role": "assistant",
    "content": "Looking at the files.",
    "tool_calls": [
        {"id": "call_0_0", "type": "function",
         "function": {"name": "bash", "arguments": '{"command": "ls -la /data"}'}},
        {"extra_content": {"google": {"thought_signature": "SIG-123"}}, "id": "call_0_1", "type": "function",
         "function": {"name": "read_file", "arguments": '{"path": "/data/a.txt"}'}}],
    "reasoning_content": "I should list the folder first.",
}


# ---------------------------------------------------------------------------
# assembling the assistant turn
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("stream", [True, False])
def test_assembly_multi_tool_calls_and_provider_fields_round_trip(tmp_path, stream):
  async def body():
    async with rig(tmp_path, [RICH, fm.say("done")], name="gemini-4-argon", stream=stream) as (_, model, fake):
      messages = convo()
      reply = await model.complete(messages, TOOLS, role="worker")
      assert reply.message == RICH_MESSAGE
      assert reply.tool_calls == RICH_MESSAGE["tool_calls"]
      assert reply.text == "Looking at the files."
      assert reply.finish_reason == "tool_calls" and not reply.cut and not reply.empty
      assert bool(fake.requests[0].get("stream")) is stream
      # the turn goes back exactly as it was stored: signatures and blocks intact
      messages.append(reply.message)
      for tc in reply.tool_calls:
        messages.append({"role": "tool", "tool_call_id": tc["id"], "content": "ok"})
      second = await model.complete(messages, TOOLS, role="worker")
      assert second.text == "done"
      assert fake.requests[1]["messages"] == messages
      assert fake.requests[1]["messages"][2] == RICH_MESSAGE
  run(body())


def test_calls_without_index_or_id_leaked_tokens_and_bad_arguments(tmp_path):
  script = [
      # Gemini style: whole calls, no index; the second has no id at all
      {"content": None, "no_index": True, "tool_calls": [
          {"name": "bash", "arguments": {"command": "pwd"}, "id": "g1"},
          {"name": "read_file<|channel|>commentary", "arguments": {"path": "/x"}, "id": ""}]},
      # malformed arguments, and a reply cut at the output limit
      {"content": None, "finish_reason": "length", "tool_calls": [
          {"name": "bash", "arguments": '{"command": "echo unterminated'},
          {"name": "bash", "arguments": "[1, 2]"},
          {"name": "bash", "arguments": '{"x": NaN}'}]},
  ]

  async def body():
    async with rig(tmp_path, script, name="gpt-oss-120b") as (_, model, _fake):
      first = await model.complete(convo(), TOOLS, role="worker")
      assert [c["function"]["name"] for c in first.tool_calls] == ["bash", "read_file"]
      assert first.tool_calls[0]["id"] == "g1"
      assert first.tool_calls[1]["id"] and first.tool_calls[1]["id"] != "g1"  # synthesised
      assert json.loads(first.tool_calls[1]["function"]["arguments"]) == {"path": "/x"}
      assert not first.arg_errors
      second = await model.complete(convo(), TOOLS, role="worker")
      assert second.cut and second.finish_reason == "length"
      assert [c["function"]["arguments"] for c in second.tool_calls] == ["{}", "{}", "{}"]
      assert set(second.arg_errors) == {c["id"] for c in second.tool_calls}
      assert all(e.startswith("error:") for e in second.arg_errors.values())
      assert len({c["id"] for c in second.tool_calls}) == 3
  run(body())


def test_unsigned_thinking_is_dropped_and_empty_turn_is_never_null(tmp_path):
  script = [
      fm.say("answer", extra={"thinking_blocks": [{"type": "thinking", "thinking": "no signature here"}],
                              "provider_specific_fields": {"thinking_blocks": [
                                  {"type": "thinking", "thinking": "x"}], "other": 1}}),
      fm.say(None),
      fm.say("<think>private</think>visible part"),
  ]

  async def body():
    async with rig(tmp_path, script) as (_, model, _fake):
      first = await model.complete(convo(), TOOLS, role="worker")
      assert "thinking_blocks" not in first.message
      assert first.message["provider_specific_fields"] == {"other": 1}
      empty = await model.complete(convo(), TOOLS, role="worker")
      assert empty.empty and empty.text == "" and empty.tool_calls == []
      assert empty.message["content"]  # never null content with no calls
      third = await model.complete(convo(), TOOLS, role="worker")
      assert third.text == "visible part"
      assert third.message["content"] == "<think>private</think>visible part"
  run(body())


# ---------------------------------------------------------------------------
# request shape: cache marks, effort, parameters
# ---------------------------------------------------------------------------
def test_cache_marks_for_claude_only_and_stored_messages_untouched(tmp_path):
  async def body():
    messages = convo() + [
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "bash", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "result text"}]
    snapshot = copy.deepcopy(messages)
    async with rig(tmp_path, [fm.say("a")]) as (_, model, fake):
      await model.complete(messages, TOOLS, role="worker")
      sent = fake.requests[0]["messages"]
      assert sent[0]["content"] == [{"type": "text", "text": "You are a test.", "cache_control": {"type": "ephemeral"}}]
      assert sent[-1]["content"] == [{"type": "text", "text": "result text", "cache_control": {"type": "ephemeral"}}]
      assert marks(sent) == 2 and marks(sent[1:-1]) == 0
    assert messages == snapshot  # never mutated
    for name in ("gemini-4-argon", "gpt-oss-120b", "glm-5.2", "gemma-4-26b", "llama-4-maverick", "gemini-3.8-flash"):
      async with rig(tmp_path / name, [fm.say("a")], name=name) as (_, model, fake):
        await model.complete(messages, TOOLS, role="worker")
        assert marks(fake.requests[0]) == 0
        assert fake.requests[0]["messages"] == snapshot
    async with rig(tmp_path / "off", [fm.say("a")], cache=False) as (_, model, fake):
      await model.complete(messages, TOOLS, role="worker")
      assert marks(fake.requests[0]) == 0
  run(body())


def test_cache_anchors_are_stable_and_at_most_four():
  def long_convo(turns):
    out = convo()
    for i in range(turns):
      out.append({"role": "assistant", "content": None, "tool_calls": [
          {"id": f"c{i}", "type": "function", "function": {"name": "bash", "arguments": "{}"}}]})
      out.append({"role": "tool", "tool_call_id": f"c{i}", "content": f"result {i}"})
    return out

  short = long_convo(3)
  assert model_mod.cache_points(short) == [0, len(short) - 1]
  base = long_convo(20)  # 42 messages
  first = model_mod.cache_points(base)
  assert len(first) == 4 and first[0] == 0 and first[-1] == len(base) - 1
  grown = base + long_convo(2)[2:]  # two more turns
  second = model_mod.cache_points(grown)
  assert second[1:3] == first[1:3]  # the older anchors did not move
  marked = model_mod.marked(grown)
  assert marks(marked) == 4 and marks(grown) == 0
  for i in second[1:3]:
    assert isinstance(grown[i]["content"], str) and grown[i]["content"]


@pytest.mark.parametrize("name,requested,expected", [
    ("claude-opus-5-5", "max", "max"),
    ("claude-opus-5-5", "medium", "medium"),
    ("glm-5.2", "max", "max"),
    ("gemini-4-argon", "max", "high"),
    ("gemini-4-neon", "medium", "medium"),
    ("gemini-3.8-flash", "max", "high"),
    ("gemini-3.1-pro-preview", "medium", "high"),
    ("gemini-3.1-pro-preview", "low", "low"),
    ("gemini-3.1-pro-preview", "max", "high"),
    ("gpt-oss-120b", "max", "high"),
    ("gpt-oss-120b", "low", "low"),
    ("gemma-4-26b", "high", None),
    ("llama-4-maverick", "max", None),
    ("some-new-model", "max", "high"),
])
def test_effort_mapping_per_family(tmp_path, name, requested, expected):
  async def body():
    async with rig(tmp_path, [fm.say("a"), fm.say("b")], name=name, effort=requested) as (_, model, fake):
      await model.complete(convo(), TOOLS, role="worker")
      assert fake.requests[0].get("reasoning_effort") == expected
      assert set(fake.requests[0]) <= ALLOWED_KEYS
      # an explicit level for the call goes through the same mapping
      await model.complete(convo(), TOOLS, role="worker", effort="low")
      assert fake.requests[1].get("reasoning_effort") == (None if expected is None else "low")
  run(body())


def test_role_effort_profile_and_tool_choice_values(tmp_path):
  async def body():
    async with rig(tmp_path, [fm.say("a")] * 4) as (_, model, fake):
      await model.complete(convo(), TOOLS, role="explorer")
      await model.complete(convo(), TOOLS, role="wrapup", tool_choice="none")
      await model.complete(convo(), TOOLS, role="worker", tool_choice="required")  # never forced
      await model.complete(convo(), None, role="worker")
      assert [r.get("reasoning_effort") for r in fake.requests] == ["high", "low", "medium", "medium"]
      assert [r.get("tool_choice") for r in fake.requests] == ["auto", "none", "auto", None]
      assert "tools" not in fake.requests[3]
      for request in fake.requests:
        assert set(request) <= ALLOWED_KEYS
        assert request["max_completion_tokens"] == 32000
        assert request["stream_options"] == {"include_usage": True}
  run(body())


def test_family_table_and_overrides(tmp_path, monkeypatch):
  ctx = fakes.make_ctx(tmp_path)
  expect = {
      "claude-opus-5-5": ("claude", True, 32000),
      "gemini-4-argon": ("gemini-4", True, 32000),
      "gemini-3.8-flash": ("gemini-3", True, 32000),
      "gpt-oss-120b": ("gpt-oss", False, 32000),
      "glm-5.2": ("glm", False, 32000),
      "gemma-4-26b": ("gemma", False, 8192),
      "llama-4-maverick": ("llama", False, 8192),
      "mystery": ("other", False, 16384),
  }
  for name, (family, vision, out) in expect.items():
    m = ModelClient(ctx.session, ctx.cfg, ctx.state, client=object(), model_name=name)
    assert (m.family, m.supports_vision, m.max_output) == (family, vision, out), name
    assert m.context_window == model_mod.FAMILIES[family].context_window
  assert ModelClient(ctx.session, ctx.cfg, ctx.state, client=object(), model_name="gemini-4-argon").context_window == 1_048_576
  ctx.cfg.vision = False
  assert not ModelClient(ctx.session, ctx.cfg, ctx.state, client=object(), model_name="claude-opus-5-5").supports_vision
  monkeypatch.setenv("PLE_CONTEXT_WINDOW", "50000")
  monkeypatch.setenv("MAX_OUTPUT_TOKENS", "12345")
  ctx.cfg.max_output_tokens = 12345
  m = ModelClient(ctx.session, ctx.cfg, ctx.state, client=object(), model_name="gemma-4-26b")
  assert m.context_window == 50000 and m.max_output == 12345
  monkeypatch.setenv("MODEL_NAME", "glm-5.2")
  assert ModelClient(ctx.session, ctx.cfg, ctx.state, client=object()).family == "glm"


def test_image_message_format(tmp_path):
  ctx = fakes.make_ctx(tmp_path)
  m = ModelClient(ctx.session, ctx.cfg, ctx.state, client=object(), model_name="claude-opus-5-5")
  message = m.image_message([{"mime": "image/png", "data_b64": "QUJD"}, {"mime": "image/jpeg", "data_b64": "REVG"}], "page 3")
  assert message == {"role": "user", "content": [
      {"type": "text", "text": "page 3"},
      {"type": "image_url", "image_url": {"url": "data:image/png;base64,QUJD"}},
      {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,REVG"}}]}


# ---------------------------------------------------------------------------
# retries
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("fault", [
    fm.http_error(429, None, {"Retry-After": "0"}),
    fm.http_error(500),
    fm.http_error(503, "upstream connect error"),
    fm.http_error(408),
    fm.http_error(409),
    fm.drop_mid_stream(fm.say("a long text that will be cut in the middle of the stream"), 2),
    fm.no_finish_reason(fm.say("text without an end")),
    fm.stream_error("The server is overloaded", type="server_error", code="overloaded"),
], ids=["429", "500", "503", "408", "409", "dropped", "no_finish", "stream_error"])
@pytest.mark.parametrize("stream", [True, False])
def test_each_retry_class_discards_the_partial_and_retries(tmp_path, fault, stream):
  async def body():
    async with rig(tmp_path, [fault, fault, fm.say("good")], stream=stream) as (ctx, model, fake):
      if not stream and fault.get("_fault") == "no_finish":
        # a whole JSON answer is complete by construction: it is accepted as it is
        reply = await model.complete(convo(), TOOLS, role="worker", timeout=20)
        assert reply.text == "text without an end" and reply.finish_reason == "stop"
        return
      reply = await model.complete(convo(), TOOLS, role="worker", timeout=20)
      assert reply.text == "good"
      assert len(fake.requests) == 3
      assert fake.requests[0] == fake.requests[2]  # retried unchanged
      assert len(ctx.session.usages) == 1  # nothing reported for the failed attempts
      assert ctx.state.counters["model_calls"] == 1 and model.calls == 1
  run(body())


def test_connection_refused_is_retried_until_the_server_is_back(tmp_path):
  async def body():
    async with fm.FakeModel([fm.say("x")]) as gone:
      port = gone.port
    ctx = fakes.make_ctx(tmp_path, retry_waits=(0.05,))
    client = fm.make_client(f"http://127.0.0.1:{port}/v1")
    model = ModelClient(ctx.session, ctx.cfg, ctx.state, client=client, model_name="glm-5.2")
    task = asyncio.ensure_future(model.complete(convo(), TOOLS, role="worker", timeout=20))
    await asyncio.sleep(0.3)
    assert not task.done()
    async with fm.FakeModel([fm.say("back")], port=port):
      reply = await task
    assert reply.text == "back"
    await client.close()
  run(body())


def test_retries_continue_past_the_listed_waits(tmp_path):
  async def body():
    script = [fm.http_error(500)] * 9 + [fm.say("finally")]
    async with rig(tmp_path, script, retry_waits=(0.01, 0.02)) as (ctx, model, fake):
      reply = await model.complete(convo(), TOOLS, role="worker", timeout=30)
      assert reply.text == "finally" and len(fake.requests) == 10
      assert reply.usage["input_tokens"] > 0
      rows = [json.loads(line) for line in (ctx.state.dir / "usage.jsonl").read_text().splitlines()]
      assert rows[-1]["attempts"] == 10
  run(body())


def test_never_sleeps_past_the_timeout(tmp_path):
  async def body():
    async with rig(tmp_path, lambda req, i: fm.http_error(500), retry_waits=(0.05, 30.0)) as (_, model, fake):
      started = time.monotonic()
      with pytest.raises(asyncio.TimeoutError):
        await model.complete(convo(), TOOLS, role="worker", timeout=1.0)
      assert time.monotonic() - started < 3  # not the 30 s the schedule asks for
      assert 1 <= len(fake.requests) <= 3
      assert model.calls == 0
  run(body())


def test_timeout_keeps_the_partial_text(tmp_path):
  text = "The deliverables are written. " * 6

  async def body():
    async with rig(tmp_path, [fm.slow(5, fm.say(text), mid_stream=True)]) as (_, model, _fake):
      started = time.monotonic()
      with pytest.raises(asyncio.TimeoutError) as info:
        await model.complete(convo(), TOOLS, role="worker", tool_choice="none", timeout=0.8)
      assert time.monotonic() - started < 4
      assert model.partial_text and text.startswith(model.partial_text)
      assert info.value.partial_text == model.partial_text
  run(body())


def test_idle_stream_is_dropped_and_retried(tmp_path):
  async def body():
    script = [fm.slow(5, fm.say("stalled " * 20), mid_stream=True), fm.say("fresh")]
    async with rig(tmp_path, script) as (_, model, fake):
      model.idle_sec = 0.3
      started = time.monotonic()
      reply = await model.complete(convo(), TOOLS, role="worker", timeout=20)
      assert reply.text == "fresh" and len(fake.requests) == 2
      assert time.monotonic() - started < 4.5
  run(body())


def test_permanent_status_gives_up(tmp_path):
  async def body():
    async with rig(tmp_path, lambda req, i: fm.http_error(403, {"error": {"message": "key not allowed for this model"}})) as (ctx, model, fake):
      with pytest.raises(ModelGiveUp):
        await model.complete(convo(), TOOLS, role="worker", timeout=20)
      assert len(fake.requests) == ModelClient.MAX_FATAL + 1
      assert [f["category"] for f in ctx.state.failures] == ["protocol_error"]
  run(body())


# ---------------------------------------------------------------------------
# 400s: context overflow and the repair ladder
# ---------------------------------------------------------------------------
def bad(message):
  return fm.http_error(400, {"error": {"message": message, "type": "invalid_request_error"}})


def test_context_overflow_is_raised_not_retried(tmp_path):
  async def body():
    async with rig(tmp_path, [fm.context_overflow(), fm.say("ok")]) as (ctx, model, fake):
      with pytest.raises(ContextOverflow):
        await model.complete(convo(), TOOLS, role="worker", timeout=20)
      assert len(fake.requests) == 1 and model.calls == 0
      assert model.last_prompt_tokens == 215032
      assert not ctx.state.failures  # the agent loop owns that record
      assert (await model.complete(convo(), TOOLS, role="worker")).text == "ok"
    # the window stated by the endpoint replaces a larger table value
    wording = ("This model's maximum context length is 65536 tokens. However, your messages resulted in 70211 tokens."
               " Please reduce the length of the messages.")
    async with rig(tmp_path / "b", [bad(wording)], name="mystery-model") as (_, model, _fake):
      with pytest.raises(ContextOverflow):
        await model.complete(convo(), TOOLS, role="worker")
      assert model.context_window == 65536
    # an error that names no window, for a prompt far under the window: nothing is learned from the
    # first one; from the second on the prompt that did not fit becomes the window (with a floor)
    too_long = bad("Input is too long for requested model.")
    async with rig(tmp_path / "d", lambda req, i: too_long, name="gemini-4-argon") as (_, model, _fake):
      assert model.context_window == 1_048_576
      with pytest.raises(ContextOverflow):
        await model.complete(convo() + [{"role": "user", "content": "x" * 200_000}], TOOLS, role="worker")
      assert model.context_window == 1_048_576
      with pytest.raises(ContextOverflow):
        await model.complete(convo() + [{"role": "user", "content": "x" * 200_000}], TOOLS, role="worker")
      assert 50_000 <= model.context_window < 60_000
    # ... but a prompt that is already near the window is believed at once
    async with rig(tmp_path / "d2", lambda req, i: too_long, name="gemini-4-argon") as (_, model, _fake):
      with pytest.raises(ContextOverflow):
        await model.complete(convo() + [{"role": "user", "content": "x" * 2_400_000}], TOOLS, role="worker")
      assert 600_000 <= model.context_window < 700_000
      with pytest.raises(ContextOverflow):
        await model.complete(convo(), TOOLS, role="worker")
      assert model.context_window == ModelClient.MIN_LEARNED_WINDOW
    # the same refusal arriving inside the stream
    in_stream = fm.stream_error("prompt is too long: 300000 tokens > 200000 maximum", type="invalid_request_error")
    async with rig(tmp_path / "c", [in_stream]) as (_, model, _fake):
      with pytest.raises(ContextOverflow):
        await model.complete(convo(), TOOLS, role="worker")
  run(body())


def test_ladder_drops_effort_and_remembers(tmp_path):
  def policy(request, index):
    if "reasoning_effort" in request:
      return bad("Unknown parameter: 'reasoning_effort'.")
    return fm.say(f"ok {index}")

  async def body():
    async with rig(tmp_path, policy, name="some-new-model") as (ctx, model, fake):
      first = await model.complete(convo(), TOOLS, role="worker")
      assert first.text == "ok 1" and len(fake.requests) == 2
      second = await model.complete(convo(), TOOLS, role="worker")
      assert second.text == "ok 2" and len(fake.requests) == 3  # the 400 is not paid again
      assert model.repairs == ["drop_effort"]
      failures = [f for f in ctx.state.failures if f["category"] == "protocol_error"]
      assert len(failures) == 1 and failures[0]["recovered"] is True and failures[0]["stage"] == "protocol"
      rows = [json.loads(line) for line in (ctx.state.dir / "usage.jsonl").read_text().splitlines()]
      assert rows[0]["effort"] is None
  run(body())


def test_ladder_drops_cache_marks_but_keeps_effort(tmp_path):
  def policy(request, index):
    if marks(request):
      return bad("messages.0.content.0: Extra inputs are not permitted")  # names nothing useful
    return fm.say("ok")

  async def body():
    async with rig(tmp_path, policy) as (ctx, model, fake):
      reply = await model.complete(convo(), TOOLS, role="worker")
      assert reply.text == "ok"
      # the error did not name the change that helped: it served this call only
      assert model.repairs == [] and len(fake.requests) == 3
      # rung 1 (drop effort) was tried alone, failed, and was undone
      assert "reasoning_effort" not in fake.requests[1] and marks(fake.requests[1]) == 2
      assert fake.requests[-1]["reasoning_effort"] == "medium" and marks(fake.requests[-1]) == 0
      # the second call meets the 400 again; the change that helped before is tried first, then kept
      await model.complete(convo(), TOOLS, role="worker")
      assert len(fake.requests) == 5 and marks(fake.requests[3]) == 2
      assert fake.requests[-1]["reasoning_effort"] == "medium" and marks(fake.requests[-1]) == 0
      assert model.repairs == ["drop_cache_marks"]
      await model.complete(convo(), TOOLS, role="worker")
      assert len(fake.requests) == 6 and marks(fake.requests[-1]) == 0  # the 400 is not paid a third time
      assert len([f for f in ctx.state.failures if f["category"] == "protocol_error"]) == 1
  run(body())


def test_ladder_swaps_the_token_parameter(tmp_path):
  def policy(request, index):
    if "max_completion_tokens" in request:
      return bad("Unsupported parameter: 'max_completion_tokens' is not supported with this model. Use 'max_tokens'.")
    return fm.say("ok")

  async def body():
    async with rig(tmp_path, policy, name="llama-4-maverick") as (_, model, fake):
      assert (await model.complete(convo(), TOOLS, role="worker")).text == "ok"
      assert len(fake.requests) == 2  # the error names the parameter: that rung goes first
      assert fake.requests[1]["max_tokens"] == 8192 and "max_completion_tokens" not in fake.requests[1]
      await model.complete(convo(), TOOLS, role="worker")
      assert "max_tokens" in fake.requests[2] and model.repairs == ["swap_token_param"]
  run(body())


def test_ladder_lowers_the_output_limit(tmp_path):
  def stated(request, index):
    asked = request.get("max_completion_tokens") or request.get("max_tokens")
    if asked > 8192:
      return bad(f"max_tokens: {asked} > 8192, which is the maximum allowed number of output tokens for this model")
    return fm.say("ok")

  def vague(request, index):
    asked = request.get("max_completion_tokens") or request.get("max_tokens")
    if asked > 20000:
      return bad("Invalid request")
    return fm.say("ok")

  async def body():
    async with rig(tmp_path, stated, name="glm-5.2") as (_, model, fake):
      assert (await model.complete(convo(), TOOLS, role="worker")).text == "ok"
      assert len(fake.requests) == 2 and fake.requests[1]["max_completion_tokens"] == 8192
      assert model.repairs == ["halve_output"] and model.max_output == 8192
    async with rig(tmp_path / "b", vague, name="glm-5.2") as (_, model, fake):
      assert (await model.complete(convo(), TOOLS, role="worker")).text == "ok"
      assert fake.requests[-1]["max_completion_tokens"] == 16000
      assert fake.requests[-1]["reasoning_effort"] == "medium"  # the rungs that did not help were undone
      assert model.repairs == [] and model.max_output == 32000  # unnamed: for that call only
      assert (await model.complete(convo(), TOOLS, role="worker")).text == "ok"
      assert model.repairs == ["halve_output"] and model.max_output == 16000  # helped twice: kept
  run(body())


def test_ladder_falls_back_to_non_streaming(tmp_path):
  def policy(request, index):
    if request.get("stream"):
      return bad("Invalid request")
    return fm.call("bash", command="ls")

  async def body():
    async with rig(tmp_path, policy, name="glm-5.2") as (_, model, fake):
      reply = await model.complete(convo(), TOOLS, role="worker")
      assert reply.tool_calls[0]["function"]["name"] == "bash"
      last = fake.requests[-1]
      assert "stream" not in last and "stream_options" not in last
      assert last["reasoning_effort"] == "medium" and last["max_completion_tokens"] == 32000
      assert model.repairs == []  # "Invalid request" names nothing: for that call only
      await model.complete(convo(), TOOLS, role="worker")
      assert "stream" not in fake.requests[-1] and model.repairs == ["no_stream"]
      count = len(fake.requests)
      await model.complete(convo(), TOOLS, role="worker")
      assert len(fake.requests) == count + 1 and "stream" not in fake.requests[-1]
  run(body())


def test_ladder_leaves_out_direct_application_tools_when_the_error_names_a_schema(tmp_path):
  """A refused tool schema: the per-tool MCP functions go, the router and the harness tools stay."""
  from harness import tooling  # pylint: disable=import-outside-toplevel

  async def nothing(ctx, args):
    return ""

  def tool(name, access):
    return tooling.ToolSpec(name, f"tool {name}", tooling.params(path="string: a path"), nothing, access=access)

  tools = [tool("read_any", tooling.READ), tool("search_tools", tooling.MCP_READ),
           tool("call_tool", tooling.MCP_CALL), tool("mail__send_email", tooling.MCP_CALL),
           tool("crm__list_records", tooling.MCP_CALL)]

  def names(request):
    return [t["function"]["name"] for t in request["tools"]]

  def policy(request, index):
    if any("__" in n for n in names(request)):
      return bad("Invalid schema for function 'mail__send_email': unsupported keyword in tools[3].parameters")
    return fm.say(f"ok {index}")

  async def body():
    async with rig(tmp_path, policy, name="gemini-4-argon") as (ctx, model, fake):
      assert [model_mod.is_direct_mcp_tool(t) for t in tools] == [False, False, False, True, True]
      assert not model_mod.is_direct_mcp_tool(TOOLS[0])
      first = await model.complete(convo(), tools, role="worker")
      assert first.text == "ok 1" and len(fake.requests) == 2  # the rung the error names is tried first
      assert names(fake.requests[1]) == ["read_any", "search_tools", "call_tool"]
      assert fake.requests[1]["reasoning_effort"] == fake.requests[0]["reasoning_effort"]
      assert len(tools) == 5  # the caller's list is not touched
      await model.complete(convo(), tools, role="worker")
      assert names(fake.requests[2]) == ["read_any", "search_tools", "call_tool"]  # remembered
      assert model.repairs == ["drop_direct_mcp_tools"]
      failures = [f for f in ctx.state.failures if f["category"] == "protocol_error"]
      assert len(failures) == 1 and failures[0]["recovered"] is True
  run(body())


def test_ladder_gives_up_and_restores_the_request_shape(tmp_path):
  async def body():
    async with rig(tmp_path, lambda req, i: bad("messages: something is malformed")) as (ctx, model, fake):
      with pytest.raises(ModelGiveUp):
        await model.complete(convo(), TOOLS, role="worker", timeout=30)
      # the original request, five single rungs, then all the changes at once
      assert len(fake.requests) == 7
      combined = fake.requests[-1]
      assert "reasoning_effort" not in combined and marks(combined) == 0 and "stream" not in combined
      assert combined["max_tokens"] == 16000
      assert model.repairs == []
      failures = [f for f in ctx.state.failures if f["category"] == "protocol_error"]
      assert len(failures) == 1 and failures[0]["recovered"] is False
      fake.policy = [fm.say("x")] * 20  # the shape went back to the default
      fake.requests.clear()
    async with rig(tmp_path / "b", [bad("nope")] * 7 + [fm.say("fine")]) as (_, model, fake):
      with pytest.raises(ModelGiveUp):
        await model.complete(convo(), TOOLS, role="worker")
      await model.complete(convo(), TOOLS, role="worker")
      last = fake.requests[-1]
      assert last["stream"] is True and last["reasoning_effort"] == "medium" and marks(last) == 2
      assert last["max_completion_tokens"] == 32000
  run(body())


def test_a_change_on_trial_is_undone_when_the_call_ends_unconfirmed(tmp_path):
  def policy(request, index):
    return bad("Invalid request") if index == 0 else fm.http_error(500)

  async def body():
    async with rig(tmp_path, policy, retry_waits=(0.05,)) as (_, model, fake):
      with pytest.raises(asyncio.TimeoutError):
        await model.complete(convo(), TOOLS, role="worker", timeout=0.5)
      assert len(fake.requests) >= 2 and "reasoning_effort" not in fake.requests[1]  # rung 1 was on trial
      assert model.repairs == []
      fake.policy = [fm.say("ok")] * 50
      fake.requests.clear()
      # (the scripted list is indexed by request number, which restarted)
      await model.complete(convo(), TOOLS, role="worker")
      assert fake.requests[-1]["reasoning_effort"] == "medium"  # the trial change did not stick
  run(body())


def test_last_waits_shrink_to_fit_the_timeout(tmp_path):
  async def body():
    script = [fm.http_error(503)] * 3 + [fm.say("made it")]
    async with rig(tmp_path, script, retry_waits=(0.05, 60.0)) as (_, model, fake):
      model.MIN_LAST_TRY_SEC = 0.2
      started = time.monotonic()
      reply = await model.complete(convo(), TOOLS, role="worker", timeout=3.0)
      # the 60 s wait was cut to fit: the call still succeeded inside its 3 s
      assert reply.text == "made it" and time.monotonic() - started < 3.0
  run(body())


# ---------------------------------------------------------------------------
# usage and caps
# ---------------------------------------------------------------------------
def test_usage_is_reported_three_ways(tmp_path, capsys):
  usage = {"prompt_tokens": 1200, "completion_tokens": 45, "total_tokens": 1245,
           "prompt_tokens_details": {"cached_tokens": 1000}}

  async def body():
    async with rig(tmp_path, [fm.say("hello", usage=usage)]) as (ctx, model, _fake):
      reply = await model.complete(convo(), TOOLS, role="verifier")
      assert reply.usage == {"input_tokens": 1200, "output_tokens": 45, "cache_read_tokens": 1000}
      assert ctx.session.usages == [{"model": "claude-opus-5-5", "input_tokens": 1200, "output_tokens": 45,
                                     "cache_read_tokens": 1000}]
      counters = ctx.state.counters
      assert (counters["model_calls"], counters["input_tokens"], counters["output_tokens"],
              counters["cache_read_tokens"]) == (1, 1200, 45, 1000)
      assert model.last_prompt_tokens == 1200 and model.total_tokens == 1245
      row = json.loads((ctx.state.dir / "usage.jsonl").read_text().splitlines()[-1])
      assert row["role"] == "verifier" and row["model"] == "claude-opus-5-5" and row["input_tokens"] == 1200
      assert row["effort"] == "high" and row["finish_reason"] == "stop" and row["latency_s"] >= 0
  run(body())
  lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("USAGE ")]
  assert len(lines) == 1
  printed = json.loads(lines[0][len("USAGE "):])
  assert printed["input_tokens"] == 1200 and printed["cache_read_tokens"] == 1000 and printed["role"] == "verifier"
  assert "estimated" not in printed


def test_usage_spellings_and_estimate(tmp_path, capsys):
  anthropic_style = {"input_tokens": 100, "output_tokens": 7, "cache_read_input_tokens": 900,
                     "cache_creation_input_tokens": 50}

  async def body():
    script = [fm.say("a", usage=anthropic_style), fm.say("four", usage=None)]
    async with rig(tmp_path, script, stream=False) as (ctx, model, _fake):
      first = await model.complete(convo(), TOOLS, role="worker")
      # input_tokens for the evaluator is the whole prompt, cache reads included
      assert first.usage == {"input_tokens": 1050, "output_tokens": 7, "cache_read_tokens": 900}
      second = await model.complete(convo(), TOOLS, role="worker")
      assert second.usage["estimated"] is True and second.usage["input_tokens"] > 0
      assert second.usage["output_tokens"] == 1
      assert ctx.session.usages[1]["input_tokens"] == second.usage["input_tokens"]
  run(body())
  printed = [json.loads(ln[6:]) for ln in capsys.readouterr().out.splitlines() if ln.startswith("USAGE ")]
  assert "estimated" not in printed[0] and printed[1]["estimated"] is True


def test_read_usage_variants():
  read = model_mod.read_usage
  assert read(None) is None and read({}) is None
  assert read({"prompt_tokens": 10, "completion_tokens": 2}) == {"input_tokens": 10, "output_tokens": 2, "cache_read_tokens": 0}
  assert read({"input_tokens": 10, "output_tokens": 2, "input_tokens_details": {"cached_tokens": 4}}) == {
      "input_tokens": 10, "output_tokens": 2, "cache_read_tokens": 4}
  assert read({"prompt_tokens": 5, "completion_tokens": 1, "prompt_cache_hit_tokens": 20})["input_tokens"] == 25


def test_turn_cap_with_wrap_up_reserve(tmp_path):
  async def body():
    async with rig(tmp_path, lambda req, i: fm.say(f"r{i}")) as (ctx, model, fake):
      ctx.cfg.max_turns = 3
      assert model.turns_left() == 3 and model.budget_ok()
      for _ in range(3):
        await model.complete(convo(), TOOLS, role="worker")
      assert model.turns_left() == 0 and not model.budget_ok()
      with pytest.raises(BudgetExhausted):
        await model.complete(convo(), TOOLS, role="worker")
      assert len(fake.requests) == 3  # refused before any request
      for _ in range(ModelClient.RESERVE_CALLS):  # wrap-ups may still close properly
        assert (await model.complete(convo(), TOOLS, role="wrapup", tool_choice="none")).text
      with pytest.raises(BudgetExhausted):
        await model.complete(convo(), TOOLS, role="wrapup", tool_choice="none")
      assert len(fake.requests) == 3 + ModelClient.RESERVE_CALLS
  run(body())


def test_token_cap(tmp_path):
  usage = {"prompt_tokens": 600, "completion_tokens": 100}

  async def body():
    async with rig(tmp_path, lambda req, i: fm.say("x", usage=usage), max_total_tokens=1000) as (_, model, _fake):
      await model.complete(convo(), TOOLS, role="worker")
      assert model.budget_ok()
      await model.complete(convo(), TOOLS, role="worker")
      assert not model.budget_ok() and model.total_tokens == 1400
      with pytest.raises(BudgetExhausted):
        await model.complete(convo(), TOOLS, role="worker")
      await model.complete(convo(), TOOLS, role="wrapup", tool_choice="none")
    async with rig(tmp_path / "b", lambda req, i: fm.say("x", usage=usage), max_total_tokens=0) as (_, model, _fake):
      for _ in range(5):
        await model.complete(convo(), TOOLS, role="worker")
      assert model.budget_ok()  # 0 disables the token cap
  run(body())


def test_output_limit_leaves_room_in_a_small_window(tmp_path, monkeypatch):
  monkeypatch.setenv("PLE_CONTEXT_WINDOW", "20000")

  async def body():
    async with rig(tmp_path, [fm.say("a")], name="gpt-oss-120b") as (_, model, fake):
      messages = convo() + [{"role": "user", "content": "x" * 40000}]  # about 10k tokens
      await model.complete(messages, TOOLS, role="worker")
      asked = fake.requests[0]["max_completion_tokens"]
      assert 1024 <= asked < 10000
  run(body())


def test_models_route_and_threaded_server():
  import urllib.request  # pylint: disable=import-outside-toplevel

  with fm.ThreadedFakeModel([fm.say("threaded")]) as fake:
    with urllib.request.urlopen(fake.base_url + "/models", timeout=5) as resp:
      assert json.loads(resp.read())["data"][0]["object"] == "model"
    body = json.dumps({"model": "m", "messages": [{"role": "user", "content": "hi"}]}).encode()
    req = urllib.request.Request(fake.base_url + "/chat/completions", data=body,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=5) as resp:
      assert json.loads(resp.read())["choices"][0]["message"]["content"] == "threaded"
    assert fake.requests[0]["model"] == "m" and "/v1/models" in fake.paths


# ---------------------------------------------------------------------------
# regressions from the independent review
# ---------------------------------------------------------------------------
def test_billed_failed_attempts_get_their_own_usage_frame(tmp_path):
  used = {"prompt_tokens": 5000, "completion_tokens": 700, "total_tokens": 5700}
  script = [fm.no_finish_reason(fm.say("partial answer", usage=used)),
            fm.no_finish_reason(fm.say("partial", usage=None)),  # no usage reported: nothing to bill
            fm.say("ok", usage=used)]

  async def body():
    async with rig(tmp_path, script) as (ctx, model, fake):
      reply = await model.complete(convo(), None, role="worker", timeout=30)
      assert reply.text == "ok" and len(fake.requests) == 3
      frame = {"model": "claude-opus-5-5", "input_tokens": 5000, "output_tokens": 700, "cache_read_tokens": 0}
      assert ctx.session.usages == [frame, frame]  # one per attempt that reported usage
      assert model.total_tokens == 11400 and model.calls == 1
      assert ctx.state.counters["model_calls"] == 1 and ctx.state.counters["input_tokens"] == 10000
      rows = [json.loads(line) for line in (ctx.state.dir / "usage.jsonl").read_text().splitlines()]
      assert [r.get("failed") for r in rows] == ["no_finish", None]
  run(body())


def test_request_size_errors_do_not_shrink_the_window(tmp_path):
  wordings = [
      fm.http_error(413, "Request Entity Too Large"),
      bad("Request payload size exceeds the limit: 20971520 bytes."),
      bad("Too many images in request: 120 exceeds limit of 100"),
  ]

  async def body():
    for n, wording in enumerate(wordings):
      async with rig(tmp_path / str(n), [wording, wording, wording]) as (_, model, _fake):
        for _ in range(3):
          with pytest.raises(ContextOverflow):  # still an overflow: the agent loop drops images and shrinks
            await model.complete(convo(), None, role="worker", timeout=30)
        assert model.context_window == 200_000
        assert model._output_limit(convo()) == 32000  # pylint: disable=protected-access
  run(body())


def test_rate_limit_wording_is_retried_not_an_overflow(tmp_path):
  limit = "This request would exceed your organization's rate limit of 400,000 input tokens per minute"

  async def body():
    # as an error inside the stream, and as a 400
    for n, fault in enumerate([fm.stream_error(limit, type="rate_limit_error"), bad(limit)]):
      async with rig(tmp_path / str(n), [fault, fm.say("ok")]) as (_, model, fake):
        assert (await model.complete(convo(), None, role="worker", timeout=30)).text == "ok"
        assert len(fake.requests) == 2 and model.context_window == 200_000 and model.repairs == []
        assert fake.requests[1] == fake.requests[0]  # the same request, unchanged
  run(body())


def test_one_spurious_400_changes_nothing_for_later_calls(tmp_path):
  script = [bad("Bad Request"), fm.say("ok"), fm.say("ok2")]

  async def body():
    async with rig(tmp_path, script) as (ctx, model, fake):
      assert (await model.complete(convo(), None, role="worker", timeout=30)).text == "ok"
      assert (await model.complete(convo(), None, role="worker", timeout=30)).text == "ok2"
      assert model.repairs == []
      assert ["reasoning_effort" in r for r in fake.requests] == [True, False, True]
      assert marks(fake.requests[2]) == 2  # cache breakpoints are still sent
      assert not [f for f in ctx.state.failures if f["category"] == "protocol_error"]
  run(body())


def test_direct_application_tools_are_recognised_in_schema_dicts(tmp_path):
  def tool(name):
    return {"type": "function", "function": {"name": name, "description": "t", "parameters": {
        "type": "object", "properties": {}}}}

  schemas = [tool("read_any"), tool("search_tools"), tool("call_tool"), tool("apps__weird"), tool("my apps__x")]
  prefixes = model_mod.mcp_prefixes([{"name": "apps", "url": "http://127.0.0.1:1/mcp/"}])
  assert prefixes == ("apps__",)
  assert [model_mod.is_direct_mcp_tool(t, prefixes) for t in schemas] == [False, False, False, True, False]
  assert not model_mod.is_direct_mcp_tool(tool("apps__weird"))  # no server known: nothing is assumed
  assert model_mod.mcp_prefixes([{"name": "my apps"}, {"url": "x"}, "junk"]) == ("my_apps__",)

  def names(request):
    return [t["function"]["name"] for t in request.get("tools") or []]

  def policy(request, index):
    if "apps__weird" in names(request):
      return bad("Invalid schema for function 'apps__weird': unsupported keyword")
    return fm.say("ok")

  async def body():
    async with fm.FakeModel(policy) as fake:
      client = fm.make_client(fake)
      ctx = fakes.make_ctx(tmp_path, mcp_servers=[{"name": "apps", "url": "http://127.0.0.1:1/mcp/"}])
      model = ModelClient(ctx.session, ctx.cfg, ctx.state, client=client, model_name="gemini-4-argon")
      try:
        # schema dicts, as the agent loop and the closing phase pass them
        assert (await model.complete(convo(), schemas[:4], role="worker", timeout=30)).text == "ok"
        assert len(fake.requests) == 2 and names(fake.requests[1]) == ["read_any", "search_tools", "call_tool"]
        assert model.repairs == ["drop_direct_mcp_tools"]
        await model.complete(convo(), schemas[:4], role="worker", timeout=30)
        assert len(fake.requests) == 3 and names(fake.requests[2]) == ["read_any", "search_tools", "call_tool"]
      finally:
        await client.close()
  run(body())


def test_cache_mark_goes_on_the_last_text_part_of_a_list_content():
  image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}
  messages = [{"role": "system", "content": "s"},
              {"role": "user", "content": [{"type": "text", "text": "first"}, {"type": "text", "text": "label"}, image]}]
  out = model_mod.marked(messages)
  assert out[1]["content"] == [{"type": "text", "text": "first"},
                               {"type": "text", "text": "label", "cache_control": {"type": "ephemeral"}}, image]
  assert "cache_control" not in out[1] and marks(out) == 2
  assert marks(messages) == 0  # the stored conversation is not touched
  only_image = model_mod.marked([{"role": "system", "content": "s"}, {"role": "user", "content": [image]}])
  assert only_image[1]["cache_control"] == {"type": "ephemeral"} and marks(only_image) == 2


def test_trailing_fragment_repeating_the_name_starts_no_call():
  def assemble(fragments):
    acc = model_mod._Assembler()  # pylint: disable=protected-access
    for fragment in fragments:
      acc.add_call(fragment)
    return [(c["id"], c["name"], c["arguments"]) for c in acc.calls.values()]

  done = {"index": 0, "id": "a", "function": {"name": "f", "arguments": '{"p": "a"}'}}
  assert assemble([done, {"index": 0, "function": {"name": "f", "arguments": ""}}]) == [("a", "f", '{"p": "a"}')]
  assert assemble([done, {"index": 0, "function": {"name": "f"}}]) == [("a", "f", '{"p": "a"}')]
  assert assemble([{"function": {"name": "f", "arguments": "{}"}}, {"function": {"name": "f", "arguments": ""}}]) == [
      ("", "f", "{}")]
  # a second call of the same tool still counts: it brings arguments, an id, or another name
  assert len(assemble([done, {"index": 0, "function": {"name": "f", "arguments": '{"p": "b"}'}}])) == 2
  assert len(assemble([done, {"index": 0, "id": "b", "function": {"name": "f", "arguments": ""}}])) == 2
  assert len(assemble([done, {"index": 0, "function": {"name": "g", "arguments": ""}}])) == 2
  # ... and a call whose arguments are still arriving is continued, not dropped
  assert assemble([{"index": 0, "id": "a", "function": {"name": "f", "arguments": '{"p":'}},
                   {"index": 0, "function": {"name": "f", "arguments": ""}},
                   {"index": 0, "function": {"arguments": ' 1}'}}]) == [("a", "f", '{"p": 1}')]


def test_log_lines_do_not_quote_the_endpoint_error(tmp_path):
  secret = "the confidential tender price is 4711 EUR"
  script = [
      fm.http_error(503, {"error": {"message": f"upstream failed while reading: {secret}", "type": "server_error"}}),
      bad(f"messages.1.content: invalid value near '{secret}'"),
      fm.say("ok"),
      bad(f"prompt is too long: 215032 tokens > 200000 maximum ({secret})"),
  ]

  async def body():
    async with rig(tmp_path, script) as (ctx, model, fake):
      assert (await model.complete(convo(), None, role="worker", timeout=30)).text == "ok"
      with pytest.raises(ContextOverflow):
        await model.complete(convo(), None, role="worker", timeout=30)
      logs = "\n".join(str(line) for line in ctx.session.logs)
      assert "model call failed (http_503: status 503" in logs and "400 from the endpoint (status 400" in logs
      assert "context overflow (status 400" in logs and "digest " in logs
      assert "4711" not in logs and "confidential" not in logs and "upstream failed" not in logs
  run(body())
