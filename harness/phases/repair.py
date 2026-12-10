# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""Phase 5, repair: the worker conversation fixes the numbered gaps, at most
``cfg.max_repair_rounds`` times, and every round is re-verified.

Each round: the gap list goes to the worker conversation (a fresh worker
conversation with the build prompt plus the list when the old one is missing
or ended in an error); the linters run again; the fresh verifier runs again
only when its own blockers or majors were in the list and there is time. For
every gap of the round the failure log records whether it was closed, and a
lint check that passed before and fails now is recorded as a
``repair_regression``. The reason for each round (categories and counts, never
the gap text) goes to the run log.
"""

from __future__ import annotations

import re

import taskbridge

from harness.phases import common
from harness.state import digest as state_digest
from harness.phases import verify
from harness.phases.common import PhaseResult

_CLAIM = re.compile(r"\bG(\d{1,3})\b[^\n]{0,400}?\b(not fixed|unfixed|fixed|disputed|skipped|wrong gap)\b", re.I)


def parse_claims(text: str) -> dict:
  """`{"G1": "fixed" | "disputed" | "open"}` from the worker's per-gap lines."""
  claims = {}
  for match in _CLAIM.finditer(text or ""):
    word = match.group(2).lower()
    state = "fixed" if word == "fixed" else "disputed" if word in ("disputed", "wrong gap") else "open"
    claims.setdefault(f"G{int(match.group(1))}", state)
  return claims


def deliverable_id(ctx, path: str) -> str | None:
  """The contract id of a deliverable path (the failure log carries ids, never names)."""
  for row in common.deliverable_rows(ctx):
    if row.get("path") == path:
      return str(row.get("id") or "") or None
  return None


def _same_gap(old: dict, new: dict) -> bool:
  if common.issue_key(old) == common.issue_key(new):
    return True
  return (bool(old.get("deliverable")) and old.get("deliverable") == new.get("deliverable")
          and old.get("category") == new.get("category"))


def _role(ctx) -> str:
  """"repair", unless the model pins one effort per conversation and the
  repair level differs from the worker's (then the worker's role is kept)."""
  cfg = ctx.cfg
  if getattr(ctx.model, "pin_effort", False) and cfg.effort_for("repair") != cfg.effort_for("worker"):
    return "worker"
  return "repair"


def _record_closed(ctx, issue: dict, round_no: int, how: str, category: str | None = None) -> None:
  common.record_failure(
      ctx, "review", category or issue.get("category") or "requirement_omitted",
      detected_by="self_check" if issue.get("source") == "lint" else "review",
      deliverable=deliverable_id(ctx, issue.get("deliverable") or ""), attempt=round_no, recovered=True,
      note=f"{issue.get('source', 'lint')} gap, {issue.get('severity', 'major')}: {how}")


async def _fingerprint(ctx) -> tuple:
  """What a round can change, as far as the harness can see it: the contracted
  files (state, size, change stamp), the list of files written through the
  write tools and the ledger."""
  status = await common.stat_deliverables(ctx, timeout=30)
  files = tuple(sorted((p, common.state_of(i), i.get("size"), i.get("stamp")) for p, i in status.items()))
  written = len(ctx.state.meta.get("files_written") or [])
  try:
    ledger = state_digest(ctx.state.ledger)
  except Exception:  # pylint: disable=broad-exception-caught
    ledger = ""
  return files, written, ledger


