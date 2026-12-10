# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""Phase 7, failure log: deterministic, no model call.

Turns what the run recorded (``state.failures``, the gaps still open, the
hard-constraint rows not passing, counters and phase times) into the
privacy-safe JSONL of the prompt pack's stage 8 and writes it to
``<state.dir>/failure_log.jsonl`` in the serve container (never the task
container). Each row has ``ts`` (ISO), ``elapsed_sec`` (since the task frame
arrived), ``stage``, ``category``, ``requirement_id``, ``deliverable``,
``detected_by``, ``attempt``, ``recovered``, ``minutes_left``, ``tool`` and
``note``. The file closes with one summary line (counts by category and by
stage, recovered rate, total minutes, the category that cost most time), which
is also sent as ONE ``failure_summary`` log frame and printed as one stdout
line ``FAILURE_SUMMARY {json}``.

Privacy: no task text, no file names, no document content. Deliverables appear
by contract id, notes are mechanism sentences with any path-like token
removed, and nothing here reads the instruction.
"""

from __future__ import annotations

import json
import posixpath
import re
import time

from harness import state as state_mod
from harness.phases import common
from harness.phases.common import PhaseResult

FIELDS = ("ts", "elapsed_sec", "stage", "category", "requirement_id", "deliverable", "detected_by", "attempt",
          "recovered", "minutes_left", "tool", "note")
DETECTED_BY = ("self_check", "tool_error", "review", "grader", "timeout")
# which phases' wall time a failure of each stage is charged with
STAGE_PHASES = {
    "inventory": ("probe",), "requirements": ("contract",), "planning": ("plan",),
    "calculation": ("build", "master", "fallback"), "writing": ("build", "master", "fallback"),
    "review": ("verify", "repair"), "repair": ("repair",), "closeout": ("close",), "protocol": (),
}
_PATHLIKE = re.compile(r"(?:[A-Za-z]:)?[/\\][^\s'\"`,;:)\]]+")
_FILELIKE = re.compile(r"(?<![\w<])[\w+@%~-][\w.+@%~-]*\.[A-Za-z][A-Za-z0-9_]{1,9}(?::\d+)?(?![\w>])")
_OWN_SOURCE = re.compile(r"^[a-z_]+\.py:\d+$")
_ID = re.compile(r"^[A-Za-z]{1,3}\d{1,4}(?:[/._-][\w.-]{1,40})?$")


def _safe_note(ctx, note) -> str:
  """A note with nothing of the task in it: contracted paths and their file
  names, anything path-like and anything that looks like a file name become
  `<path>` (the harness's own `module.py:line` marks stay)."""
  text = " ".join(str(note or "").split())
  names = set()
  for row in common.deliverable_rows(ctx):
    path = str(row.get("path") or "")
    names.update((path, posixpath.basename(path.rstrip("/"))))
  for name in sorted((n for n in names if len(n) >= 3), key=len, reverse=True):
    text = text.replace(name, "<path>")
  text = _PATHLIKE.sub("<path>", text)
  text = _FILELIKE.sub(lambda m: m.group(0) if _OWN_SOURCE.match(m.group(0)) else "<path>", text)
  return text[:200]


def _safe_id(value) -> str | None:
  """Keeps contract/ledger ids (D1, H3, Q12, H1/F-03); drops anything else."""
  if value is None:
    return None
  text = str(value).strip()
  return text if _ID.match(text) else None


def _deliverable_id(ctx, value) -> str | None:
  if value is None:
    return None
  text = str(value)
  for row in common.deliverable_rows(ctx):
    if row.get("path") == text or str(row.get("id")) == text:
      return _safe_id(row.get("id"))
  return _safe_id(text)


def _safe_tool(value) -> str | None:
  if value is None:
    return None
  text = re.sub(r"[^A-Za-z0-9_.:=-]+", " ", str(value)).strip()
  return text[:60] or None


def normalise(ctx, row: dict) -> dict:
  """One failure row in the fixed shape, with nothing task-specific in it."""
  stage = row.get("stage") if row.get("stage") in state_mod.FAILURE_STAGES else "protocol"
  category = row.get("category") if row.get("category") in state_mod.FAILURE_CATEGORIES else "tool_call_error"
  detected = row.get("detected_by") if row.get("detected_by") in DETECTED_BY else "tool_error"
  try:
    attempt = max(1, int(row.get("attempt") or 1))
  except (TypeError, ValueError):
    attempt = 1
  minutes = row.get("minutes_left")
  return {
      "ts": str(row.get("ts") or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())),
      "elapsed_sec": row.get("elapsed_sec") if isinstance(row.get("elapsed_sec"), (int, float)) else None,
      "stage": stage, "category": category, "requirement_id": _safe_id(row.get("requirement_id")),
      "deliverable": _deliverable_id(ctx, row.get("deliverable")), "detected_by": detected, "attempt": attempt,
      "recovered": bool(row.get("recovered")),
      "minutes_left": round(float(minutes), 1) if isinstance(minutes, (int, float)) else None,
      "tool": _safe_tool(row.get("tool")), "note": _safe_note(ctx, row.get("note")),
  }


