# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""Per-task run state in the serve container.

Layout (``<run_root>/<session>/``, default ``/tmp/run/<session>/``):

  state.json       phase, counters, deliverable status, MCP tool index summary
  contract.json    deliverable paths, formats, requirements, hard constraints, objective
  notebook.md      compact always-in-context working memory (rewritten, never appended)
  ledger.json      numbers with provenance; constraint rows with pass/fail
  events.jsonl     every tool call / phase transition / error (append-only, digests only)
  usage.jsonl      one line per model call (append-only)
  failures.jsonl   the privacy-safe failure log (append-only)
  trajectory.json  optional export for post-hoc analysis
  work/            scratch dir for python_run scripts and their outputs
  mirror/          cached copies of task-container files, by absolute path
  extracts/        text extracts of documents, by absolute path + ".txt"

Everything is best-effort: a failed write to the state dir must never fail the
task, so every method swallows OSError.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any

# The fixed failure categories of the failure log (prompt pack, stage 8).
FAILURE_CATEGORIES = (
    "missing_tool", "tool_call_error", "mcp_schema_misread", "file_unreadable",
    "format_unwritable", "source_conflict", "missing_input", "unit_error",
    "arithmetic_error", "constraint_missed", "hard_constraint_breach",
    "objective_suboptimal", "requirement_omitted", "deliverable_path_wrong",
    "deliverable_unparseable", "review_false_positive", "repair_regression",
    "time_exhausted", "protocol_error", "context_overflow", "model_refusal",
)
FAILURE_STAGES = (
    "inventory", "requirements", "planning", "calculation", "writing",
    "review", "repair", "closeout", "protocol",
)


def digest(value: Any, n: int = 12) -> str:
  """Short stable digest of a value, for logs that must not carry content."""
  if isinstance(value, (bytes, bytearray)):
    raw = bytes(value)
  elif isinstance(value, str):
    raw = value.encode("utf-8", "replace")
  else:
    raw = json.dumps(value, sort_keys=True, default=str).encode()
  return hashlib.sha256(raw).hexdigest()[:n]


def empty_contract() -> dict:
  """The contract every phase can rely on, before or without the model's."""
  return {
      "task_type": "unknown",  # calculation | drawing | model | memo | review | mixed | unknown
      "discipline": "unknown",  # electrical | mechanical | civil | structural | unknown
      "deliverables": [],  # {id, path, kind, format, required_contents[], template, layout[], grading_surface}
      "requirements": [],  # {id, type, statement, value, unit, source, hard, check}
      "hard_constraints": [],  # {id, statement, source, limit, check}
      "objective": {"statement": "", "direction": "none", "metric": "", "baseline": ""},
      "ambiguities": [],  # {id, issue, adopted, why}
      "app_actions": [],  # record updates / emails / app edits the brief asks for (MCP)
      "notes": "",
  }


def empty_ledger() -> dict:
  return {"numbers": [], "constraints": []}


