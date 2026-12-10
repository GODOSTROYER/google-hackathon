# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""Tests for harness/tools/pyrun.py and harness/runtime/task_io.py.

No network, no Docker: `FakeSession` plays the task container in a temp dir and
real Python subprocesses are spawned. When `harness/bridge.py` is not there yet,
`_MiniIO` below stands in for `TaskIO` (same methods, same shapes).
"""

from __future__ import annotations

import asyncio
import hashlib
import http.client
import json
import os
import shlex
import sys
import time
import types
import urllib.parse
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fakes  # noqa: E402  pylint: disable=wrong-import-position
import taskbridge  # noqa: E402  pylint: disable=wrong-import-position

from harness import runtime, tooling  # noqa: E402  pylint: disable=wrong-import-position
from harness.tools import pyrun  # noqa: E402  pylint: disable=wrong-import-position


class _MiniIO:
  """Minimal TaskIO stand-in over a FakeSession (used only while bridge.py is missing)."""

  def __init__(self, session, cfg, state):
    self.session, self.cfg, self.state = session, cfg, state
    self._sem = asyncio.Semaphore(cfg.max_inflight)

  async def sh(self, command, timeout=None):
    async with self._sem:
      r = await self.session.exec(command, timeout or self.cfg.exec_timeout_sec)
    return types.SimpleNamespace(exit_code=r["exit_code"], output=r["output"],
                                 truncated=r["truncated"], timed_out=r["timed_out"])

  async def read_bytes(self, path, max_bytes=None):
    async with self._sem:
      try:
        return await self.session.read_file(path)
      except taskbridge.TaskError as exc:
        raise RuntimeError(str(exc)) from None

  async def write_bytes(self, path, data, verify=True):
    async with self._sem:
      size = await self.session.write_file(path, data)
    return {"size": size, "sha256": hashlib.sha256(data).hexdigest()}

  async def stat(self, path):
    r = await self.sh(f"stat -c '%s %Y %F' -- {shlex.quote(path)}")
    if r.exit_code != 0:
      return None
    size, mtime, kind = r.output.strip().split(" ", 2)
    return {"size": int(size), "mtime": float(mtime), "is_file": kind.startswith("regular"),
            "is_dir": kind == "directory", "is_link": kind == "symbolic link"}

  async def find(self, root, max_depth=6, limit=5000):
    r = await self.sh(f"find {shlex.quote(root)} -maxdepth {int(max_depth)} -printf '%y\\t%s\\t%T@\\t%p\\n'")
    rows = []
    for line in r.output.splitlines():
      parts = line.split("\t", 3)
      if len(parts) == 4:
        rows.append({"type": parts[0], "size": int(parts[1]), "mtime": float(parts[2]), "path": parts[3]})
    return rows[:limit]

  async def local_copy(self, path, refresh=False):
    data = await self.read_bytes(path)
    dest = Path(self.state.mirror) / path.lstrip("/")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    return dest


def _ctx(tmp_path, **knobs):
  """A Ctx on a FakeSession. PYRUN_TEST_IO=mini forces the stand-in over the real TaskIO."""
  ctx = fakes.make_ctx(tmp_path, **knobs)
  if ctx.io is None or os.environ.get("PYRUN_TEST_IO") == "mini":
    ctx.io = _MiniIO(ctx.session, ctx.cfg, ctx.state)
  return ctx


async def _run(ctx, code, **args):
  spec = pyrun.specs(ctx)[0]
  result = await spec.handler(ctx, {"code": code, **args})
  assert isinstance(result, tooling.ToolResult)
  return result


def _alive(pid) -> bool:
  try:
    with open(f"/proc/{pid}/stat", encoding="ascii", errors="replace") as f:
      return f.read().rsplit(")", 1)[1].split()[0] != "Z"
  except OSError:
    return False


async def _wait_dead(pids, seconds=5.0) -> bool:
  end = time.monotonic() + seconds
  while time.monotonic() < end:
    if not any(_alive(p) for p in pids):
      return True
    await asyncio.sleep(0.05)
  return not any(_alive(p) for p in pids)


async def _wait_file(path: Path, seconds=10.0) -> str:
  end = time.monotonic() + seconds
  while time.monotonic() < end:
    if path.exists() and path.read_text().strip().count("\n") + 1 >= 1 and path.read_text().strip():
      return path.read_text()
    await asyncio.sleep(0.05)
  raise AssertionError(f"{path} never appeared")


# A script that records its own pid and a child's pid, then sleeps for a long time.
SLEEPER = """
import os, subprocess, time
child = subprocess.Popen(["sleep", "300"])
with open("pids.txt", "w") as f:
    f.write(f"{os.getpid()} {child.pid}")
print("started", flush=True)
time.sleep(300)
"""


# ------------------------------------------------------------------ the spec


def test_spec_shape(tmp_path):
  ctx = _ctx(tmp_path)
  specs = pyrun.specs(ctx)
  assert [s.name for s in specs] == ["python_run"]
  spec = specs[0]
  assert spec.access == tooling.COMPUTE
  props = spec.parameters["properties"]
  assert set(props) == {"code", "timeout_sec", "name"}
  assert spec.parameters["required"] == ["code"]
  assert props["timeout_sec"]["type"] == "integer"
  assert str(ctx.cfg.python_max_timeout_sec) in props["timeout_sec"]["description"]
  words = len(spec.description.split())
  assert 80 <= words <= 140, words
  for needle in ("NOT run in the task container", "import task_io as T", "T.local", "T.publish",
                 "numpy", "ifcopenshell", "persist", "units", "clipped"):
    assert needle in spec.description
  assert spec.schema()["function"]["name"] == "python_run"


def test_reference_docstring_is_short():
  ref = runtime.task_io_reference()
  assert ref.startswith("task_io:")
  assert len(ref.splitlines()) <= 40
  for name in ("T.local", "T.publish", "T.sh", "T.find", "T.ls", "T.stat", "T.exists", "T.out",
               "T.write_text", "T.write_bytes", "T.publish_dir", "T.read_text", "T.read_bytes", "Example:"):
    assert name in ref


def test_reference_example_runs_as_written(tmp_path):
  """The example in the helper's docstring is what the model will copy: it must work."""
  import textwrap  # pylint: disable=import-outside-toplevel
  import openpyxl  # pylint: disable=import-outside-toplevel
  example = textwrap.dedent(runtime.task_io_reference().split("Example:\n", 1)[1])

  async def main():
    ctx = _ctx(tmp_path)
    wb = openpyxl.Workbook()
    wb.active.append(["Load", "kW"])
    wb.active.append(["pump", 7.5])
    wb.active.append(["fan", 2.5])
    wb.save(Path(ctx.workdir) / "loads.xlsx")
    res = await _run(ctx, example, name="doc_example")
    await pyrun.stop(ctx)
    return ctx, res

  ctx, res = asyncio.run(main())
  assert res.ok, res.text
  assert "connected load = 10.0 kW (2 rows of" in res.text
  made = openpyxl.load_workbook(Path(ctx.workdir) / "output" / "load_summary.xlsx")["Summary"]
  assert [c.value for c in made[2]] == ["Connected load", 10.0, "kW"]