def derive(ctx) -> None:
  """Adds the rows only the end state can tell: open gaps, red rows, the clock."""
  state = ctx.state
  rounds = int(state.counters.get("repair_rounds", 0) or 0)
  for issue in state.issues or []:
    if not isinstance(issue, dict):
      continue
    common.record_failure(
        ctx, "review", issue.get("category") or "requirement_omitted",
        detected_by="self_check" if issue.get("source") == "lint" else "review",
        deliverable=_deliverable_id(ctx, issue.get("deliverable")), attempt=rounds + 1, recovered=False,
        note=f"{issue.get('source', 'lint')} gap, {issue.get('severity', 'major')}: open at close")
  for row in state.red_rows():
    failing = row.get("status") == "fail"
    common.record_failure(
        ctx, "closeout", "hard_constraint_breach" if failing else "constraint_missed", detected_by="self_check",
        requirement_id=str(row.get("ref") or row.get("id") or "") or None, recovered=False,
        note="hard constraint failing at close" if failing else "hard constraint never checked")
  stopped = state.meta.get("stopped_by")
  if stopped in ("hard_stop", "cancel", "freeze"):
    common.record_failure(
        ctx, "protocol" if stopped != "freeze" else "closeout", "time_exhausted", detected_by="timeout",
        recovered=stopped == "freeze",
        note={"hard_stop": "the watchdog's hard stop ended the run", "cancel": "the evaluator cancelled the task",
              "freeze": "the freeze threshold was reached while work was still in progress"}[stopped])


def _phase_minutes(state) -> dict:
  times = dict(state.phase_times or {})
  if state.phase and state.phase not in ("init", ""):  # the phase still open
    times[state.phase] = round(times.get(state.phase, 0.0) + time.monotonic() - state._phase_t0, 1)  # pylint: disable=protected-access
  return {k: round(float(v) / 60.0, 2) for k, v in times.items() if isinstance(v, (int, float))}


def summarise(ctx, rows: list) -> dict:
  state = ctx.state
  by_category: dict = {}
  by_stage: dict = {}
  for row in rows:
    by_category[row["category"]] = by_category.get(row["category"], 0) + 1
    by_stage[row["stage"]] = by_stage.get(row["stage"], 0) + 1
  phase_min = _phase_minutes(state)
  # time charged to a category: each stage's phase time, split evenly over the rows of that stage
  cost: dict = {}
  for stage, count in by_stage.items():
    minutes = sum(phase_min.get(p, 0.0) for p in STAGE_PHASES.get(stage, ()))
    for row in rows:
      if row["stage"] == stage:
        cost[row["category"]] = cost.get(row["category"], 0.0) + minutes / count
  costliest = None
  if rows:
    costliest = max(by_category, key=lambda c: (round(cost.get(c, 0.0), 3), by_category[c], c))
  recovered = sum(1 for row in rows if row["recovered"])
  status = state.deliverable_status or {}
  paths = state.deliverable_paths()
  counters = state.counters or {}
  try:
    knobs = ctx.cfg.knobs()
  except Exception:  # pylint: disable=broad-exception-caught
    knobs = {}
  return {
      "summary": True, "failures": len(rows), "counts_by_category": by_category, "counts_by_stage": by_stage,
      "recovered": recovered, "recovered_rate": round(recovered / len(rows), 3) if rows else None,
      "total_minutes": round((time.monotonic() - state.t0) / 60.0, 2),
      "costliest_category": costliest,
      "cost_minutes_by_category": {k: round(v, 2) for k, v in sorted(cost.items()) if v > 0},
      "minutes_by_phase": phase_min,
      "counters": {k: counters.get(k, 0) for k in (
          "model_calls", "tool_calls", "tool_errors", "input_tokens", "output_tokens", "cache_read_tokens",
          "compactions", "repair_rounds")},
      "deliverables": {"contracted": len(paths),
                       "present": sum(1 for p in paths if (status.get(p) or {}).get("exists"))},
      "red_rows": len(state.red_rows()), "open_issues": len(state.issues or []),
      "stopped_by": state.meta.get("stopped_by") or "done", "knobs": knobs,
  }


def emit(ctx) -> dict:
  """Writes the log file, the stdout line and (optionally) the trajectory.

  Synchronous and safe to call from a `finally`: it never raises. Runs once
  per task; a second call returns the first summary.
  """
  state = ctx.state
  done = state.meta.get("failure_summary")
  if isinstance(done, dict):
    return done
  summary: dict = {"summary": True, "failures": 0}
  try:
    derive(ctx)
    rows = [normalise(ctx, row) for row in state.failures if isinstance(row, dict)]
    summary = summarise(ctx, rows)
    lines = [json.dumps(row, sort_keys=True, default=str) for row in rows]
    lines.append(json.dumps(summary, sort_keys=True, default=str))
    state._write("failure_log.jsonl", "\n".join(lines) + "\n")  # pylint: disable=protected-access
  except Exception as exc:  # pylint: disable=broad-exception-caught
    summary = {"summary": True, "failures": len(getattr(state, "failures", []) or []),
               "error": type(exc).__name__}
  state.meta["failure_summary"] = summary
  try:
    print("FAILURE_SUMMARY " + json.dumps(summary, sort_keys=True, default=str), flush=True)
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  if getattr(ctx.cfg, "export_trajectory", True):
    try:
      state.export_trajectory()
    except Exception:  # pylint: disable=broad-exception-caught
      pass
  try:
    state.save()
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  return summary


def frame(summary: dict) -> dict:
  """The fields of the one compact `failure_summary` log frame."""
  keep = ("failures", "counts_by_category", "counts_by_stage", "recovered_rate", "total_minutes",
          "costliest_category", "minutes_by_phase", "counters", "deliverables", "red_rows", "open_issues",
          "stopped_by")
  return {k: summary[k] for k in keep if k in summary}


async def run(ctx, until: float) -> PhaseResult:
  del until
  first = not isinstance(ctx.state.meta.get("failure_summary"), dict)
  summary = emit(ctx)
  if first:
    await ctx.log_json("failure_summary", **frame(summary))
  return PhaseResult(ok=True, stop="done", text=json.dumps(frame(summary), sort_keys=True, default=str))
