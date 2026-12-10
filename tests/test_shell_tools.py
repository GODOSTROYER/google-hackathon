# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""Tests of the plain tools (bash / read_file / write_file) and the registry."""

from __future__ import annotations

import asyncio
import importlib
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fakes  # noqa: E402  pylint: disable=wrong-import-position

from harness import tooling  # noqa: E402
from harness import tools  # noqa: E402
from harness.tools import shell  # noqa: E402


def make(tmp_path, **knobs):
  ctx = fakes.make_ctx(tmp_path, **knobs)
  assert ctx.io is not None
  ctx.tools = tooling.ToolRegistry()
  ctx.tools.extend(shell.specs(ctx))
  return ctx


def run(ctx, name, **args):
  return asyncio.run(ctx.tools.get(name).handler(ctx, args))


def text(result):
  return result.text if isinstance(result, tooling.ToolResult) else result


# ---------------------------------------------------------------- bash
def test_bash_reports_exit_code_and_output(tmp_path):
  ctx = make(tmp_path)
  out = run(ctx, "bash", command="echo hi; exit 3")
  assert text(out).startswith("exit code 3\nhi")
  assert out.ok


def test_bash_starts_in_the_workdir_and_is_read_access(tmp_path):
  ctx = make(tmp_path)
  out = run(ctx, "bash", command="pwd")
  assert os.path.realpath(text(out).split("\n")[1]) == os.path.realpath(ctx.workdir)
  assert ctx.tools.get("bash").access == tooling.READ
  assert ctx.tools.get("write_file").access == tooling.WRITE
  assert [s.name for s in ctx.tools.for_role("verifier")] == ["bash", "read_file"]


def test_bash_sanitises_model_timeouts(tmp_path):
  ctx = make(tmp_path)
  for bad in ("60", True, -5, 0, None, "soon", 99999, float("nan")):
    out = run(ctx, "bash", command="echo ok", timeout_sec=bad)
    assert text(out).startswith("exit code 0\nok"), bad
  timeouts = [c for c in ctx.session.calls if c[0] == "exec"]
  assert len(timeouts) == 8


def test_bash_timeout_note(tmp_path):
  ctx = make(tmp_path)
  out = run(ctx, "bash", command="sleep 5", timeout_sec=1)
  assert "exit code 124" in text(out)
  assert "stopped at the 1 s limit" in text(out) and "nohup" in text(out)


def test_bash_truncation_note_points_to_a_file_under_the_task_workdir(tmp_path):
  ctx = make(tmp_path)
  ctx.state.task_workdir = str(tmp_path / "task_tmp" / "ple")
  out = run(ctx, "bash", command="head -c 300000 /dev/zero | tr '\\0' 'x'")
  body = text(out)
  assert "the output was cut to 100000 bytes" in body
  assert ctx.state.task_workdir in body and "read_file" in body


def test_bash_rejects_bad_arguments_without_raising(tmp_path):
  ctx = make(tmp_path)
  for args in ({}, {"command": ""}, {"command": 7}, {"command": "   "}):
    out = asyncio.run(ctx.tools.get("bash").handler(ctx, args))
    assert text(out).startswith("error:") and not out.ok


def test_bash_reports_an_evaluator_refusal_as_an_error(tmp_path):
  ctx = make(tmp_path)
  ctx.session.fail_next["exec"] = 1
  out = run(ctx, "bash", command="echo hi")
  assert text(out).startswith("error:") and not out.ok


def test_bash_marks_background_jobs(tmp_path):
  ctx = make(tmp_path)
  out = run(ctx, "bash", command="nohup sleep 30 > /dev/null 2>&1 &\necho started $!")
  assert "started" in text(out)
  pid = int(text(out).split("started")[1].split()[0])
  assert ctx.state.meta["background_jobs"] == 1
  sent = [c[1] for c in ctx.session.calls if c[0] == "exec"][-1]
  assert sent.startswith("export PLE_HARNESS_JOB=")
  # plain commands are sent exactly as written
  run(ctx, "bash", command="true && echo a 2>&1")
  assert [c[1] for c in ctx.session.calls if c[0] == "exec"][-1] == "true && echo a 2>&1"
  assert ctx.state.meta["background_jobs"] == 1
  try:
    os.kill(pid, 15)  # only the job this test started
  except ProcessLookupError:
    pass