# ---------------------------------------------------------------- round trip


def test_round_trip_numpy_openpyxl(tmp_path):
  async def main():
    ctx = _ctx(tmp_path)
    task = Path(ctx.workdir)
    (task / "inputs").mkdir()
    (task / "inputs" / "loads.csv").write_text("name,kw\npump,7.5\nfan,2.5\nheater,12.0\n")
    remote = str(task / "output" / "summary.xlsx")
    await pyrun.start(ctx)
    try:
      code = f"""
import csv
import numpy as np
import openpyxl
import task_io as T

src = T.find(T.TASKDIR, "*.csv")[0]
rows = list(csv.DictReader(open(T.local(src))))
kw = np.array([float(r["kw"]) for r in rows])
print(f"connected load = {{kw.sum():.1f}} kW from {{len(rows)}} rows")
wb = openpyxl.Workbook()
ws = wb.active
ws.title = "Summary"
ws.append(["Quantity", "Value", "Unit"])
ws.append(["Connected load", float(kw.sum()), "kW"])
ws.append(["Largest load", float(kw.max()), "kW"])
wb.save(T.out("summary.xlsx"))
receipt = T.publish(T.out("summary.xlsx"), {remote!r})
assert set(receipt) == {{"path", "size", "sha256"}}, receipt
"""
      res = await _run(ctx, code, name="Load Summary!")
    finally:
      await pyrun.stop(ctx)
    return ctx, res, remote

  ctx, res, remote = asyncio.run(main())
  assert res.ok, res.text
  lines = res.text.splitlines()
  assert lines[0].startswith("exit code 0 (") and "scripts/001_load_summary.py" in lines[0]
  assert "connected load = 22.0 kW from 3 rows" in res.text
  assert f"published {remote} (" in res.text  # the helper's own receipt line
  assert any(l.startswith("out/: summary.xlsx (") for l in lines)
  assert any(l.startswith(f"published: {remote} (") for l in lines)
  assert "sandbox only" not in res.text

  import openpyxl  # pylint: disable=import-outside-toplevel
  ws = openpyxl.load_workbook(remote)["Summary"]
  assert [c.value for c in ws[2]] == ["Connected load", 22.0, "kW"]
  assert [c.value for c in ws[3]] == ["Largest load", 12.0, "kW"]
  # same bytes on both sides
  local = Path(ctx.state.work) / "out" / "summary.xlsx"
  assert local.read_bytes() == Path(remote).read_bytes()
  rows = pyrun.published(ctx)
  assert rows and rows[-1]["path"] == remote and rows[-1]["script"] == "001_load_summary.py"
  assert rows[-1]["sha256"] == hashlib.sha256(local.read_bytes()).hexdigest()
  assert res.full_path and Path(res.full_path).name == "001_load_summary.out"


def test_helper_api(tmp_path):
  async def main():
    ctx = _ctx(tmp_path)
    task = Path(ctx.workdir)
    (task / "docs" / "deep").mkdir(parents=True)
    (task / "docs" / "spec.txt").write_text("cable: 4 mm2\n")
    (task / "docs" / "deep" / "Sheet.XLSX").write_bytes(b"x" * 10)
    code = """
import json, os, hashlib
import task_io as T

r = {}
r["taskdir"] = T.TASKDIR
r["cwd_is_work"] = os.getcwd() == str(T.WORK)
r["out_under_work"] = T.out("a/b.txt").startswith(str(T.OUT)) and os.path.isdir(T.OUT / "a")
r["sh"] = T.sh("echo hi && exit 3")
r["exists"] = [T.exists("docs/spec.txt"), T.exists(T.TASKDIR + "/nope.txt")]
st = T.stat("docs/spec.txt")
r["stat"] = [st["size"], st["is_file"], st["is_dir"]]
r["stat_missing"] = T.stat("nope")
r["ls"] = [p[len(T.TASKDIR):] for p in T.ls("docs")]
r["find_all"] = [p[len(T.TASKDIR):] for p in T.find(T.TASKDIR)]
r["find_glob"] = [p[len(T.TASKDIR):] for p in T.find(T.TASKDIR, "*.xlsx")]
r["find_details"] = sorted(T.find("docs", "spec.*", details=True)[0])
r["text"] = T.read_text("docs/spec.txt")
r["bytes"] = len(T.read_bytes("docs/deep/Sheet.XLSX"))
rec = T.write_text("made/note.md", "# hello\\n")
r["write_text"] = [rec["path"][len(T.TASKDIR):], rec["size"]]
rec = T.write_bytes(T.TASKDIR + "/made/blob.bin", b"\\x00\\x01\\x02")
r["write_bytes"] = [rec["size"], rec["sha256"] == hashlib.sha256(b"\\x00\\x01\\x02").hexdigest()]
os.makedirs(T.OUT / "pkg" / "sub")
open(T.OUT / "pkg" / "one.txt", "w").write("1")
open(T.OUT / "pkg" / "sub" / "two.txt", "w").write("22")
r["publish_dir"] = sorted(x["path"][len(T.TASKDIR):] for x in T.publish_dir(T.OUT / "pkg", "bundle"))
big = os.urandom(5_000_000)
open(T.out("big.bin"), "wb").write(big)
T.publish(T.out("big.bin"), "made/big.bin")
r["big_back"] = hashlib.sha256(T.read_bytes("made/big.bin")).hexdigest() == hashlib.sha256(big).hexdigest()
errors = {}
for label, call in {
    "missing_local": lambda: T.local("docs/absent.pdf"),
    "dir_local": lambda: T.local("docs"),
    "missing_ls": lambda: T.ls("no_such_dir"),
    "missing_find": lambda: T.find("no_such_dir"),
    "sandbox_path": lambda: T.read_text(T.out("a/b.txt")),
    "publish_missing": lambda: T.publish("nothing_here.txt", "made/x.txt"),
    "bad_command": lambda: T.sh(""),
}.items():
    try:
        call()
        errors[label] = "no error"
    except Exception as exc:
        errors[label] = type(exc).__name__
r["errors"] = errors
r["leftover_tmp"] = os.listdir(T.WORK / "tmp")
print("RESULT " + json.dumps(r))
"""
    res = await _run(ctx, code, name="helper")
    await pyrun.stop(ctx)
    return ctx, res

  ctx, res = asyncio.run(main())
  assert res.ok, res.text
  line = next(l for l in res.text.splitlines() if l.startswith("RESULT "))
  r = json.loads(line[len("RESULT "):])
  assert r["taskdir"] == ctx.workdir
  assert r["cwd_is_work"] and r["out_under_work"]
  assert r["sh"] == [3, "hi\n"]
  assert r["exists"] == [True, False]
  assert r["stat"] == [13, True, False] and r["stat_missing"] is None
  assert r["ls"] == ["/docs/deep/", "/docs/spec.txt"]
  assert r["find_all"] == ["/docs/deep/Sheet.XLSX", "/docs/spec.txt"]
  assert r["find_glob"] == ["/docs/deep/Sheet.XLSX"]
  assert r["find_details"] == ["mtime", "path", "size", "type"]
  assert r["text"] == "cable: 4 mm2\n" and r["bytes"] == 10
  assert r["write_text"] == ["/made/note.md", 8] and r["write_bytes"] == [3, True]
  assert r["publish_dir"] == ["/bundle/one.txt", "/bundle/sub/two.txt"]
  assert r["big_back"] is True
  assert r["errors"] == {
      "missing_local": "FileNotFoundError", "dir_local": "IsADirectoryError",
      "missing_ls": "FileNotFoundError", "missing_find": "FileNotFoundError",
      "sandbox_path": "ValueError", "publish_missing": "FileNotFoundError", "bad_command": "ValueError"}
  assert r["leftover_tmp"] == []
  task = Path(ctx.workdir)
  assert (task / "made" / "note.md").read_text() == "# hello\n"
  assert (task / "bundle" / "sub" / "two.txt").read_text() == "22"
  assert "published 2 files to" in res.text


