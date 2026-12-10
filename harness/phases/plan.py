# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""Phase 2, plan: the explorer conversation continues and submits the plan.

Success is ``state.plan_md`` set by ``submit_plan``; otherwise the reply text
is taken as the plan. The phase is skipped (with a note) when the clock cannot
afford it.
"""

from __future__ import annotations

import taskbridge

from harness.phases import common
from harness.phases.common import PhaseResult

PLAN_MAX_CHARS = 40_000


async def _stash(ctx) -> None:
  """Keeps a copy of the plan next to the contract in the task container."""
  workdir = (ctx.state.task_workdir or "").rstrip("/")
  if not workdir or ctx.io is None or not ctx.state.plan_md:
    return
  for p in ctx.state.deliverable_paths():  # hard rule 8: never inside a deliverable folder
    folder = p.rstrip("/") + "/"
    if folder.startswith(workdir + "/") or (workdir + "/").startswith(folder):
      return
  try:
    await common.bounded(ctx, ctx.io.write_bytes(f"{workdir}/plan.md", ctx.state.plan_md.encode("utf-8"), verify=False), 30)
  except taskbridge.Cancelled:
    raise
  except Exception:  # pylint: disable=broad-exception-caught
    pass


async def run(ctx, until: float) -> PhaseResult:
  if not common.can_start(ctx, until):
    return PhaseResult(ok=False, stop="skipped", note="no time left for a separate plan")
  try:
    messages = ctx.convos.get("explorer")
    fresh = not messages
    prompt = common.user_for("plan", ctx, until=until, fresh=fresh)
    if fresh:
      messages = common.conversation(common.system_for("explorer", ctx), prompt)
      ctx.convos["explorer"] = messages
    else:
      messages.append({"role": "user", "content": prompt})
    before = ctx.state.plan_md
    result = await common.run_agent(
        ctx, role="explorer", messages=messages, tools=ctx.tools.for_role("explorer"), until=until)
    submitted = bool(ctx.state.plan_md) and ctx.state.plan_md != before
    if not submitted and (result.text or "").strip():
      ctx.state.plan_md = result.text.strip()[:PLAN_MAX_CHARS]
      await _stash(ctx)
    ctx.state.save()
    await ctx.log_json("plan_phase", chars=len(ctx.state.plan_md or ""), submitted=submitted, stop=result.stop)
    return PhaseResult(ok=bool(ctx.state.plan_md), stop=result.stop,
                       note="" if submitted else "plan taken from the reply text")
  except taskbridge.Cancelled:
    raise
  except Exception as exc:  # pylint: disable=broad-exception-caught
    common.record_failure(ctx, "planning", "protocol_error", detected_by="tool_error",
                          note=f"plan phase raised {type(exc).__name__} at {common.where(exc)}")
    return PhaseResult(ok=bool(ctx.state.plan_md), stop="error", note=type(exc).__name__)