def test_bash_saves_long_output_when_python_run_can_slice_it(tmp_path):
  ctx = make(tmp_path)

  async def noop(ctx, args):
    del ctx, args
    return ""

  ctx.tools.add(tooling.ToolSpec("python_run", "x", tooling.params([]), noop, tooling.COMPUTE))
  out = run(ctx, "bash", command="seq 1 5000")
  assert out.full_path and Path(out.full_path).read_text().startswith("exit code 0\n1\n2\n")
  short = run(ctx, "bash", command="echo hi")
  assert short.full_path is None


# ---------------------------------------------------------------- read_file
def test_read_file_returns_a_short_file_whole(tmp_path):
  ctx = make(tmp_path)
  (Path(ctx.workdir) / "a.txt").write_text("alpha\nbeta\n")
  assert text(run(ctx, "read_file", path="a.txt")) == "alpha\nbeta\n"
  assert text(run(ctx, "read_file", path=str(Path(ctx.workdir) / "a.txt"))) == "alpha\nbeta\n"


def test_read_file_slices_with_line_numbers(tmp_path):
  ctx = make(tmp_path)
  (Path(ctx.workdir) / "n.txt").write_text("".join(f"line {i}\n" for i in range(1, 51)))
  out = text(run(ctx, "read_file", path="n.txt", start_line=10, max_lines=3))
  head, *rows = out.split("\n")
  assert "lines 10-12 of 50" in head and "start_line=13" in head
  assert rows == ["    10\tline 10", "    11\tline 11", "    12\tline 12"]
  past = run(ctx, "read_file", path="n.txt", start_line=99)
  assert text(past).startswith("error:") and "50 lines" in text(past)


def test_read_file_shows_the_head_of_a_long_file_with_a_pointer(tmp_path):
  ctx = make(tmp_path)
  (Path(ctx.workdir) / "long.txt").write_text("".join(f"row {i} {'x' * 80}\n" for i in range(1, 2001)))
  out = text(run(ctx, "read_file", path="long.txt"))
  assert "lines 1-400 of 2000" in out.split("\n")[0]
  assert out.split("\n")[1].startswith("     1\trow 1 ")


def test_read_file_refuses_binary_and_points_to_read_any(tmp_path):
  ctx = make(tmp_path)
  (Path(ctx.workdir) / "doc.pdf").write_bytes(b"%PDF-1.7\n" + bytes(range(256)) * 4)
  (Path(ctx.workdir) / "blob.bin").write_bytes(b"abc\x00\x01\x02" * 100)
  out = run(ctx, "read_file", path="doc.pdf")
  assert text(out).startswith("error:") and "PDF" in text(out) and "shell tools" in text(out)

  async def noop(ctx, args):
    del ctx, args
    return ""

  ctx.tools.add(tooling.ToolSpec("read_any", "x", tooling.params([]), noop))
  out = run(ctx, "read_file", path="blob.bin")
  assert text(out).startswith("error:") and "read_any" in text(out)


def test_read_file_errors_are_text(tmp_path):
  ctx = make(tmp_path)
  missing = run(ctx, "read_file", path="nope.txt")
  assert text(missing).startswith("error:") and "does not exist" in text(missing)
  folder = run(ctx, "read_file", path=".")
  assert text(folder).startswith("error:") and "directory" in text(folder)
  assert text(run(ctx, "read_file")).startswith("error:")
  (Path(ctx.workdir) / "empty.txt").write_text("")
  assert text(run(ctx, "read_file", path="empty.txt")) == "(the file is empty)"


def test_read_file_slices_a_large_file_in_the_container(tmp_path, monkeypatch):
  ctx = make(tmp_path)
  monkeypatch.setattr(shell, "LOCAL_READ_MAX", 1000)
  (Path(ctx.workdir) / "big.log").write_text("".join(f"entry {i}\n" for i in range(1, 1001)))
  out = text(run(ctx, "read_file", path="big.log", start_line=500, max_lines=2))
  assert out.split("\n")[1:] == ["   500\tentry 500", "   501\tentry 501"]
  assert not [c for c in ctx.session.calls if c[0] == "read_file"]  # never fetched
  (Path(ctx.workdir) / "big.bin").write_bytes(b"\x00" * 5000)
  assert "not a text file" in text(run(ctx, "read_file", path="big.bin"))


