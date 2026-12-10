# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""Tests of harness/context.py: clipping, estimates, compaction and its validity."""

from __future__ import annotations

import asyncio
import copy
import json
import random
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fakes  # noqa: E402  pylint: disable=wrong-import-position

from harness import context  # noqa: E402  pylint: disable=wrong-import-position


def run(coro):
  return asyncio.run(coro)


def make_ctx(tmp_path, window=200_000, **knobs):
  ctx = fakes.make_ctx(tmp_path, **knobs)
  ctx.model = SimpleNamespace(context_window=window, last_prompt_tokens=0)
  return ctx


def turn(i, size=3000, n_calls=1, text=None, extra=None, name="read_any"):
  """One assistant turn with `n_calls` tool calls, and its results."""
  tool_calls = []
  for k in range(n_calls):
    tool_calls.append({
        "id": f"c{i}_{k}", "type": "function",
        "function": {"name": name, "arguments": json.dumps({"path": f"/data/file_{i}_{k}.pdf", "pages": "1-3"})}})
  assistant = {"role": "assistant", "content": text, "tool_calls": tool_calls, **(extra or {})}
  results = [{"role": "tool", "tool_call_id": c["id"], "content": f"RESULT {c['id']} " + "x" * size} for c in tool_calls]
  return [assistant] + results


def long_convo(turns=30, size=3000, **kw):
  messages = [{"role": "system", "content": "SYSTEM PROMPT"}, {"role": "user", "content": "THE TASK BRIEF"}]
  for i in range(turns):
    messages += turn(i, size, **kw)
  return messages


# ---------------------------------------------------------------------------
# clip_result / estimate / trigger
# ---------------------------------------------------------------------------
def test_clip_result_policies(tmp_path):
  ctx = make_ctx(tmp_path)
  text = "HEAD" + "a" * 50_000 + "TAIL"
  digest = context.clip_result(ctx.cfg, text, "/tmp/run/x/extracts/a.txt")
  assert digest.startswith("HEAD") and digest.endswith("TAIL")
  assert len(digest) < ctx.cfg.tool_result_chars + 200
  assert "full output saved at /tmp/run/x/extracts/a.txt: grep or slice it with python_run" in digest
  assert "characters cut" in digest
  plain = context.clip_result(ctx.cfg, text)
  assert "full output saved" not in plain and len(plain) < ctx.cfg.tool_result_chars + 100
  assert context.clip_result(ctx.cfg, "short", "/p") == "short"
  ctx.cfg.context_policy = "raw"
  raw = context.clip_result(ctx.cfg, text)
  assert ctx.cfg.raw_result_chars <= len(raw) < ctx.cfg.raw_result_chars + 100
  assert context.clip_result(ctx.cfg, None) == ""


def test_estimate_counts_arguments_and_images():
  base = [{"role": "user", "content": "x" * 4000}]
  assert 1000 <= context.estimate_tokens(base) <= 1010
  with_call = base + [{"role": "assistant", "content": None, "tool_calls": [
      {"id": "a", "type": "function", "function": {"name": "python_run", "arguments": json.dumps({"code": "y" * 8000})}}]}]
  assert context.estimate_tokens(with_call) - context.estimate_tokens(base) >= 2000
  image = {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "A" * 2_000_000}}
  with_image = base + [{"role": "user", "content": [{"type": "text", "text": "page"}, image]}]
  added = context.estimate_tokens(with_image) - context.estimate_tokens(base)
  assert context.IMAGE_TOKENS <= added <= context.IMAGE_TOKENS + 20  # not the base64 length
  with_extra = base + [{"role": "assistant", "content": "a", "reasoning_content": "r" * 4000}]
  assert context.estimate_tokens(with_extra) - context.estimate_tokens(base) >= 1000


def test_trigger_rule(tmp_path):
  ctx = make_ctx(tmp_path, window=200_000)
  assert context.threshold(ctx.cfg, ctx.model) == 120_000  # 0.6 x window < compact_at_tokens
  ctx.model.context_window = 1_048_576
  assert context.threshold(ctx.cfg, ctx.model) == ctx.cfg.compact_at_tokens == 140_000
  ctx.model.last_prompt_tokens = 140_001
  assert context.should_compact(ctx.cfg, ctx.model)
  ctx.model.last_prompt_tokens = 139_000
  assert not context.should_compact(ctx.cfg, ctx.model)
  assert context.should_compact(ctx.cfg, ctx.model, prompt_tokens=150_000)


