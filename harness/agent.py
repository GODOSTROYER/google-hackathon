# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""The tool-calling loop shared by every role.

``run_agent`` drives one conversation until the model answers without calling
a tool, or until the step must close (its time threshold `until`, the
watchdog's freeze, a stop event, a turn cap, the task's model budget). Closing
means asking the model once to stop and answer, with ``tool_choice="none"``.

What the loop guarantees:

* The conversation stays valid: every tool call gets exactly one result, in
  call order; an assistant turn is stored only when it has text or calls.
* Tool handlers cannot break it: any exception becomes an ``error: ...``
  result, a handler that would run into the step's wrap-up is cancelled and
  reported as timed out, an unknown tool name gets the list of real ones.
* It never raises for model trouble: it returns ``stop="error"`` with the best
  text so far. ``taskbridge.Cancelled`` and ``asyncio.CancelledError`` always
  propagate.
* Logs carry names, sizes and digests only.

Tool calls of one turn: calls that only read (access ``read`` / ``mcp_read``)
run concurrently; a call that changes something (write, compute, memory,
mcp_call) runs alone, after everything before it in the turn has finished, so
"write the file, then use it" in one turn behaves as the model expects and two
heavy computations never run side by side in the small serve container. Set
the config attribute ``parallel_tools`` to "all" to run every call of a turn
concurrently, or "off" for strictly one at a time.
"""

from __future__ import annotations

import asyncio
import dataclasses
import inspect
import json
import time
from typing import Any

import taskbridge

from harness import context as context_mod
from harness import tooling
from harness.model import BudgetExhausted, ContextOverflow, ModelGiveUp, visible
from harness.state import digest

WRAP_UP_TEXT = "Time is up for this step. Stop and reply with your answer."
TURN_CAP_TEXT = "You have used all the tool turns available for this step. Stop and reply with your answer."
BUDGET_TEXT = "The model budget for this task is used up. Stop and reply with your answer."
CONTINUE_TEXT = "Continue, and finish with your answer."
CUT_TEXT = ("Your reply was cut off at the output limit. Continue exactly where it stopped, and put long content"
            " into files with your tools rather than into a reply.")
MAX_NUDGES = 3  # consecutive empty or cut-off replies that get a "continue"
MAX_OVERFLOW_RETRIES = 3  # consecutive context-overflow errors before giving up
OVERFLOW_KEEP_CHARS = (4000, 1500, 500)  # per retry: what each tool result keeps
SAME_ERROR_HINT_AT = 3  # identical consecutive errors of one tool before the hint
EVENT_GRACE_SEC = 45.0  # a call in flight when freeze/stop fires may still finish within this
GRACE_FLOOR_SEC = 8.0  # ... scaled down on a task shorter than an hour, but never below this
WRAP_UP_FLOOR_SEC = 30.0  # the same for the wrap-up call's allowance
MIN_TOOL_SEC = 2.0  # a tool is not started with less time than this before the wrap-up
HARD_RESULT_CHARS = 120_000  # ceiling for results of tools that clip themselves
MAX_IMAGES_PER_TURN = 8
MAX_IMAGE_B64 = 7_000_000  # about 5 MB of image
MAX_TURN_IMAGE_B64 = 10_000_000  # base64 characters of images shown after one turn
CONCURRENT_ACCESS = (tooling.READ, tooling.MCP_READ)
FILES_WRITTEN_CAP = 300


@dataclasses.dataclass
class AgentResult:
  text: str
  stop: str  # "answer" | "wrap_up" | "turn_cap" | "budget" | "frozen" | "error"
  turns: int
  messages: list


def conversation(system: str, user: Any) -> list:
  """The initial ``[system, user]`` message list of a role."""
  return [{"role": "system", "content": system}, {"role": "user", "content": user}]


async def run_agent(ctx: Any, *, role: str, messages: list, tools: list | None, until: float,
                    final: bool = False, max_turns: int | None = None, on_turn: Any = None,
                    stop_event: Any = None) -> AgentResult:
  """Runs the tool loop on `messages` (extended in place) until the step ends.

  Args:
    ctx: the run context (``ctx.model`` must be set).
    role: the role name, for effort selection, usage rows and logs.
    messages: the conversation; its last message must be a user message.
    tools: the ``ToolSpec`` list this step may use (None: the role's tools
      from ``ctx.tools``).
    until: seconds left on the task clock at which this step wraps up.
    final: keep ``session.final_message`` equal to the newest non-empty text.
    max_turns: model calls allowed in this step (None: only the task's cap).
    on_turn: ``on_turn(ctx, n, messages)`` (sync or async), called before each
      model call with the number of calls made so far; a returned string is
      appended as a user message.
    stop_event: an ``asyncio.Event``; once set the step wraps up.
  """
  run = _Run(ctx, role, messages, tools, until, final, max_turns, on_turn, stop_event)
  # application (MCP) calls get the step's limit too, so that one of them ends
  # with a message of its own instead of being cut at the step's end
  router = getattr(ctx, "mcp", None)
  before = getattr(router, "until", None)
  if router is not None:
    router.until = run.until
  # python_run reads ctx.step_until (with getattr) to cap its own timeout
  had_step, step_before = hasattr(ctx, "step_until"), getattr(ctx, "step_until", None)
  step_set = False
  try:
    ctx.step_until = run.until
    step_set = True
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  try:
    return await run.loop()
  except taskbridge.Cancelled:
    raise
  except Exception as exc:  # pylint: disable=broad-exception-caught
    run.note_error("agent_error", exc)
    try:
      context_mod.ensure_valid(messages)  # no call may stay without a result
    except Exception:  # pylint: disable=broad-exception-caught
      pass
    return run.result("error")
  finally:
    if router is not None and getattr(router, "until", None) == run.until:
      router.until = before
    if step_set:
      try:
        if had_step:
          ctx.step_until = step_before
        else:
          del ctx.step_until
      except Exception:  # pylint: disable=broad-exception-caught
        pass


class _Run:
  """State of one ``run_agent`` call."""

  def __init__(self, ctx, role, messages, tools, until, final, max_turns, on_turn, stop_event):
    self.ctx, self.role, self.messages = ctx, role, messages
    self.until = float(until or 0.0)
    self.final, self.max_turns, self.on_turn, self.stop_event = final, max_turns, on_turn, stop_event
    if tools is None:
      tools = ctx.tools.for_role(role) if ctx.tools is not None else []
    # ToolSpec objects; a bare schema dict is offered to the model but has no handler
    self.specs = {spec.name: spec for spec in tools if hasattr(spec, "handler")}
    self.schemas = [spec.schema() if hasattr(spec, "schema") else spec for spec in tools]
    self.model, self.cfg, self.state, self.clock = ctx.model, ctx.cfg, ctx.state, ctx.clock
    self.turns = 0
    self.nudges = 0
    self.head = ""  # text of a reply that was cut off or needed a nudge
    self.best = ""  # newest non-empty text of this step
    self.partial = ""  # text streamed by a call that ran out of time
    self.overflows = 0
    self.overflow_logged = False
    self.prompt_tokens = float(context_mod.estimate_tokens(messages))
    self.calib = 1.0  # real prompt tokens / estimate, from the last call
    self.floor: float | None = None  # real prompt size on the first call after the last compaction
    self.measure_floor = False
    self.error_streak: dict = {}  # tool name -> (error digest, count)
    self.mode = str(getattr(self.cfg, "parallel_tools", "safe") or "safe").lower()

  # ---- small helpers ----
  def result(self, stop: str, text: str | None = None) -> AgentResult:
    text = text if text else (self.head or self.best or self.partial)
    try:
      self.state.event("agent_stop", role=self.role, stop=stop, turns=self.turns, text_chars=len(text or ""))
    except Exception:  # pylint: disable=broad-exception-caught
      pass
    return AgentResult(text=text or "", stop=stop, turns=self.turns, messages=self.messages)

  def note_error(self, kind: str, exc: BaseException) -> None:
    try:
      self.state.event(kind, role=self.role, error=f"{type(exc).__name__}: {str(exc)[:300]}", turns=self.turns)
    except Exception:  # pylint: disable=broad-exception-caught
      pass

  def keep_text(self, text: str) -> None:
    if text:
      self.best = text
      if self.final:
        self.ctx.session.final_message = text

  def events(self) -> list:
    return [e for e in (getattr(self.ctx, "freeze", None), self.stop_event) if e is not None]

  def closing(self) -> str | None:
    """Why the step must close now ("frozen" / "wrap_up"), or None."""
    freeze = getattr(self.ctx, "freeze", None)
    if freeze is not None and freeze.is_set():
      return "frozen"
    if self.stop_event is not None and self.stop_event.is_set():
      return "wrap_up"
    left = self.clock.left()
    if left is not None and (left < self.until or left <= self.clock.hard_stop_sec):
      return "wrap_up"
    return None

  def scaled(self, seconds: float, floor: float) -> float:
    """A fixed allowance, shortened on a task of less than an hour (never below `floor`)."""
    scale = getattr(self.clock, "scaled", None)
    try:
      return float(scale(seconds, floor)) if callable(scale) else float(seconds)
    except Exception:  # pylint: disable=broad-exception-caught
      return float(seconds)

  async def guarded(self, tasks: list, grace: float | None = None) -> None:
    """Waits for `tasks`; once freeze/stop fires they get `grace` seconds, then are cancelled.

    Never raises for what the tasks do (read each task's outcome afterwards);
    if this coroutine itself is cancelled, the tasks are cancelled with it.
    """
    grace = self.scaled(EVENT_GRACE_SEC, GRACE_FLOOR_SEC) if grace is None else grace
    pending = {t for t in tasks if not t.done()}
    events = self.events()
    waiters = [asyncio.ensure_future(e.wait()) for e in events if not e.is_set()]
    fired = any(e.is_set() for e in events)
    try:
      while pending and not fired:
        done, _ = await asyncio.wait(pending | set(waiters), return_when=asyncio.FIRST_COMPLETED)
        pending -= done
        fired = any(w in done for w in waiters)
      if pending:
        _, late = await asyncio.wait(pending, timeout=grace)
        for task in late:
          task.cancel()
        if late:
          await asyncio.wait(late)
    except BaseException:
      for task in tasks:
        if not task.done():
          task.cancel()
      raise
    finally:
      for waiter in waiters:
        waiter.cancel()

  # ---- the loop ----
  async def loop(self) -> AgentResult:
    if self.model is None:
      raise RuntimeError("no model client on the context")
    while True:
      why = self.closing()
      if why:
        return await self.wrap_up(why, WRAP_UP_TEXT)
      if self.max_turns is not None and self.turns >= self.max_turns:
        return await self.wrap_up("turn_cap", TURN_CAP_TEXT)
      if not self.model.budget_ok():
        return await self.wrap_up("budget", BUDGET_TEXT)
      await self.hook()
      await self.maybe_compact()
      context_mod.ensure_valid(self.messages)
      left = self.clock.left()
      timeout = None if left is None else max(0.0, left - self.until)
      try:
        reply = await self.call_model("auto", timeout, None)
      except asyncio.TimeoutError as exc:
        self.partial = getattr(exc, "partial_text", "") or getattr(self.model, "partial_text", "") or ""
        return await self.wrap_up(self.closing() or "wrap_up", WRAP_UP_TEXT)
      except BudgetExhausted:
        return await self.wrap_up("budget", BUDGET_TEXT)
      except ContextOverflow as exc:
        if not await self.on_overflow(exc):
          return self.result("error")
        continue
      except ModelGiveUp as exc:
        self.note_error("model_give_up", exc)
        return self.result("error")
      self.overflows = 0
      self.turns += 1
      done = await self.take(reply)
      if done is not None:
        return done

  async def call_model(self, tool_choice: str, timeout: float | None, effort: str | None) -> Any:
    """One model call that also ends early when freeze/stop fires (after a grace)."""
    estimate = context_mod.estimate_tokens(self.messages)
    request = self.model.complete(
        self.messages, self.schemas, role=self.role, tool_choice=tool_choice, timeout=timeout, effort=effort)
    if tool_choice == "none":
      # the wrap-up itself is not interrupted by the events that caused it
      reply = await request
    else:
      task = asyncio.ensure_future(request)
      await self.guarded([task])
      if task.cancelled():
        raise asyncio.TimeoutError("stopped: the step is closing")
      reply = task.result()  # re-raises what the call raised
    usage = reply.usage or {}
    real = usage.get("input_tokens") or 0
    if real and not usage.get("estimated") and estimate > 500:
      self.calib = min(2.5, max(0.8, real / estimate))
    self.prompt_tokens = float((real or estimate) + (usage.get("output_tokens") or 0))
    if self.measure_floor:
      # what compaction could not remove, tool definitions included
      self.floor, self.measure_floor = float(real or estimate), False
    return reply

  async def hook(self) -> None:
    if self.on_turn is None:
      return
    try:
      note = self.on_turn(self.ctx, self.turns, self.messages)
      if inspect.isawaitable(note):
        note = await note
    except taskbridge.Cancelled:
      raise
    except Exception as exc:  # pylint: disable=broad-exception-caught
      self.note_error("on_turn_error", exc)
      return
    if not isinstance(note, str) or not note.strip():
      return
    last = self.messages[-1] if self.messages else {}
    if last.get("role") == "assistant" and last.get("tool_calls"):
      return  # a user message may not come between calls and their results
    self.messages.append({"role": "user", "content": note})
    self.prompt_tokens += len(note) / 4

  async def maybe_compact(self) -> None:
    if not context_mod.should_compact(self.cfg, self.model, self.prompt_tokens, self.floor):
      return
    changed = await context_mod.compact(self.ctx, self.messages, self.role, scale=self.calib)
    if changed:
      self.prompt_tokens = context_mod.estimate_tokens(self.messages) * self.calib
      self.measure_floor = True

  async def on_overflow(self, exc: BaseException) -> bool:
    """Shrinks the conversation after a context-overflow error. False: give up."""
    self.overflows += 1
    self.note_error("context_overflow", exc)
    if not self.overflow_logged:
      self.overflow_logged = True
      try:
        left = self.clock.left()
        self.state.failure("protocol", "context_overflow", detected_by="model_api", recovered=True,
                           minutes_left=None if left is None else round(left / 60.0, 1))
      except Exception:  # pylint: disable=broad-exception-caught
        pass
    if self.overflows > MAX_OVERFLOW_RETRIES:
      return False
    await context_mod.compact(self.ctx, self.messages, self.role, force=True, scale=self.calib)
    keep = OVERFLOW_KEEP_CHARS[min(self.overflows, len(OVERFLOW_KEEP_CHARS)) - 1]
    cut = context_mod.shrink_hard(self.messages, keep)
    context_mod.ensure_valid(self.messages)
    self.prompt_tokens = context_mod.estimate_tokens(self.messages) * self.calib
    self.floor, self.measure_floor = None, True
    await self.ctx.log(
        f"context overflow ({self.role}): retry {self.overflows}, tool results cut to {keep} chars ({cut} changed)")
    return True

  # ---- handling one reply ----
  async def take(self, reply: Any) -> AgentResult | None:
    """Stores the turn and runs its tools. Returns the result when the step is done."""
    text = reply.text or ""
    calls = list(reply.tool_calls or [])
    if reply.finish_reason == "content_filter":
      try:
        self.state.failure("protocol", "model_refusal", detected_by="model_api", recovered=bool(text or calls))
      except Exception:  # pylint: disable=broad-exception-caught
        pass
    if not calls:
      # pieces of a cut-off answer are joined as they came (no trimming between them)
      piece = "" if reply.empty else visible(reply.message.get("content"), strip=False)
      joined = self.head + piece if text else self.head
      full = joined.strip()
      if not reply.empty and reply.message.get("content"):
        self.messages.append(reply.message)
      self.keep_text(full)
      self.record_turn(reply, [], "cut" if reply.cut else ("answer" if text else "empty"))
      if text and not reply.cut:
        return self.result("answer", full)
      if self.nudges >= MAX_NUDGES:
        return self.result("answer" if full else "error", full)
      self.nudges += 1
      self.head = joined
      self.messages.append({"role": "user", "content": CUT_TEXT if reply.cut and text else CONTINUE_TEXT})
      return None
    self.nudges, self.head = 0, ""
    self.keep_text(text)
    self.messages.append(reply.message)
    names = [c["function"]["name"] for c in calls]
    outcomes = await self.run_tools(reply, calls)
    images, image_tools = [], []
    for call, (content, pictures) in zip(calls, outcomes):
      if pictures:
        if getattr(self.model, "supports_vision", False):
          images.extend(pictures)
          image_tools.append(call["function"]["name"])
        else:
          content += f"\n[{len(pictures)} image(s) not shown: this model does not read images; use the text extract]"
      self.messages.append({"role": "tool", "tool_call_id": call["id"], "content": content})
    note = self.time_note()
    if note:
      self.messages[-1]["content"] += "\n" + note
    if images:
      shown, size = [], 0
      for image in images[:MAX_IMAGES_PER_TURN]:
        if shown and size + len(image["data_b64"]) > MAX_TURN_IMAGE_B64:
          break  # the request body is bounded in bytes too
        shown.append(image)
        size += len(image["data_b64"])
      label = f"{len(shown)} image(s) returned by {', '.join(dict.fromkeys(image_tools))}, in order."
      if len(images) > len(shown):
        label += f" {len(images) - len(shown)} more were left out; ask for fewer pages at a time."
      self.messages.append(self.model.image_message(shown, label))
      # every later call sends the images again: old ones go, in batches
      dropped = context_mod.prune_images(self.messages)
      if dropped:
        try:
          self.state.event("images_pruned", role=self.role, messages=dropped)
        except Exception:  # pylint: disable=broad-exception-caught
          pass
    self.prompt_tokens += sum(len(c) for c, _ in outcomes) / 4 * self.calib
    self.record_turn(reply, names, "tools")
    return None

  def time_note(self) -> str:
    left = self.clock.left()
    if left is None:
      return ""
    step = max(0, int((left - self.until) // 60))
    note = f"[{step} min left for this step; {max(0, int(left // 60))} min left on the task"
    turns = self.model.turns_left() if hasattr(self.model, "turns_left") else None
    if self.max_turns is not None:
      mine = self.max_turns - self.turns
      turns = mine if turns is None else min(turns, mine)
    if turns is not None and turns <= 10:
      note += f"; {max(0, turns)} tool turns left"
    return note + "]"

  def record_turn(self, reply: Any, names: list, stop: str) -> None:
    try:
      usage = reply.usage or {}
      self.state.step(role=self.role, tools=names, n_chars=len(reply.text or ""), stop=stop)
      self.state.event(
          "turn", role=self.role, n=self.turns, tools=names, text_chars=len(reply.text or ""),
          text_digest=digest(reply.text or ""), finish=reply.finish_reason,
          input_tokens=usage.get("input_tokens"), output_tokens=usage.get("output_tokens"),
          messages=len(self.messages))
    except Exception:  # pylint: disable=broad-exception-caught
      pass

  # ---- tools ----
  def concurrent(self, call: dict) -> bool:
    if self.mode == "all":
      return True
    if self.mode == "off":
      return False
    spec = self.specs.get(call["function"]["name"])
    if spec is not None and getattr(spec, "exclusive", False):
      return False  # runs alone and in call order (bash can change files a later call reads)
    return spec is None or spec.access in CONCURRENT_ACCESS

  async def run_tools(self, reply: Any, calls: list) -> list:
    """Runs the calls of one turn; returns [(result text, images)] in call order."""
    outcomes: list = [None] * len(calls)
    groups: list = []  # lists of call indices; a group runs concurrently
    for i, call in enumerate(calls):
      if self.concurrent(call) and groups and groups[-1][1]:
        groups[-1][0].append(i)
      else:
        groups.append(([i], self.concurrent(call)))
    for indices, _ in groups:
      if self.closing():
        for i in indices:
          outcomes[i] = ("error: not run: this step is closing. Reply with your answer.", [])
        continue
      tasks = [asyncio.ensure_future(self.run_one(reply, calls[i])) for i in indices]
      for t in tasks:
        # read the outcome so a cancelled tool call is not reported as an unretrieved exception
        t.add_done_callback(lambda d: d.cancelled() or d.exception())
      await self.guarded(tasks)
      for i, task in zip(indices, tasks):
        if task.cancelled():
          outcomes[i] = ("error: stopped: this step is closing and the call was cancelled; anything it was"
                         " writing may be incomplete.", [])
          continue
        exc = task.exception()
        if exc is not None:
          for other in tasks:  # retrieve the rest so nothing is left unobserved
            if other is not task and not other.cancelled():
              other.exception()
          raise exc  # only Cancelled / CancelledError get here
        outcomes[i] = task.result()
    return outcomes

  async def run_one(self, reply: Any, call: dict) -> tuple:
    """Runs one tool call. Returns (text for the model, images). Raises only cancellation."""
    name = call["function"]["name"]
    arguments = call["function"]["arguments"]
    started = time.monotonic()
    images: list = []
    full_path = None
    error = False
    spec = self.specs.get(name)
    bad_args = (getattr(reply, "arg_errors", None) or {}).get(call["id"])
    args: Any = None
    if bad_args:
      text, error = bad_args, True
      if reply.cut:
        text += " Your reply hit the output limit: write large files in parts."
    elif spec is None:
      text, error = f"error: there is no tool named {name!r}. Available tools: {', '.join(self.specs) or '(none)'}.", True
    else:
      try:
        args = json.loads(arguments or "{}")
      except ValueError:
        args = {}
      left = self.clock.left()
      budget = None if left is None else left - self.until
      if budget is not None and budget < MIN_TOOL_SEC:
        text, error = "error: not run: the time for this step is up. Reply with your answer.", True
      else:
        try:
          out = spec.handler(self.ctx, args)
          if inspect.isawaitable(out):
            out = await asyncio.wait_for(out, budget)
          if isinstance(out, tooling.ToolResult):
            text, images, full_path = out.text, list(out.images or []), out.full_path
            error = not out.ok
          else:
            text = out if isinstance(out, str) else ("" if out is None else str(out))
          if not isinstance(text, str):
            text = str(text)
        except asyncio.TimeoutError as exc:
          waited = time.monotonic() - started
          if budget is not None and waited >= budget - 0.5:
            text, error = (f"error: timed out after {int(budget)} s: the time for this step is nearly up, so the"
                           " call was cancelled. Anything it was writing may be incomplete."), True
          else:
            # a timeout of the tool's own (a socket, a subprocess), not the step's deadline
            text, error = f"error: {type(exc).__name__}: {str(exc)[:1500] or 'the operation timed out'}", True
        except taskbridge.Cancelled:
          raise
        except SystemExit as exc:
          # a library that calls sys.exit() must not take the server down with it
          text, error = f"error: the tool tried to exit the process (SystemExit {str(exc)[:200]})", True
        except Exception as exc:  # pylint: disable=broad-exception-caught
          text, error = f"error: {type(exc).__name__}: {str(exc)[:1500]}", True
      error = error or text.lstrip()[:6].lower() == "error:"
      if spec.clip:
        text = context_mod.clip_result(self.cfg, text, full_path)
      elif len(text) > HARD_RESULT_CHARS:
        text = tooling.clip_text(text, HARD_RESULT_CHARS, "result too large for the context")
    if not text.strip():
      text = "(no output)"
    images = [im for im in images if isinstance(im, dict) and im.get("data_b64")
              and len(im["data_b64"]) <= MAX_IMAGE_B64]
    counters = self.state.counters
    counters["tool_calls"] = counters.get("tool_calls", 0) + 1
    if error:
      counters["tool_errors"] = counters.get("tool_errors", 0) + 1
      mark = digest(text)
      last, count = self.error_streak.get(name, ("", 0))
      count = count + 1 if last == mark else 1
      self.error_streak[name] = (mark, count)
      if count >= SAME_ERROR_HINT_AT:
        text += (f"\n[hint: {name} has now returned this same error {count} times in a row. Do not repeat the"
                 " call: change the arguments or take a different approach.]")
    else:
      self.error_streak.pop(name, None)
      if spec is not None and spec.access == tooling.WRITE and isinstance(args, dict):
        self.remember_file(args)
    duration = time.monotonic() - started
    brief = context_mod.args_brief(arguments, for_log=True)
    try:
      self.state.event("tool", role=self.role, name=name, args_digest=digest(arguments), args_chars=len(arguments or ""),
                       result_chars=len(text), result_digest=digest(text), images=len(images), ok=not error,
                       dur=round(duration, 2))
    except Exception:  # pylint: disable=broad-exception-caught
      pass
    await self.ctx.log(
        f"{self.role} tool {name}({brief}) -> {len(text)} chars{' ERROR' if error else ''} in {duration:.1f}s")
    return text, images

  def remember_file(self, args: dict) -> None:
    """Notes a path a write tool reported success for (shown again after compaction)."""
    meta = getattr(self.state, "meta", None)
    if not isinstance(meta, dict):
      return
    written = meta.setdefault("files_written", [])
    for key in ("path", "output_path", "zip_path", "dest", "dst"):
      path = args.get(key)
      if isinstance(path, str) and path and path not in written and len(written) < FILES_WRITTEN_CAP:
        written.append(path[:400])

  # ---- closing the step ----
  async def wrap_up(self, stop: str, ask: str) -> AgentResult:
    """Asks the model once to stop and answer (no tools), within the wrap-up allowance."""
    context_mod.ensure_valid(self.messages)
    question = {"role": "user", "content": ask}
    if self.messages[-1:] != [question]:
      self.messages.append(question)
    # Claude keeps one effort level per conversation; other families answer
    # the wrap-up at the (lower) wrap-up level.
    effort = None if getattr(self.model, "pin_effort", False) else self.cfg.effort_for("wrapup")
    for attempt in (1, 2):
      left = self.clock.left()
      allowance = self.scaled(float(self.cfg.wrap_up_sec), WRAP_UP_FLOOR_SEC)
      if left is not None:
        allowance = min(allowance, left - self.clock.hard_stop_sec)
      if allowance < 1.0:
        return self.result(stop)
      try:
        reply = await self.call_model("none", allowance, effort)
      except asyncio.TimeoutError as exc:
        partial = getattr(exc, "partial_text", "") or getattr(self.model, "partial_text", "") or ""
        text = (self.head + partial).strip()
        self.keep_text(text)
        return self.result(stop, text)
      except BudgetExhausted:
        return self.result(stop)
      except ContextOverflow as exc:
        if attempt == 1 and await self.on_overflow(exc):
          continue
        return self.result("error")
      except ModelGiveUp as exc:
        self.note_error("model_give_up", exc)
        return self.result("error")
      self.turns += 1
      text = (self.head + (reply.text or "")).strip()
      if not reply.empty and reply.message.get("content"):
        turn = {k: v for k, v in reply.message.items() if k != "tool_calls"}  # calls made at the wrap-up are not run
        self.messages.append(turn)
      self.keep_text(text)
      self.record_turn(reply, [], stop)
      return self.result(stop, text)
    return self.result(stop)
