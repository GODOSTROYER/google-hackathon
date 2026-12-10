# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""Phase 0, probe: deterministic code, no model call.

Finds out what the task container can run and what it holds
(`harness.tools.inventory`), starts MCP discovery alongside, and leaves the
compact report in `state.inventory_md` and in the task container at
`<state.task_workdir>/inventory.md`.

The probe must never sink a task: every step is time-boxed, every ordinary
failure is logged (`state.failure("inventory", ...)`) and survived, and when
the inventory cannot be built at all the report degrades to a plain `ls -la`
of the workdir. Only `taskbridge.Cancelled` / `asyncio.CancelledError` leave
`run`.
"""

from __future__ import annotations

import asyncio
import posixpath
import shlex
import time

from harness.tools import inventory as inventory_mod

try:
  import taskbridge
  _Cancelled = taskbridge.Cancelled
except Exception:  # pylint: disable=broad-exception-caught
  class _Cancelled(Exception):  # type: ignore[no-redef]
    """Stand-in when taskbridge is not importable (never raised)."""

MAX_BOX_SEC = 300.0  # the probe never takes more than five minutes
MIN_BOX_SEC = 10.0
MCP_MIN_SEC = 5.0  # MCP discovery gets at least this long, at most 90 s
REPORT_NAME = "inventory.md"


def time_box(ctx, until: float | None = None) -> float:
  """Seconds the probe may take: min(its clock share, 5 minutes), within the time left.

  `until` is the seconds-left threshold the caller wants the phase to end at
  (default: the clock's own share for the probe)."""
  try:
    left = ctx.clock.left()
    if left is None:
      return MAX_BOX_SEC
    if not isinstance(until, (int, float)) or isinstance(until, bool):
      until = ctx.clock.phase_until("probe")
    box = min(MAX_BOX_SEC, max(MIN_BOX_SEC, left - float(until)))
    return max(3.0, min(box, left - getattr(ctx.clock, "hard_stop_sec", 0.0) - 5.0))
  except Exception:  # pylint: disable=broad-exception-caught
    return 120.0


def _fail(ctx, category: str, tool: str, exc: BaseException | None = None, note: str = "") -> None:
  """One failure-log row: mechanics only (exception class), never task text."""
  try:
    ctx.state.failure("inventory", category, tool=tool, minutes_left=ctx.clock.minutes_left(),
                      note=note or (type(exc).__name__ if exc is not None else ""))
  except Exception:  # pylint: disable=broad-exception-caught
    pass


async def _start_mcp(ctx, timeout: float) -> bool:
  """MCP discovery, bounded; a failure is logged, not fatal."""
  try:
    await asyncio.wait_for(ctx.mcp.start(), timeout)
    return True
  except _Cancelled:
    raise
  except asyncio.TimeoutError:
    _fail(ctx, "time_exhausted", "mcp", note="mcp discovery timed out")
  except Exception as exc:  # pylint: disable=broad-exception-caught
    _fail(ctx, "tool_call_error", "mcp", exc)
  return False


async def _minimal_inventory(ctx, errors: list) -> dict:
  """The fallback: a plain `ls -la` of the workdir (or nothing, if even that fails)."""
  workdir = ctx.workdir or "/"
  listing = ""
  try:
    res = await asyncio.wait_for(
        ctx.io.sh(f"ls -la {shlex.quote(workdir)} 2>&1 | head -n 200", timeout=30), 45)
    out = getattr(res, "output", "") or ""
    if getattr(res, "exit_code", -1) != -1 or not out.startswith("error:"):
      listing = out[:8000]
  except _Cancelled:
    raise
  except Exception as exc:  # pylint: disable=broad-exception-caught
    errors.append({"stage": "ls", "error": type(exc).__name__})
  caps = ctx.state.capabilities if isinstance(ctx.state.capabilities, dict) else {}
  return {
      "minimal": True, "version": 1, "workdir": workdir, "ls": listing, "errors": errors[:10],
      "capabilities": caps, "n_files": 0, "n_dirs": 0, "roots": [{"path": workdir, "why": "workdir"}],
      "infra_dirs": [], "infra_guard_dirs": [], "output_dirs": [], "templates": [], "conflicts": [],
  }


async def run(ctx, until: float | None = None, **_kw) -> dict:
  """Runs the probe. Returns counts only; the report is in `ctx.state.inventory_md`.

  `until`: optional seconds-left threshold at which the phase must be over."""
  t0 = time.monotonic()
  state = ctx.state
  box = time_box(ctx, until)
  max_chars = int(getattr(ctx.cfg, "inventory_chars", inventory_mod.DEFAULT_MAX_CHARS)
                  or inventory_mod.DEFAULT_MAX_CHARS)
  errors: list = []
  inv: dict | None = None
  mcp_task = None
  try:
    # the harness's own folder in the task container (outside every deliverable folder)
    try:
      await asyncio.wait_for(ctx.io.ensure_task_workdir(), max(5.0, min(60.0, box * 0.3)))
    except _Cancelled:
      raise
    except Exception as exc:  # pylint: disable=broad-exception-caught
      _fail(ctx, "tool_call_error", "ensure_task_workdir", exc)
    if not state.task_workdir:
      state.task_workdir = str(getattr(ctx.cfg, "task_workdir", "") or "/tmp/ple")

    if getattr(ctx, "mcp", None) is not None:
      mcp_task = asyncio.ensure_future(_start_mcp(ctx, max(MCP_MIN_SEC, min(90.0, box * 0.6))))

    try:
      inv = await asyncio.wait_for(
          inventory_mod.build_inventory(ctx, budget_sec=box * 0.75), timeout=box * 0.9)
    except _Cancelled:
      raise
    except asyncio.TimeoutError:
      errors.append({"stage": "inventory", "error": "timed out"})
      _fail(ctx, "time_exhausted", "inventory", note="inventory timed out")
    except Exception as exc:  # pylint: disable=broad-exception-caught
      errors.append({"stage": "inventory", "error": type(exc).__name__})
      _fail(ctx, "tool_call_error", "inventory", exc)

    if inv is not None:
      for e in inv.get("errors") or []:
        _fail(ctx, "tool_call_error", "inventory", note=f"{e.get('stage')} step failed")
      first = (inv.get("roots") or [{}])[0]
      if not inv.get("n_files") and first.get("error"):
        errors += list(inv.get("errors") or [])
        inv = None  # the workdir could not be listed: fall back to ls
    if inv is None:
      inv = await _minimal_inventory(ctx, errors)
      if not inv["ls"]:
        _fail(ctx, "file_unreadable", "inventory", note="workdir could not be listed")

    mcp_ok = None
    if mcp_task is not None:
      mcp_ok = await mcp_task
    inventory_mod.attach_mcp(ctx, inv)
  except BaseException:
    if mcp_task is not None and not mcp_task.done():
      mcp_task.cancel()
    raise

  try:
    state.meta["inventory"] = inv
    state.meta["infra_dirs"] = list(inv.get("infra_dirs") or [])
    # evaluation tooling no tool may read (the bridge refuses reads there); never overlay or app data
    state.meta["infra_guard_dirs"] = list(inv.get("infra_guard_dirs") or [])
    state.inventory_md = inventory_mod.render_inventory(inv, max_chars)
  except _Cancelled:
    raise
  except Exception as exc:  # pylint: disable=broad-exception-caught
    _fail(ctx, "tool_call_error", "inventory", exc)
    state.inventory_md = (f"# Inventory unavailable (the probe failed)\nworkdir: {ctx.workdir}\n"
                          "List folders with bash before reading files.")

  # a copy in the task container, so a re-read is possible after context loss
  report_path = ""
  if state.task_workdir:
    target = posixpath.join(state.task_workdir, REPORT_NAME)
    try:
      await asyncio.wait_for(
          ctx.io.write_bytes(target, state.inventory_md.encode("utf-8"), verify=False), 45)
      report_path = target
    except _Cancelled:
      raise
    except Exception as exc:  # pylint: disable=broad-exception-caught
      _fail(ctx, "tool_call_error", "write_inventory", exc)

  caps = inv.get("capabilities") or {}
  python = caps.get("python")
  mcp = inv.get("mcp") or {}
  result = {
      "ok": not inv.get("minimal"), "minimal": bool(inv.get("minimal")),
      "n_files": int(inv.get("n_files") or 0), "n_roots": len(inv.get("roots") or []),
      "python": python.get("version") if isinstance(python, dict) else python,
      "mcp_tools": int(mcp.get("n_tools") or 0), "mcp_ok": mcp_ok,
      "templates": len(inv.get("templates") or []), "conflicts": len(inv.get("conflicts") or []),
      "infra_dirs": len(inv.get("infra_dirs") or []),
      "report_chars": len(state.inventory_md), "report_path": report_path,
      "errors": len(inv.get("errors") or []), "seconds": round(time.monotonic() - t0, 1),
  }
  try:
    state.event("probe", **result)
    state.save()
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  await ctx.log_json(
      "probe", n_files=result["n_files"], roots=result["n_roots"], python=result["python"],
      mcp_tools=result["mcp_tools"], minimal=result["minimal"], seconds=result["seconds"])
  return result