def test_task_io_outside_python_run_fails_clearly(monkeypatch):
  monkeypatch.delenv("PLE_BRIDGE_URL", raising=False)
  monkeypatch.delenv("PLE_BRIDGE_TOKEN", raising=False)
  sys.path.insert(0, str(runtime.RUNTIME_DIR))
  try:
    import task_io  # pylint: disable=import-outside-toplevel,import-error
    with pytest.raises(task_io.TaskIOError, match="only inside python_run"):
      task_io.sh("true")
  finally:
    sys.path.remove(str(runtime.RUNTIME_DIR))
    sys.modules.pop("task_io", None)


def test_bridge_rejects_a_wrong_token_and_read_only_blocks_writes(tmp_path):
  async def main():
    ctx = _ctx(tmp_path)
    await pyrun.start(ctx)
    eng = ctx.relay
    parts = urllib.parse.urlsplit(eng.url)
    assert parts.hostname == "127.0.0.1"

    def post(token):
      conn = http.client.HTTPConnection(parts.hostname, parts.port, timeout=10)
      conn.request("POST", "/v1/sh", body=json.dumps({"command": "echo x"}),
                   headers={"Authorization": f"Bearer {token}"})
      resp = conn.getresponse()
      out = resp.status, json.loads(resp.read())
      conn.close()
      return out

    bad = await asyncio.to_thread(post, "wrong")
    # the right token, but from no running script: a process that outlived its run gets nothing
    stray = await asyncio.to_thread(post, eng.token)
    (Path(ctx.workdir) / "keep.txt").write_text("worker result")
    pyrun.set_read_only(ctx, True)
    blocked = await _run(ctx, """
import task_io as T
print("readable:", T.read_text("keep.txt"), T.exists("keep.txt"), len(T.find(T.TASKDIR, "keep.*")))
for label, call in (("write", lambda: T.write_text("x.txt", "no")),
                    ("sh", lambda: T.sh("echo overwritten > keep.txt")),
                    ("sh-read", lambda: T.sh("cat keep.txt"))):
    try:
        call()
        print(label, "WENT THROUGH")
    except PermissionError as exc:
        print(label, "blocked:", exc)
""")
    kept = (Path(ctx.workdir) / "keep.txt").read_text()
    pyrun.set_read_only(ctx, False)
    allowed = await _run(ctx, 'import task_io as T\nT.write_text("x.txt", "yes")\nprint(T.sh("echo fine"))')
    await pyrun.stop(ctx)
    return ctx, bad, stray, blocked, kept, allowed

  ctx, bad, stray, blocked, kept, allowed = asyncio.run(main())
  assert bad[0] == 401 and bad[1]["ok"] is False
  assert stray[0] == 200 and stray[1]["ok"] is False and "no longer running" in stray[1]["error"]
  assert "readable: worker result True 1" in blocked.text
  assert "write blocked:" in blocked.text and "sh blocked:" in blocked.text and "sh-read blocked:" in blocked.text
  assert "WENT THROUGH" not in blocked.text and "T.local" in blocked.text
  assert kept == "worker result"
  assert allowed.ok and "fine" in allowed.text and (Path(ctx.workdir) / "x.txt").read_text() == "yes"


def test_read_only_binds_an_engine_created_later(tmp_path):
  async def main():
    ctx = _ctx(tmp_path)
    pyrun.set_read_only(ctx, True)  # before any engine exists
    assert pyrun._engine(ctx) is None
    res = await _run(ctx, """
import task_io as T
try:
    T.write_text("late.txt", "no")
except PermissionError:
    print("blocked")
""")
    pyrun.set_read_only(ctx, False)
    await pyrun.stop(ctx)
    return ctx, res

  ctx, res = asyncio.run(main())
  assert "blocked" in res.text and not (Path(ctx.workdir) / "late.txt").exists()


def test_bridge_requests_end_with_their_script(tmp_path):
  """A killed script's queued requests never start, and its handlers are released."""
  async def main():
    ctx = _ctx(tmp_path)
    await pyrun.start(ctx)
    eng = ctx.relay
    gate = asyncio.Event()
    seen = []
    real_sh = ctx.io.sh

    async def slow_sh(command, timeout=None):
      seen.append("asked")
      await gate.wait()  # stands for a request queued behind the in-flight limit
      seen.append("sent")
      return await real_sh(command, timeout)

    ctx.io.sh = slow_sh
    res = await _run(ctx, 'import task_io as T\nprint(T.sh("echo late > late.txt"))', timeout_sec=1)
    handlers_left = len(eng._handlers)
    gate.set()
    await asyncio.sleep(0.3)
    ctx.io.sh = real_sh
    await pyrun.stop(ctx)
    return ctx, res, seen, handlers_left

  ctx, res, seen, handlers_left = asyncio.run(main())
  assert res.text.startswith("timeout: killed after 1 s")
  assert seen == ["asked"], seen  # cancelled while waiting: the command was never sent
  assert handlers_left == 0
  assert not (Path(ctx.workdir) / "late.txt").exists()


