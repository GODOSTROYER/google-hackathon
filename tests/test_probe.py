# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""Tests for harness/phases/probe.py: phase 0 never raises and never calls a model."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import taskbridge  # noqa: E402  pylint: disable=wrong-import-position
import test_inventory as ti  # noqa: E402  pylint: disable=wrong-import-position

from harness.phases import probe  # noqa: E402  pylint: disable=wrong-import-position
from harness.tools import inventory as inv_mod  # noqa: E402  pylint: disable=wrong-import-position


# FakeSession leaves a bash child behind when a request is cancelled mid-flight; its transport is
# collected after the loop closed, which pytest reports as an unraisable warning.
pytestmark = pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning")


def run(coro):
  return asyncio.run(coro)


def read_lines(path):
  try:
    with open(path, encoding="utf-8") as f:
      return [json.loads(line) for line in f if line.strip()]
  except OSError:
    return []


class Router:
  """Duck-types McpRouter: `async start()`, `summary()`, `tools`."""

  def __init__(self, mode="ok"):
    self.mode, self.tools, self.started = mode, [], False

  async def start(self):
    if self.mode == "raise":
      raise RuntimeError("server down")
    if self.mode == "hang":
      await asyncio.sleep(3600)
    await asyncio.sleep(0.05)
    self.started = True
    self.tools = [{"name": "mail_send"}, {"name": "mail_list"}]

  def summary(self):
    if not self.started:
      return "App tools (MCP): none available yet."
    return "App tools (MCP): 2 tools on apps. mail_send(to, body), mail_list()."


def test_probe_happy_path(tmp_path):
  ctx = ti.make_ctx(tmp_path, instruction=ti.PACKAGE_BRIEF)
  root = ti.build(ctx, ti.build_package)
  ctx.model = None  # the probe must not need a model
  result = run(probe.run(ctx))
  assert result["ok"] and not result["minimal"]
  assert result["n_files"] == 21 and result["n_roots"] >= 1 and result["templates"] == 3
  assert result["mcp_tools"] == 0 and result["mcp_ok"] is None and result["seconds"] < 60
  md = ctx.state.inventory_md
  assert md and len(md) <= 9000 and "## Templates and starting deliverables" in md
  assert f"- {root}/templates/constraint_register_template.xlsx" in md
  # the harness folder exists, is outside the workdir, and holds a copy of the report
  twd = ctx.state.task_workdir
  assert twd and not (twd + "/").startswith(str(root) + "/")
  assert result["report_path"] == os.path.join(twd, "inventory.md")
  assert Path(result["report_path"]).read_text(encoding="utf-8") == md
  assert not (root / "inventory.md").exists() and sorted(os.listdir(root / "output")) == [".keep"]
  # state: capabilities, inventory, infra list, saved to disk
  assert ctx.state.capabilities.get("ok") and ctx.state.meta["inventory"]["n_files"] == 21
  assert ctx.state.meta["infra_dirs"] == [] and ctx.state.meta["infra_guard_dirs"] == []
  saved = json.loads((ctx.state.dir / "state.json").read_text(encoding="utf-8"))
  assert saved["task_workdir"] == twd and saved["meta"]["inventory"]["n_files"] == 21
  # logs: one JSON frame, counts only, no file names anywhere in logs or events
  frames = [json.loads(x) for x in ctx.session.logs if isinstance(x, str) and x.startswith("{")]
  (frame,) = [f for f in frames if f.get("k") == "probe"]
  assert frame["n_files"] == 21 and frame["roots"] == result["n_roots"] and frame["mcp_tools"] == 0
  assert "python" in frame and "min_left" in frame
  events = (ctx.state.dir / "events.jsonl").read_text(encoding="utf-8")
  assert '"kind": "probe"' in events and '"kind": "inventory"' in events
  for secret in ("S-101", "constraint_register", "RFI-007", "feeder"):
    assert secret not in events and all(secret not in str(x) for x in ctx.session.logs)
  assert ctx.state.failures == []
  # nothing but exec / read / write requests were made, and never more than the gate allows
  assert {k for k, _ in ctx.session.calls} <= {"exec", "read_file", "write_file"}
  assert ctx.session.max_inflight <= ctx.cfg.max_inflight