async def one_round(ctx, until: float, round_no: int, more: bool) -> dict:
  """Runs one repair round and its re-verification; returns the round record."""
  issues = [dict(i) for i in ctx.state.issues]
  mode = getattr(ctx.cfg, "verify_loop", "plan-then-verify")
  left = common.left(ctx)
  round_until = until if (left is None or not more) else until + max(0.0, left - until) * 0.35
  reviewer_listed = any(i.get("source") in ("verifier", "self") and i.get("severity") in ("blocker", "major")
                        for i in issues)
  # the WHY of the round: categories and counts only
  await ctx.log_json(
      "repair_round", round=round_no, issues=len(issues), by_category=common.tally(issues, "category"),
      by_severity=common.tally(issues, "severity"), by_source=common.tally(issues, "source"),
      until=round(round_until))
  fix_list = common.render_issues(issues)
  before = await _fingerprint(ctx)
  messages = ctx.convos.get("worker")
  if messages and ctx.state.meta.get("worker_stop") != "error":
    messages.append({"role": "user", "content": common.user_for(
        "repair", ctx, fix_list=fix_list, until=round_until, fresh=False)})
    role = _role(ctx)
  else:
    opening = (common.user_for("build", ctx, until=round_until, mode="repair") + "\n\n"
               + common.user_for("repair", ctx, fix_list=fix_list, until=round_until, fresh=False))
    messages = common.conversation(common.system_for("worker", ctx), opening)
    ctx.convos["worker"] = messages
    role = "worker"
  result = await common.run_agent(
      ctx, role=role, messages=messages, tools=ctx.tools.for_role(role), until=round_until)
  ctx.state.counters["repair_rounds"] = int(ctx.state.counters.get("repair_rounds", 0)) + 1
  ctx.state.meta["worker_stop"] = result.stop
  claims = parse_claims(result.text)

  # ---- re-verify: linters always, the reviewer only when it is worth it ----
  old_lint = [i for i in issues if i.get("source") == "lint"]
  old_review = [i for i in issues if i.get("source") != "lint"]
  changed = await _fingerprint(ctx) != before
  new_lint = await verify.lint(ctx, until=until)
  reviewed, new_review = False, []
  if (reviewer_listed and mode == "plan-then-verify" and result.stop != "budget" and common.budget_ok(ctx)
      and not common.frozen(ctx) and common.can_start(ctx, until)):
    now = common.left(ctx)
    review_until = until if (now is None or not more) else until + max(0.0, now - until) * 0.4
    stop, passed, found = await verify.review_fresh(ctx, review_until, new_lint)
    reviewed = bool(passed or found) and stop != "error"
    new_review = found if reviewed else []

  closed = regressions = 0
  new_lint_keys = {common.issue_key(i) for i in new_lint}
  for issue in old_lint:
    if common.issue_key(issue) not in new_lint_keys:
      closed += 1
      _record_closed(ctx, issue, round_no, "closed, lint re-run")
  old_lint_keys = {common.issue_key(i) for i in old_lint}
  for issue in new_lint:
    if common.issue_key(issue) not in old_lint_keys:
      regressions += 1
      common.record_failure(
          ctx, "repair", "repair_regression", detected_by="self_check",
          deliverable=deliverable_id(ctx, issue.get("deliverable") or ""), attempt=round_no, recovered=False,
          note=f"a lint check that passed before the round fails after it ({issue.get('category')})")
  carried = []
  for issue in old_review:
    claim = claims.get(issue.get("id") or "", "")
    if reviewed:
      if not any(_same_gap(issue, new) for new in new_review):
        closed += 1
        if claim == "disputed":
          _record_closed(ctx, issue, round_no, "disputed and not raised again", "review_false_positive")
        else:
          _record_closed(ctx, issue, round_no, "closed, fresh review")
    elif claim == "fixed":
      closed += 1
      _record_closed(ctx, issue, round_no, "reported fixed, not re-reviewed")
    elif claim == "disputed":
      closed += 1
      _record_closed(ctx, issue, round_no, "disputed with evidence, not re-reviewed", "review_false_positive")
    else:
      carried.append(issue)
  ctx.state.issues = common.merge_issues(new_lint, new_review if reviewed else carried)
  record = {"round": round_no, "listed": len(issues), "closed": closed, "open": len(ctx.state.issues),
            "regressions": regressions, "reviewed": reviewed, "stop": result.stop, "changed": changed}
  ctx.state.meta.setdefault("repair", []).append(record)
  ctx.state.save()
  await ctx.log_json("repair_result", **record)
  return record


async def run(ctx, until: float) -> PhaseResult:
  note, stop = "", ""
  rounds = int(getattr(ctx.cfg, "max_repair_rounds", 2) or 0)
  try:
    for index in range(rounds):
      if not ctx.state.issues:
        break
      if common.frozen(ctx) or not common.can_start(ctx, until):
        note = "no time for another repair round"
        break
      if not common.budget_ok(ctx):
        note = "no model budget for another repair round"
        break
      record = await one_round(ctx, until, index + 1, more=index + 1 < rounds)
      stop = record["stop"]
      if stop in ("budget", "turn_cap", "error"):
        note = f"repair stopped: {stop}"
        break
      if not record["closed"] and not record["changed"]:
        note = "repair stopped: the round closed no gap and changed nothing"
        break
      if not any(i.get("severity") in ("blocker", "major") for i in ctx.state.issues):
        note = "only minor findings remain"
        break
  except taskbridge.Cancelled:
    raise
  except Exception as exc:  # pylint: disable=broad-exception-caught
    common.record_failure(ctx, "repair", "protocol_error", detected_by="tool_error",
                          note=f"repair phase raised {type(exc).__name__} at {common.where(exc)}")
    stop, note = "error", type(exc).__name__
  return PhaseResult(ok=not ctx.state.issues, stop=stop, text=common.render_issues(ctx.state.issues), note=note)