def test_sh_announces_cut_output(tmp_path):
  async def main():
    ctx = _ctx(tmp_path)
    (Path(ctx.workdir) / "big.csv").write_text("".join(f"{i},{i * 2}\n" for i in range(40000)))
    res = await _run(ctx, """
import task_io as T
code, out = T.sh("cat big.csv")
print("exit", code, "rows", sum(1 for l in out.splitlines() if l.count(",") == 1))
print("small", T.sh("echo ok"))
""")
    await pyrun.stop(ctx)
    return res

  res = asyncio.run(main())
  assert res.ok and "exit 0 rows" in res.text and "rows 40000" not in res.text
  assert res.text.count("note: the output of this T.sh command was cut") == 1
  assert "T.local(path)" in res.text


def test_a_full_disk_still_runs_a_short_cleanup_script(tmp_path, monkeypatch):
  """ENOSPC when saving the script: logs are given up, and a short script runs from memory."""
  async def main():
    ctx = _ctx(tmp_path)
    await pyrun.start(ctx)
    work = Path(ctx.state.work)
    first = await _run(ctx, "print('before')", name="before")
    (work / "hog.bin").write_bytes(b"0" * 300_000)
    (work / "tmp" / "junk.bin").write_bytes(b"0" * 10)
    real_write = Path.write_text
    full = {"on": True}

    def write_text(self, *a, **k):
      if full["on"] and self.parent == work / "scripts":
        self.touch()  # like a full tmpfs: the name is created, the bytes do not fit
        raise OSError(28, "No space left on device")
      return real_write(self, *a, **k)

    monkeypatch.setattr(Path, "write_text", write_text)
    long_code = "print('long')\n" + "# padding\n" * 400
    refused = await _run(ctx, long_code, name="long")
    logs_left = sorted(p.name for p in (work / "logs").iterdir())
    tmp_left = list((work / "tmp").iterdir())
    cleanup = await _run(ctx, "import os\nos.remove('hog.bin')\nprint('deleted', os.path.basename(os.getcwd()))",
                         name="cleanup")
    scripts_now = sorted(p.name for p in (work / "scripts").iterdir())
    full["on"] = False
    after = await _run(ctx, long_code, name="long")
    await pyrun.stop(ctx)
    return work, first, refused, logs_left, tmp_left, cleanup, scripts_now, after

  work, first, refused, logs_left, tmp_left, cleanup, scripts_now, after = asyncio.run(main())
  assert first.ok
  assert not refused.ok and "disk is full" in refused.text and "hog.bin (300.0 kB)" in refused.text
  assert "it runs without being saved" in refused.text
  assert logs_left == [] and tmp_left == []  # what the harness could free, it freed
  assert cleanup.ok and "deleted work" in cleanup.text and "script not saved" in cleanup.text.splitlines()[0]
  assert not (work / "hog.bin").exists()
  assert scripts_now == ["001_before.py"]  # no empty script files left behind
  assert after.ok and "long" in after.text


def test_old_logs_are_pruned_beyond_the_total_cap(tmp_path, monkeypatch):
  async def main():
    ctx = _ctx(tmp_path)
    monkeypatch.setattr(pyrun, "LOGS_TOTAL_CAP", 5000)
    names = []
    for i in range(4):
      res = await _run(ctx, "print('x' * 3000)", name=f"chatty{i}")
      assert res.ok
      names.append(sorted(p.name for p in (Path(ctx.state.work) / "logs").iterdir()))
      os.utime(Path(res.full_path), ns=(i * 10**9, i * 10**9))  # unambiguous ages
    await pyrun.stop(ctx)
    return ctx, names

  ctx, names = asyncio.run(main())
  assert names[0] == ["001_chatty0.out"] and names[1] == ["001_chatty0.out", "002_chatty1.out"]
  assert names[2] == ["002_chatty1.out", "003_chatty2.out"]  # pruned before the run: the oldest went
  assert names[3] == ["003_chatty2.out", "004_chatty3.out"]
  assert len(list((Path(ctx.state.work) / "scripts").iterdir())) == 4  # scripts are provenance: all kept


# ------------------------------------------------------------------- limits


def test_timeout_kills_the_process_group(tmp_path):
  async def main():
    ctx = _ctx(tmp_path)
    t0 = time.monotonic()
    res = await _run(ctx, SLEEPER, timeout_sec=2, name="sleeper")
    took = time.monotonic() - t0
    pids = [int(p) for p in (Path(ctx.state.work) / "pids.txt").read_text().split()]
    dead = await _wait_dead(pids)
    await pyrun.stop(ctx)
    return res, took, dead

  res, took, dead = asyncio.run(main())
  assert not res.ok
  assert res.text.startswith("timeout: killed after 2 s (limit 2 s)")
  assert "started" in res.text  # the partial output
  assert "timeout_sec" in res.text
  assert took < 8
  assert dead, "the script or its child survived the timeout"


def test_leftover_processes_do_not_hold_the_result(tmp_path):
  async def main():
    ctx = _ctx(tmp_path)
    t0 = time.monotonic()
    # a background child in the script's group that inherits stdout: killed when the script ends
    same = await _run(ctx, """
import subprocess
p = subprocess.Popen(["sleep", "300"])
open("bg.txt", "w").write(str(p.pid))
print("main done")
""", name="background")
    t_same = time.monotonic() - t0
    bg = int((Path(ctx.state.work) / "bg.txt").read_text())
    bg_dead = await _wait_dead([bg])
    # a child that left the group and still holds stdout: the timeout result does not wait for it
    t0 = time.monotonic()
    away = await _run(ctx, """
import subprocess, time
p = subprocess.Popen(["sleep", "300"], start_new_session=True)
open("away.txt", "w").write(str(p.pid))
print("waiting", flush=True)
time.sleep(300)
""", timeout_sec=1, name="escapee")
    t_away = time.monotonic() - t0
    stray = int((Path(ctx.state.work) / "away.txt").read_text())
    stray_dead = await _wait_dead([stray])
    # a daemon: new session AND orphaned (its parent exits at once), while the script ends normally
    t0 = time.monotonic()
    daemon = await _run(ctx, """
import subprocess, sys
code = ("import subprocess; p = subprocess.Popen(['sleep', '300'], start_new_session=True); "
        "open('daemon.txt', 'w').write(str(p.pid))")
subprocess.run([sys.executable, "-c", code], check=True)
print("script done")
""", name="daemon")
    t_daemon = time.monotonic() - t0
    orphan = int((Path(ctx.state.work) / "daemon.txt").read_text())
    orphan_dead = await _wait_dead([orphan])
    for pid in (stray, orphan):
      try:
        os.kill(pid, 9)
      except ProcessLookupError:
        pass
    await pyrun.stop(ctx)
    return same, t_same, bg_dead, away, t_away, stray_dead, daemon, t_daemon, orphan_dead

  same, t_same, bg_dead, away, t_away, stray_dead, daemon, t_daemon, orphan_dead = asyncio.run(main())
  assert same.ok and same.text.startswith("exit code 0 (") and "main done" in same.text
  assert t_same < 5 and bg_dead
  assert away.text.startswith("timeout: killed after 1 s") and "waiting" in away.text
  assert t_away < 8
  if sys.platform.startswith("linux"):
    assert stray_dead, "a child that left the process group survived the timeout"
    assert daemon.ok and "script done" in daemon.text and t_daemon < 5
    assert orphan_dead, "an orphaned child in its own session survived its script"


