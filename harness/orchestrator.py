# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""The phase machine: ordering, deadlines, fallbacks and the watchdog.

``solve(session)`` is the ``taskbridge`` handler. It always returns a non-empty
final message and never raises (``asyncio.CancelledError`` aside, and then
``session.final_message`` is already set):

* the pipeline (probe -> contract -> plan -> build -> verify -> repair ->
  close -> failure log) runs as a child task; every phase is wrapped, so one
  failing phase never stops the next;
* a watchdog polls the clock: at the freeze threshold it sets ``ctx.freeze``
  (agent loops wrap up and the pipeline skips to close); at the hard stop it
  cancels the pipeline and returns a message composed from state alone; when
  the evaluator cancels it returns at once, because no container request
  works after that;
* a pipeline that dies gets one rescue: the single-loop fallback worker when
  no deliverable exists and time allows, then a deterministic close.

Nothing here depends on which task is running.
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import json
import secrets
import time

import taskbridge

from harness import clock as clock_mod
from harness import config
from harness import state as state_mod
from harness import tooling
from harness.phases import common
from harness.phases.common import PhaseResult

POLL_SEC = 2.0
SERVICES_START_SEC = 60.0
PROVISIONAL = "The task is in progress; no deliverable has been confirmed yet."
NO_MESSAGE = "The run ended before a summary could be written; any files already written remain in place."
WORKING_PHASES = ("init", "probe", "contract", "plan", "build", "master", "fallback", "verify", "repair")
# formats one write_file call covers, for the small-task check
SMALL_FORMATS = ("txt", "text", "md", "csv", "json", "")
SMALL_INSTRUCTION_CHARS = 1500
SMALL_WORKSPACE_FILES = 25


# ---------------------------------------------------------------------------
# building the context
# ---------------------------------------------------------------------------
def make_io(session, cfg, state):
  from harness import bridge  # pylint: disable=import-outside-toplevel
  return bridge.TaskIO(session, cfg, state)


def make_model(session, cfg, state):
  from harness import model  # pylint: disable=import-outside-toplevel
  return model.ModelClient(session, cfg, state)


def build_ctx(session) -> tooling.Ctx:
  cfg = config.load()
  clock = clock_mod.Clock(session.time_left, cfg.shares(), cfg.time_budget_min, cfg.freeze_sec, cfg.hard_stop_sec)
  task = getattr(session, "task", None)
  session_id = (task.get("session") if isinstance(task, dict) else None) or f"session-{secrets.token_hex(4)}"
  state = state_mod.RunState(str(session_id), cfg.run_root)
  ctx = tooling.Ctx(session=session, cfg=cfg, clock=clock, state=state)
  ctx.freeze = asyncio.Event()
  for name, factory in (("io", make_io), ("model", make_model)):
    try:
      setattr(ctx, name, factory(session, cfg, state))
    except Exception as exc:  # pylint: disable=broad-exception-caught
      common.record_failure(ctx, "protocol", "missing_tool", detected_by="tool_error", tool=name,
                            note=f"{name} could not be created: {type(exc).__name__} at {common.where(exc)}")
  if ctx.io is not None:
    try:
      ctx.io.clock = clock  # the bridge clamps its own waits to the task clock
    except Exception:  # pylint: disable=broad-exception-caught
      pass
  return ctx


# ---------------------------------------------------------------------------
# messages that need no I/O
# ---------------------------------------------------------------------------
def emergency_message(ctx) -> str:
  """The best final message available right now, from state alone."""
  try:
    from harness.phases import close  # pylint: disable=import-outside-toplevel
    message = close.compose(ctx, fresh=False)  # no I/O here: the status is as last seen
    if message.strip():
      return message
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  try:
    current = ctx.session.final_message
    if isinstance(current, str) and current.strip():
      return current
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  return NO_MESSAGE


def _refresh_final(ctx) -> None:
  """Keeps `session.final_message` (the crash fallback) current after a phase."""
  try:
    ctx.session.final_message = emergency_message(ctx)
  except Exception:  # pylint: disable=broad-exception-caught
    pass


def _stdout(kind: str, fields: dict) -> None:
  try:
    print(f"{kind} " + json.dumps(fields, sort_keys=True, default=str), flush=True)
  except Exception:  # pylint: disable=broad-exception-caught
    pass


