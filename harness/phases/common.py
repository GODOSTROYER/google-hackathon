# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""Shared pieces of the phase machine.

Every phase is ``async def run(ctx, until) -> PhaseResult``. A phase never
raises for ordinary trouble: only ``taskbridge.Cancelled`` and
``asyncio.CancelledError`` leave it. This module holds what the phases share:

* ``PhaseResult`` and guarded doors to the modules other engineers own
  (``harness.agent``, ``harness.prompts``, the optional tool modules), each
  with a small built-in fallback so a missing or broken piece degrades the run
  instead of ending it;
* the gap-list (issue) helpers: build, de-duplicate, number, render;
* deliverable status checks through ``ctx.io``;
* clock helpers that also work on short tasks and on untimed ones.

Nothing here depends on which task is running.
"""

from __future__ import annotations

import asyncio
import dataclasses
import importlib
import json
import posixpath
import re
import time
import traceback
from typing import Any

import taskbridge

from harness import state as state_mod

SEVERITIES = ("blocker", "major", "minor")
# Deliverable formats a model can write as plain text in one call.
TEXT_FORMATS = ("txt", "text", "md", "markdown", "csv", "tsv", "json", "yaml", "yml", "xml", "html", "log", "")
# Which failure-log stage a phase belongs to.
STAGE_OF = {
    "probe": "inventory", "contract": "requirements", "plan": "planning", "build": "calculation",
    "master": "calculation", "fallback": "calculation", "verify": "review", "repair": "repair",
    "close": "closeout", "failure_log": "closeout",
}
MAX_ISSUES = 15


@dataclasses.dataclass
class PhaseResult:
  ok: bool
  stop: str = ""
  text: str = ""
  note: str = ""


@dataclasses.dataclass
class StepResult:
  """Stand-in for ``agent.AgentResult`` when the agent loop could not run."""
  text: str = ""
  stop: str = "error"
  turns: int = 0
  messages: list = dataclasses.field(default_factory=list)


# ---------------------------------------------------------------------------
# guarded imports
# ---------------------------------------------------------------------------
_BROKEN: dict = {}  # module name -> error text of a failed import (not retried)


def optional(name: str) -> Any:
  """Imports ``harness.<name>``; returns None (once and for all) when it fails."""
  full = f"harness.{name}"
  if full in _BROKEN:
    return None
  try:
    return importlib.import_module(full)
  except Exception as exc:  # pylint: disable=broad-exception-caught
    _BROKEN[full] = f"{type(exc).__name__}: {exc}"[:300]
    return None


def broken_modules() -> dict:
  return dict(_BROKEN)


def where(exc: BaseException) -> str:
  """`file:line` of the innermost harness frame of an exception (no task text)."""
  try:
    frames = traceback.extract_tb(exc.__traceback__)
    for frame in reversed(frames):
      if "harness" in frame.filename:
        return f"{posixpath.basename(frame.filename)}:{frame.lineno}"
    if frames:
      return f"{posixpath.basename(frames[-1].filename)}:{frames[-1].lineno}"
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  return "?"


def record_failure(ctx, stage: str, category: str, **kw: Any) -> None:
  """`state.failure` that cannot raise and fills in the clock."""
  try:
    if "minutes_left" not in kw:
      left = ctx.clock.left()
      kw["minutes_left"] = None if left is None else round(left / 60.0, 1)
    ctx.state.failure(stage, category, **kw)
  except Exception:  # pylint: disable=broad-exception-caught
    pass


# ---------------------------------------------------------------------------
# clock helpers
# ---------------------------------------------------------------------------
def left(ctx) -> float | None:
  try:
    return ctx.clock.left()
  except Exception:  # pylint: disable=broad-exception-caught
    return None


def min_step(ctx) -> float:
  """Shortest window worth starting a step in; scaled down for short tasks."""
  base = float(getattr(ctx.cfg, "min_step_sec", 120.0) or 0.0)
  total = getattr(ctx.clock, "task_total", None)
  if total is not None:
    base = min(base, max(1.0, 0.02 * float(total)))
  return base


def can_start(ctx, until: float) -> bool:
  try:
    return bool(ctx.clock.can_start(until, min_step(ctx)))
  except Exception:  # pylint: disable=broad-exception-caught
    return True


def frozen(ctx) -> bool:
  try:
    if ctx.freeze is not None and ctx.freeze.is_set():
      return True
    return bool(ctx.clock.frozen())
  except Exception:  # pylint: disable=broad-exception-caught
    return False


def budget_ok(ctx) -> bool:
  """False once the model client's turn or token cap is reached."""
  try:
    model = ctx.model
    if model is None:
      return False
    check = getattr(model, "budget_ok", None)
    return bool(check()) if callable(check) else True
  except Exception:  # pylint: disable=broad-exception-caught
    return True