def test_orphans_are_reaped_when_the_harness_is_the_reaper(tmp_path):
  """As PID 1 of its container the harness inherits what a killed script spawned: no zombies may stay."""
  if not sys.platform.startswith("linux"):
    pytest.skip("needs Linux process semantics")
  driver = tmp_path / "driver.py"
  driver.write_text(f"""
import asyncio, ctypes, os, sys, time
sys.path[:0] = [{str(fakes.ROOT)!r}, {str(Path(__file__).resolve().parent)!r}]
assert ctypes.CDLL(None).prctl(36, 1, 0, 0, 0) == 0  # PR_SET_CHILD_SUBREAPER: orphans come to this process
import fakes
from harness.tools import pyrun

async def main():
    ctx = fakes.make_ctx({str(tmp_path)!r})
    res = await pyrun.specs(ctx)[0].handler(ctx, {{"code": {SLEEPER!r}, "timeout_sec": 1}})
    pids = [int(p) for p in open(os.path.join(ctx.state.work, "pids.txt")).read().split()]
    await asyncio.sleep(0.2)
    await pyrun.stop(ctx)
    print("HEAD", res.text.splitlines()[0])
    print("LEFT", [p for p in pids if os.path.exists(f"/proc/{{p}}")])

asyncio.run(main())
""")
  import subprocess  # pylint: disable=import-outside-toplevel
  done = subprocess.run([sys.executable, str(driver)], capture_output=True, text=True, timeout=60, check=False)
  assert done.returncode == 0, done.stderr[-2000:]
  assert "HEAD timeout: killed after 1 s" in done.stdout
  assert "LEFT []" in done.stdout, done.stdout  # neither running nor a zombie


def test_memory_limit_trips_cleanly(tmp_path):
  async def main():
    ctx = _ctx(tmp_path, python_memory_mb=400)
    res = await _run(ctx, "print('before', flush=True)\nblock = bytearray(1 << 30)\nprint('after')", name="hog")
    again = await _run(ctx, "print(sum(range(10)))")
    await pyrun.stop(ctx)
    return res, again

  res, again = asyncio.run(main())
  assert not res.ok
  assert res.text.startswith("exit code 1 (")
  assert "before" in res.text and "after" not in res.text
  assert "MemoryError" in res.text and "400 MB memory limit" in res.text
  assert again.ok and "45" in again.text


def test_scientific_stack_imports_under_the_default_limits(tmp_path):
  async def main():
    ctx = _ctx(tmp_path)
    res = await _run(ctx, """
import numpy, scipy.optimize, pandas, openpyxl, sympy, matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
a = np.random.rand(200, 200)
print("det ok", np.isfinite(np.linalg.det(a @ a.T)))
fig, ax = plt.subplots(); ax.plot([0, 1], [0, 1]); fig.savefig("out/plot.png")
print("backend", matplotlib.get_backend())
""", name="stack")
    await pyrun.stop(ctx)
    return res

  res = asyncio.run(main())
  assert res.ok, res.text
  assert "det ok True" in res.text and "backend" in res.text
  assert "out/: plot.png (" in res.text
  assert "sandbox only" in res.text  # nothing was published


def test_environment_is_a_whitelist(tmp_path, monkeypatch):
  secrets_set = {
      "OPENAI_API_KEY": "sk-leak-openai", "OPENAI_BASE_URL": "http://leak-openai",
      "MODEL_API_KEY": "leak-model-key", "MODEL_BASE_URL": "http://leak-model",
      "ANTHROPIC_API_KEY": "leak-anthropic", "GEMINI_API_KEY": "leak-gemini",
      "GOOGLE_API_KEY": "leak-google", "GOOGLE_GEMINI_BASE_URL": "http://leak-gg",
      "HTTPS_PROXY": "http://leak-proxy:3128", "HTTP_PROXY": "http://leak-proxy:3128",
      "ALL_PROXY": "http://leak-proxy:3128", "https_proxy": "http://leak-proxy:3128",
      "http_proxy": "http://leak-proxy:3128", "all_proxy": "http://leak-proxy:3128",
      "NO_PROXY": "leak-noproxy", "MODEL_PROXY_KEY": "leak-proxy-key", "UNRELATED_SETTING": "leak-unrelated",
  }
  for k, v in secrets_set.items():
    monkeypatch.setenv(k, v)

  async def main():
    ctx = _ctx(tmp_path)
    res = await _run(ctx, """
import json, os, urllib.request
print("ENV " + json.dumps(dict(os.environ)))
print("PROXIES " + json.dumps(urllib.request.getproxies()))
""", name="env")
    await pyrun.stop(ctx)
    return ctx, res

  ctx, res = asyncio.run(main())
  assert res.ok, res.text
  full = Path(res.full_path).read_text()
  assert "leak-" not in full and "leak-" not in res.text
  env = json.loads(next(l for l in full.splitlines() if l.startswith("ENV "))[4:])
  for key in env:
    upper = key.upper()
    assert not upper.startswith(("MODEL_", "OPENAI_", "ANTHROPIC_", "GEMINI", "GOOGLE_")), key
    assert "PROXY" not in upper, key
  assert json.loads(next(l for l in full.splitlines() if l.startswith("PROXIES "))[8:]) == {}
  work = str(ctx.state.work)
  assert env["TMPDIR"] == os.path.join(work, "tmp")
  assert env["PLE_WORK"] == work and env["PLE_MIRROR"] == str(ctx.state.mirror)
  assert env["MPLBACKEND"] == "Agg" and env["MPLCONFIGDIR"].startswith(work)
  assert env["OMP_NUM_THREADS"] == env["OPENBLAS_NUM_THREADS"] == env["MKL_NUM_THREADS"] == "2"
  assert env["PYTHONPATH"].split(os.pathsep)[0] == str(runtime.RUNTIME_DIR)
  assert env["PYTHONDONTWRITEBYTECODE"] == "1"
  assert env["PLE_BRIDGE_URL"].startswith("http://127.0.0.1:") and env["PLE_BRIDGE_TOKEN"]
  assert env["PATH"] and env["HOME"] and env["LANG"]
  # the public whitelist for the harness's other child processes
  for shared in (pyrun.child_env(), pyrun.child_env(ctx)):
    assert not any("leak-" in v for v in shared.values())
    assert "UNRELATED_SETTING" not in shared and not any("PROXY" in k.upper() or "KEY" in k.upper() for k in shared)
    assert shared["PATH"] and shared["HOME"] and "PLE_BRIDGE_TOKEN" not in shared
  assert pyrun.child_env(ctx)["TMPDIR"] == os.path.join(work, "tmp") and "TMPDIR" not in pyrun.child_env()