def test_probe_never_raises_when_the_container_is_dead(tmp_path):
  ctx = ti.make_ctx(tmp_path, instruction=ti.PACKAGE_BRIEF)
  ti.build(ctx, ti.build_package)
  ctx.session.fail_next = {"exec": 10_000, "read_file": 10_000, "write_file": 10_000}
  result = run(probe.run(ctx))
  assert result["minimal"] and not result["ok"] and result["n_files"] == 0 and result["report_path"] == ""
  assert "minimal" in ctx.state.inventory_md and ctx.workdir in ctx.state.inventory_md
  assert ctx.state.task_workdir  # falls back to the configured folder
  assert ctx.state.failures and {f["stage"] for f in ctx.state.failures} == {"inventory"}
  from harness import state as state_mod  # pylint: disable=import-outside-toplevel
  assert all(f["category"] in state_mod.FAILURE_CATEGORIES for f in ctx.state.failures)
  assert all("S-101" not in f["note"] and str(tmp_path) not in f["note"] for f in ctx.state.failures)
  assert ctx.state.meta["inventory"]["minimal"] is True


def test_probe_recovers_once_the_container_answers_again(tmp_path):
  ctx = ti.make_ctx(tmp_path, instruction=ti.PACKAGE_BRIEF)
  ti.build(ctx, ti.build_package)
  ctx.session.fail_next = {"exec": 10_000}
  assert run(probe.run(ctx))["minimal"]
  ctx.session.fail_next = {}
  tool = inv_mod.specs(ctx)[0]
  res = run(tool.handler(ctx, {}))  # a minimal inventory is rebuilt on the next call
  assert "## Tree" in res.text and ctx.state.meta["inventory"]["n_files"] == 21
  assert ctx.state.inventory_md == res.text


def test_probe_falls_back_to_ls_when_only_the_listing_fails(tmp_path):
  ctx = ti.make_ctx(tmp_path, instruction=ti.PACKAGE_BRIEF)
  ti.build(ctx, ti.build_package)
  run(ctx.io.ensure_task_workdir())

  async def no_find(root, max_depth=6, limit=5000, prune=()):
    raise RuntimeError("listing broke")

  ctx.io.find = no_find
  result = run(probe.run(ctx))
  assert result["minimal"]
  md = ctx.state.inventory_md
  assert "## ls -la of the workdir" in md and "task.md" in md and "templates" in md
  assert "## Task container" in md  # what was learned before the failure is kept
  assert Path(result["report_path"]).read_text(encoding="utf-8") == md


def test_probe_survives_an_io_that_raises_everywhere(tmp_path):
  ctx = ti.make_ctx(tmp_path)

  class Broken:
    async def sh(self, command, timeout=None):
      raise RuntimeError("boom")

    async def find(self, *a, **k):
      raise RuntimeError("boom")

    async def stat(self, path):
      raise RuntimeError("boom")

    async def read_text(self, *a, **k):
      raise RuntimeError("boom")

    async def write_bytes(self, *a, **k):
      raise RuntimeError("boom")

    async def ensure_task_workdir(self):
      raise RuntimeError("boom")

  ctx.io = Broken()
  result = run(probe.run(ctx))
  assert result["minimal"] and ctx.state.inventory_md and ctx.state.task_workdir == ctx.cfg.task_workdir
  assert len(ctx.state.failures) >= 3


def test_probe_time_box_cuts_a_stuck_inventory(tmp_path, monkeypatch):
  ctx = ti.make_ctx(tmp_path, instruction=ti.PACKAGE_BRIEF)
  ti.build(ctx, ti.build_package)

  async def stuck(ctx, **kw):
    await asyncio.sleep(3600)

  monkeypatch.setattr(inv_mod, "build_inventory", stuck)
  monkeypatch.setattr(probe, "time_box", lambda ctx, until=None: 1.0)
  result = run(probe.run(ctx))
  assert result["minimal"] and result["seconds"] < 10
  assert "task.md" in ctx.state.inventory_md
  assert any(f["category"] == "time_exhausted" for f in ctx.state.failures)