def window_share(ctx, start_left: float | None, until: float) -> float | None:
  """Share of a step's window already used; None on an untimed task."""
  now = left(ctx)
  if now is None or start_left is None:
    return None
  span = start_left - until
  if span <= 0:
    return 1.0
  return max(0.0, min(1.0, (start_left - now) / span))


def minutes(ctx) -> str:
  try:
    m = ctx.clock.minutes_left()
  except Exception:  # pylint: disable=broad-exception-caught
    m = None
  return "an unlimited number of" if m is None else str(m)


# ---------------------------------------------------------------------------
# the agent loop and conversations
# ---------------------------------------------------------------------------
def conversation(system: str, user: str) -> list:
  agent = optional("agent")
  if agent is not None:
    try:
      return agent.conversation(system, user)
    except Exception:  # pylint: disable=broad-exception-caught
      pass
  return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def last_text(messages: list) -> str:
  """Text of the newest assistant message that has any."""
  for m in reversed(messages or []):
    if isinstance(m, dict) and m.get("role") == "assistant":
      content = m.get("content")
      if isinstance(content, str) and content.strip():
        return content
      if isinstance(content, list):
        parts = [p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text"]
        if "".join(parts).strip():
          return "\n".join(parts)
  return ""


def sealed(messages: list) -> list:
  """A copy of a conversation that an endpoint accepts.

  A step that was cancelled or cut mid-turn can leave an assistant turn whose
  tool calls have no results; such a tail is dropped (never the system prompt
  or the first user turn).
  """
  out = [m for m in (messages or []) if isinstance(m, dict)]
  context = optional("context")
  if context is not None:
    try:
      context.ensure_valid(out)
      return out
    except Exception:  # pylint: disable=broad-exception-caught
      out = [m for m in (messages or []) if isinstance(m, dict)]
  while len(out) > 2:
    last_call = None
    for i in range(len(out) - 1, -1, -1):
      if out[i].get("role") == "assistant" and out[i].get("tool_calls"):
        last_call = i
        break
    if last_call is None:
      break
    wanted = {c.get("id") for c in out[last_call]["tool_calls"] if isinstance(c, dict)}
    got = {m.get("tool_call_id") for m in out[last_call + 1:] if m.get("role") == "tool"}
    if wanted <= got:
      break
    del out[last_call:]
  return out


async def run_agent(ctx, *, role: str, messages: list, tools: list, until: float, final: bool = False,
                    max_turns: int | None = None, on_turn: Any = None) -> Any:
  """`agent.run_agent` behind a guard: returns a result object, never raises
  (except for cancellation). `stop` is "budget" when the model budget ran out
  and "error" for anything else that went wrong."""
  agent = optional("agent")
  stage = STAGE_OF.get(getattr(ctx.state, "phase", ""), "protocol")
  if agent is None or ctx.model is None:
    record_failure(ctx, stage, "missing_tool", detected_by="tool_error", tool="agent",
                   note="the agent loop or the model client is not available")
    return StepResult(last_text(messages), "error", 0, messages)
  kw: dict = {"role": role, "messages": messages, "tools": tools, "until": until, "final": final}
  if max_turns is not None:
    kw["max_turns"] = max_turns
  if on_turn is not None:
    kw["on_turn"] = on_turn
  try:
    result = await agent.run_agent(ctx, **kw)
  except taskbridge.Cancelled:
    raise
  except Exception as exc:  # pylint: disable=broad-exception-caught
    name = type(exc).__name__
    stop = "budget" if name == "BudgetExhausted" else "error"
    category = {"BudgetExhausted": "time_exhausted", "ContextOverflow": "context_overflow"}.get(name, "protocol_error")
    record_failure(ctx, stage, category, detected_by="tool_error", tool=f"run_agent:{role}",
                   note=f"agent loop raised {name} at {where(exc)}")
    await ctx.log_json("agent_error", role=role, error=name, at=where(exc))
    return StepResult(last_text(messages), stop, 0, messages)
  if result is None or not hasattr(result, "stop"):
    return StepResult(last_text(messages), "error", 0, messages)
  return result


def exhausted(result: Any) -> bool:
  return getattr(result, "stop", "") in ("budget", "turn_cap")


# ---------------------------------------------------------------------------
# prompts (the prompts module, with a built-in minimal fallback)
# ---------------------------------------------------------------------------
PROMPT_STEPS = ("contract", "plan", "build", "deliverable_first", "self_check", "verify", "repair", "wrapup",
                "freeze", "master", "fallback")

_SYSTEM = {
    "explorer": (
        "You are the exploration and planning stage of an engineering agent. The task runs in a Linux container "
        "with no internet access; your tools act inside it and shell commands start in {workdir}. Read the brief "
        "and the project files. Do not create or change any file of the project. Decide which document governs "
        "each parameter (superseded revisions and unrelated sheets are common), and record where every "
        "requirement comes from: file, page, sheet, cell or clause."),
    "worker": (
        "You are an expert engineer carrying out a task in a Linux container with no internet access. Your tools "
        "act inside it and shell commands start in {workdir}. Compute with code, not by hand. Write each "
        "deliverable exactly at the path and in the format the task asks, write a valid first version early and "
        "improve it, and open every file again to check it. Check every hard constraint for every item before "
        "optimising anything, and re-check after each change. Keep working files out of the deliverable folders. "
        "When you are done, reply without calling a tool: each deliverable with its path, the key results with "
        "units, and the assumptions you made."),
    "verifier": (
        "You are the review stage. You did not write this work. You have the task brief, the contract and the "
        "files on disk; shell commands start in {workdir}. Read and run commands, but do not create, change or "
        "delete any file. Open every deliverable yourself and check it against the brief: the exact path and "
        "format, every section, tab, column and field the brief names, the key numbers recomputed by another "
        "route, every hard constraint, and anything the brief asks for that is missing. Reply with a numbered "
        "list of gaps ordered by impact, each as `deliverable | location | problem | fix`. If there are no gaps, "
        "reply with the single word PASS."),
    "master": (
        "You are an expert engineering agent working on a task in a Linux container with no internet access. "
        "Your tools act inside it and shell commands start in {workdir}. Work in this order: list the project "
        "files and decide which documents govern; extract every deliverable (exact path and format), requirement "
        "and hard constraint; plan; compute with code; write a valid first version of every deliverable early at "
        "its exact path and improve it; check every hard constraint; review your own files against the brief and "
        "fix the gaps. When you are done, reply without calling a tool: each deliverable with its path, the key "
        "results with units, and the assumptions you made."),
    "fallback": (
        "You are an expert engineer working on a task in a Linux container with no internet access. Your tools "
        "act inside it and shell commands start in {workdir}. Compute with code, not by hand. Write each "
        "deliverable exactly where and in the format the task asks, as early as you can, then open it again to "
        "check it. When you are done, reply without calling a tool: a short summary of each deliverable, where "
        "it is, and the key results."),
}
_SYSTEM["repair"] = _SYSTEM["worker"]
_SYSTEM["wrapup"] = _SYSTEM["worker"]


def _has_tool(ctx, name: str) -> bool:
  try:
    return ctx.tools.get(name) is not None
  except Exception:  # pylint: disable=broad-exception-caught
    return False


def contract_text(ctx, max_chars: int = 3500) -> str:
  """The contract as compact text for a prompt."""
  contract = ctx.state.contract or {}
  ledger = optional("tools.ledger")
  if ledger is not None:
    try:
      return ledger.render_contract(contract, max_chars)
    except Exception:  # pylint: disable=broad-exception-caught
      pass
  try:
    text = json.dumps(contract, ensure_ascii=False, default=str)
  except (TypeError, ValueError):
    text = ""
  return text[:max_chars]


def _task_block(ctx) -> str:
  parts = [f"## Task\n{ctx.instruction}"]
  inventory = (ctx.state.inventory_md or "").strip()
  if inventory:
    parts.append(f"## Project files\n{inventory}")
  return "\n\n".join(parts)


def _builtin_user(step: str, ctx, **kw: Any) -> str:
  clock = f"{minutes(ctx)} minutes remain on the task clock."
  if step == "contract":
    how = ("Call `submit_contract` with it." if _has_tool(ctx, "submit_contract")
           else "Reply with it as one JSON object and nothing else.")
    return (
        f"{_task_block(ctx)}\n\nRead the brief and the files it points to, then extract the task contract: a "
        "JSON object with `task_type`, `discipline`, `deliverables` (each: `id`, `path` absolute and exactly as "
        "the brief writes it, `kind` file|zip|dir|app_record, `format`, `required_contents`, `template`), "
        "`requirements` (each: `id`, `statement`, `value`, `unit`, `source`, `hard`, `check`), `hard_constraints` "
        "(each: `id`, `statement`, `source`, `limit`, `check`), `objective` (`statement`, `direction` "
        f"min|max|none, `metric`, `baseline`), `ambiguities` and `app_actions`. {how} {clock}")
  if step == "contract_followup":
    how = ("Call `submit_contract` now" if _has_tool(ctx, "submit_contract")
           else "Reply now with one JSON object and nothing else")
    return (f"{how}: the task contract with `deliverables` (each with its absolute `path` exactly as the brief "
            "writes it, `kind` and `format`), `requirements`, `hard_constraints` and `objective`. Do not "
            "explore further.")
  if step == "plan":
    how = "Call `submit_plan` with it." if _has_tool(ctx, "submit_plan") else "Reply with the plan."
    text = ("Now write the plan. For each deliverable: the method and governing equations or clauses, the "
            "inputs found (file and location) and the inputs missing, the unoptimised compliant baseline, the "
            f"order of work, and how each requirement and hard constraint will be verified. {how} {clock}")
    if kw.get("fresh"):  # no exploration conversation to continue: the turn must carry the task itself
      parts = [_task_block(ctx)]
      if ctx.state.deliverable_paths() or (ctx.state.contract or {}).get("hard_constraints"):
        parts.append(f"## Contract\n{contract_text(ctx)}")
      text = "\n\n".join(parts + [text])
    return text
  if step in ("build", "master", "fallback"):
    parts = [_task_block(ctx)]
    if step == "build":
      if ctx.state.deliverable_paths() or (ctx.state.contract or {}).get("hard_constraints"):
        parts.append(f"## Contract\n{contract_text(ctx)}")
      if (ctx.state.plan_md or "").strip():
        parts.append(f"## Plan\n{ctx.state.plan_md.strip()[:12000]}")
      parts.append("Carry out the task. Use the contract and the plan, and correct them where the files show "
                   "they are wrong.")
    parts.append(clock)
    return "\n\n".join(parts)
  if step == "deliverable_first":
    missing = [str(p) for p in (kw.get("missing") or [])]
    return ("These deliverables do not exist yet:\n" + "\n".join(f"- {p}" for p in missing[:30])
            + "\nWrite a valid first version of each one now, at exactly that path and in the required format, "
            "with the results you have so far. Then go on improving them.")
  if step == "notebook_reminder":
    return ("Your notebook is still empty. Record the facts, decisions and numbers you rely on with the "
            "`notebook` tool now: it is what survives when older tool results are trimmed.")
  if step == "red_rows":
    rows = kw.get("rows") or []
    lines = [f"- {r.get('id')}: {str(r.get('statement') or '')[:160]} [{r.get('status')}]" for r in rows[:20]]
    return ("These hard constraints are still failing or unchecked:\n" + "\n".join(lines)
            + "\nCheck each one against the delivered design now and fix any breach. A constraint that cannot "
            "be checked must be recorded as an assumption, with the reason.")
  if step == "self_check":
    lint = str(kw.get("lint") or "").strip()
    return ("Stop and review your own deliverables against the brief, as a reviewer who did not write them: "
            "exact paths and formats, every part the brief names, the key numbers recomputed, every hard "
            "constraint. Fix what you can fix quickly. Then reply with a numbered list of the gaps that remain, "
            "each as `deliverable | location | problem | fix`, or the single word PASS."
            + (f"\n\nAutomatic checks found:\n{lint}" if lint else ""))
  if step == "verify":
    parts = [f"## Task\n{ctx.instruction}"]
    if ctx.state.deliverable_paths() or (ctx.state.contract or {}).get("hard_constraints"):
      parts.append(f"## Contract\n{contract_text(ctx)}")
    summary = str(ctx.state.meta.get("worker_summary") or "").strip()
    if summary:
      parts.append(f"## The engineer's summary\n{summary[:4000]}")
    lint = str(kw.get("lint") or "").strip()
    if lint:
      parts.append(f"## Automatic checks\n{lint}")
    parts.append(f"Review the deliverables against the task. {clock}")
    return "\n\n".join(parts)
  if step == "repair":
    return ("A reviewer checked your files and found these gaps:\n" + str(kw.get("fix_list") or "")
            + "\n\nFix them in order, changing only what each gap needs and keeping every deliverable at its "
            "path; verify each fix by reading the file back. Then reply with one line per gap and nothing more: "
            f"id, fixed or disputed, what changed, how you verified it. {clock}")
  if step == "wrapup":
    words = kw.get("words") or 300
    deliverables = kw.get("deliverables") or ""
    if isinstance(deliverables, dict):
      deliverables = "\n".join(
          f"- {path}: " + ("present" if isinstance(info, dict) and info.get("exists") else "MISSING")
          for path, info in list(deliverables.items())[:40])
    deliverables = str(deliverables).strip()
    red = kw.get("red_rows") or ""
    if isinstance(red, list):
      red = "\n".join(f"- {r.get('id')}: {str(r.get('statement') or '')[:160]} [{r.get('status')}]"
                      for r in red[:20] if isinstance(r, dict))
    red = str(red).strip()
    return ("Time to close. Without calling a tool, write the closing summary for the reviewer in at most "
            f"{words} words: what each deliverable contains and where it is, the key results with units, the "
            "governing documents used, and the assumptions made. Report what is on disk, not what was planned."
            + (f"\n\nDeliverables on disk:\n{deliverables}" if deliverables else "")
            + (f"\n\nHard constraints still failing or unchecked (declare them):\n{red}" if red else ""))
  if step == "freeze":
    return ("Time is almost up. Stop starting new work: make sure every deliverable on disk is valid as it is, "
            "then reply with your summary.")
  return ""


def system_for(role: str, ctx) -> str:
  prompts = optional("prompts")
  if prompts is not None:
    try:
      text = prompts.system_for(role, ctx)
      if isinstance(text, str) and text.strip():
        return text
    except Exception as exc:  # pylint: disable=broad-exception-caught
      ctx.state.event("prompt_fallback", what=f"system:{role}", error=type(exc).__name__)
  template = _SYSTEM.get(role) or _SYSTEM["worker"]
  return template.replace("{workdir}", str(ctx.workdir))


def user_for(step: str, ctx, **kw: Any) -> str:
  if step in PROMPT_STEPS:
    prompts = optional("prompts")
    if prompts is not None:
      try:
        text = prompts.user_for(step, ctx, **kw)
        if isinstance(text, str) and text.strip():
          return text
      except Exception as exc:  # pylint: disable=broad-exception-caught
        ctx.state.event("prompt_fallback", what=f"user:{step}", error=type(exc).__name__)
  return _builtin_user(step, ctx, **kw)


# ---------------------------------------------------------------------------
# issues (the gap list)
# ---------------------------------------------------------------------------
def make_issue(problem: str, *, severity: str = "major", deliverable: str = "", location: str = "",
               fix: str = "", source: str = "lint", category: str = "requirement_omitted") -> dict:
  return {
      "id": "", "severity": severity if severity in SEVERITIES else "major",
      "deliverable": str(deliverable or ""), "location": str(location or "")[:200],
      "problem": " ".join(str(problem or "").split())[:700], "fix": " ".join(str(fix or "").split())[:400],
      "source": source if source in ("lint", "verifier", "self") else "lint",
      "category": category if category in state_mod.FAILURE_CATEGORIES else "requirement_omitted",
  }


def clean_issues(raw: Any, source: str = "lint") -> list:
  """Coerces whatever a linter returned into well-formed issues."""
  out = []
  for item in raw or []:
    if isinstance(item, str):
      item = {"problem": item}
    if not isinstance(item, dict):
      continue
    problem = item.get("problem") or item.get("message") or item.get("text") or ""
    if not str(problem).strip():
      continue
    out.append(make_issue(
        problem, severity=str(item.get("severity") or "major").lower(), deliverable=item.get("deliverable") or "",
        location=item.get("location") or "", fix=item.get("fix") or "", source=item.get("source") or source,
        category=item.get("category") or "requirement_omitted"))
  return out


def issue_key(issue: dict) -> tuple:
  problem = re.sub(r"[^a-z0-9]+", " ", str(issue.get("problem") or "").lower()).strip()
  return (str(issue.get("deliverable") or ""), problem[:90])


def merge_issues(*groups: list, cap: int = MAX_ISSUES) -> list:
  """Merges gap lists: lint blockers first, then by severity; de-duplicated,
  capped and numbered G1.. (ids are assigned here)."""
  seen, merged = set(), []
  for group in groups:
    for issue in group or []:
      key = issue_key(issue)
      if key in seen:
        continue
      seen.add(key)
      merged.append(dict(issue))

  def rank(issue: dict) -> tuple:
    sev = SEVERITIES.index(issue["severity"]) if issue.get("severity") in SEVERITIES else 1
    lint_blocker = 0 if (issue.get("source") == "lint" and sev == 0) else 1
    return (lint_blocker, sev)

  merged.sort(key=rank)  # stable: keeps each list's own order within a rank
  merged = merged[:cap]
  for n, issue in enumerate(merged, 1):
    issue["id"] = f"G{n}"
  return merged


def render_issues(issues: list, max_chars: int = 6000) -> str:
  """The numbered gap list as text ("" when there is none). One renderer for
  the whole harness: the linters module's when it is importable, the built-in
  one below otherwise."""
  rows = [i for i in issues or [] if isinstance(i, dict)]
  if not rows:
    return ""
  linters = optional("tools.linters")
  if linters is not None and hasattr(linters, "render_issues"):
    try:
      text = linters.render_issues(rows, max_chars)
      if isinstance(text, str) and text.strip():
        return text
    except Exception:  # pylint: disable=broad-exception-caught
      pass
  return builtin_render_issues(rows, max_chars)


def builtin_render_issues(issues: list, max_chars: int = 6000) -> str:
  lines = []
  for n, issue in enumerate(issues or [], 1):
    head = f"{issue.get('id') or 'G' + str(n)} [{issue.get('severity', 'major')}]"
    parts = [p for p in (issue.get("deliverable"), issue.get("location")) if p]
    parts.append(str(issue.get("problem") or ""))
    line = f"{head} " + " | ".join(parts)
    if issue.get("fix"):
      line += f" | fix: {issue['fix']}"
    lines.append(line)
  text = "\n".join(lines)
  if len(text) > max_chars:
    text = text[:max_chars] + "\n[gap list cut]"
  return text


def tally(issues: list, field: str) -> dict:
  out: dict = {}
  for issue in issues or []:
    key = str(issue.get(field) or "?")
    out[key] = out.get(key, 0) + 1
  return out


# ---------------------------------------------------------------------------
# deliverables on disk
# ---------------------------------------------------------------------------
def deliverable_rows(ctx) -> list:
  """Contract deliverables that name a path, in contract order."""
  rows, seen = [], set()
  for d in (ctx.state.contract or {}).get("deliverables") or []:
    if isinstance(d, dict) and isinstance(d.get("path"), str) and d["path"] and d["path"] not in seen:
      seen.add(d["path"])
      rows.append(d)
  return rows


def known_missing(ctx) -> list:
  """Contracted paths not known to exist (from the cached status only)."""
  status = ctx.state.deliverable_status or {}
  return [p for p in ctx.state.deliverable_paths() if not (status.get(p) or {}).get("exists")]


# A status entry has three states: `exists` True (present), False (looked for
# and not there) and None or no entry at all (not checked: nobody looked, or
# the task container gave no usable answer).
def state_of(info: dict | None) -> str:
  """"present" | "missing" | "unknown" for one `deliverable_status` entry."""
  if not isinstance(info, dict) or not info:
    return "unknown"
  if info.get("exists") is True:
    return "present"
  return "missing" if info.get("exists") is False else "unknown"


def step_box(ctx, seconds: float, share: float = 1 / 3) -> float:
  """A time box for one container step: `seconds`, or `share` of what is left
  before the hard stop when that is less (at least 1 s)."""
  now = left(ctx)
  if now is None:
    return seconds
  hard = float(getattr(ctx.clock, "hard_stop_sec", 0.0) or 0.0)
  return max(1.0, min(seconds, (now - hard) * share))


async def bounded(ctx, coro, seconds: float, default: Any = None) -> Any:
  """Awaits `coro` for at most `seconds` (and never past the hard stop);
  `default` when it did not finish. Only cancellation is raised."""
  limit = max(0.05, float(seconds))
  now = left(ctx)
  if now is not None:
    limit = max(0.05, min(limit, now - float(getattr(ctx.clock, "hard_stop_sec", 0.0) or 0.0)))
  try:
    return await asyncio.wait_for(coro, limit)
  except taskbridge.Cancelled:
    raise
  except (asyncio.TimeoutError, TimeoutError):
    record_failure(ctx, STAGE_OF.get(getattr(ctx.state, "phase", ""), "protocol"), "time_exhausted",
                   detected_by="timeout", note=f"a container step was given up after {limit:.0f} s")
    return default


async def _io_stat(ctx, path: str) -> tuple:
  """`(known, info)`: `known` is False when the task container gave no usable
  answer (which is not the same as the path being absent)."""
  io = ctx.io
  raw = getattr(io, "_stat", None)
  if callable(raw) and callable(getattr(io, "abspath", None)):
    try:
      return True, await raw(io.abspath(path))
    except taskbridge.Cancelled:
      raise
    except Exception as exc:  # pylint: disable=broad-exception-caught
      if type(exc).__name__ == "TaskIOError":
        return False, None
      raise
  return True, await io.stat(path)


async def _stat_one(ctx, path: str) -> dict:
  known, info = await _io_stat(ctx, path)
  entry = dict((ctx.state.deliverable_status or {}).get(path) or {})
  if not known:
    # no answer: what was known stays; a path never seen (or last seen absent) is "not checked"
    if entry.get("exists") is not True:
      entry.update({"exists": None, "size": 0})
      ctx.state.deliverable_status[path] = entry
    return entry
  if info is None:
    entry.update({"exists": False, "size": 0})
  else:
    if entry.get("size") != info.get("size"):
      entry.pop("sha256", None)  # the file changed since it was hashed
    entry.update({"exists": True, "size": int(info.get("size") or 0), "is_file": bool(info.get("is_file")),
                  "is_dir": bool(info.get("is_dir")), "is_link": bool(info.get("is_link")),
                  "stamp": str(info.get("stamp") or info.get("mtime") or "")})
  entry["t"] = round(time.monotonic() - ctx.state.t0, 1)
  ctx.state.deliverable_status[path] = entry
  return entry


async def stat_deliverables(ctx, paths: list | None = None, timeout: float | None = None) -> dict:
  """Fresh status of contracted paths (or `paths`): path -> status entry.

  Never raises except for cancellation; a path that could not be checked in
  time keeps its cached entry.
  """
  paths = list(paths if paths is not None else ctx.state.deliverable_paths())
  if ctx.io is None or not paths:
    return {p: dict((ctx.state.deliverable_status or {}).get(p) or {}) for p in paths}
  gate = asyncio.Semaphore(4)

  async def one(path: str) -> None:
    async with gate:
      try:
        await _stat_one(ctx, path)
      except taskbridge.Cancelled:
        raise
      except Exception:  # pylint: disable=broad-exception-caught
        pass

  async def every() -> None:
    await asyncio.gather(*(one(p) for p in paths))

  try:
    if timeout is None:
      await every()
    else:
      await asyncio.wait_for(every(), max(0.01, timeout))
  except taskbridge.Cancelled:
    raise
  except (asyncio.TimeoutError, TimeoutError):
    pass
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  return {p: dict((ctx.state.deliverable_status or {}).get(p) or {}) for p in paths}


def any_deliverable_known(ctx) -> bool:
  status = ctx.state.deliverable_status or {}
  return any((status.get(p) or {}).get("exists") for p in ctx.state.deliverable_paths())


def provisional_message(ctx) -> str:
  """What `done` carries if the run dies now: where the files are meant to be."""
  paths = ctx.state.deliverable_paths()
  if not paths:
    return "Work in progress: no deliverable has been confirmed yet."
  return "Work in progress: the deliverables are being written to: " + "; ".join(paths[:20]) + "."