# -------------------------------------------------------------------- output


def test_traceback_survives_clipping(tmp_path):
  async def main():
    ctx = _ctx(tmp_path, tool_result_chars=3000)
    res = await _run(ctx, """
def level3(x):
    raise ValueError("boom-marker-xyz")

def level2(x):
    return level3(x)

def level1(x):
    return level2(x)

print("FIRST-LINE")
for i in range(9000):
    print(f"row {i:05d} " + "x" * 68)
print("LAST-LINE-BEFORE-ERROR")
level1(1)
""", name="noisy")
    await pyrun.stop(ctx)
    return ctx, res

  ctx, res = asyncio.run(main())
  assert not res.ok
  text = res.text
  assert len(text) <= 3000, len(text)
  assert text.startswith("exit code 1 (")
  assert "FIRST-LINE" in text
  trace = text[text.index("Traceback (most recent call last):"):]
  for needle in ("scripts/001_noisy.py", "in level1", "in level2", "in level3", "ValueError: boom-marker-xyz"):
    assert needle in trace, needle
  assert str(ctx.state.work) not in text  # local paths are shortened to the working dir
  assert "characters cut" in text and "logs/001_noisy.out" in text
  full = Path(res.full_path).read_text()
  assert len(full) > 700_000
  assert "row 00000 " in full and "row 08999 " in full and "ValueError: boom-marker-xyz" in full


def test_clip_output_unit():
  short = "abc\n" * 10
  assert pyrun.clip_output(short, 1000) == short
  plain = "".join(f"line {i}\n" for i in range(5000))
  clipped = pyrun.clip_output(plain, 1000, "see log")
  assert len(clipped) <= 1000 and clipped.startswith("line 0\n") and clipped.endswith("line 4999\n")
  assert "characters cut; see log" in clipped
  # two tracebacks: the LAST one is kept whole
  first = pyrun.TRACEBACK + "\n  File \"a.py\", line 1\nKeyError: 'first'\n"
  last = pyrun.TRACEBACK + "\n  File \"b.py\", line 2, in f\n    g()\nZeroDivisionError: division by zero\n"
  text = plain + first + plain + last
  clipped = pyrun.clip_output(text, 1000)
  assert clipped.endswith(last) and len(clipped) <= 1000
  assert "KeyError: 'first'" not in clipped
  # a traceback longer than the limit keeps its first lines and its end
  huge = pyrun.TRACEBACK + "\n" + "".join(f"  File \"m.py\", line {i}, in f{i}\n" for i in range(3000)) + "RecursionError: deep\n"
  clipped = pyrun.clip_output(plain + huge, 1000)
  assert len(clipped) <= 1000 and pyrun.TRACEBACK in clipped and clipped.endswith("RecursionError: deep\n")


def test_scripts_and_logs_are_kept(tmp_path):
  async def main():
    ctx = _ctx(tmp_path)
    a = await _run(ctx, "x = 6 * 7\nprint('answer', x)", name="first_calc")
    b = await _run(ctx, "```python\nprint(open('scripts/001_first_calc.py').read().count('answer'))\n```")
    c = await _run(ctx, "open('helper_mod.py', 'w').write('VALUE = 41\\n')\nprint('saved')", name="save module")
    d = await _run(ctx, "import helper_mod\nprint(helper_mod.VALUE + 1)", name="use-module")
    await pyrun.stop(ctx)
    await pyrun.start(ctx)  # a restart keeps numbering
    e = await _run(ctx, "print('after restart')")
    await pyrun.stop(ctx)
    return ctx, a, b, c, d, e

  ctx, a, b, c, d, e = asyncio.run(main())
  work = Path(ctx.state.work)
  assert a.ok and b.ok and c.ok and d.ok and e.ok
  assert (work / "scripts" / "001_first_calc.py").read_text() == "x = 6 * 7\nprint('answer', x)\n"
  assert (work / "logs" / "001_first_calc.out").read_text() == "answer 42\n"
  # the markdown fence was dropped, the default name used, and the earlier script is readable
  assert (work / "scripts" / "002_script.py").read_text().startswith("print(open(")
  assert b.text.splitlines()[1] == "1"
  assert d.text.splitlines()[1] == "42"  # a module saved in the working dir is importable later
  assert sorted(p.name for p in (work / "scripts").iterdir()) == [
      "001_first_calc.py", "002_script.py", "003_save_module.py", "004_use_module.py", "005_script.py"]
  assert sorted(p.name for p in (work / "logs").iterdir()) == [
      "001_first_calc.out", "002_script.out", "003_save_module.out", "004_use_module.out", "005_script.out"]
  events = [json.loads(l) for l in (Path(ctx.state.dir) / "events.jsonl").read_text().splitlines()]
  runs = [ev for ev in events if ev["kind"] == "python_run"]
  assert len(runs) == 5 and runs[0]["exit"] == 0 and runs[0]["name"] == "first_calc"
  assert "answer" not in json.dumps(runs)  # digests and sizes only


def test_bad_arguments_and_script_errors_return_text(tmp_path):
  async def main():
    ctx = _ctx(tmp_path)
    spec = pyrun.specs(ctx)[0]
    empty = await spec.handler(ctx, {"code": "   "})
    wrong = await spec.handler(ctx, {"code": 42})
    syntax = await _run(ctx, "def broken(:\n  pass")
    missing = await _run(ctx, "import not_a_real_library_xyz")
    exit3 = await _run(ctx, "import sys\nprint('partial')\nsys.exit(3)", timeout_sec="5")
    silent = await _run(ctx, "x = 1")
    await pyrun.stop(ctx)
    return empty, wrong, syntax, missing, exit3, silent

  empty, wrong, syntax, missing, exit3, silent = asyncio.run(main())
  assert empty.text.startswith("error:") and not empty.ok
  assert wrong.text.startswith("error:") and not wrong.ok
  assert "SyntaxError" in syntax.text and not syntax.ok
  assert "ModuleNotFoundError" in missing.text and "nothing can be installed" in missing.text
  assert exit3.text.startswith("exit code 3 (") and "partial" in exit3.text and not exit3.ok
  assert silent.ok and "no output" in silent.text


