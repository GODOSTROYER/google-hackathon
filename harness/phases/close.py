# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""Phase 6, close: path check, cleanup, the closing summary, the final message.

1. Path check: every contracted path is looked at again in the task container
   (the linters' ``path_check`` when present, a ``stat`` otherwise).
2. Cleanup: background jobs the model left running through ``bash`` are
   stopped, the bridge's own staging leftovers are swept
   (``ctx.io.cleanup_staging()``), and the harness's known working files
   (``HARNESS_NAMES``) are taken out of a task-side folder that had to sit
   inside the project. Nothing else is ever deleted.
3. Closing summary: one wrap-up call on the worker conversation when it is
   alive and the clock allows, else a deterministic summary.
4. The final message is always assembled deterministically: the summary
   (trimmed), then a machine-made block with every contracted path and its
   real status (present with size, or MISSING), the hard-constraint tally with
   the rows that are not passing declared as known gaps, the assumptions
   adopted, and the app actions performed. A missing file is reported missing.

``compose`` needs no I/O, so the watchdog and the cancel path can call it at
any moment.
"""

from __future__ import annotations

import asyncio
import posixpath
import re
import shlex

import taskbridge

from harness.phases import common
from harness.phases import verify
from harness.phases.common import PhaseResult

MAX_FINAL_CHARS = 6000
MIN_SUMMARY_CHARS = 1200  # the summary keeps at least this much when the block is long
MAX_LISTED = 30  # deliverable lines in the block
WORD_SLACK = 1.5  # the summary may exceed the word budget by this factor before it is cut


# ---------------------------------------------------------------------------
# the deterministic block
# ---------------------------------------------------------------------------
def _size(n) -> str:
  try:
    return f"{int(n):,} bytes"
  except (TypeError, ValueError):
    return "size unknown"


def _status_line(path: str, row: dict | None, info: dict, problem: str = "", fresh: bool = True) -> str:
  """One line of the block. Three states: present, MISSING, not checked.

  `fresh=False` (a message composed without a new look at the disk, on cancel
  or at the hard stop): a path that was absent at the last look may have been
  written since, so it is not reported as MISSING."""
  label = path
  fmt = str((row or {}).get("format") or "").strip()
  known = common.state_of(info)
  if known == "unknown":
    state = "not checked"
  elif known == "missing":
    state = "MISSING" if fresh else "not found when last checked (not re-checked at the end)"
  elif info.get("is_link"):
    state = f"present, but a symbolic link ({_size(info.get('size'))})"
  elif info.get("is_dir"):
    state = "present (folder)"
  elif not info.get("size") and (row or {}).get("kind") != "dir":
    state = "present but EMPTY"
  else:
    state = f"present, {_size(info.get('size'))}"
    if info.get("parsed_ok") is False:
      state += ", does NOT open as its format"
  if problem and info.get("exists"):
    state += f"; check: {problem}"
  return f"- {label}{f' [{fmt}]' if fmt else ''}: {state}"


def deliverables_block(ctx, problems: dict | None = None, fresh: bool = True) -> list:
  status = ctx.state.deliverable_status or {}
  problems = problems or {}
  lines = []
  rows = common.deliverable_rows(ctx)
  for row in rows[:MAX_LISTED]:
    path = row["path"]
    lines.append(_status_line(path, row, status.get(path) or {}, problems.get(path, ""), fresh))
  if len(rows) > MAX_LISTED:
    rest = rows[MAX_LISTED:]
    states = [common.state_of(status.get(r["path"])) for r in rest]
    lines.append(f"- and {len(rest)} more ({states.count('missing')} of them missing, "
                 f"{states.count('unknown')} not checked)")
  if not rows:
    written = [p for p in (ctx.state.meta.get("files_written") or []) if isinstance(p, str)][:12]
    for path in written:
      info = status.get(path) or {}
      lines.append(f"- {path}: " + ("written" if common.state_of(info) == "unknown"
                                    else _status_line(path, None, info, "", fresh).split(": ", 1)[1]))
  return lines


def constraints_block(ctx) -> list:
  rows = [r for r in (ctx.state.ledger.get("constraints") or []) if isinstance(r, dict)]
  hard = [r for r in rows if r.get("hard", True)]
  if not hard:
    return []
  counts = {k: sum(1 for r in hard if r.get("status") == k) for k in ("pass", "fail", "unknown", "assumed")}
  lines = [f"Hard constraints: {counts['pass']} pass, {counts['fail']} fail, {counts['unknown']} not checked, "
           f"{counts['assumed']} assumed (of {len(hard)})."]
  red = [r for r in hard if r.get("status") in ("fail", "unknown")]
  assumed = [r for r in hard if r.get("status") == "assumed"]
  if red or assumed:
    lines.append("Known gaps and declared assumptions:")
  for r in (red + assumed)[:10]:
    what = " ".join(str(r.get("statement") or "").split())[:160]
    item = f" [{r['item']}]" if r.get("item") else ""
    detail = ""
    if r.get("computed") not in (None, "") and r.get("limit") not in (None, ""):
      detail = f" (computed {r['computed']} against limit {r['limit']} {r.get('unit') or ''}".rstrip() + ")"
    label = {"fail": "NOT MET", "unknown": "not verified", "assumed": "assumed"}[r["status"]]
    lines.append(f"- {r.get('id')}{item}: {what}{detail}: {label}")
  if len(red) + len(assumed) > 10:
    lines.append(f"- and {len(red) + len(assumed) - 10} more")
  return lines


def assumptions_block(ctx) -> list:
  rows = [a for a in (ctx.state.contract or {}).get("ambiguities") or [] if isinstance(a, dict)]
  lines = []
  for a in rows[:5]:
    issue = " ".join(str(a.get("issue") or "").split())[:140]
    adopted = " ".join(str(a.get("adopted") or "").split())[:140]
    if issue or adopted:
      lines.append(f"- {issue}{' -> ' if issue and adopted else ''}{adopted}")
  return (["Assumptions:"] + lines) if lines else []


def actions_block(ctx) -> list:
  router = ctx.mcp
  if router is None or not hasattr(router, "actions_summary"):
    return []
  try:
    text = str(router.actions_summary() or "").strip()
  except Exception:  # pylint: disable=broad-exception-caught
    return []
  if not text:
    return []
  return ["App actions:", text[:1200]]


def open_gaps_block(ctx) -> list:
  issues = [i for i in (ctx.state.issues or []) if i.get("severity") in ("blocker", "major")]
  if not issues:
    return []
  lines = ["Open review items:"]
  for issue in issues[:5]:
    where = posixpath.basename(str(issue.get("deliverable") or "").rstrip("/"))
    lines.append(f"- {where + ': ' if where else ''}{str(issue.get('problem') or '')[:180]}")
  if len(issues) > 5:
    lines.append(f"- and {len(issues) - 5} more")
  return lines


def trim_words(text: str, words: int) -> str:
  """Cuts `text` to about `words` words, at a line or sentence end when possible."""
  text = (text or "").strip()
  limit = max(20, int(words * WORD_SLACK))
  spans = list(re.finditer(r"\S+", text))
  if len(spans) <= limit:
    return text
  cut = text[:spans[limit - 1].end()]
  for mark in ("\n", ". ", "; "):
    at = cut.rfind(mark)
    if at >= len(cut) * 0.7:
      cut = cut[:at + (1 if mark != "\n" else 0)]
      break
  return cut.rstrip() + " [...]"


def deterministic_summary(ctx, fresh: bool = True) -> str:
  """A summary from state alone, for when no model summary is to be had."""
  for key in ("closing_summary", "worker_summary"):
    text = str(ctx.state.meta.get(key) or "").strip()
    if text:
      return text
  status = ctx.state.deliverable_status or {}
  paths = ctx.state.deliverable_paths()
  if not paths:
    if any(isinstance(p, str) for p in ctx.state.meta.get("files_written") or []):
      return "The task ran without a confirmed list of deliverables; the files written are listed below."
    return ("The task ended before any deliverable was confirmed: no contracted path is recorded and no file is "
            "known to have been written.")
  states = [common.state_of(status.get(p)) for p in paths]
  present, missing, unknown = states.count("present"), states.count("missing"), states.count("unknown")
  if present == len(paths):
    return f"All {len(paths)} contracted deliverables are on disk; their status is listed below."
  if not fresh or not missing:
    return (f"{present} of {len(paths)} contracted deliverables were confirmed on disk; the status of the others "
            "could not be checked at the end and is listed below as last seen.")
  text = f"{present} of {len(paths)} contracted deliverables are on disk; {missing} are missing"
  if unknown:
    text += f" and {unknown} could not be checked"
  return text + "; each is listed below."


def compose(ctx, summary: str = "", problems: dict | None = None, fresh: bool = True) -> str:
  """The final message: summary + the machine-assembled block. Pure, no I/O.

  `fresh=False`: composed without a new look at the disk (cancel, hard stop,
  the crash fallback), so nothing is reported MISSING on old evidence."""
  summary = trim_words(summary or deterministic_summary(ctx, fresh),
                       int(getattr(ctx.cfg, "final_message_words", 300)))
  block: list = []
  lines = deliverables_block(ctx, problems, fresh)
  if lines:
    block.append("Deliverables:" if common.deliverable_rows(ctx) else "Files written:")
    block.extend(lines)
  for part in (constraints_block(ctx), open_gaps_block(ctx), assumptions_block(ctx), actions_block(ctx)):
    block.extend(part)
  tail = "\n".join(block)
  room = MAX_FINAL_CHARS - len(tail) - 2
  if room < MIN_SUMMARY_CHARS:  # a very long block gives way first, then the summary
    tail = tail[:max(0, MAX_FINAL_CHARS - MIN_SUMMARY_CHARS - 20)].rstrip() + "\n[...]"
    room = MAX_FINAL_CHARS - len(tail) - 2
  if len(summary) > room:
    summary = summary[:max(0, room - 6)].rstrip() + " [...]"
  message = (summary + "\n\n" + tail).strip() if tail else summary.strip()
  return message or "The task ended without a summary."


# ---------------------------------------------------------------------------
# cleanup
# ---------------------------------------------------------------------------
async def cleanup(ctx) -> dict:
  """Stops marked background jobs, sweeps the harness's staging and its known
  files in a project-side folder. Never raises
  (cancellation aside); returns counts for the log."""
  done = {"jobs": 0, "strays": 0}
  if ctx.io is None:
    return done
  if ctx.state.meta.get("background_jobs"):
    shell = common.optional("tools.shell")
    marker = shell.job_marker(ctx) if shell is not None else ""
    if marker:
      # only processes that carry the marker of this task's `bash` tool
      script = (
          f"m={shlex.quote(marker)}; n=0; for d in /proc/[0-9]*; do p=${{d#/proc/}}; "
          '[ "$p" = "$$" ] && continue; '
          'if tr "\\000" "\\n" < "$d/environ" 2>/dev/null | grep -qxF -- "$m"; then '
          'kill "$p" 2>/dev/null && n=$((n+1)); fi; done; '
          'if [ "$n" -gt 0 ]; then sleep 1; for d in /proc/[0-9]*; do p=${d#/proc/}; '
          '[ "$p" = "$$" ] && continue; '
          'if tr "\\000" "\\n" < "$d/environ" 2>/dev/null | grep -qxF -- "$m"; then kill -9 "$p" 2>/dev/null; fi; '
          'done; fi; echo "stopped $n"')
      try:
        result = await common.bounded(ctx, ctx.io.sh(script, 30), 35)
        found = re.search(r"stopped (\d+)", getattr(result, "output", "") or "")
        done["jobs"] = int(found.group(1)) if found else 0
      except taskbridge.Cancelled:
        raise
      except Exception:  # pylint: disable=broad-exception-caught
        pass
  # the harness's own transfer leftovers (`.stage`, `.parts`, listings) in its task-side folder
  sweep = getattr(ctx.io, "cleanup_staging", None)
  if callable(sweep):
    try:
      done["staging"] = bool(await sweep())
    except taskbridge.Cancelled:
      raise
    except Exception:  # pylint: disable=broad-exception-caught
      done["staging"] = False
  done["strays"] += await _clear_project_side_folder(ctx)
  return done


# what the harness itself writes into its task-side folder
HARNESS_NAMES = ("contract.json", "plan.md", "inventory.md", "requirements.md")
PROJECT_SIDE_FOLDER = ".ple-work"


async def _clear_project_side_folder(ctx) -> int:
  """When the harness had to keep its folder INSIDE the project workdir
  (`<workdir>/.ple-work`, the last resort of `ensure_task_workdir`), its own
  files are taken out again so that they are not collected with the project:
  the files of `HARNESS_NAMES` by name, then the folder itself if that left
  it empty (`rmdir`, which removes nothing that holds a file). A harness
  folder anywhere else (`/tmp/ple`, ...) is left alone, and nothing outside
  that one folder is ever touched."""
  folder = posixpath.normpath((ctx.state.task_workdir or "").rstrip("/") or "/")
  root = posixpath.normpath(ctx.workdir or "/")
  if posixpath.basename(folder) != PROJECT_SIDE_FOLDER or posixpath.dirname(folder) != root:
    return 0
  removed = 0
  for name in HARNESS_NAMES:
    try:
      if (await common.bounded(ctx, ctx.io.stat(f"{folder}/{name}"), 30) is not None
          and await common.bounded(ctx, ctx.io.remove(f"{folder}/{name}"), 30)):
        removed += 1
    except taskbridge.Cancelled:
      raise
    except Exception:  # pylint: disable=broad-exception-caught
      pass
  try:
    await common.bounded(ctx, ctx.io.sh(f"rmdir -- {shlex.quote(folder)} 2>/dev/null; true", 30), 35)
  except taskbridge.Cancelled:
    raise
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  return removed


# ---------------------------------------------------------------------------
# the closing summary
# ---------------------------------------------------------------------------
def _step_box(ctx, seconds: float) -> float:
  """A time box for one container step of the close (see `common.step_box`)."""
  return common.step_box(ctx, seconds)


def wrapup_allowance(ctx) -> float | None:
  """Seconds a wrap-up call may take now; 0 when the clock does not allow one."""
  left = common.left(ctx)
  allowance = float(getattr(ctx.cfg, "wrap_up_sec", 240.0))
  scaled = getattr(ctx.clock, "scaled", None)
  if callable(scaled):  # a short task cannot afford four minutes for the summary
    allowance = float(scaled(allowance, 30.0))
  if left is None:
    return allowance
  hard = float(getattr(ctx.clock, "hard_stop_sec", 300.0))
  total = getattr(ctx.clock, "task_total", None)
  margin = 60.0 if total is None else min(60.0, 0.1 * float(total))
  if left <= hard + margin:
    return 0.0
  return min(allowance, left - hard)


async def model_summary(ctx, status: dict) -> str:
  """One wrap-up call on the worker conversation; "" when it cannot be had."""
  convo = ctx.convos.get("worker")
  model = ctx.model
  if not convo or model is None or ctx.state.meta.get("worker_stop") == "error":
    return ""
  allowance = wrapup_allowance(ctx)
  if not allowance or allowance < 5.0:
    return ""
  role = str(ctx.state.meta.get("worker_role") or "worker")
  prompt = common.user_for(
      "wrapup", ctx, words=int(getattr(ctx.cfg, "final_message_words", 300)), red_rows=ctx.state.red_rows(),
      deliverables=status)
  messages = common.sealed(convo) + [{"role": "user", "content": prompt}]
  # the same tools and (where the model pins it) the same effort as the conversation so far
  schemas = [spec.schema() for spec in ctx.tools.for_role(role)]
  effort = ctx.cfg.effort_for(role) if getattr(model, "pin_effort", False) else None
  try:
    reply = await model.complete(
        messages, schemas, role="wrapup", tool_choice="none", timeout=allowance, effort=effort)
    return (getattr(reply, "text", "") or "").strip()
  except taskbridge.Cancelled:
    raise
  except asyncio.TimeoutError as exc:
    partial = (getattr(exc, "partial_text", "") or "").strip()
    return partial if len(partial) >= 400 else ""
  except Exception as exc:  # pylint: disable=broad-exception-caught
    common.record_failure(ctx, "closeout", "protocol_error", detected_by="tool_error", tool="wrapup",
                          note=f"the closing summary call raised {type(exc).__name__}")
    return ""


async def run(ctx, until: float, deterministic: bool = False) -> PhaseResult:
  """`deterministic=True`: no model call, the summary comes from state."""
  del until  # close has no wrap-up threshold of its own: the hard stop bounds it
  session = ctx.session
  problems: dict = {}
  note = ""
  try:
    # (1) path check: the linters' re-read when present, and a fresh stat for the sizes
    # every container step here is time-boxed: one request that is never
    # answered must not hold the close until the hard stop
    path_issues = await verify.lint(ctx, path_only=True)
    status = await common.stat_deliverables(ctx, timeout=_step_box(ctx, 60.0))
    if not common.deliverable_rows(ctx):
      await common.stat_deliverables(ctx, [p for p in (ctx.state.meta.get("files_written") or [])
                                           if isinstance(p, str)][:12], timeout=20)
    for issue in path_issues:
      if issue.get("deliverable") and issue["deliverable"] not in problems:
        problems[issue["deliverable"]] = str(issue.get("problem") or "")[:160]
    ctx.state.meta["path_issues"] = len(path_issues)
    session.final_message = compose(ctx, "", problems)
    # (2) cleanup
    cleaned = await common.bounded(ctx, cleanup(ctx), _step_box(ctx, 90.0), None) or {"jobs": 0, "strays": 0}
    # (3) the closing summary
    summary = ""
    if ctx.state.meta.get("trivial") and str(ctx.state.meta.get("worker_summary") or "").strip():
      note = "summary: the worker's own (small task)"
    elif not deterministic:
      summary = await model_summary(ctx, status)
    if not note:
      note = "summary: wrap-up call" if summary else "summary: deterministic"
    if summary:
      ctx.state.meta["closing_summary"] = summary[:20000]
    # (4) the final message
    message = compose(ctx, summary, problems)
    session.final_message = message
    missing = [p for p, info in status.items() if common.state_of(info) == "missing"]
    unchecked = [p for p, info in status.items() if common.state_of(info) == "unknown"]
    for path in missing:
      row = next((r for r in common.deliverable_rows(ctx) if r["path"] == path), {})
      common.record_failure(ctx, "closeout", "deliverable_path_wrong", detected_by="self_check",
                            deliverable=str(row.get("id") or "") or None, recovered=False,
                            note="a contracted deliverable is missing at close")
    ctx.state.save()
    await ctx.log_json(
        "close_phase", deliverables=len(status), missing=len(missing), unchecked=len(unchecked),
        path_issues=len(path_issues),
        red_rows=len(ctx.state.red_rows()), open_issues=len(ctx.state.issues or []), summary=note,
        jobs_stopped=cleaned["jobs"], strays_removed=cleaned["strays"], chars=len(message))
    return PhaseResult(ok=not missing, stop="done", text=message, note=note)
  except taskbridge.Cancelled:
    raise
  except Exception as exc:  # pylint: disable=broad-exception-caught
    common.record_failure(ctx, "closeout", "protocol_error", detected_by="tool_error",
                          note=f"close phase raised {type(exc).__name__} at {common.where(exc)}")
    try:
      message = compose(ctx, "", problems)
    except Exception:  # pylint: disable=broad-exception-caught
      message = session.final_message or common.provisional_message(ctx)
    session.final_message = message
    return PhaseResult(ok=False, stop="error", text=message, note=type(exc).__name__)