# ---------------------------------------------------------------------------
# running one phase
# ---------------------------------------------------------------------------
def _phase_module(name: str):
  return importlib.import_module(f"harness.phases.{name}")


def _note(ctx, name: str, result: PhaseResult, seconds: float) -> None:
  ctx.state.meta.setdefault("phases", {})[name] = {
      "ok": bool(result.ok), "stop": result.stop, "note": result.note[:200], "sec": round(seconds, 1)}
  ctx.state.meta["last_phase"] = name


async def skip_phase(ctx, name: str, why: str) -> PhaseResult:
  ctx.state.meta.setdefault("phases", {})[name] = {"skipped": why}
  ctx.state.meta.setdefault("skipped", {})[name] = why
  ctx.state.event("phase_skip", skipped=name, why=why)
  await ctx.log_json("phase_skip", name=name, why=why)
  return PhaseResult(ok=False, stop="skipped", note=why)


async def run_phase(ctx, name: str, until: float, **kw) -> PhaseResult:
  """Runs one phase behind a guard. Only cancellation leaves it."""
  state = ctx.state
  last = state.meta.get("last_phase")
  transition = {"phase": name, **ctx.clock.stamp(), "until": round(until)}
  if last:
    transition["prev"] = {"phase": last, **(state.meta.get("phases", {}).get(last) or {})}
  skipped = state.meta.pop("skipped", None)
  if skipped:
    transition["skipped"] = skipped
  state.set_phase(name)
  _stdout("PHASE", transition)
  await ctx.log_json("phase", name=name, until=round(until))
  started = time.monotonic()
  try:
    if name == "probe":
      result = await run_probe(ctx, until)
    else:
      result = await _phase_module(name).run(ctx, until, **kw)
    if not isinstance(result, PhaseResult):
      result = PhaseResult(ok=bool(result), stop="done")
  except taskbridge.Cancelled:
    raise
  except Exception as exc:  # pylint: disable=broad-exception-caught
    common.record_failure(
        ctx, common.STAGE_OF.get(name, "protocol"), "protocol_error", detected_by="tool_error",
        note=f"phase {name} raised {type(exc).__name__} at {common.where(exc)}")
    await ctx.log_json("phase_error", name=name, error=type(exc).__name__, at=common.where(exc))
    result = PhaseResult(ok=False, stop="error", note=f"raised {type(exc).__name__}")
  _note(ctx, name, result, time.monotonic() - started)
  if common.frozen(ctx):  # the phase ran into the freeze threshold before the watchdog's next look
    await _enter_freeze(ctx, name)
  if name not in ("close", "failure_log"):
    _refresh_final(ctx)
  try:
    state.save()
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  return result


# ---------------------------------------------------------------------------
# the probe (programmatic) and its fallback
# ---------------------------------------------------------------------------
async def minimal_inventory(ctx) -> None:
  """The least a later phase needs when the probe is missing or failed: a
  harness folder in the task container and a short file listing."""
  state = ctx.state
  if ctx.io is None:
    return
  try:
    await common.bounded(ctx, ctx.io.ensure_task_workdir(), common.step_box(ctx, 30.0, 0.25))
  except taskbridge.Cancelled:
    raise
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  if not state.task_workdir:
    state.task_workdir = str(getattr(ctx.cfg, "task_workdir", "") or "/tmp/ple")
  if (state.inventory_md or "").strip():
    return
  listing = await common.bounded(
      ctx, ctx.io.sh("ls -la 2>&1 | head -n 80; echo; find . -maxdepth 3 -type f 2>/dev/null | head -n 200", 60),
      common.step_box(ctx, 65.0, 0.25))
  if listing is None:
    return
  text = (listing.output or "").strip()
  if text and listing.exit_code != -1:
    state.inventory_md = f"Listing of {ctx.workdir} (the full inventory could not be built):\n{text[:6000]}"