# --------------------------------------------------------------- concurrency


def test_at_most_two_scripts_run_at_once(tmp_path):
  code = """
import time
with open("marks.txt", "a") as f:
    f.write(f"{time.time()} +1\\n")
time.sleep(0.6)
with open("marks.txt", "a") as f:
    f.write(f"{time.time()} -1\\n")
"""

  async def main():
    ctx = _ctx(tmp_path)
    await pyrun.start(ctx)
    results = await asyncio.gather(*[_run(ctx, code, name=f"job{i}") for i in range(5)])
    await pyrun.stop(ctx)
    return ctx, results

  ctx, results = asyncio.run(main())
  assert all(r.ok for r in results), [r.text for r in results]
  marks = sorted((float(t), int(d)) for t, d in
                 (l.split() for l in (Path(ctx.state.work) / "marks.txt").read_text().splitlines()))
  assert len(marks) == 10
  level = peak = 0
  for _, delta in marks:
    level += delta
    peak = max(peak, level)
  assert peak == 2
  assert len(list((Path(ctx.state.work) / "scripts").iterdir())) == 5


# ------------------------------------------------------- stop / cancellation


def test_stop_kills_a_running_child(tmp_path):
  async def main():
    ctx = _ctx(tmp_path)
    await pyrun.start(ctx)
    task = asyncio.ensure_future(_run(ctx, SLEEPER, name="sleeper"))
    pids = [int(p) for p in (await _wait_file(Path(ctx.state.work) / "pids.txt")).split()]
    assert all(_alive(p) for p in pids)
    t0 = time.monotonic()
    await pyrun.stop(ctx)
    await pyrun.stop(ctx)  # idempotent
    res = await asyncio.wait_for(task, 10)
    took = time.monotonic() - t0
    dead = await _wait_dead(pids)
    after = await _run(ctx, "print('alive again')")  # the engine restarts on demand
    await pyrun.stop(ctx)
    return res, took, dead, after

  res, took, dead, after = asyncio.run(main())
  assert dead, "a child survived stop()"
  assert took < 8
  assert not res.ok and res.text.startswith("stopped after")
  assert after.ok and "alive again" in after.text


def test_cancellation_kills_the_child_and_propagates(tmp_path):
  async def main():
    ctx = _ctx(tmp_path)
    task = asyncio.ensure_future(_run(ctx, SLEEPER, name="sleeper"))
    pids = [int(p) for p in (await _wait_file(Path(ctx.state.work) / "pids.txt")).split()]
    assert all(_alive(p) for p in pids)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
      await task
    dead = await _wait_dead(pids)
    active = ctx.relay.active()
    after = await _run(ctx, "print('next call works')")
    await pyrun.stop(ctx)
    return dead, active, after

  dead, active, after = asyncio.run(main())
  assert dead, "a child survived the cancellation"
  assert active == 0
  assert after.ok and "next call works" in after.text


def test_cancellation_while_queued_propagates(tmp_path):
  async def main():
    ctx = _ctx(tmp_path)
    busy = [asyncio.ensure_future(_run(ctx, "import time\ntime.sleep(1.0)\nprint('done')")) for _ in range(2)]
    await asyncio.sleep(0.2)
    queued = asyncio.ensure_future(_run(ctx, "print('never runs')", name="queued"))
    await asyncio.sleep(0.2)
    queued.cancel()
    with pytest.raises(asyncio.CancelledError):
      await queued
    done = await asyncio.gather(*busy)
    await pyrun.stop(ctx)
    return ctx, done

  ctx, done = asyncio.run(main())
  assert all(r.ok for r in done)
  assert not list((Path(ctx.state.work) / "scripts").glob("*queued*"))


def test_session_cancel_raises_taskbridge_cancelled(tmp_path):
  async def main():
    ctx = _ctx(tmp_path)
    task = asyncio.ensure_future(_run(ctx, SLEEPER, name="sleeper"))
    pids = [int(p) for p in (await _wait_file(Path(ctx.state.work) / "pids.txt")).split()]
    ctx.session.cancelled.set()
    with pytest.raises(taskbridge.Cancelled):
      await asyncio.wait_for(task, 10)
    dead = await _wait_dead(pids)
    await pyrun.stop(ctx)
    return dead

  assert asyncio.run(main())


# ------------------------------------------------------------ clock and disk


def test_time_budget_respects_the_task_clock(tmp_path):
  ctx = _ctx(tmp_path)

  class Clock:
    hard_stop_sec = 300.0

    def __init__(self, left):
      self._left = left

    def left(self):
      return self._left

  cfg = ctx.cfg
  ctx.clock = Clock(None)
  assert pyrun._time_budget(ctx, None) == (cfg.python_timeout_sec, False)
  assert pyrun._time_budget(ctx, 10 ** 9) == (cfg.python_max_timeout_sec, False)
  assert pyrun._time_budget(ctx, "45") == (45, False)
  assert pyrun._time_budget(ctx, -5) == (cfg.python_timeout_sec, False)
  ctx.clock = Clock(10_000.0)
  assert pyrun._time_budget(ctx, 600) == (600, False)
  ctx.clock = Clock(300.0 + 15.0 + 100.0)
  assert pyrun._time_budget(ctx, 600) == (100, True)
  ctx.clock = Clock(310.0)
  assert pyrun._time_budget(ctx, 600) == (0, True)

  async def main():
    refused = await _run(ctx, "print('x')")
    await pyrun.stop(ctx)
    return refused

  refused = asyncio.run(main())
  assert refused.text.startswith("error: no time is left in this step") and not refused.ok


def test_time_budget_respects_the_agent_step(tmp_path):
  """`ctx.step_until` (seconds left at which the step wraps up) caps the script, which keeps its output."""
  ctx = _ctx(tmp_path, timeout_sec=10_000.0)
  left = ctx.clock.left()
  assert pyrun._time_budget(ctx, 600) == (600, False)  # attribute absent
  ctx.step_until = None
  assert pyrun._time_budget(ctx, 600) == (600, False)
  ctx.step_until = left - 100.0
  seconds, capped = pyrun._time_budget(ctx, 600)
  assert capped and 90 <= seconds <= 100 - pyrun.STEP_MARGIN_SEC
  ctx.step_until = left - 4.0
  assert pyrun._time_budget(ctx, 600) == (0, True)

  async def main():
    ctx.step_until = ctx.clock.left() - (4.0 + pyrun.STEP_MARGIN_SEC + 0.9)
    t0 = time.monotonic()
    res = await _run(ctx, "import time\nprint('partial result 42 kW', flush=True)\ntime.sleep(60)", timeout_sec=600)
    await pyrun.stop(ctx)
    return res, time.monotonic() - t0

  res, took = asyncio.run(main())
  assert not res.ok and took < 8
  assert res.text.startswith("stopped after") and "in this step" in res.text.splitlines()[0]
  assert "partial result 42 kW" in res.text


