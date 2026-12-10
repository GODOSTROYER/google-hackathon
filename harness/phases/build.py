# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""Phase 3, build: the worker conversation computes and writes the deliverables.

The ``on_turn`` hook implements deliverable-first and two one-time reminders:

* once more than 35% of the build window is used and a contracted deliverable
  does not exist yet, the worker is told to write a valid first version now
  (at most twice; the check costs at most one ``stat`` per missing path every
  five turns);
* once, when the notebook is still empty after 12 turns;
* once, when 70% of the window is used and hard-constraint rows are still
  failing or unchecked.

The worker's final text is kept as ``state.meta["worker_summary"]``.
"""

from __future__ import annotations

import taskbridge

from harness.phases import common
from harness.phases.common import PhaseResult

FIRST_VERSION_SHARE = 0.35
RED_ROWS_SHARE = 0.70
STAT_EVERY_TURNS = 5
NOTEBOOK_TURNS = 12
MAX_FIRST_VERSION_NUDGES = 2
# on an untimed task the shares are read against this many turns
UNTIMED_TURNS = 60


class Hook:
  """The build phase's per-turn reminders; one instance per worker step."""

  def __init__(self, ctx, until: float, role: str = "worker"):
    self.ctx, self.until, self.role = ctx, until, role
    self.start_left = common.left(ctx)
    self.first_version_nudges = 0
    self.notebook_done = False
    self.red_done = False
    self.last_stat_turn = -STAT_EVERY_TURNS
    self.turn0: int | None = None

  def share(self, n: int) -> float:
    used = common.window_share(self.ctx, self.start_left, self.until)
    if used is None:
      return min(1.0, n / float(UNTIMED_TURNS))
    return used

  async def missing(self, n: int) -> list:
    """Contracted paths that do not exist, checked cheaply."""
    ctx = self.ctx
    unknown = common.known_missing(ctx)
    if not unknown:
      return []
    if n - self.last_stat_turn < STAT_EVERY_TURNS:
      return []  # not this turn: the next check is due later
    self.last_stat_turn = n
    status = await common.stat_deliverables(ctx, unknown, timeout=30)
    return [p for p in unknown if not (status.get(p) or {}).get("exists")]

  async def __call__(self, ctx, n: int, messages: list):
    del messages
    try:
      if self.turn0 is None:
        self.turn0 = n
      n = n - self.turn0  # turns of this step, whatever the loop counts from
      share = self.share(n)
      if (getattr(ctx.cfg, "deliverable_first", True) and share > FIRST_VERSION_SHARE
          and self.first_version_nudges < MAX_FIRST_VERSION_NUDGES and ctx.state.deliverable_paths()):
        missing = await self.missing(n)
        if missing:
          self.first_version_nudges += 1
          ctx.state.event("nudge", what="deliverable_first", missing=len(missing), share=round(share, 2))
          return common.user_for("deliverable_first", ctx, missing=missing)
      if (not self.notebook_done and n >= NOTEBOOK_TURNS and not (ctx.state.notebook or "").strip()
          and ctx.tools.get("notebook") is not None):
        self.notebook_done = True
        ctx.state.event("nudge", what="notebook")
        return common.user_for("notebook_reminder", ctx)
      if not self.red_done and share > RED_ROWS_SHARE:
        rows = ctx.state.red_rows()
        if rows:
          self.red_done = True
          ctx.state.event("nudge", what="red_rows", rows=len(rows), share=round(share, 2))
          return common.user_for("red_rows", ctx, rows=rows)
    except taskbridge.Cancelled:
      raise
    except Exception as exc:  # pylint: disable=broad-exception-caught
      ctx.state.event("nudge_error", error=type(exc).__name__)
    return None


async def work(ctx, until: float, *, role: str, system_role: str, step: str, key: str = "worker",
               **prompt_kw) -> PhaseResult:
  """Starts a writing conversation for `role` and runs it to `until`."""
  stage = common.STAGE_OF.get(step, "calculation")
  try:
    messages = common.conversation(
        common.system_for(system_role, ctx), common.user_for(step, ctx, until=until, **prompt_kw))
    ctx.convos[key] = messages
    ctx.state.meta["worker_role"] = role
    result = await common.run_agent(
        ctx, role=role, messages=messages, tools=ctx.tools.for_role(role), until=until, final=True,
        on_turn=Hook(ctx, until, role))
    text = (result.text or "").strip()
    if text:
      ctx.state.meta["worker_summary"] = text[:20000]
    ctx.state.meta["worker_stop"] = result.stop
    ctx.state.save()
    await ctx.log_json(f"{step}_phase", stop=result.stop, turns=getattr(result, "turns", 0),
                       summary_chars=len(text), red_rows=len(ctx.state.red_rows()))
    return PhaseResult(ok=result.stop in ("answer", "wrap_up", "frozen"), stop=result.stop, text=text)
  except taskbridge.Cancelled:
    raise
  except Exception as exc:  # pylint: disable=broad-exception-caught
    common.record_failure(ctx, stage, "protocol_error", detected_by="tool_error",
                          note=f"{step} phase raised {type(exc).__name__} at {common.where(exc)}")
    ctx.state.meta["worker_stop"] = "error"
    return PhaseResult(ok=False, stop="error", note=type(exc).__name__)


async def run(ctx, until: float) -> PhaseResult:
  return await work(ctx, until, role="worker", system_role="worker", step="build")
