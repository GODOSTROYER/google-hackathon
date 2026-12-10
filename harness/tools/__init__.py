# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""Tool registry assembly and the per-task services behind the tools.

``build_registry(ctx)`` honours ``cfg.tool_surface``:

* ``"bash"``: only ``shell.py`` (``bash`` / ``read_file`` / ``write_file``),
  the surface of the kit's plan-verify sample;
* ``"full"``: shell + python_run + inventory + readers + writers + linters +
  ledger, plus the MCP router's tools when the task lists MCP servers.

Every tool module is optional: one that fails to import, or whose ``specs()``
raises, is skipped and logged as a ``missing_tool`` failure, so a broken tool
never stops a task from running with the rest.

``start_services`` / ``stop_services`` bring the python_run engine and the MCP
router up and down; both are idempotent and never raise (cancellation aside).
"""

from __future__ import annotations

import asyncio
import dataclasses
import importlib

import taskbridge

from harness import tooling

BASH_SURFACE = ("shell",)
FULL_SURFACE = ("shell", "pyrun", "inventory", "readers", "writers", "linters", "ledger")


def has_mcp(ctx) -> bool:
  try:
    return bool(ctx.session.mcp_servers)
  except Exception:  # pylint: disable=broad-exception-caught
    return False


def surface(ctx) -> tuple:
  """Names of the tool modules this task's registry is built from."""
  if getattr(ctx.cfg, "tool_surface", "full") == "bash":
    return BASH_SURFACE
  return FULL_SURFACE + (("mcp",) if has_mcp(ctx) else ())


def _note_missing(ctx, name: str, exc: BaseException, what: str) -> None:
  try:
    ctx.state.failure(
        "protocol", "missing_tool", detected_by="tool_error", tool=name,
        note=f"tool module {name} {what}: {type(exc).__name__}")
    ctx.state.event("missing_tool", module=name, what=what, error=type(exc).__name__)
  except Exception:  # pylint: disable=broad-exception-caught
    pass


def load_module(ctx, name: str):
  """Imports ``harness.tools.<name>``; None (and a failure row) when it cannot."""
  try:
    return importlib.import_module(f"harness.tools.{name}")
  except Exception as exc:  # pylint: disable=broad-exception-caught
    _note_missing(ctx, name, exc, "did not import")
    return None


def forget_absent(ctx) -> None:
  """A command may have created a deliverable an earlier check did not find:
  such "missing" status entries go back to "not checked" (the next check looks
  again), so no message reports a stale MISSING."""
  try:
    status = ctx.state.deliverable_status
    for path in [p for p, info in status.items() if isinstance(info, dict) and info.get("exists") is False]:
      status.pop(path, None)
  except Exception:  # pylint: disable=broad-exception-caught
    pass


def _forgetting(spec: tooling.ToolSpec) -> tooling.ToolSpec:
  """`spec` whose handler forgets cached "missing" statuses after it ran (for
  tools that run arbitrary code: they can create any file)."""
  inner = spec.handler

  async def handler(ctx, args):
    try:
      return await inner(ctx, args)
    finally:
      forget_absent(ctx)

  return dataclasses.replace(spec, handler=handler)


def build_registry(ctx) -> tooling.ToolRegistry:
  registry = tooling.ToolRegistry()
  loaded, skipped = [], []
  for name in surface(ctx):
    module = load_module(ctx, name)
    if module is None:
      skipped.append(name)
      continue
    try:
      specs = list(module.specs(ctx) or [])
    except Exception as exc:  # pylint: disable=broad-exception-caught
      _note_missing(ctx, name, exc, "gave no tool specs")
      skipped.append(name)
      continue
    added = 0
    for spec in specs:
      if isinstance(spec, tooling.ToolSpec) and spec.name and callable(spec.handler):
        if spec.access == tooling.COMPUTE and asyncio.iscoroutinefunction(spec.handler):
          spec = _forgetting(spec)
        registry.add(spec)
        added += 1
    loaded.append(f"{name}:{added}")
  try:
    ctx.state.event("registry", loaded=loaded, skipped=skipped, tools=len(registry.names()))
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  return registry


async def start_services(ctx) -> None:
  """Starts the python_run engine and creates the MCP router (its `start()` is
  awaited by the probe). Safe to call twice."""
  if getattr(ctx, "_services_started", False):
    return
  ctx._services_started = True  # pylint: disable=protected-access
  ctx._services_stopped = False  # pylint: disable=protected-access
  if getattr(ctx.cfg, "tool_surface", "full") == "bash":
    return
  pyrun = load_module(ctx, "pyrun")
  if pyrun is not None:
    try:
      await pyrun.start(ctx)
    except taskbridge.Cancelled:
      raise
    except Exception as exc:  # pylint: disable=broad-exception-caught
      _note_missing(ctx, "pyrun", exc, "did not start")
  if has_mcp(ctx) and ctx.mcp is None:
    mcp = load_module(ctx, "mcp")
    if mcp is not None:
      try:
        ctx.mcp = mcp.McpRouter(ctx)
      except Exception as exc:  # pylint: disable=broad-exception-caught
        ctx.mcp = None
        _note_missing(ctx, "mcp", exc, "router was not created")


async def stop_services(ctx, timeout: float = 1.2) -> None:
  """Stops what `start_services` started, within `timeout` seconds."""
  if not getattr(ctx, "_services_started", False) or getattr(ctx, "_services_stopped", False):
    return
  ctx._services_stopped = True  # pylint: disable=protected-access

  async def stop_all() -> None:
    if getattr(ctx.cfg, "tool_surface", "full") != "bash":
      try:
        pyrun = importlib.import_module("harness.tools.pyrun")
        await pyrun.stop(ctx)
      except taskbridge.Cancelled:
        pass  # the session is over: nothing more to stop in the task container
      except Exception:  # pylint: disable=broad-exception-caught
        pass
    for name in ("stop", "close", "aclose"):
      closer = getattr(ctx.mcp, name, None) if ctx.mcp is not None else None
      if callable(closer):
        try:
          result = closer()
          if asyncio.iscoroutine(result):
            await result
        except taskbridge.Cancelled:
          pass
        except Exception:  # pylint: disable=broad-exception-caught
          pass
        break

  try:
    await asyncio.wait_for(stop_all(), max(0.05, timeout))
  except (asyncio.TimeoutError, TimeoutError):
    pass
  except Exception:  # pylint: disable=broad-exception-caught
    pass