def test_low_disk_refuses_with_an_actionable_error(tmp_path, monkeypatch):
  async def main():
    ctx = _ctx(tmp_path)
    await pyrun.start(ctx)
    work = Path(ctx.state.work)
    (work / "out" / "huge.bin").write_bytes(b"0" * 200_000)
    (work / "tmp" / "junk.bin").write_bytes(b"0" * 50_000)
    (work / "tmp" / "sub").mkdir()
    (work / "tmp" / "sub" / "more.bin").write_bytes(b"0" * 1_000)
    monkeypatch.setattr(pyrun, "_free_mb", lambda path: 12.0)
    long_code = "print('long')\n" + "# padding\n" * 400
    refused = await _run(ctx, long_code)
    tmp_left = list((work / "tmp").iterdir())
    short = await _run(ctx, "import os\nos.remove('out/huge.bin')\nprint('deleted')")
    monkeypatch.setattr(pyrun, "_free_mb", lambda path: 5000.0)
    fine = await _run(ctx, long_code)
    (work / "tmp" / "again.bin").write_bytes(b"0" * 7_000)
    freed = pyrun.cleanup_tmp(ctx)
    await pyrun.stop(ctx)
    return ctx, refused, tmp_left, short, fine, freed

  ctx, refused, tmp_left, short, fine, freed = asyncio.run(main())
  assert not refused.ok and refused.text.startswith("error: the sandbox disk is nearly full (12 MB free)")
  assert "out/huge.bin (200.0 kB)" in refused.text and "short script" in refused.text
  assert tmp_left == []  # tmp/ was emptied before giving up
  assert short.ok and "deleted" in short.text
  assert not (Path(ctx.state.work) / "out" / "huge.bin").exists()
  assert fine.ok
  assert freed == 7_000
  assert list((Path(ctx.state.work) / "tmp").iterdir()) == []


def test_over_the_wire_with_the_real_session(tmp_path):
  """python_run through a real taskbridge.Session and TaskIO, against the wire-level evaluator."""
  fake_evaluator = pytest.importorskip("fake_evaluator")
  bridge = pytest.importorskip("harness.bridge")
  from harness import clock as clock_mod, config as config_mod, state as state_mod  # pylint: disable=import-outside-toplevel

  seen: dict = {}

  def make(session):
    cfg = config_mod.load(path=str(tmp_path / "none.json"), env={})
    cfg.run_root = str(tmp_path / "run")
    cfg.task_workdir = str(tmp_path / "task_tmp" / "ple")
    clk = clock_mod.Clock(session.time_left, cfg.shares(), cfg.time_budget_min, cfg.freeze_sec, cfg.hard_stop_sec)
    st = state_mod.RunState(session.task.get("session") or "wire", cfg.run_root)
    ctx = tooling.Ctx(session=session, cfg=cfg, clock=clk, state=st)
    ctx.io = bridge.TaskIO(session, cfg, st)
    return ctx

  transfer = """
import hashlib, os, threading
import task_io as T
big = os.urandom(13_000_000)  # over the 10 MB one protocol message carries
open(T.out("big.bin"), "wb").write(big)
rec = T.publish(T.out("big.bin"), "deliver/big.bin")
back = T.read_bytes("deliver/big.bin")
print("same", hashlib.sha256(back).hexdigest() == rec["sha256"] == hashlib.sha256(big).hexdigest())
got = []
threads = [threading.Thread(target=lambda i=i: got.append(T.sh(f"sleep 0.2; echo {i}"))) for i in range(20)]
[t.start() for t in threads]; [t.join() for t in threads]
print("threads", sorted(int(o) for c, o in got) == list(range(20)))
"""

  async def solve_transfer(session):
    ctx = make(session)
    await pyrun.start(ctx)
    try:
      seen["transfer"] = await _run(ctx, transfer, name="wire")
      return "finished"
    finally:
      await pyrun.stop(ctx)

  async def solve_cancel(session):
    ctx = make(session)
    seen["work"] = Path(ctx.state.work)
    try:
      await _run(ctx, SLEEPER.replace("time.sleep(300)", "import task_io as T\nT.sh('sleep 200')"), name="sleeper")
      seen["cancel"] = "returned"
    except taskbridge.Cancelled:
      seen["cancel"] = "Cancelled"
      raise
    finally:
      await pyrun.stop(ctx)

  async def main():
    task = tmp_path / "task"
    task.mkdir()
    first = await fake_evaluator.run_task(solve_transfer, str(task), timeout_sec=600)
    second = await fake_evaluator.run_task(solve_cancel, str(task), timeout_sec=600, cancel_after=2.0)
    pids = [int(p) for p in (seen["work"] / "pids.txt").read_text().split()]
    return first, second, await _wait_dead(pids)

  first, second, dead = asyncio.run(main())
  assert first.status == "done" and first.final_message == "finished"
  assert first.malformed == 0 and first.stalls == 0 and first.max_inflight <= 7
  res = seen["transfer"]
  assert res.ok and "same True" in res.text and "threads True" in res.text, res.text
  assert (tmp_path / "task" / "deliver" / "big.bin").stat().st_size == 13_000_000
  assert seen["cancel"] == "Cancelled" and second.malformed == 0
  assert dead, "a child survived the evaluator's cancel"


def test_start_and_stop_never_raise(tmp_path):
  async def main():
    ctx = _ctx(tmp_path)
    await pyrun.stop(ctx)  # before start
    await pyrun.start(ctx)
    first = ctx.relay
    url = first.url
    await pyrun.start(ctx)  # idempotent
    assert ctx.relay is first and first.url == url
    for sub in ("scripts", "logs", "out", "tmp"):
      assert (Path(ctx.state.work) / sub).is_dir()
    await pyrun.stop(ctx)
    await pyrun.stop(ctx)
    assert first.url == ""
    assert pyrun.published(ctx) == []
    assert pyrun.cleanup_tmp(ctx) == 0
    if sys.platform.startswith("linux"):
      import ctypes  # pylint: disable=import-outside-toplevel
      assert ctypes.CDLL(None).prctl(3, 0, 0, 0, 0) == 0  # PR_GET_DUMPABLE: the harness hides its memory

  asyncio.run(main())
