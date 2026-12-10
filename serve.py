# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""Entry point: the WebSocket server of the harness.

  python serve.py              serve tasks on $PORT (taskbridge runs the loop)
  python serve.py --selfcheck  import every harness module, load the prompts and
                               build the tool registry on a dummy task, then exit
                               (0 = sound). The build's `install` step runs it,
                               so a broken bundle fails the build, not a task.
  python serve.py --selfcheck --strict   also fail when an optional library is missing

Nothing heavy is imported at start: the server must accept a connection within
120 s of the container starting and normally does so in about a second.
"""

import sys

ESSENTIAL_LIBS = ("openai", "websockets")
# the compute engine's libraries: reported by the self-check, fatal only with --strict
OPTIONAL_LIBS = (
    "numpy", "scipy", "pandas", "openpyxl", "xlrd", "docx", "pptx", "ezdxf", "ifcopenshell", "fitz",
    "reportlab", "shapely", "yaml", "jsonschema", "lxml", "pint", "networkx", "matplotlib", "sympy",
)


class _DummySession:
  """Stands in for a task session while the self-check builds a context."""

  def __init__(self, workdir, mcp_servers=None):
    self.workdir = workdir
    self.instruction = "Self-check: no task."
    self.limits = {"agent_timeout_sec": 3600, "exec_timeout_sec": 600, "max_output_bytes": 100000,
                   "max_write_bytes": 10000000}
    self.mcp_servers = list(mcp_servers or [])
    self.task = {"session": "selfcheck"}
    self.final_message = ""

  def time_left(self):
    return 3600.0

  async def log(self, text):
    del text

  async def usage(self, *args, **kwargs):
    del args, kwargs


def selfcheck(strict: bool = False) -> int:
  """Returns 0 when the bundle is sound, 1 otherwise; prints what it found."""
  import importlib  # pylint: disable=import-outside-toplevel
  import pkgutil  # pylint: disable=import-outside-toplevel
  import shutil  # pylint: disable=import-outside-toplevel
  import tempfile  # pylint: disable=import-outside-toplevel

  problems, notes = [], []
  for name in ESSENTIAL_LIBS + ("taskbridge",):
    try:
      importlib.import_module(name)
    except Exception as exc:  # pylint: disable=broad-exception-caught
      problems.append(f"import {name}: {type(exc).__name__}: {exc}")
  modules = []
  try:
    import harness  # pylint: disable=import-outside-toplevel
    for info in pkgutil.walk_packages(harness.__path__, "harness."):
      if ".runtime" in info.name:
        continue  # shipped to python_run children; not part of the server
      modules.append(info.name)
      try:
        importlib.import_module(info.name)
      except Exception as exc:  # pylint: disable=broad-exception-caught
        problems.append(f"import {info.name}: {type(exc).__name__}: {exc}")
    for sub in ("phases", "tools", "prompts"):  # folders without __init__.py are still walked
      pkg = importlib.import_module(f"harness.{sub}")
      for info in pkgutil.iter_modules(pkg.__path__, f"harness.{sub}."):
        if info.name in modules:
          continue
        modules.append(info.name)
        try:
          importlib.import_module(info.name)
        except Exception as exc:  # pylint: disable=broad-exception-caught
          problems.append(f"import {info.name}: {type(exc).__name__}: {exc}")
  except Exception as exc:  # pylint: disable=broad-exception-caught
    problems.append(f"import harness: {type(exc).__name__}: {exc}")
  for required in ("harness.orchestrator", "harness.agent", "harness.model", "harness.bridge",
                   "harness.phases.close", "harness.tools.shell"):
    if required not in modules and not any(p.startswith(f"import {required}:") for p in problems):
      problems.append(f"{required} is not in the bundle")

  scratch = tempfile.mkdtemp(prefix="ple-selfcheck-")
  try:
    import asyncio  # pylint: disable=import-outside-toplevel
    from harness import clock as clock_mod  # pylint: disable=import-outside-toplevel
    from harness import config as config_mod  # pylint: disable=import-outside-toplevel
    from harness import state as state_mod  # pylint: disable=import-outside-toplevel
    from harness import tooling  # pylint: disable=import-outside-toplevel
    from harness import tools  # pylint: disable=import-outside-toplevel
    from harness.phases import common  # pylint: disable=import-outside-toplevel

    cfg = config_mod.load()
    unknown = sorted(k for k in cfg.extra if k not in ("cell_id", "model_api", "replicate", "notes"))
    if unknown:
      notes.append(f"harness_config.json has keys that are not knobs: {', '.join(unknown)}")
    for surface, servers in (("full", [{"name": "apps", "url": "http://127.0.0.1:8000/mcp/"}]), ("bash", [])):
      cfg.tool_surface = surface
      cfg.run_root = scratch
      session = _DummySession("/selfcheck/workdir", servers)
      clock = clock_mod.Clock(session.time_left, cfg.shares(), cfg.time_budget_min, cfg.freeze_sec,
                              cfg.hard_stop_sec)
      state = state_mod.RunState(f"selfcheck-{surface}", scratch)
      ctx = tooling.Ctx(session=session, cfg=cfg, clock=clock, state=state)
      ctx.freeze = asyncio.Event()
      ctx.tools = tools.build_registry(ctx)
      names = ctx.tools.names()
      for row in state.failures:
        problems.append(f"registry ({surface}): {row.get('tool')}: {row.get('note')}")
      for needed in ("bash", "read_file", "write_file"):
        if needed not in names:
          problems.append(f"registry ({surface}): tool {needed} is missing")
      for role in ("explorer", "worker", "verifier"):
        if not ctx.tools.for_role(role):
          problems.append(f"registry ({surface}): role {role} has no tools")
      schemas = [spec.schema() for spec in ctx.tools.for_role("worker")]
      import json  # pylint: disable=import-outside-toplevel
      json.dumps(schemas)  # every schema must be plain JSON
      prompts = importlib.import_module("harness.prompts")
      for role in ("explorer", "worker", "verifier", "master", "fallback"):
        if not str(prompts.system_for(role, ctx)).strip():
          problems.append(f"prompts ({surface}): empty system prompt for {role}")
      for step in common.PROMPT_STEPS:
        if not str(prompts.user_for(step, ctx)).strip():
          problems.append(f"prompts ({surface}): empty user turn for {step}")
      for event in _prompt_errors(state):
        problems.append(f"prompts ({surface}): {event}")
      notes.append(f"{surface}: {len(names)} tools")
  except Exception as exc:  # pylint: disable=broad-exception-caught
    problems.append(f"context: {type(exc).__name__}: {exc}")
  finally:
    shutil.rmtree(scratch, ignore_errors=True)

  missing = []
  for name in OPTIONAL_LIBS:
    try:
      if importlib.util.find_spec(name) is None:
        missing.append(name)
    except Exception:  # pylint: disable=broad-exception-caught
      missing.append(name)
  if missing:
    (problems if strict else notes).append("optional libraries not installed: " + ", ".join(missing))

  print(f"selfcheck: {len(modules)} harness modules; " + "; ".join(notes))
  for problem in problems:
    print(f"selfcheck FAILED: {problem}")
  if not problems:
    print("selfcheck: ok")
  return 1 if problems else 0


def _prompt_errors(state) -> list:
  """`prompt_error` events the prompt layer logged while composing (a missing file)."""
  import json  # pylint: disable=import-outside-toplevel
  found = []
  try:
    with open(state.dir / "events.jsonl", encoding="utf-8") as events:
      for line in events:
        row = json.loads(line)
        if row.get("kind") == "prompt_error":
          found.append(f"{row.get('what')}: {row.get('error')}")
  except (OSError, ValueError):
    pass
  return found


def main(argv: list) -> int:
  if "--selfcheck" in argv:
    return selfcheck(strict="--strict" in argv)
  import taskbridge  # pylint: disable=import-outside-toplevel
  from harness.orchestrator import solve  # pylint: disable=import-outside-toplevel
  taskbridge.run(solve)
  return 0


if __name__ == "__main__":
  sys.exit(main(sys.argv[1:]))