def test_args_brief_shows_locations_not_content():
  arguments = json.dumps({"path": "/app/out/report.xlsx", "content": "SECRET " * 50, "timeout_sec": 30, "sheet": "Loads",
                          "note": "short text"})
  logged = context.args_brief(arguments, for_log=True)
  # a log line names nothing of the task: a location is its extension, length and a hash
  assert "report" not in logged and "Loads" not in logged and "timeout_sec=30" in logged
  assert re.search(r"path=<\.xlsx 20 chars #[0-9a-f]{8}>", logged) and re.search(r"sheet=<5 chars #[0-9a-f]{8}>", logged)
  assert "SECRET" not in logged and "short text" not in logged and "<350 chars>" in logged
  assert logged == context.args_brief(arguments, for_log=True)  # the same file gives the same mark
  shown = context.args_brief(arguments)
  assert "/app/out/report.xlsx" in shown and "Loads" in shown
  assert "short text" in shown and "SECRET" not in shown
  assert len(context.args_brief(json.dumps({"path": "/p/" + "d" * 500}), for_log=True)) < 200
  assert "not JSON" in context.args_brief("{broken")


# ---------------------------------------------------------------------------
# structure
# ---------------------------------------------------------------------------
def test_ensure_valid_repairs_orphans_and_missing_results():
  messages = long_convo(3, n_calls=2)
  assert context.is_valid(messages) and context.ensure_valid(messages) == 0
  broken = copy.deepcopy(messages)
  del broken[2]  # an assistant turn: its two results are now orphans
  del broken[-1]  # a result: its call is now unanswered
  assert not context.is_valid(broken)
  assert context.ensure_valid(broken) == 3
  assert context.is_valid(broken)
  assert broken[-1]["role"] == "tool" and broken[-1]["content"].startswith("error:")


# ---------------------------------------------------------------------------
# tier 1
# ---------------------------------------------------------------------------
def test_tier1_trims_old_results_in_one_batch(tmp_path):
  ctx = make_ctx(tmp_path, compact_at_tokens=20_000)  # 30 results x 750 tokens: over the trigger
  messages = long_convo(30)
  messages[3]["content"] = ("exit 0\n" + "y" * 5000
                            + "\n[... 9000 characters cut; full output saved at /tmp/run/s/work/out_1.txt: grep or slice it with python_run ...]\ntail")
  before = copy.deepcopy(messages)
  assert context.should_compact(ctx.cfg, ctx.model, context.estimate_tokens(messages))
  assert run(context.compact(ctx, messages, "worker")) is True
  assert len(messages) == len(before)  # tier 1 removes nothing
  results = [m for m in messages if m["role"] == "tool"]
  old, recent = results[:-context.KEEP_RECENT_RESULTS], results[-context.KEEP_RECENT_RESULTS:]
  assert recent == [m for m in before if m["role"] == "tool"][-context.KEEP_RECENT_RESULTS:]
  for m in old:
    assert len(m["content"]) < 700
    assert "read_any(" in m["content"] and "/data/file_" in m["content"] and "Re-run the tool if needed" in m["content"]
  assert "full output is saved at /tmp/run/s/work/out_1.txt" in messages[3]["content"]
  assert [m for m in messages if m["role"] != "tool"] == [m for m in before if m["role"] != "tool"]
  assert context.is_valid(messages)
  assert ctx.state.counters["compactions"] == 1
  events = [json.loads(line) for line in (ctx.state.dir / "events.jsonl").read_text().splitlines()]
  compactions = [e for e in events if e["kind"] == "compaction"]
  assert len(compactions) == 1 and compactions[0]["tier"] == 1 and compactions[0]["trimmed"] == 18
  assert any("compaction" in line for line in ctx.session.logs)
  # well under the trigger now: the prefix stays stable for many turns
  assert context.estimate_tokens(messages) <= context.LOW_WATER * 20_000
  assert not context.should_compact(ctx.cfg, ctx.model, context.estimate_tokens(messages))


def test_tier1_leaves_unread_and_short_results_alone(tmp_path):
  ctx = make_ctx(tmp_path, compact_at_tokens=6_000)
  messages = long_convo(2, size=100) + turn(99, size=2500, n_calls=16)  # one turn with 16 unread results
  before = copy.deepcopy(messages)
  run(context.compact(ctx, messages, "worker"))
  assert messages[-16:] == before[-16:]  # nothing the model has not read yet is trimmed
  assert context.is_valid(messages)