def test_probe_with_mcp(tmp_path, monkeypatch):
  ctx = ti.make_ctx(tmp_path, instruction=ti.PACKAGE_BRIEF)
  ti.build(ctx, ti.build_package)
  ctx.mcp = Router()
  result = run(probe.run(ctx))
  assert result["mcp_ok"] is True and result["mcp_tools"] == 2
  assert "mail_send(to, body)" in ctx.state.inventory_md

  # a failing discovery is logged, not fatal
  ctx2 = ti.make_ctx(tmp_path / "b", instruction=ti.PACKAGE_BRIEF)
  ti.build(ctx2, ti.build_package)
  ctx2.mcp = Router("raise")
  result = run(probe.run(ctx2))
  assert result["ok"] and result["mcp_ok"] is False and result["n_files"] == 21
  assert [f["tool"] for f in ctx2.state.failures] == ["mcp"]
  assert "none available yet" in ctx2.state.inventory_md

  # a hanging discovery is cut by its own timeout
  monkeypatch.setattr(probe, "MCP_MIN_SEC", 0.3)
  monkeypatch.setattr(probe, "time_box", lambda ctx, until=None: 0.4 / 0.6 if ctx.mcp.mode == "hang" else 60.0)
  ctx3 = ti.make_ctx(tmp_path / "c", instruction=ti.PACKAGE_BRIEF)
  ti.build(ctx3, ti.build_package)
  ctx3.mcp = Router("hang")
  result = run(probe.run(ctx3))
  assert result["mcp_ok"] is False and result["seconds"] < 20
  assert any(f["tool"] == "mcp" and f["category"] == "time_exhausted" for f in ctx3.state.failures)


def test_probe_cancel_propagates(tmp_path):
  ctx = ti.make_ctx(tmp_path, instruction=ti.PACKAGE_BRIEF)
  ti.build(ctx, ti.build_package)
  ctx.session.cancelled.set()
  with pytest.raises(taskbridge.Cancelled):
    run(probe.run(ctx))

  # also when the cancel arrives in the middle, with MCP discovery still running
  ctx2 = ti.make_ctx(tmp_path / "b", instruction=ti.PACKAGE_BRIEF)
  ti.build(ctx2, ti.build_package)
  ctx2.mcp = Router("hang")

  async def scenario():
    task = asyncio.ensure_future(probe.run(ctx2))
    await asyncio.sleep(0.05)
    ctx2.session.cancelled.set()
    with pytest.raises(taskbridge.Cancelled):
      await task
    await asyncio.sleep(0)
    assert not [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]

  run(scenario())


def test_time_box(tmp_path):
  six_hours = ti.make_ctx(tmp_path / "a", timeout_sec=21600.0)
  assert probe.time_box(six_hours) == 300.0  # 5% of six hours is 18 minutes: capped at five
  untimed = ti.make_ctx(tmp_path / "b", timeout_sec=None)
  assert probe.time_box(untimed) == 300.0
  half_hour = ti.make_ctx(tmp_path / "c", timeout_sec=1800.0)
  assert 85.0 <= probe.time_box(half_hour) <= 90.0  # its 5% share
  left = half_hour.clock.left()
  assert 38.0 <= probe.time_box(half_hour, left - 40.0) <= 40.0  # the caller's threshold wins
  assert probe.time_box(half_hour, left + 500.0) == 10.0  # never below the floor
  smoke = ti.make_ctx(tmp_path / "d", timeout_sec=60.0)
  assert 3.0 <= probe.time_box(smoke) <= 10.0

  class NoClock:
    clock = None

  assert probe.time_box(NoClock()) == 120.0


def test_probe_on_an_empty_workdir(tmp_path):
  ctx = ti.make_ctx(tmp_path, instruction="Write /nonexistent_root_zz/out/result.json.")
  result = run(probe.run(ctx))
  assert result["ok"] and result["n_files"] == 0
  md = ctx.state.inventory_md
  assert "(no files listed)" in md and "output folders: none found by name" in md
  assert "Where deliverables go" not in md  # the brief does name an absolute path


def test_probe_fills_the_read_guard_with_evaluation_folders_only(tmp_path):
  ctx = ti.make_ctx(tmp_path, instruction="Review the pump estimate.")
  root = ti.build(ctx, ti.build_world_app)
  result = run(probe.run(ctx))
  assert result["ok"]
  guard = ctx.state.meta["infra_guard_dirs"]
  assert set(guard) == {str(root / d) for d in ("tools/runner", "tools/helpers", "tests", "grading")}
  assert not any((str(root / "tools/files") + "/").startswith(d + "/") for d in guard)
  assert not any(d.endswith((".apps_data", "mcp_servers")) for d in guard)
  assert "Review_Memo_TEMPLATE_v2.docx" in ctx.state.inventory_md