# ---------------------------------------------------------------- write_file
def test_write_file_writes_exact_text_and_reports_bytes(tmp_path):
  ctx = make(tmp_path)
  out = text(run(ctx, "write_file", path="out/hello.txt", content="HELLO\n"))
  target = Path(ctx.workdir) / "out" / "hello.txt"
  assert target.read_bytes() == b"HELLO\n"
  assert out == f"wrote 6 bytes to {target}"
  out = text(run(ctx, "write_file", path="out/u.txt", content="5 Ω ≤ 10 Ω"))
  assert (Path(ctx.workdir) / "out" / "u.txt").read_text(encoding="utf-8") == "5 Ω ≤ 10 Ω"
  assert out.startswith("wrote 14 bytes")


def test_write_file_updates_deliverable_status_for_a_contracted_path(tmp_path):
  ctx = make(tmp_path)
  target = str(Path(ctx.workdir) / "out" / "memo.md")
  ctx.state.contract["deliverables"] = [{"id": "D1", "path": target, "kind": "file", "format": "md"}]
  ctx.state.deliverable_status[target] = {"exists": False, "parsed_ok": False}
  run(ctx, "write_file", path="out/memo.md", content="# Memo\n")
  entry = ctx.state.deliverable_status[target]
  assert entry["exists"] is True and entry["size"] == 7 and len(entry["sha256"]) == 64
  assert "parsed_ok" not in entry
  # a file with the deliverable's name somewhere else gets a warning
  out = text(run(ctx, "write_file", path="memo.md", content="x"))
  assert "the contract names this deliverable as" in out and target in out
  other = text(run(ctx, "write_file", path="notes.txt", content="x"))
  assert "contract" not in other


def test_write_file_argument_and_io_errors_are_text(tmp_path):
  ctx = make(tmp_path)
  assert text(run(ctx, "write_file", path="a.txt")).startswith("error:")
  assert text(run(ctx, "write_file", path="", content="x")).startswith("error:")
  assert text(run(ctx, "write_file", path="a.txt", content=["x"])).startswith("error:")
  ctx.session.fail_next["write_file"] = 2  # the bridge retries once
  out = run(ctx, "write_file", path="a.txt", content="x")
  assert text(out).startswith("error:") and not out.ok


def test_handlers_let_cancellation_through(tmp_path):
  import taskbridge  # pylint: disable=import-outside-toplevel
  ctx = make(tmp_path)
  ctx.session.cancelled.set()
  for name, args in (("bash", {"command": "echo"}), ("read_file", {"path": "a"}),
                     ("write_file", {"path": "a", "content": "b"})):
    try:
      run(ctx, name, **args)
    except taskbridge.Cancelled:
      continue
    raise AssertionError(f"{name} swallowed the cancellation")


def test_binary_kind():
  assert shell.binary_kind(b"plain text\nwith lines\n") is None
  assert shell.binary_kind("naïve café Ω".encode()) is None
  assert shell.binary_kind(b"") is None
  assert shell.binary_kind(b"PK\x03\x04rest").startswith("zip")
  assert shell.binary_kind(b"\xd0\xcf\x11\xe0") == "OLE document"
  assert shell.binary_kind(b"ab\x00cd") == "binary"
  assert shell.binary_kind("﻿hi".encode("utf-16")) is None


# ---------------------------------------------------------------- registry
def test_bash_surface_has_only_the_shell_tools(tmp_path):
  ctx = fakes.make_ctx(tmp_path, tool_surface="bash")
  registry = tools.build_registry(ctx)
  assert registry.names() == ["bash", "read_file", "write_file"]
  assert not ctx.state.failures


def test_full_surface_builds_and_skips_a_module_that_fails_to_import(tmp_path, monkeypatch):
  ctx = fakes.make_ctx(tmp_path)
  real = importlib.import_module

  def broken(name, *args, **kwargs):
    if name == "harness.tools.writers":
      raise ImportError("simulated: no module named writers")
    return real(name, *args, **kwargs)

  monkeypatch.setattr(tools.importlib, "import_module", broken)
  registry = tools.build_registry(ctx)
  names = registry.names()
  assert {"bash", "read_file", "write_file"} <= set(names)
  assert "write_deliverable" not in names
  rows = [f for f in ctx.state.failures if f["category"] == "missing_tool"]
  assert any(f["tool"] == "writers" for f in rows)