def test_tier1_drops_old_images(tmp_path):
  ctx = make_ctx(tmp_path, compact_at_tokens=8_000)
  image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}
  messages = [{"role": "system", "content": "S"}, {"role": "user", "content": "task"}]
  for i in range(8):
    messages += turn(i, size=100)
    messages.append({"role": "user", "content": [{"type": "text", "text": f"page {i}"}, image, image]})
  assert run(context.compact(ctx, messages, "worker")) is True
  with_images = [m for m in messages if isinstance(m.get("content"), list)]
  assert len(with_images) == context.KEEP_RECENT_IMAGES
  stubs = [m for m in messages if isinstance(m.get("content"), str) and "image(s) removed" in m["content"]]
  assert len(stubs) == 6 and stubs[0]["content"].startswith("page 0")
  assert context.is_valid(messages)


# ---------------------------------------------------------------------------
# tier 2
# ---------------------------------------------------------------------------
def fill_state(ctx):
  state = ctx.state
  state.set_notebook("FACT: design wind speed 42 m/s\nDECISION: use 6 mm fillet welds")
  state.contract.update({
      "task_type": "calculation", "discipline": "structural",
      "deliverables": [{"id": "D1", "path": "/app/out/calc.xlsx", "kind": "file", "format": "xlsx",
                        "required_contents": ["Summary", "Loads"], "template": None}],
      "hard_constraints": [{"id": "H1", "statement": "Utilisation of every member <= 1.0", "limit": "1.0"}],
      "objective": {"statement": "Minimise steel mass", "direction": "min", "metric": "kg", "baseline": ""},
  })
  state.upsert_constraint({"id": "H1", "statement": "Utilisation <= 1.0", "computed": 1.08, "limit": 1.0,
                           "status": "fail", "hard": True})
  state.upsert_constraint({"id": "H2", "statement": "Deflection <= L/360", "status": "pass"})
  state.upsert_number({"id": "N1", "name": "wind pressure", "value": 1.1, "unit": "kPa"})
  state.plan_md = "# Plan\n## 1. Loads\nwind and dead\n## 2. Member checks\n## 3. Workbook\n"
  state.deliverable_status["/app/out/calc.xlsx"] = {"exists": True, "size": 20480, "parsed_ok": True}
  state.meta["files_written"] = ["/app/out/notes.md"]
  state.task_workdir = "/tmp/ple"


def test_tier2_replaces_the_middle_with_one_state_summary(tmp_path):
  ctx = make_ctx(tmp_path, compact_at_tokens=6_000)
  fill_state(ctx)
  extra = {"thinking_blocks": [{"type": "thinking", "thinking": "t", "signature": "sig"}]}
  messages = long_convo(30, size=400, text="Checking the next file.", extra=extra)
  messages[-2]["tool_calls"][0]["extra_content"] = {"google": {"thought_signature": "KEEP"}}
  before = copy.deepcopy(messages)
  # results of 400 chars are never trimmed by tier 1, so this must go to tier 2
  assert run(context.compact(ctx, messages, "worker")) is True
  assert messages[:2] == before[:2]  # system + first user
  summary = messages[2]
  assert summary["role"] == "user" and summary["content"].startswith(context.SUMMARY_MARK)
  assert messages[3:] == before[-(len(messages) - 3):]  # the tail is untouched, provider fields included
  assert context.KEEP_TAIL_MESSAGES <= len(messages) - 3 <= context.KEEP_TAIL_MESSAGES + 1
  assert messages[3]["role"] != "tool"
  assert messages[-2]["tool_calls"][0]["extra_content"] == {"google": {"thought_signature": "KEEP"}}
  assert all(m.get("thinking_blocks") == extra["thinking_blocks"] for m in messages[3:] if m["role"] == "assistant")
  assert context.is_valid(messages)
  text = summary["content"]
  for needle in ("design wind speed 42 m/s", "/app/out/calc.xlsx", "Summary; Loads", "H1", "Utilisation of every member",
                 "Minimise steel mass", "1 fail", "1 pass", "computed 1.08 vs limit 1.0", "/app/out/notes.md", "20480 bytes",
                 "# Plan", "## 2. Member checks", "read_any(", "Checking the next file.",
                 str(ctx.state.extracts), str(ctx.state.work), "/tmp/ple", "compacted", "Numbers ledger: 1"):
    assert needle in text, needle
  assert ctx.state.counters["compactions"] == 1
  # a later compaction replaces the old summary: there is only ever one
  for i in range(100, 120):
    messages += turn(i, size=400)
  assert run(context.compact(ctx, messages, "worker")) is True
  assert sum(1 for m in messages if isinstance(m.get("content"), str) and m["content"].startswith(context.SUMMARY_MARK)) == 1
  assert messages[:2] == before[:2] and context.is_valid(messages)
  # nothing left to do: no change, no counter, no log spam
  count = ctx.state.counters["compactions"]
  assert run(context.compact(ctx, messages, "worker")) is False
  assert ctx.state.counters["compactions"] == count