async def run_probe(ctx, until: float) -> PhaseResult:
  try:
    probe = _phase_module("probe")
    parameters = inspect.signature(probe.run).parameters
    positional = [p for p in parameters.values() if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
    left = common.left(ctx)
    box = 1500.0
    if left is not None:  # the phase's window plus a grace (shorter on a short task), never past the hard stop
      clock = ctx.clock
      grace = clock.scaled(60.0, 10.0) if callable(getattr(clock, "scaled", None)) else 60.0
      hard = float(getattr(clock, "hard_stop_sec", 0.0) or 0.0)
      box = max(1.0, min(max(10.0, left - until + grace), left - hard - 1.0))
    call = probe.run(ctx, until) if len(positional) >= 2 else probe.run(ctx, until=until)
    info = await asyncio.wait_for(call, box)
    if isinstance(info, dict):
      ctx.state.meta["probe"] = {k: v for k, v in info.items() if isinstance(v, (int, float, bool, str))}
  except taskbridge.Cancelled:
    raise
  except Exception as exc:  # pylint: disable=broad-exception-caught
    common.record_failure(ctx, "inventory", "tool_call_error", detected_by="tool_error", tool="probe",
                          note=f"probe failed with {type(exc).__name__} at {common.where(exc)}")
    await ctx.log_json("probe_error", error=type(exc).__name__, at=common.where(exc))
    await minimal_inventory(ctx)
    return PhaseResult(ok=False, stop="error", note="minimal inventory")
  if not (ctx.state.inventory_md or "").strip() or not ctx.state.task_workdir:
    await minimal_inventory(ctx)
  router = ctx.mcp
  if router is not None and not getattr(router, "started", True):
    try:  # the probe normally starts it; make sure it is up before the model needs it
      await common.bounded(ctx, router.start(), 90)
    except taskbridge.Cancelled:
      raise
    except Exception:  # pylint: disable=broad-exception-caught
      pass
  return PhaseResult(ok=True, stop="done")


# ---------------------------------------------------------------------------
# the pipeline
# ---------------------------------------------------------------------------
async def is_small_task(ctx) -> bool:
  """True when the staged loop would be wasteful: no hard constraints, no
  objective, at most one small text deliverable, a short brief and a nearly
  empty workspace. Decided from the contract's shape, never from the task's
  identity."""
  contract = ctx.state.contract or {}
  # a guessed contract has no requirements or constraints because nobody read
  # the brief for them, not because the task has none: never "small"
  if str(contract.get("notes") or "").strip() == "heuristic contract":
    return False
  if not (ctx.state.meta.get("phases", {}).get("contract") or {}).get("ok"):
    return False
  if contract.get("hard_constraints") or len(contract.get("requirements") or []) > 4:
    return False
  objective = contract.get("objective") or {}
  if str(objective.get("statement") or "").strip() or objective.get("direction") in ("min", "max"):
    return False
  deliverables = [d for d in contract.get("deliverables") or [] if isinstance(d, dict)]
  if len(deliverables) != 1 or not str(deliverables[0].get("path") or "").strip():
    return False
  for d in deliverables:
    if str(d.get("kind") or "file") != "file" or str(d.get("format") or "").lower() not in SMALL_FORMATS:
      return False
    if len(d.get("required_contents") or []) > 3 or d.get("template") or d.get("layout"):
      return False
  if len(ctx.instruction or "") > SMALL_INSTRUCTION_CHARS or ctx.io is None:
    return False
  # a real project workspace is never a small task, whatever the brief looks like
  count = await common.bounded(
      ctx, ctx.io.sh(f"find . -type f 2>/dev/null | head -n {SMALL_WORKSPACE_FILES + 5} | wc -l", 30), 40)
  if count is None:
    return False
  try:
    return count.exit_code == 0 and int(count.output.strip().split()[-1]) <= SMALL_WORKSPACE_FILES
  except (ValueError, IndexError):
    return False


def _contract_until(ctx) -> float:
  """The contract phase's wrap-up threshold. When start-up and the probe
  overran the phase's own window while most of the task is still ahead (a
  short task, a slow container), the phase gets a floor window (half its
  share, at least four minimum steps) instead of being skipped: without the
  model's contract every later phase works from a guess."""
  clock = ctx.clock
  until = clock.phase_until("contract")
  left = common.left(ctx)
  total = getattr(clock, "total", None)
  if left is None or not total or common.can_start(ctx, until):
    return until
  if left < 0.5 * float(total):
    return until
  share = max(0.0, clock.phase_until("probe") - until)
  window = max(4.0 * common.min_step(ctx), 0.5 * share)
  return max(clock.phase_until("build"), left - window)


def _model_ready(ctx) -> str:
  """"" when a model phase may start; otherwise why not."""
  if ctx.model is None:
    return "no model client"
  if common.frozen(ctx):
    return "frozen: closing"
  if not common.budget_ok(ctx):
    return "model budget used up"
  return ""


async def _nothing_delivered(ctx) -> bool:
  if common.any_deliverable_known(ctx):
    return False
  if ctx.state.deliverable_paths():
    status = await common.stat_deliverables(ctx, timeout=30)
    return not any(info.get("exists") for info in status.values())
  return not ctx.state.meta.get("files_written")


async def pipeline(ctx) -> str:
  """Runs the phases in order and returns the final message."""
  cfg, clock, state = ctx.cfg, ctx.clock, ctx.state
  await run_phase(ctx, "probe", clock.phase_until("probe"))
  lint_only = False
  no_repair = ""
  if cfg.prompt_variant == "master":
    until = clock.phase_until("repair")  # the freeze threshold
    why = _model_ready(ctx) or ("" if common.can_start(ctx, until) else "no time left")
    if why:
      await skip_phase(ctx, "master", why)
    else:
      await run_phase(ctx, "master", until)
    lint_only = True
  else:
    # ---- contract ----
    until = _contract_until(ctx)
    why = _model_ready(ctx) or ("" if common.can_start(ctx, until) else "no time left")
    await run_phase(ctx, "contract", until, use_model=not why)
    small = False
    try:
      small = await is_small_task(ctx)
    except taskbridge.Cancelled:
      raise
    except Exception:  # pylint: disable=broad-exception-caught
      small = False
    state.meta["trivial"] = small
    # ---- plan ----
    until = clock.phase_until("plan")
    why = ("small task: no separate plan" if small else _model_ready(ctx)
           or ("" if common.can_start(ctx, until) else "no time left for a separate plan"))
    if why:
      await skip_phase(ctx, "plan", why)
    else:
      await run_phase(ctx, "plan", until)
    # ---- build ----
    until = clock.phase_until("build")
    why = _model_ready(ctx) or ("" if common.can_start(ctx, until) else "no time left")
    built = PhaseResult(ok=False, stop="skipped")
    if why:
      await skip_phase(ctx, "build", why)
    else:
      built = await run_phase(ctx, "build", until)
    exhausted = built.stop in ("budget", "turn_cap") or not common.budget_ok(ctx)
    if built.stop == "error" and not exhausted:
      # the staged loop died: one plain worker loop, if nothing was delivered yet
      until = clock.phase_until("verify")
      if not _model_ready(ctx) and common.can_start(ctx, until) and await _nothing_delivered(ctx):
        built = await run_phase(ctx, "fallback", until)
        exhausted = built.stop in ("budget", "turn_cap") or not common.budget_ok(ctx)
    # no reviewer for a small task, a spent budget, or when nothing was built
    lint_only = small or exhausted or built.stop in ("skipped", "error")
    no_repair = ("model budget used up" if exhausted else "")
  # ---- verify ----
  lint_only = lint_only or bool(_model_ready(ctx))
  await run_phase(ctx, "verify", clock.phase_until("verify"), lint_only=lint_only)
  # ---- repair ----
  serious = any(i.get("severity") in ("blocker", "major") for i in state.issues or [])
  if not state.issues:
    pass
  elif cfg.verify_loop == "none" or cfg.prompt_variant == "master":
    await skip_phase(ctx, "repair", "this configuration has no repair round")
  elif no_repair or _model_ready(ctx):
    await skip_phase(ctx, "repair", no_repair or _model_ready(ctx))
  elif not serious:
    await skip_phase(ctx, "repair", "minor findings only")
  else:
    await run_phase(ctx, "repair", clock.phase_until("repair"))
  # ---- close (always) and the failure log ----
  closed = await run_phase(ctx, "close", clock.phase_until("close"))
  message = closed.text or emergency_message(ctx)
  await run_phase(ctx, "failure_log", clock.phase_until("close"))
  state.set_phase("done")
  _stdout("PHASE", {"phase": "done", **clock.stamp(),
                    "prev": {"phase": "close", **(state.meta.get("phases", {}).get("close") or {})}})
  return message


async def rescue(ctx) -> str:
  """After a pipeline crash: the fallback worker when nothing was delivered and
  time allows, then a close without a model call."""
  until = ctx.clock.phase_until("verify")
  ran = False
  if not _model_ready(ctx) and common.can_start(ctx, until) and await _nothing_delivered(ctx):
    await run_phase(ctx, "fallback", until)
    await run_phase(ctx, "verify", ctx.clock.phase_until("verify"), lint_only=True)
    ran = True
  closed = await run_phase(ctx, "close", ctx.clock.phase_until("close"), deterministic=not ran)
  return closed.text or emergency_message(ctx)


# ---------------------------------------------------------------------------
# the watchdog
# ---------------------------------------------------------------------------
async def _enter_freeze(ctx, phase: str) -> None:
  """Sets the freeze once and records which phase it caught at work."""
  if ctx.freeze.is_set():
    return
  ctx.freeze.set()
  if phase in WORKING_PHASES:
    ctx.state.meta.setdefault("stopped_by", "freeze")
  ctx.state.event("freeze", during=phase)
  await ctx.log_json("freeze", phase=phase)


def _poll(ctx) -> float:
  """Seconds to the next look at the clock: short when a threshold is near."""
  left = common.left(ctx)
  if left is None:
    return POLL_SEC
  clock = ctx.clock
  nxt = clock.hard_stop_sec
  if not ctx.freeze.is_set():
    nxt = max(nxt, clock.freeze_sec + clock.soft_floor())
  return min(POLL_SEC, max(0.02, left - nxt))


async def supervise(ctx, task: asyncio.Task) -> str:
  """Watches `task` against the clock: "done", "hard_stop" or "cancelled"."""
  cancelled = getattr(ctx.session, "cancelled", None)
  waiter = asyncio.ensure_future(cancelled.wait()) if isinstance(cancelled, asyncio.Event) else None
  try:
    while True:
      if waiter is not None and (waiter.done() or cancelled.is_set()):
        return "cancelled"
      if task.done():
        return "done"
      if ctx.clock.must_stop():
        ctx.freeze.set()  # whatever is still running sees that the task is closing
        return "hard_stop"
      if not ctx.freeze.is_set() and ctx.clock.frozen():
        await _enter_freeze(ctx, ctx.state.phase)
      waiting = {task} if waiter is None else {task, waiter}
      await asyncio.wait(waiting, timeout=_poll(ctx), return_when=asyncio.FIRST_COMPLETED)
  finally:
    if waiter is not None:
      waiter.cancel()


def _observe(task: asyncio.Task) -> None:
  """Reads a finished task's exception, so that one nobody waits for any more
  (the pipeline after a cancel or the hard stop) is not reported on stderr."""
  if not task.cancelled():
    task.exception()


async def _stop_task(task: asyncio.Task, wait_sec: float) -> None:
  if task.done():
    return
  task.cancel()
  if wait_sec > 0:
    await asyncio.wait({task}, timeout=wait_sec)


def _outcome(task: asyncio.Task):
  """(value, exception) of a finished task; a cancelled one gives (None, None)."""
  if not task.done() or task.cancelled():
    return None, None
  exc = task.exception()
  if exc is not None:
    return None, exc
  return task.result(), None


async def drive(ctx) -> str:
  """Runs the pipeline under the watchdog; always returns a message."""
  state = ctx.state
  work = pipeline
  for attempt in (1, 2):
    task = asyncio.ensure_future(work(ctx))
    task.add_done_callback(_observe)
    try:
      verdict = await supervise(ctx, task)
    except BaseException:
      task.cancel()
      raise
    if verdict == "cancelled":
      await _stop_task(task, 0)
      state.meta["stopped_by"] = "cancel"
      return emergency_message(ctx)
    if verdict == "hard_stop":
      left = common.left(ctx) or 0.0
      await _stop_task(task, min(3.0, max(0.05, left * 0.3)))
      state.meta["stopped_by"] = "hard_stop"
      await ctx.log_json("hard_stop", phase=state.phase)
      try:  # a last look at what is on disk, if the clock allows; no model call
        await common.stat_deliverables(ctx, timeout=min(4.0, max(0.02, (common.left(ctx) or 0.0) * 0.25)))
      except taskbridge.Cancelled:
        pass
      return emergency_message(ctx)
    value, exc = _outcome(task)
    if exc is None:
      if isinstance(value, str) and value.strip():
        return value
      return emergency_message(ctx)
    if isinstance(exc, taskbridge.Cancelled):
      state.meta["stopped_by"] = "cancel"
      return emergency_message(ctx)
    common.record_failure(
        ctx, "protocol", "protocol_error", detected_by="tool_error",
        note=f"{work.__name__} raised {type(exc).__name__} at {common.where(exc)}")
    await ctx.log_json("pipeline_error", stage=work.__name__, error=type(exc).__name__, at=common.where(exc))
    if attempt == 2:
      break
    work = rescue
  return emergency_message(ctx)


# ---------------------------------------------------------------------------
# the handler
# ---------------------------------------------------------------------------
async def _wind_down(ctx) -> None:
  """Stops services, saves state, writes the failure log. Cannot raise; < 2 s."""
  try:
    from harness import tools  # pylint: disable=import-outside-toplevel
    await asyncio.wait_for(tools.stop_services(ctx, timeout=1.0), 1.3)
  except BaseException:  # pylint: disable=broad-exception-caught
    pass
  try:
    ctx.state.save()
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  try:
    from harness.phases import failure_log  # pylint: disable=import-outside-toplevel
    first = not isinstance(ctx.state.meta.get("failure_summary"), dict)
    summary = failure_log.emit(ctx)
    if first:
      await asyncio.wait_for(ctx.log_json("failure_summary", **failure_log.frame(summary)), 0.4)
  except BaseException:  # pylint: disable=broad-exception-caught
    pass


def _tools_failure(ctx, what: str, exc: BaseException) -> None:
  common.record_failure(ctx, "protocol", "missing_tool", detected_by="tool_error", tool=what,
                        note=f"tool {what} failed: {type(exc).__name__} at {common.where(exc)}")


async def _prepare_tools(ctx) -> None:
  """Starts the tool services and builds the registry. Each step is guarded
  and the start is bounded, so a service that will not start costs a minute at
  most; if the registry cannot be built the three plain tools are still tried."""
  try:
    from harness import tools  # pylint: disable=import-outside-toplevel
  except Exception as exc:  # pylint: disable=broad-exception-caught
    _tools_failure(ctx, "package", exc)
    return
  try:
    await asyncio.wait_for(tools.start_services(ctx), SERVICES_START_SEC)
  except taskbridge.Cancelled:
    raise
  except Exception as exc:  # pylint: disable=broad-exception-caught
    _tools_failure(ctx, "services", exc)
  try:
    ctx.tools = tools.build_registry(ctx)
  except taskbridge.Cancelled:
    raise
  except Exception as exc:  # pylint: disable=broad-exception-caught
    _tools_failure(ctx, "registry", exc)
    try:
      from harness.tools import shell  # pylint: disable=import-outside-toplevel
      ctx.tools.extend(shell.specs(ctx))
    except Exception as inner:  # pylint: disable=broad-exception-caught
      _tools_failure(ctx, "shell", inner)


async def solve(session) -> str:
  """The taskbridge handler: runs one task and returns its final message."""
  try:
    if not getattr(session, "final_message", ""):
      session.final_message = PROVISIONAL
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  try:
    ctx = build_ctx(session)
  except Exception as exc:  # pylint: disable=broad-exception-caught
    _stdout("PHASE", {"phase": "abort", "error": type(exc).__name__})
    return f"The harness could not start ({type(exc).__name__}); no work was done on the task."
  message = ""
  try:
    await _prepare_tools(ctx)
    message = await drive(ctx)
  except taskbridge.Cancelled:
    ctx.state.meta["stopped_by"] = "cancel"
    message = emergency_message(ctx)
  except asyncio.CancelledError:
    # taskbridge cancels the handler 2 s after the evaluator's cancel: leave the
    # best message where it will be picked up, and let the cancellation through
    ctx.state.meta["stopped_by"] = "cancel"
    try:
      session.final_message = emergency_message(ctx)
    except Exception:  # pylint: disable=broad-exception-caught
      pass
    await _wind_down(ctx)
    raise
  except Exception as exc:  # pylint: disable=broad-exception-caught
    common.record_failure(ctx, "protocol", "protocol_error", detected_by="tool_error",
                          note=f"solve raised {type(exc).__name__} at {common.where(exc)}")
    message = emergency_message(ctx)
  if not isinstance(message, str) or not message.strip():
    message = emergency_message(ctx)
  try:
    session.final_message = message
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  await _wind_down(ctx)
  return message