def test_registry_skips_a_module_whose_specs_raise(tmp_path, monkeypatch):
  ctx = fakes.make_ctx(tmp_path)
  ledger = importlib.import_module("harness.tools.ledger")

  def boom(ctx):
    raise RuntimeError("specs exploded")

  monkeypatch.setattr(ledger, "specs", boom)
  registry = tools.build_registry(ctx)
  assert "bash" in registry.names() and "submit_contract" not in registry.names()
  assert any(f["tool"] == "ledger" and f["category"] == "missing_tool" for f in ctx.state.failures)


def test_mcp_tools_only_when_the_task_has_servers(tmp_path):
  plain = fakes.make_ctx(tmp_path / "a")
  assert "mcp" not in tools.surface(plain)
  with_mcp = fakes.make_ctx(tmp_path / "b", mcp_servers=[{"name": "apps", "url": "http://127.0.0.1:9/mcp/"}])
  assert tools.surface(with_mcp)[-1] == "mcp"
  assert tools.surface(fakes.make_ctx(tmp_path / "c", tool_surface="bash",
                                      mcp_servers=[{"name": "apps", "url": "http://127.0.0.1:9/mcp/"}])) == ("shell",)


def test_services_start_and_stop_twice_without_raising(tmp_path):
  ctx = fakes.make_ctx(tmp_path, mcp_servers=[{"name": "apps", "url": "http://127.0.0.1:9/mcp/"}])

  async def go():
    await tools.start_services(ctx)
    await tools.start_services(ctx)
    router = ctx.mcp
    assert router is not None
    await tools.stop_services(ctx)
    await tools.stop_services(ctx)
    return router

  asyncio.run(go())


# ---------------------------------------------------------------- stale "missing" statuses
def test_bash_is_exclusive_and_forgets_cached_missing_statuses(tmp_path):
  ctx = make(tmp_path)
  assert ctx.tools.get("bash").exclusive is True and ctx.tools.get("read_file").exclusive is False
  ctx.state.deliverable_status = {"/x/gone.md": {"exists": False, "size": 0},
                                  "/x/here.md": {"exists": True, "size": 5}}
  run(ctx, "bash", command="true")
  assert ctx.state.deliverable_status == {"/x/here.md": {"exists": True, "size": 5}}


def test_compute_tools_forget_cached_missing_statuses_even_when_they_fail(tmp_path):
  ctx = fakes.make_ctx(tmp_path)

  async def compute(ctx, args):
    if args.get("fail"):
      raise RuntimeError("boom")
    return "ran"

  spec = tooling.ToolSpec(name="python_run", description="x", parameters=tooling.params(),
                          handler=compute, access=tooling.COMPUTE)
  wrapped = tools._forgetting(spec)  # pylint: disable=protected-access
  assert wrapped.access == tooling.COMPUTE and wrapped.name == "python_run"
  ctx.state.deliverable_status = {"/x/gone.md": {"exists": False}}
  assert asyncio.run(wrapped.handler(ctx, {})) == "ran"
  assert ctx.state.deliverable_status == {}
  ctx.state.deliverable_status = {"/x/gone.md": {"exists": False}}
  try:
    asyncio.run(wrapped.handler(ctx, {"fail": True}))
  except RuntimeError:
    pass
  assert ctx.state.deliverable_status == {}
  registry = tools.build_registry(ctx)
  if registry.get("python_run") is not None:
    ctx.state.deliverable_status = {"/x/gone.md": {"exists": False}}
    tools.forget_absent(ctx)
    assert ctx.state.deliverable_status == {}


def test_the_verifier_may_not_call_application_tools():
  assert tooling.MCP_CALL not in tooling.ROLE_ACCESS["verifier"]
  assert tooling.MCP_READ in tooling.ROLE_ACCESS["verifier"]
  assert tooling.MCP_CALL in tooling.ROLE_ACCESS["worker"]