class RunState:
  """File-backed state for one task session."""

  def __init__(self, session_id: str, run_root: str = "/tmp/run"):
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", session_id or "session")[:64] or "session"
    root = Path(run_root) / safe
    try:
      root.mkdir(parents=True, exist_ok=True)
    except OSError:
      root = Path(tempfile.mkdtemp(prefix=f"ple-run-{safe}-"))
    self.dir = root
    self.work = root / "work"
    self.mirror = root / "mirror"
    self.extracts = root / "extracts"
    for d in (self.work, self.mirror, self.extracts):
      try:
        d.mkdir(parents=True, exist_ok=True)
      except OSError:
        pass
    self.t0 = time.monotonic()
    self._phase_t0 = self.t0
    self.phase = "init"
    self.counters: dict = {
        "model_calls": 0, "tool_calls": 0, "tool_errors": 0,
        "input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0,
        "compactions": 0, "repair_rounds": 0,
    }
    self.contract: dict = empty_contract()
    self.ledger: dict = empty_ledger()
    self.notebook: str = ""
    self.inventory_md: str = ""  # the probe's compact report
    self.capabilities: dict = {}  # what the task container can run
    self.plan_md: str = ""
    self.task_workdir: str = ""  # harness working dir inside the task container
    self.mcp_index: list = []  # [{server, name, description, schema}]
    self.deliverable_status: dict = {}  # path -> {exists, size, sha256, parsed_ok, t}
    self.issues: list = []  # the current numbered gap list
    self.failures: list = []  # failure-log rows (also appended to failures.jsonl)
    self.phase_times: dict = {}  # phase -> seconds
    self.trajectory: list = []  # compact step records (no document text)
    self.meta: dict = {}

  # ---- low-level file helpers ----
  def _write(self, name: str, text: str) -> None:
    try:
      tmp = self.dir / (name + ".tmp")
      tmp.write_text(text, encoding="utf-8")
      os.replace(tmp, self.dir / name)
    except OSError:
      pass

  def _append(self, name: str, row: dict) -> None:
    try:
      with open(self.dir / name, "a", encoding="utf-8") as f:
        f.write(json.dumps(row, sort_keys=True, default=str) + "\n")
    except OSError:
      pass

  # ---- persistence ----
  def save(self) -> None:
    """Writes state.json, contract.json, ledger.json and notebook.md."""
    self._write("state.json", json.dumps({
        "phase": self.phase,
        "counters": self.counters,
        "deliverable_status": self.deliverable_status,
        "issues": self.issues,
        "phase_times": self.phase_times,
        "capabilities": self.capabilities,
        "task_workdir": self.task_workdir,
        "mcp_tools": len(self.mcp_index),
        "meta": self.meta,
    }, indent=1, default=str))
    self._write("contract.json", json.dumps(self.contract, indent=1, default=str))
    self._write("ledger.json", json.dumps(self.ledger, indent=1, default=str))
    self._write("notebook.md", self.notebook)

  def set_phase(self, phase: str) -> None:
    now = time.monotonic()
    if self.phase and self.phase != "init":
      self.phase_times[self.phase] = round(
          self.phase_times.get(self.phase, 0.0) + now - self._phase_t0, 1)
    self._phase_t0 = now
    self.phase = phase
    self.event("phase", phase=phase)
    self.save()


  # ---- append-only logs ----
  def event(self, kind: str, **fields: Any) -> None:
    """Appends one event. Callers pass digests and sizes, never file content."""
    self._append("events.jsonl", {
        "ts": round(time.time(), 3), "t": round(time.monotonic() - self.t0, 1),
        "phase": self.phase, "kind": kind, **fields,
    })

  def usage_row(self, row: dict) -> None:
    self._append("usage.jsonl", {"ts": round(time.time(), 3), "phase": self.phase, **row})

  def failure(
      self, stage: str, category: str, *, detected_by: str = "self_check",
      requirement_id: str | None = None, deliverable: str | None = None,
      attempt: int = 1, recovered: bool = False, minutes_left: float | None = None,
      tool: str | None = None, note: str = "",
  ) -> dict:
    """Records one failure-log row (categories and mechanics only, no task text)."""
    if category not in FAILURE_CATEGORIES:
      category = "tool_call_error"
    if stage not in FAILURE_STAGES:
      stage = "protocol"
    row = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "elapsed_sec": round(time.monotonic() - self.t0, 1),
        "stage": stage, "category": category, "requirement_id": requirement_id,
        "deliverable": deliverable, "detected_by": detected_by, "attempt": attempt,
        "recovered": recovered, "minutes_left": minutes_left, "tool": tool,
        "note": (note or "")[:200],
    }
    self.failures.append(row)
    self._append("failures.jsonl", row)
    return row

  def step(self, **fields: Any) -> None:
    """Appends one compact trajectory step (bounded; no document content)."""
    if len(self.trajectory) < 20000:
      self.trajectory.append({"t": round(time.monotonic() - self.t0, 1), "phase": self.phase, **fields})

  # ---- notebook / ledger / contract ----
  def set_notebook(self, text: str, max_chars: int = 4000) -> str:
    text = (text or "").strip()
    if len(text) > max_chars:
      text = text[:max_chars] + "\n[notebook cut at the size limit: keep it compact]"
    self.notebook = text
    self._write("notebook.md", text)
    return text

  def upsert_number(self, row: dict) -> dict:
    """Adds or replaces a numbers-ledger row keyed by `id` (or `name`)."""
    key = str(row.get("id") or row.get("name") or f"N{len(self.ledger['numbers']) + 1}")
    row = {**row, "id": key}
    rows = self.ledger["numbers"]
    for i, r in enumerate(rows):
      if r.get("id") == key:
        rows[i] = row
        break
    else:
      rows.append(row)
    self._write("ledger.json", json.dumps(self.ledger, indent=1, default=str))
    return row

  def upsert_constraint(self, row: dict) -> dict:
    """Adds or replaces a constraint row keyed by `id`.

    Row fields: id, statement, source, computed, limit, unit, utilisation,
    status ("pass" | "fail" | "unknown" | "assumed"), hard (bool), note.
    """
    key = str(row.get("id") or f"H{len(self.ledger['constraints']) + 1}")
    status = str(row.get("status") or "unknown").lower()
    if status not in ("pass", "fail", "unknown", "assumed"):
      status = "unknown"
    row = {**row, "id": key, "status": status, "hard": bool(row.get("hard", True))}
    rows = self.ledger["constraints"]
    for i, r in enumerate(rows):
      if r.get("id") == key:
        rows[i] = {**r, **row}
        row = rows[i]
        break
    else:
      rows.append(row)
    self._write("ledger.json", json.dumps(self.ledger, indent=1, default=str))
    return row

  def red_rows(self) -> list:
    """Hard constraints that are failing, unchecked, or stored as 'pass' while
    their own numbers breach the limit (the row then carries a `warning`)."""
    return [
        r for r in self.ledger["constraints"]
        if r.get("hard", True) and (r.get("status") in ("fail", "unknown")
                                    or (r.get("status") == "pass" and bool(r.get("warning"))))
    ]

  def deliverable_paths(self) -> list:
    """Contracted deliverable paths, in contract order, de-duplicated."""
    seen, out = set(), []
    for d in self.contract.get("deliverables") or []:
      p = d.get("path") if isinstance(d, dict) else None
      if isinstance(p, str) and p and p not in seen:
        seen.add(p)
        out.append(p)
    return out

  def export_trajectory(self, limit_bytes: int = 30 << 20) -> str | None:
    """Writes trajectory.json (bounded) and returns its path."""
    data = {
        "schema": "ple-harness-trajectory/1",
        "counters": self.counters, "phase_times": self.phase_times,
        "failures": self.failures, "steps": self.trajectory,
    }
    text = json.dumps(data, default=str)
    while len(text.encode()) > limit_bytes and data["steps"]:
      data["steps"] = data["steps"][len(data["steps"]) // 2:]
      text = json.dumps(data, default=str)
    self._write("trajectory.json", text)
    return str(self.dir / "trajectory.json")