def test_tier2_never_splits_a_turn(tmp_path):
  ctx = make_ctx(tmp_path, compact_at_tokens=3_000)
  for n_calls in (1, 2, 3, 5, 9):
    messages = long_convo(12, size=300, n_calls=n_calls)
    first_user = messages[1]
    assert run(context.compact(ctx, messages, "worker")) is True
    assert context.is_valid(messages), n_calls
    assert messages[0]["role"] == "system" and messages[1] is first_user
    assert messages[3]["role"] == "assistant"  # the tail starts at a turn, not inside one
    assert len(messages[3]["tool_calls"]) == n_calls
    assert [m["role"] for m in messages[4:4 + n_calls]] == ["tool"] * n_calls


def test_tier2_tail_respects_the_keep_budget(tmp_path):
  ctx = make_ctx(tmp_path, compact_at_tokens=30_000, compact_keep_tokens=4_000)
  messages = long_convo(12, size=700)  # 700-char results are not tier-1 candidates
  messages += turn(50, size=30_000) + turn(51, size=30_000)  # two huge recent turns
  assert run(context.compact(ctx, messages, "worker")) is True
  assert context.is_valid(messages)
  # only the newest turn fits the keep budget; it always stays whole
  assert [m["role"] for m in messages[3:]] == ["assistant", "tool"]
  assert messages[-1]["tool_call_id"] == "c51_0" and len(messages[-1]["content"]) > 30_000


def test_forced_compaction_and_shrink_hard(tmp_path):
  ctx = make_ctx(tmp_path)
  messages = long_convo(20, size=5000)
  assert run(context.compact(ctx, messages, "worker", force=True)) is True
  assert messages[2]["content"].startswith(context.SUMMARY_MARK)
  assert len(messages) - 3 <= context.FORCED_TAIL_MESSAGES + 1 and context.is_valid(messages)
  messages = long_convo(10, size=5000)
  changed = context.shrink_hard(messages, 600)
  assert changed == 10 and context.is_valid(messages)
  for m in messages:
    if m["role"] == "tool":
      assert len(m["content"]) < 800 and m["content"].startswith("RESULT") and "characters cut" in m["content"]
  # with a target the oldest results go first and the newest survive
  messages = long_convo(10, size=5000)
  target = context.estimate_tokens(messages) - 4000
  context.shrink_hard(messages, 600, target_tokens=target)
  results = [m for m in messages if m["role"] == "tool"]
  assert len(results[0]["content"]) < 800 and len(results[-1]["content"]) > 5000
  assert context.estimate_tokens(messages) <= target


def test_compact_is_a_no_op_on_short_conversations(tmp_path):
  ctx = make_ctx(tmp_path)
  messages = long_convo(2, size=100)
  before = copy.deepcopy(messages)
  assert run(context.compact(ctx, messages, "worker")) is False
  assert run(context.compact(ctx, messages[:2], "worker")) is False
  assert messages == before and ctx.state.counters["compactions"] == 0


