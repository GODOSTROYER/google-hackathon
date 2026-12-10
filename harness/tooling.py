# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""The shared spine: the run context, the tool-spec type and the tool registry.

Every tool is a ``ToolSpec`` whose handler is ``async handler(ctx, args) -> str``
(or a ``ToolResult``). Handlers never raise for ordinary failures: they return
a string starting with ``error:`` so the model can react. ``taskbridge.Cancelled``
and ``asyncio.CancelledError`` must always propagate.

Tool modules expose ``def specs(ctx) -> list[ToolSpec]`` and the registry is
assembled by ``harness.tools.build_registry(ctx)``.
"""

from __future__ import annotations

import dataclasses
import json
from typing import Any, Awaitable, Callable

# Tool access classes. A role is given a set of classes; a tool is offered to
# the role when its class is in the set.
READ = "read"  # inspects the task container or the local cache, changes nothing
COMPUTE = "compute"  # runs code in the serve container (python_run)
WRITE = "write"  # creates or changes files / app records in the task container
MEMORY = "memory"  # notebook, ledger, contract: harness-side state only
MCP_READ = "mcp_read"  # search/describe MCP tools
MCP_CALL = "mcp_call"  # call an MCP tool (may change app state)

ROLE_ACCESS = {
    "explorer": {READ, COMPUTE, MEMORY, MCP_READ, MCP_CALL},
    "worker": {READ, COMPUTE, WRITE, MEMORY, MCP_READ, MCP_CALL},
    "repair": {READ, COMPUTE, WRITE, MEMORY, MCP_READ, MCP_CALL},
    # the reviewer inspects: it may search and describe application tools but not
    # call them (a call can change app state), and its `bash` is for inspection
    # only (the verifier prompt says so; python_run is set read-only for it)
    "verifier": {READ, COMPUTE, MCP_READ},
    "master": {READ, COMPUTE, WRITE, MEMORY, MCP_READ, MCP_CALL},
    "fallback": {READ, COMPUTE, WRITE, MEMORY, MCP_READ, MCP_CALL},
    "wrapup": set(),
}


@dataclasses.dataclass
class ToolResult:
  """What a tool hands back to the agent loop.

  text: what the model reads (the loop clips it per the context policy).
  images: optional list of {"mime": "image/png", "data_b64": "..."} to show a
    vision-capable model right after the tool result.
  ok: False marks a tool error for the counters and the failure log.
  full_path: local path of the unclipped output, when it was saved to disk.
  """
  text: str
  images: list = dataclasses.field(default_factory=list)
  ok: bool = True
  full_path: str | None = None


Handler = Callable[[Any, dict], Awaitable["str | ToolResult"]]


@dataclasses.dataclass
class ToolSpec:
  name: str
  description: str
  parameters: dict  # JSON Schema object: {"type": "object", "properties": {...}, "required": [...]}
  handler: Handler
  access: str = READ
  # False: the result is passed to the model unclipped (the tool clips itself).
  clip: bool = True
  # True: the call runs alone and in call order within a turn, whatever its
  # access class (bash: READ for role access, but it can change files, so a
  # later call of the same turn must see its effect).
  exclusive: bool = False

  def schema(self) -> dict:
    """The OpenAI function-tool definition."""
    return {
        "type": "function",
        "function": {
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters or {"type": "object", "properties": {}},
        },
    }


def params(required: list | tuple = (), **props: Any) -> dict:
  """Builds a JSON Schema for tool parameters.

  Each property is either a JSON-Schema dict or a shorthand string
  "type: description" (e.g. ``path="string: absolute path in the task container"``).
  """
  out = {}
  for name, spec in props.items():
    if isinstance(spec, dict):
      out[name] = spec
    else:
      typ, _, desc = str(spec).partition(":")
      out[name] = {"type": typ.strip() or "string"}
      if desc.strip():
        out[name]["description"] = desc.strip()
  return {"type": "object", "properties": out, "required": list(required)}


class ToolRegistry:
  """Name -> ToolSpec, with per-role views."""

  def __init__(self):
    self._tools: dict = {}

  def add(self, spec: ToolSpec) -> None:
    self._tools[spec.name] = spec

  def extend(self, specs) -> None:
    for s in specs or []:
      self.add(s)

  def get(self, name: str) -> ToolSpec | None:
    return self._tools.get(name)

  def names(self) -> list:
    return list(self._tools)

  def for_role(self, role: str, only: set | None = None, exclude: set | None = None) -> list:
    """Tools a role may use, optionally narrowed to `only` names / minus `exclude`."""
    access = ROLE_ACCESS.get(role, set())
    out = []
    for spec in self._tools.values():
      if spec.access not in access:
        continue
      if only is not None and spec.name not in only:
        continue
      if exclude and spec.name in exclude:
        continue
      out.append(spec)
    return out


@dataclasses.dataclass
class Ctx:
  """Everything one task run shares. Built once per task by the orchestrator.

  Attributes are filled in order: session, cfg, clock, state first; then io,
  model, relay, mcp, tools. Code must tolerate `mcp` and `relay` being None.
  """
  session: Any  # taskbridge.Session
  cfg: Any  # harness.config.Config
  clock: Any  # harness.clock.Clock
  state: Any  # harness.state.RunState
  io: Any = None  # harness.bridge.TaskIO
  model: Any = None  # harness.model.ModelClient
  relay: Any = None  # taskbridge.Relay (for python_run subprocesses)
  mcp: Any = None  # harness.tools.mcp.McpRouter
  tools: ToolRegistry = dataclasses.field(default_factory=ToolRegistry)
  # Set by the watchdog at T-freeze: agent loops stop taking new tool calls.
  freeze: Any = None  # asyncio.Event
  # Live conversations by role ("explorer", "worker"): message lists that later
  # phases continue (plan continues the explorer's, repair the worker's).
  convos: dict = dataclasses.field(default_factory=dict)

  @property
  def workdir(self) -> str:
    return self.session.workdir

  @property
  def instruction(self) -> str:
    return self.session.instruction

  async def log(self, text: str) -> None:
    """One-line run-log frame; never raises."""
    try:
      await self.session.log(text)
    except Exception:  # pylint: disable=broad-exception-caught
      pass

  async def log_json(self, kind: str, **fields: Any) -> None:
    """One-line JSON log frame (phase transitions, tool errors, constraint failures)."""
    try:
      await self.session.log(json.dumps({"k": kind, **self.clock.stamp(), **fields}, default=str)[:4000])
    except Exception:  # pylint: disable=broad-exception-caught
      pass


def clip_text(text: str, limit: int, note: str = "") -> str:
  """Keeps the head and tail of `text` when it exceeds `limit` characters."""
  if text is None:
    return ""
  if limit <= 0 or len(text) <= limit:
    return text
  head = int(limit * 0.6)
  tail = limit - head
  cut = len(text) - limit
  hint = f"; {note}" if note else ""
  return f"{text[:head]}\n[... {cut} characters cut{hint} ...]\n{text[-tail:]}"