@pytest.mark.parametrize("seed", range(12))
def test_compaction_validity_on_long_synthetic_conversations(tmp_path, seed):
  """Whatever the shape, compaction keeps system + first user and a valid structure."""
  rng = random.Random(seed)
  ctx = make_ctx(tmp_path, compact_at_tokens=rng.choice([4_000, 12_000, 40_000]),
                 compact_keep_tokens=rng.choice([2_000, 40_000]))
  fill_state(ctx)
  image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}
  messages = [{"role": "system", "content": "SYSTEM"}, {"role": "user", "content": "TASK"}]
  for i in range(rng.randint(15, 70)):
    kind = rng.random()
    if kind < 0.75:
      extra = {"thinking_blocks": [{"type": "thinking", "thinking": "t", "signature": f"s{i}"}]} if rng.random() < 0.5 else None
      messages += turn(i, size=rng.choice([50, 700, 3000, 9000]), n_calls=rng.randint(1, 4),
                       text=rng.choice([None, "Some notes."]), extra=extra)
      if rng.random() < 0.2:
        messages.append({"role": "user", "content": [{"type": "text", "text": "images"}, image]})
    elif kind < 0.9:
      messages.append({"role": "user", "content": "[reminder] keep the notebook current"})
    else:
      messages.append({"role": "assistant", "content": "Interim answer."})
      messages.append({"role": "user", "content": "Continue, and finish with your answer."})
  signatures_before = {m["thinking_blocks"][0]["signature"] for m in messages if m.get("thinking_blocks")}
  for step in range(4):
    force = step == 3
    size_before = context.estimate_tokens(messages)
    changed = run(context.compact(ctx, messages, "worker", force=force))
    assert context.is_valid(messages), (seed, step)
    assert messages[0] == {"role": "system", "content": "SYSTEM"}
    assert messages[1] == {"role": "user", "content": "TASK"}
    if changed:
      assert context.estimate_tokens(messages) < size_before
    for m in messages:  # kept assistant turns keep their provider fields whole
      if m.get("thinking_blocks"):
        assert m["thinking_blocks"][0]["signature"] in signatures_before and m["thinking_blocks"][0]["thinking"] == "t"
    for i in range(1000 + step * 10, 1000 + step * 10 + rng.randint(1, 6)):
      messages += turn(i, size=rng.choice([200, 4000]), n_calls=rng.randint(1, 3))
  context.shrink_hard(messages, 500)
  assert context.is_valid(messages)


# ---------------------------------------------------------------------------
# regressions from the independent review
# ---------------------------------------------------------------------------
def _image_message(label, chars):
  return {"role": "user", "content": [
      {"type": "text", "text": label},
      {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "A" * chars}}]}


def test_prune_images_bounds_count_and_bytes_in_batches():
  messages = [{"role": "system", "content": "S"}, {"role": "user", "content": "TASK"}]
  for i in range(context.IMAGE_MESSAGES_HIGH):
    messages.append(_image_message(f"page {i}", 1000))
  before = [dict(m) for m in messages]
  assert context.prune_images(messages) == 0 and messages == before  # at the limit: nothing moves
  messages.append(_image_message("page new", 1000))
  changed = context.prune_images(messages)
  holders = [m for m in messages if isinstance(m["content"], list)]
  assert changed == context.IMAGE_MESSAGES_HIGH + 1 - context.IMAGE_MESSAGES_LOW
  assert len(holders) == context.IMAGE_MESSAGES_LOW and holders[-1]["content"][0]["text"] == "page new"
  assert messages[2]["content"] == "page 0\n[1 image(s) removed to save context; view them again if needed]"
  assert messages[0] == before[0] and messages[1] == before[1] and context.is_valid(messages)
  assert context.prune_images(messages) == 0  # stable until the next batch
  # the byte budget acts on its own, and the newest message stays even when it alone is over it
  heavy = [{"role": "system", "content": "S"}, _image_message("a", 700), _image_message("b", 700),
           _image_message("c", 2000)]
  assert context.prune_images(heavy, budget=1000) == 2
  assert [isinstance(m["content"], list) for m in heavy] == [False, False, False, True]
  two = [_image_message("a", 400), _image_message("b", 400), _image_message("c", 400)]
  assert context.prune_images(two, budget=1000) == 1 and isinstance(two[1]["content"], list)


def test_compact_trigger_moves_above_what_compaction_left():
  cfg = type("Cfg", (), {"compact_at_tokens": 140_000})()
  model = type("Model", (), {"context_window": 200_000})()
  limit = context.threshold(cfg, model)
  assert limit == 120_000 and context.compact_trigger(cfg, model) == limit
  assert context.compact_trigger(cfg, model, floor=40_000) == limit  # a small floor changes nothing
  assert context.compact_trigger(cfg, model, floor=118_000) == 148_000  # floor + a quarter of the trigger
  assert context.compact_trigger(cfg, model, floor=165_000) == 170_000  # capped at 85% of the window
  assert not context.should_compact(cfg, model, 130_000, floor=118_000)
  assert context.should_compact(cfg, model, 130_000) and context.should_compact(cfg, model, 150_000, floor=118_000)
