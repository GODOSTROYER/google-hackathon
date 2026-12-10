# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""Tests of harness/bridge.py (TaskIO) on the local FakeSession and on the wire."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fakes  # noqa: E402  pylint: disable=wrong-import-position
import fake_evaluator as fe  # noqa: E402  pylint: disable=wrong-import-position
import taskbridge  # noqa: E402  pylint: disable=wrong-import-position

from harness import bridge  # noqa: E402  pylint: disable=wrong-import-position
from harness import config as config_mod  # noqa: E402  pylint: disable=wrong-import-position
from harness import state as state_mod  # noqa: E402  pylint: disable=wrong-import-position


def run(coro):
  return asyncio.run(coro)


def blob(n: int, seed: int = 1) -> bytes:
  out, h = bytearray(), hashlib.sha256(str(seed).encode()).digest()
  while len(out) < n:
    h = hashlib.sha256(h).digest()
    out += h
  return bytes(out[:n])


def kinds(session, kind):
  return [c for c in session.calls if c[0] == kind]


def events(ctx):
  path = ctx.state.dir / "events.jsonl"
  return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


@pytest.fixture
def ctx(tmp_path, monkeypatch):
  monkeypatch.setenv("HOME", str(tmp_path / "home"))
  c = fakes.make_ctx(tmp_path)
  assert c.io is not None
  return c


# ------------------------------------------------------------------ gate
def test_semaphore_cap_under_30_concurrent_calls(ctx):
  io, session = ctx.io, ctx.session
  (Path(ctx.workdir) / "f.txt").write_text("data")

  async def main():
    jobs = []
    for i in range(30):
      jobs.append([
          lambda: io.sh(f"sleep 0.05; echo {i}"), lambda: io.read_bytes("f.txt"), lambda: io.stat("f.txt"),
          lambda: io.write_bytes(f"out/{i}.txt", b"x" * i), lambda: io.sha256("f.txt"), lambda: io.find("."),
      ][i % 6]())
    return await asyncio.gather(*jobs)

  results = run(main())
  assert len(results) == 30
  assert session.max_inflight <= ctx.cfg.max_inflight == 6
  assert session.max_inflight >= 4  # the calls did overlap
  assert io.peak_inflight <= 6 and io.inflight == 0


def test_two_taskio_on_one_session_share_the_gate(ctx):
  other = bridge.TaskIO(ctx.session, ctx.cfg, ctx.state)

  async def main():
    await asyncio.gather(*[(ctx.io if i % 2 else other).sh("sleep 0.03") for i in range(24)])

  run(main())
  assert ctx.session.max_inflight <= 6


# ------------------------------------------------------------------ exec
def test_sh_result_and_error_mapping(ctx):
  io, session = ctx.io, ctx.session

  async def main():
    ok = await io.sh("echo out; echo err >&2")
    assert ok == bridge.ExecResult(0, "out\nerr\n", False, False) and ok.ok
    bad = await io.sh("exit 7")
    assert bad.exit_code == 7 and not bad.ok
    session.fail_next["exec"] = 1
    failed = await io.sh("echo never")
    assert failed == bridge.ExecResult(-1, "error: injected exec failure", False, False)
    assert (await io.sh_ok("printf abc")) == "abc"
    with pytest.raises(bridge.TaskIOError, match="exit 3"):
      await io.sh_ok("echo boom; exit 3")
    session.fail_next["exec"] = 1
    with pytest.raises(bridge.TaskIOError):
      await io.sh_ok("true")
    slow = await io.sh("sleep 5", timeout=1)
    assert slow.timed_out and slow.exit_code == 124

  run(main())


def test_sh_timeout_clamps(ctx, monkeypatch):
  io, session = ctx.io, ctx.session
  seen = []

  async def fake_exec(command, timeout_sec=120):
    seen.append(timeout_sec)
    return {"type": "result", "exit_code": 0, "output": "", "truncated": False, "timed_out": False}

  monkeypatch.setattr(session, "exec", fake_exec)

  async def main():
    await io.sh("true")  # default
    await io.sh("true", timeout=45)
    await io.sh("true", timeout=5000)  # over the evaluator's limit
    await io.sh("true", timeout="junk")  # not a number: the default
    session.deadline = time.monotonic() + 30  # 30 s left
    await io.sh("true", timeout=500)
    session.deadline = time.monotonic() + 2  # nearly over
    await io.sh("true")
    session.deadline = None  # untimed
    await io.sh("true", timeout=700)

  run(main())
  assert seen[:4] == [ctx.cfg.exec_timeout_sec, 45, 600, ctx.cfg.exec_timeout_sec]
  assert 20 <= seen[4] <= 25
  assert seen[5] == 1
  assert seen[6] == 600


def test_cancelled_propagates_everywhere(ctx):
  io, session = ctx.io, ctx.session
  (Path(ctx.workdir) / "f.txt").write_text("data")
  session.cancelled.set()

  async def main():
    calls = [
        lambda: io.sh("true"), lambda: io.sh_ok("true"), lambda: io.read_bytes("f.txt"),
        lambda: io.read_text("f.txt"), lambda: io.write_bytes("g.txt", b"1"),
        lambda: io.append_text("g.txt", "1"), lambda: io.stat("f.txt"), lambda: io.exists("f.txt"),
        lambda: io.sha256("f.txt"), lambda: io.find("."), lambda: io.local_copy("f.txt"),
        lambda: io.http("http://127.0.0.1:1/mcp/"), lambda: io.ensure_task_workdir(),
        lambda: io.remove("f.txt"),
    ]
    for call in calls:
      with pytest.raises(taskbridge.Cancelled):
        await call()

  run(main())


def test_asyncio_cancel_propagates(ctx):
  async def main():
    task = asyncio.ensure_future(ctx.io.sh("sleep 0.4; touch finished"))
    await asyncio.sleep(0.1)
    assert ctx.io.inflight == 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
      await task
    # the caller is gone, but the evaluator still runs the request: it keeps its slot
    assert ctx.io.inflight == 1
    await asyncio.sleep(0.6)
    assert ctx.io.inflight == 0 and (Path(ctx.workdir) / "finished").exists()

  run(main())


def test_abandoned_requests_keep_their_slots(tmp_path, monkeypatch):
  """Callers that time out do not free slots the evaluator is still using."""
  monkeypatch.setenv("HOME", str(tmp_path / "home"))
  ctx = fakes.make_ctx(tmp_path, max_inflight=3)
  io, session = ctx.io, ctx.session

  async def main():
    for _ in range(3):
      with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(io.sh("sleep 0.6"), 0.05)
    assert io.inflight == 3
    t0 = time.monotonic()
    assert (await io.sh("echo next")).output == "next\n"  # waits for a slot to come back
    assert time.monotonic() - t0 > 0.3
    assert session.max_inflight == 3
    await asyncio.sleep(0.3)
    assert io.inflight == 0

  run(main())


# ------------------------------------------------------------------ read
def test_read_small_missing_and_max_bytes(ctx):
  io = ctx.io
  work = Path(ctx.workdir)
  (work / "a.bin").write_bytes(blob(5000))
  (work / "t.txt").write_bytes("héllo wörld\xff".encode("latin-1"))
  (work / "d").mkdir()

  async def main():
    assert await io.read_bytes("a.bin") == blob(5000)
    assert await io.read_bytes(str(work / "a.bin"), max_bytes=5000) == blob(5000)
    with pytest.raises(bridge.TaskIOError, match="over the 4999 bytes"):
      await io.read_bytes("a.bin", max_bytes=4999)
    with pytest.raises(bridge.TaskIOError, match="nope"):
      await io.read_bytes("nope.bin")
    with pytest.raises(bridge.TaskIOError):
      await io.read_bytes("d")
    text = await io.read_text("t.txt")
    assert text.startswith("h") and "�" in text
    assert await io.read_text("t.txt", max_chars=3) == text[:3]

  run(main())


def test_large_file_is_read_in_parts(ctx, monkeypatch):
  monkeypatch.setattr(fakes, "MAX_READ", 64_000)
  monkeypatch.setattr(bridge, "PART_BYTES", 48_000)
  io, session = ctx.io, ctx.session
  data = blob(300_001)
  (Path(ctx.workdir) / "big file.bin").write_bytes(data)

  async def main():
    assert await io.read_bytes("big file.bin") == data
    workdir = Path(ctx.state.task_workdir)
    assert io.task_workdir_writable and workdir.is_dir()
    assert not list((workdir / ".parts").glob("*"))  # the parts were removed
    assert session.max_inflight <= 6
    # an exact multiple of the part size, and a size just over the read limit
    (Path(ctx.workdir) / "even.bin").write_bytes(data[:192_000])
    assert await io.read_bytes("even.bin") == data[:192_000]
    (Path(ctx.workdir) / "edge.bin").write_bytes(data[:64_001])
    assert await io.read_bytes("edge.bin") == data[:64_001]
    with pytest.raises(bridge.TaskIOError, match="over the 100000 bytes"):
      await io.read_bytes("big file.bin", max_bytes=100_000)
    # the start of a big text file needs no parts
    (Path(ctx.workdir) / "big.txt").write_bytes(b"abcdefghij" * 20_000)
    before = len(kinds(session, "exec"))
    assert await io.read_text("big.txt", max_chars=25) == "abcdefghijabcdefghijabcde"
    assert len(kinds(session, "exec")) == before
    # the local copy of a big file is streamed to disk, complete
    local = await io.local_copy("big file.bin")
    assert local.read_bytes() == data
    assert not list((workdir / ".parts").glob("*"))

  run(main())


def test_large_read_reports_a_file_that_shrinks(ctx, monkeypatch):
  monkeypatch.setattr(fakes, "MAX_READ", 64_000)
  monkeypatch.setattr(bridge, "PART_BYTES", 48_000)
  io, session = ctx.io, ctx.session
  target = Path(ctx.workdir) / "moving.bin"
  target.write_bytes(blob(200_000))
  real = session.read_result
  state = {"n": 0}

  async def shrinking(path):
    result = await real(path)
    state["n"] += 1
    if state["n"] == 1:
      target.write_bytes(blob(70_000))  # the file changes after the first read
    return result

  monkeypatch.setattr(session, "read_result", shrinking)

  async def main():
    with pytest.raises(bridge.TaskIOError, match="parts"):
      await io.read_bytes("moving.bin")

  run(main())


# ----------------------------------------------------------------- write
def test_write_and_verify(ctx):
  io, session = ctx.io, ctx.session
  data = blob(20_000)

  async def main():
    info = await io.write_bytes("out/sub dir/file.bin", data)
    assert info == {"size": 20_000, "sha256": hashlib.sha256(data).hexdigest(), "verified": "sha256"}
    assert (Path(ctx.workdir) / "out/sub dir/file.bin").read_bytes() == data
    empty = await io.write_bytes("out/empty.txt", b"")
    assert empty["size"] == 0 and (Path(ctx.workdir) / "out/empty.txt").read_bytes() == b""
    text = await io.write_text("out/t.md", "héllo\n")
    assert text["size"] == 7
    assert await io.append_text("out/t.md", "more\n") == 12
    assert (Path(ctx.workdir) / "out/t.md").read_text() == "héllo\nmore\n"
    quick = await io.write_bytes("out/q.bin", b"abc", verify=False)
    assert quick["verified"] == "none" and quick["size"] == 3
    # a verified write is kept as the local copy: reading it back costs no request
    before = len(kinds(session, "read_file"))
    local = await io.local_copy("out/sub dir/file.bin")
    assert local.read_bytes() == data and len(kinds(session, "read_file")) == before
    with pytest.raises(bridge.TaskIOError):
      await io.write_bytes("x.bin", 12345)

  run(main())


def test_write_retries_once_on_mismatch_then_raises(ctx, monkeypatch):
  io, session = ctx.io, ctx.session
  real = session.write_file
  state = {"bad": 1, "calls": 0}

  async def flaky(path, data, append=False):
    state["calls"] += 1
    if state["bad"] > 0:
      state["bad"] -= 1
      data = bytes(data)[:-1] + b"?"  # same size, wrong content
    return await real(path, data, append)

  monkeypatch.setattr(session, "write_file", flaky)
  data = blob(4000)

  async def main():
    info = await io.write_bytes("d/one.bin", data)
    assert info["verified"] == "sha256" and state["calls"] == 2
    assert (Path(ctx.workdir) / "d/one.bin").read_bytes() == data
    state["bad"] = 99
    with pytest.raises(bridge.TaskIOError, match="differs"):
      await io.write_bytes("d/two.bin", data)
    assert state["calls"] == 4  # exactly two attempts

  run(main())
  writes = [e for e in events(ctx) if e.get("op") == "write"]
  assert [e["ok"] for e in writes] == [True, False] and writes[0]["attempts"] == 2


def test_write_size_mismatch_and_task_errors(ctx, monkeypatch):
  io, session = ctx.io, ctx.session
  real = session.write_file
  state = {"short": 1}

  async def short(path, data, append=False):
    if state["short"] > 0:
      state["short"] -= 1
      data = bytes(data)[:10]
    return await real(path, data, append)

  monkeypatch.setattr(session, "write_file", short)

  async def main():
    info = await io.write_bytes("s.bin", blob(500))
    assert info["size"] == 500 and (Path(ctx.workdir) / "s.bin").read_bytes() == blob(500)
    state["short"] = 1
    quick = await io.write_bytes("s2.bin", blob(500), verify=False)  # the reported size is checked
    assert quick["size"] == 500 and (Path(ctx.workdir) / "s2.bin").stat().st_size == 500
    session.fail_next["write_file"] = 1
    assert (await io.write_bytes("e.bin", b"abc"))["verified"] == "sha256"
    session.fail_next["write_file"] = 2
    with pytest.raises(bridge.TaskIOError, match="injected write_file failure"):
      await io.write_bytes("e2.bin", b"abc")
    session.fail_next["write_file"] = 1
    with pytest.raises(bridge.TaskIOError):
      await io.append_text("e3.txt", "abc")

  run(main())


def test_large_write_is_staged_outside_the_destination(ctx, monkeypatch):
  monkeypatch.setattr(bridge, "STAGE_OVER", 1000)
  io, session = ctx.io, ctx.session
  data = blob(50_000)
  target = Path(ctx.workdir) / "deliverables" / "model.bin"
  target.parent.mkdir()
  target.write_bytes(b"previous good version")

  async def main():
    info = await io.write_bytes("deliverables/model.bin", data)
    assert info["verified"] == "sha256" and target.read_bytes() == data
    written = [c[1] for c in kinds(session, "write_file")]
    assert len(written) == 1 and written[0].startswith(ctx.state.task_workdir + "/.stage/")
    assert not list((Path(ctx.state.task_workdir) / ".stage").glob("*"))
    assert os.listdir(target.parent) == ["model.bin"]  # nothing else in the deliverable folder
    # a transfer that fails leaves the previous version untouched, and no staging file
    real = session.write_file

    async def cut_short(path, payload, append=False):
      await real(path, bytes(payload)[:100], append)
      raise taskbridge.TaskError("the connection to the container dropped")

    session.write_file = cut_short
    with pytest.raises(bridge.TaskIOError, match="dropped"):
      await io.write_bytes("deliverables/model.bin", blob(60_000, 2))
    assert target.read_bytes() == data
    assert not list((Path(ctx.state.task_workdir) / ".stage").glob("*"))

  run(main())


# ------------------------------------------------------------- stat, sha
def test_stat_exists_sha256(ctx):
  io, session = ctx.io, ctx.session
  work = Path(ctx.workdir)
  (work / "f.txt").write_bytes(b"12345")
  (work / "dir one").mkdir()
  os.symlink("f.txt", work / "link")
  os.symlink("gone", work / "dangling")
  os.mkfifo(work / "pipe")

  async def main():
    st = await io.stat("f.txt")
    assert st["size"] == 5 and st["is_file"] and not st["is_dir"] and not st["is_link"]
    assert abs(st["mtime"] - time.time()) < 100 and st["stamp"]
    d = await io.stat(str(work / "dir one"))
    assert d["is_dir"] and not d["is_file"]
    ln = await io.stat("link")
    assert ln["is_link"] and ln["is_file"] and ln["size"] == 5
    other = await io.stat("pipe")
    assert other is not None and not other["is_file"] and not other["is_dir"]
    assert await io.stat("dangling") is None
    assert await io.stat("missing") is None
    assert await io.exists("f.txt") and await io.exists("dir one") and not await io.exists("missing")
    assert await io.sha256("f.txt") == hashlib.sha256(b"12345").hexdigest()
    assert await io.sha256("link") == hashlib.sha256(b"12345").hexdigest()
    assert await io.sha256("missing") is None and await io.sha256("dir one") is None
    session.fail_next["exec"] = 1  # one hiccup is retried
    assert (await io.stat("f.txt"))["size"] == 5
    session.fail_next["exec"] = 2  # no answer at all: None, and the event says so
    assert await io.stat("f.txt") is None

  run(main())
  stats = [e for e in events(ctx) if e.get("op") == "stat"]
  assert stats[-1]["ok"] is False and stats[-2]["ok"] is True


# ------------------------------------------------------------------ find
ODD_NAMES = ["plain.txt", "with space.txt", "tab\there.txt", "new\nline.txt", "ünï©ode.txt",
             "-dash.txt", "quote'\"$x.txt", "sub dir/inner one.txt", "sub dir/deep/er/file.bin"]


def make_tree(root: Path):
  for name in ODD_NAMES:
    p = root / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"x" * (len(name) + 1))
  os.symlink("plain.txt", root / "a link")


def test_find_with_odd_filenames(ctx):
  io = ctx.io
  root = Path(ctx.workdir) / "tree"
  make_tree(root)

  async def main():
    found = await io.find("tree")
    by_path = {e["path"]: e for e in found}
    for name in ODD_NAMES:
      entry = by_path[str(root / name)]
      assert entry["type"] == "f" and entry["size"] == len(name) + 1 and entry["mtime"] > 1_600_000_000
    assert by_path[str(root / "sub dir")]["type"] == "d"
    assert by_path[str(root / "a link")]["type"] == "l"
    assert str(root) not in by_path  # the root itself is not listed
    assert len(found) == len(ODD_NAMES) + 4 and not found.truncated
    assert [e["path"] for e in found] == sorted(by_path)
    shallow = await io.find(str(root), max_depth=1)
    assert {Path(e["path"]).name for e in shallow} == {
        "plain.txt", "with space.txt", "tab\there.txt", "new\nline.txt", "ünï©ode.txt", "-dash.txt",
        "quote'\"$x.txt", "sub dir", "a link"}
    capped = await io.find("tree", limit=5)
    assert len(capped) == 5 and capped.truncated
    assert all(e["path"].count("/") == str(root).count("/") + 1 for e in capped)  # shallowest kept
    pruned = await io.find("tree", prune=("deep",))
    names = {e["path"] for e in pruned}
    assert str(root / "sub dir/deep") in names and str(root / "sub dir/deep/er") not in names
    os.symlink(root, Path(ctx.workdir) / "tree link")  # a link to a directory is entered
    linked = await io.find("tree link", max_depth=1)
    assert str(Path(ctx.workdir) / "tree link" / "plain.txt") in {e["path"] for e in linked}
    assert len(linked) == len(shallow)
    missing = await io.find("no such dir")
    assert missing == [] and missing.error == "no such directory"
    # tools without `find -printf` (busybox) give the same listing
    assert io._find_printf is True  # pylint: disable=protected-access
    io._find_printf = False  # pylint: disable=protected-access
    plain = await io.find("tree")
    assert [(e["path"], e["type"], e["size"]) for e in plain] == [
        (e["path"], e["type"], e["size"]) for e in found]

  run(main())


def test_find_long_listing_goes_through_a_file(ctx):
  io, session = ctx.io, ctx.session
  root = Path(ctx.workdir) / "many"
  root.mkdir()
  for i in range(1500):
    (root / f"file-with-a-rather-long-name-to-fill-the-listing-{i:05d}.dat").write_bytes(b"")

  async def main():
    found = await io.find("many")
    assert len(found) == 1500 and not found.truncated
    assert len(kinds(session, "read_file")) == 1  # the listing came through read_file
    assert not list(Path(ctx.state.task_workdir).glob(".find-*"))
    capped = await io.find("many", limit=100)
    assert len(capped) == 100 and capped.truncated
    assert all(len(c[1]) < 200_000 for c in session.calls)

  run(main())


# ---------------------------------------------------------------- mirror
def test_mirror_hit_miss_refresh(ctx):
  io, session = ctx.io, ctx.session
  target = Path(ctx.workdir) / "docs" / "spec v1.txt"
  target.parent.mkdir()
  target.write_bytes(b"first")

  async def main():
    local = await io.local_copy("docs/spec v1.txt")
    assert local == Path(ctx.state.mirror) / str(target).lstrip("/")
    assert local.read_bytes() == b"first" and len(kinds(session, "read_file")) == 1
    assert await io.local_copy(str(target)) == local  # hit, by absolute path too
    assert len(kinds(session, "read_file")) == 1
    target.write_bytes(b"second!")  # the size changed
    assert (await io.local_copy("docs/spec v1.txt")).read_bytes() == b"second!"
    assert len(kinds(session, "read_file")) == 2
    target.write_bytes(b"third!!")  # same size, later mtime
    os.utime(target, (time.time() + 50, time.time() + 50))
    assert (await io.local_copy("docs/spec v1.txt")).read_bytes() == b"third!!"
    assert len(kinds(session, "read_file")) == 3
    await io.local_copy("docs/spec v1.txt", refresh=True)
    assert len(kinds(session, "read_file")) == 4
    local.unlink()  # a lost local file is fetched again
    assert (await io.local_copy("docs/spec v1.txt")).read_bytes() == b"third!!"
    # writing through TaskIO refreshes the copy
    await io.write_bytes("docs/spec v1.txt", b"fourth")
    assert (await io.local_copy("docs/spec v1.txt")).read_bytes() == b"fourth"
    with pytest.raises(bridge.TaskIOError, match="no such file"):
      await io.local_copy("docs/none.txt")
    with pytest.raises(bridge.TaskIOError, match="directory"):
      await io.local_copy("docs")
    # concurrent requests for one file make one transfer
    (Path(ctx.workdir) / "c.bin").write_bytes(blob(1000))
    before = len(kinds(session, "read_file"))
    copies = await asyncio.gather(*[io.local_copy("c.bin") for _ in range(8)])
    assert len(set(copies)) == 1 and len(kinds(session, "read_file")) == before + 1

  run(main())
  hits = [e.get("hit") for e in events(ctx) if e.get("op") == "mirror" and e["ok"]]
  assert hits[:3] == [False, True, False]


def test_mirror_eviction_and_size_cap(tmp_path, monkeypatch):
  monkeypatch.setenv("HOME", str(tmp_path / "home"))
  ctx = fakes.make_ctx(tmp_path, mirror_cap_mb=1)
  io, session = ctx.io, ctx.session
  work = Path(ctx.workdir)
  for name in "abcd":
    (work / f"{name}.bin").write_bytes(blob(400_000, ord(name)))
  (work / "huge.bin").write_bytes(b"\0" * (1_048_577))

  async def main():
    a = await io.local_copy("a.bin")
    b = await io.local_copy("b.bin")
    assert a.is_file() and b.is_file()
    await io.local_copy("a.bin")  # a is now the most recently used
    c = await io.local_copy("c.bin")  # 1.2 MB would not fit: b goes
    assert a.is_file() and c.is_file() and not b.exists()
    d = await io.local_copy("d.bin")
    assert d.is_file() and c.is_file() and not a.exists()
    total = sum(p.stat().st_size for p in Path(ctx.state.mirror).rglob("*") if p.is_file())
    assert total <= 1 << 20
    reads = len(kinds(session, "read_file"))
    assert (await io.local_copy("b.bin")).read_bytes() == blob(400_000, ord("b"))  # fetched again
    assert len(kinds(session, "read_file")) == reads + 1
    with pytest.raises(bridge.TaskIOError, match="over the 1 MB local cache"):
      await io.local_copy("huge.bin")
    assert len(kinds(session, "read_file")) == reads + 1  # refused before any transfer

  run(main())
  assert any(e.get("op") == "mirror_evict" for e in events(ctx))


def test_mirror_file_replaced_by_directory(ctx):
  io = ctx.io
  work = Path(ctx.workdir)
  (work / "thing").write_bytes(b"a file")

  async def main():
    assert (await io.local_copy("thing")).read_bytes() == b"a file"
    (work / "thing").unlink()
    (work / "thing").mkdir()
    (work / "thing" / "inner.txt").write_bytes(b"inside")
    assert (await io.local_copy("thing/inner.txt")).read_bytes() == b"inside"
    shutil.rmtree(work / "thing")
    (work / "thing").write_bytes(b"a file again")
    assert (await io.local_copy("thing")).read_bytes() == b"a file again"

  run(main())


# --------------------------------------------------------------- workdir
def test_ensure_task_workdir_fallback_order(tmp_path, monkeypatch):
  home = tmp_path / "home"
  home.mkdir()
  blocker = tmp_path / "blocker"
  blocker.write_text("a file, so nothing can be created under it")
  monkeypatch.setenv("HOME", str(home))
  monkeypatch.setattr(bridge, "WORKDIR_FALLBACK", str(tmp_path / "vartmp" / "ple"))

  def fresh(name, task_workdir):
    c = fakes.make_ctx(tmp_path / name)
    c.cfg.task_workdir = task_workdir
    return c

  async def main():
    # 1. the configured directory
    c = fresh("one", str(tmp_path / "cfg dir" / "ple"))
    assert await c.io.ensure_task_workdir() == str(tmp_path / "cfg dir" / "ple")
    assert c.state.task_workdir == str(tmp_path / "cfg dir" / "ple") and c.io.task_workdir_writable
    assert (tmp_path / "cfg dir" / "ple").is_dir() and not os.listdir(tmp_path / "cfg dir" / "ple")
    assert await c.io.ensure_task_workdir() == c.state.task_workdir  # idempotent: one exec
    assert len(kinds(c.session, "exec")) == 1
    # 2. $HOME/.ple-work
    c = fresh("two", str(blocker / "ple"))
    assert await c.io.ensure_task_workdir() == str(home / ".ple-work")
    # 3. /var/tmp/ple (patched to a temp path here)
    monkeypatch.setenv("HOME", str(blocker / "home"))
    c = fresh("three", str(blocker / "ple"))
    assert await c.io.ensure_task_workdir() == str(tmp_path / "vartmp" / "ple")
    # 4. <workdir>/.ple-work as the last resort
    monkeypatch.setattr(bridge, "WORKDIR_FALLBACK", str(blocker / "var"))
    c = fresh("four", str(blocker / "ple"))
    assert await c.io.ensure_task_workdir() == os.path.join(c.workdir, ".ple-work")
    # nowhere: no raise, the configured path is kept and flagged, and the next call retries
    c = fresh("five", str(blocker / "ple"))
    in_the_way = Path(c.workdir) / ".ple-work"
    in_the_way.write_text("a file where the last resort would go")
    assert await c.io.ensure_task_workdir() == str(blocker / "ple")
    assert not c.io.task_workdir_writable and c.state.task_workdir == str(blocker / "ple")
    in_the_way.unlink()
    assert await c.io.ensure_task_workdir() == os.path.join(c.workdir, ".ple-work")
    assert c.io.task_workdir_writable
    # a container that does not answer is not a reason to raise either
    c = fresh("six", str(tmp_path / "six dir"))
    c.session.fail_next["exec"] = 1
    assert await c.io.ensure_task_workdir() == str(tmp_path / "six dir")
    assert not c.io.task_workdir_writable
    assert await c.io.ensure_task_workdir() == str(tmp_path / "six dir") and c.io.task_workdir_writable

  run(main())


def test_ensure_task_workdir_concurrent_callers_share_one_probe(ctx):
  async def main():
    dirs = await asyncio.gather(*[ctx.io.ensure_task_workdir() for _ in range(10)])
    assert len(set(dirs)) == 1 and len(kinds(ctx.session, "exec")) == 1

  run(main())


# ---------------------------------------------------------------- remove
def test_remove_is_restricted(ctx):
  io = ctx.io
  work = Path(ctx.workdir)
  (work / "junk.txt").write_text("x")
  (work / "keep").mkdir()
  (work / "keep" / "k.txt").write_text("x")

  async def main():
    wd = await io.ensure_task_workdir()
    assert await io.remove("junk.txt") and not (work / "junk.txt").exists()
    assert await io.remove("already gone.txt")
    assert not await io.remove("keep") and (work / "keep" / "k.txt").exists()  # a directory stays
    with pytest.raises(bridge.TaskIOError):
      await io.remove("keep", recursive=True)  # outside the task workdir
    for bad in ("/", ctx.workdir, wd, "."):
      with pytest.raises(bridge.TaskIOError):
        await io.remove(bad, recursive=True)
    await io.write_bytes(f"{wd}/scratch/a/b.txt", b"1")
    assert await io.remove(f"{wd}/scratch", recursive=True) and not Path(wd, "scratch").exists()
    (work / "star").mkdir()
    (work / "star" / "a.txt").write_text("x")
    assert await io.remove("star/*")  # no globbing: nothing matched, nothing removed
    assert (work / "star" / "a.txt").exists()

  run(main())


# ------------------------------------------------------------------ http
def test_http_passthrough_and_errors(tmp_path, monkeypatch):
  monkeypatch.setenv("HOME", str(tmp_path / "home"))
  stub = fe.McpStub({"echo": lambda args: "said " + str(args.get("text"))}).start()
  try:
    ctx = fakes.make_ctx(tmp_path, mcp_servers=[stub.server])
    io = ctx.io

    async def main():
      body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode()
      reply = await io.http(stub.url, headers={"Content-Type": "application/json"}, body=body)
      assert reply["status"] == 200 and b'"echo"' in reply["body"] and not reply["truncated"]
      with pytest.raises(bridge.TaskIOError, match="not one of the task's MCP servers"):
        await io.http("http://127.0.0.1:9/elsewhere")
      ctx.session.fail_next["http"] = 1
      with pytest.raises(bridge.TaskIOError):
        await io.http(stub.url, body=body)
      await asyncio.gather(*[io.http(stub.url, headers={"Content-Type": "application/json"}, body=body)
                             for _ in range(20)])
      assert ctx.session.max_inflight <= 6

    run(main())
  finally:
    stub.stop()


# ---------------------------------------------------------------- events
def test_events_carry_digests_not_content(ctx):
  io = ctx.io
  secret = "TOP-SECRET-CONTENT-12345"

  async def main():
    await io.write_text("private name.txt", secret)
    await io.read_text("private name.txt")
    await io.sh(f"echo {secret}")
    await io.stat("private name.txt")
    await io.find(".")
    await io.local_copy("private name.txt")

  run(main())
  raw = (ctx.state.dir / "events.jsonl").read_text()
  assert secret not in raw and "private name" not in raw
  rows = [e for e in events(ctx) if e["kind"] == "io"]
  assert {"write", "read", "exec", "stat", "find", "mirror"} <= {e["op"] for e in rows}
  for e in rows:
    assert set(e) >= {"op", "path", "bytes", "dur", "ok"}
    assert len(e["path"]) == 12 and isinstance(e["bytes"], int)
  write = next(e for e in rows if e["op"] == "write")
  assert write["path"] == state_mod.digest("private name.txt") and write["bytes"] == len(secret)


# ---------------------------------------------- a container with few tools
def test_works_with_a_minimal_toolbox(tmp_path, monkeypatch):
  """No stat, no sha256sum, no dd, no `find -printf` user: the fallbacks carry."""
  toolbox = tmp_path / "bin"
  toolbox.mkdir()
  for tool in ("bash", "sh", "mkdir", "rm", "cat", "tail", "head", "wc", "tr", "find", "dirname",
               "base64", "date", "sleep"):
    found = shutil.which(tool)
    assert found, tool
    os.symlink(found, toolbox / tool)
  monkeypatch.setenv("PATH", str(toolbox))
  monkeypatch.setenv("HOME", str(tmp_path / "home"))
  monkeypatch.setattr(fakes, "MAX_READ", 64_000)
  monkeypatch.setattr(bridge, "PART_BYTES", 48_000)
  monkeypatch.setattr(bridge, "STAGE_OVER", 30_000)
  ctx = fakes.make_ctx(tmp_path)
  io = ctx.io
  io._find_printf = False  # pylint: disable=protected-access
  work = Path(ctx.workdir)
  data = blob(150_000)
  (work / "big.bin").write_bytes(data)
  make_tree(work / "tree")

  async def main():
    assert (await io.sh("command -v stat sha256sum dd shasum openssl; echo end")).output == "end\n"
    st = await io.stat("big.bin")
    assert st["size"] == 150_000 and st["is_file"] and st["mtime"] > 1_600_000_000
    assert await io.stat("missing") is None
    assert await io.read_bytes("big.bin") == data  # tail | head instead of dd
    assert await io.sha256("big.bin") == hashlib.sha256(data).hexdigest()  # hashed from a copy
    small = await io.write_bytes("out/small.bin", data[:5000])  # verified by reading back
    assert small["verified"] == "sha256"
    staged = await io.write_bytes("out/staged.bin", data[:40_000])
    assert staged["verified"] == "sha256" and (work / "out/staged.bin").read_bytes() == data[:40_000]
    found = await io.find("tree")
    assert {e["path"] for e in found} >= {str(work / "tree" / n) for n in ODD_NAMES}
    assert (await io.local_copy("big.bin")).read_bytes() == data

  run(main())


# ----------------------------------------------- on the wire (real Session)
def make_wire_io(session, tmp_path, **knobs):
  cfg = config_mod.load(path=str(tmp_path / "no_such_config.json"), env={})
  cfg.run_root = str(tmp_path / "run")
  cfg.task_workdir = str(tmp_path / "task_tmp" / "ple")
  for k, v in knobs.items():
    setattr(cfg, k, v)
  state = state_mod.RunState(session.task.get("session") or "wire", cfg.run_root)
  return bridge.TaskIO(session, cfg, state), cfg, state


def test_gate_covers_direct_session_users_on_the_wire(tmp_path):
  """30 concurrent calls, half through TaskIO and half straight on the Session
  (as taskbridge.Relay and MCPClient do): the evaluator never sees more than 6."""
  work = tmp_path / "task"
  work.mkdir()
  (work / "f.txt").write_text("data")
  seen = {}

  async def solve(session):
    io, _, _ = make_wire_io(session, tmp_path)
    jobs = []
    for i in range(30):
      if i % 3 == 0:
        jobs.append(session.exec(f"sleep 0.1; echo raw {i}"))
      elif i % 3 == 1:
        jobs.append(io.sh(f"sleep 0.1; echo io {i}"))
      else:
        jobs.append(session.read_file("f.txt"))
    out = await asyncio.gather(*jobs)
    seen["peak"] = io.peak_inflight
    info = await io.write_bytes("deliver/x.bin", blob(70_000))
    assert await io.read_bytes("deliver/x.bin") == blob(70_000)
    seen["found"] = [e["path"] for e in await io.find("deliver")]
    return f"ran {len(out)} calls; wrote {info['size']} bytes"

  result = run(fe.run_task(solve, work, timeout_sec=60))
  assert result.status == "done" and result.final_message == "ran 30 calls; wrote 70000 bytes"
  assert result.max_inflight <= 6 and result.stalls == 0 and result.malformed == 0
  assert 4 <= seen["peak"] <= 6
  assert seen["found"] == [str(work / "deliver" / "x.bin")]
  assert (work / "deliver" / "x.bin").read_bytes() == blob(70_000)


def test_chunked_read_and_staged_write_on_the_wire(tmp_path, monkeypatch):
  monkeypatch.setattr(bridge, "PART_BYTES", 48_000)
  monkeypatch.setattr(bridge, "STAGE_OVER", 30_000)
  work = tmp_path / "task"
  work.mkdir()
  data = blob(250_000)
  (work / "big.bin").write_bytes(data)
  seen = {}

  async def solve(session):
    io, _, state = make_wire_io(session, tmp_path)
    seen["read"] = await io.read_bytes("big.bin")
    seen["copy"] = (await io.local_copy("big.bin")).read_bytes()
    seen["write"] = await io.write_bytes("out/copy of big.bin", seen["read"][:60_000])
    seen["workdir"] = state.task_workdir
    seen["stat"] = await io.stat("out/copy of big.bin")
    return "ok"

  result = run(fe.run_task(solve, work, timeout_sec=60, max_read_bytes=64_000))
  assert result.status == "done" and result.malformed == 0 and result.stalls == 0
  assert seen["read"] == data and seen["copy"] == data
  assert seen["write"]["verified"] == "sha256" and seen["stat"]["size"] == 60_000
  assert (work / "out" / "copy of big.bin").read_bytes() == data[:60_000]
  assert seen["workdir"] == str(tmp_path / "task_tmp" / "ple")
  assert not list(Path(seen["workdir"], ".parts").glob("*"))
  assert not list(Path(seen["workdir"], ".stage").glob("*"))


def test_cancel_on_the_wire_propagates_and_done_arrives(tmp_path):
  work = tmp_path / "task"
  work.mkdir()

  async def solve(session):
    io, _, _ = make_wire_io(session, tmp_path)
    session.final_message = "partial summary"
    await io.sh("echo start")
    await io.sh("sleep 30")  # cut short by the cancel: Cancelled must come out of TaskIO
    return "never"

  result = run(fe.run_task(solve, work, timeout_sec=60, cancel_after=1.0))
  assert result.status == "timeout" and result.done_after_cancel
  assert result.final_message == "partial summary"
  assert result.cancel_to_done_sec < 3


# ------------------------------- against the kit's own relay (when present)
KIT_DIR = Path(os.environ.get("PLE_KIT_DIR", "/home/user/work/ple"))


def _kit_relay():
  """The competition kit's `kit.relay` (the real evaluator code), or None."""
  if not (KIT_DIR / "kit" / "relay.py").is_file():
    return None
  before, sys.dont_write_bytecode = sys.dont_write_bytecode, True  # the kit stays untouched
  sys.path.insert(0, str(KIT_DIR))
  try:
    from kit import relay as kit_relay  # pylint: disable=import-outside-toplevel,import-error
    return kit_relay
  except Exception:  # pylint: disable=broad-exception-caught
    return None
  finally:
    sys.path.remove(str(KIT_DIR))
    sys.dont_write_bytecode = before


class _LocalExecutor:
  """Stands in for the kit's DockerExecutor: the "container" is this machine."""

  async def exec(self, command, *, cwd, timeout_sec, user=None):  # pylint: disable=unused-argument
    proc = await asyncio.create_subprocess_exec(
        "bash", "-c", command, cwd=cwd, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, start_new_session=True)
    try:
      out, err = await asyncio.wait_for(proc.communicate(), timeout_sec)
    except BaseException:
      try:
        os.killpg(proc.pid, 9)
      except OSError:
        pass
      raise
    return proc.returncode, err.decode("utf-8", "replace") + out.decode("utf-8", "replace")

  async def upload(self, local, remote):
    await asyncio.to_thread(shutil.copyfile, local, remote)


def test_against_the_kits_real_relay(tmp_path, monkeypatch):
  """TaskIO's commands through the evaluator's real request handling."""
  kit_relay = _kit_relay()
  if kit_relay is None:
    pytest.skip("the competition kit is not on this machine")
  monkeypatch.setattr(bridge, "STAGE_OVER", 150_000)
  work = tmp_path / "task"
  work.mkdir()
  data = blob(10_300_000)  # just over one read
  (work / "big.bin").write_bytes(data)
  make_tree(work / "tree")
  seen = {}

  async def solve(session):
    io, _, state = make_wire_io(session, tmp_path)
    seen["workdir"] = (await io.ensure_task_workdir(), io.task_workdir_writable)
    seen["sh"] = await io.sh("echo hi; echo err >&2; exit 4")
    seen["stat"] = await io.stat("big.bin")
    seen["missing"] = await io.stat("nope")
    seen["sha"] = await io.sha256("big.bin")
    seen["read"] = await io.read_bytes("big.bin") == data
    seen["copy"] = (await io.local_copy("big.bin")).read_bytes() == data
    seen["small"] = await io.write_bytes("out dir/small.bin", b"bytes \xff\x00 here\n")
    seen["large"] = await io.write_bytes("out dir/large.bin", data[:400_000])
    found = await io.find("tree")
    seen["find"] = {e["path"] for e in found}
    seen["text"] = await io.read_text("tree/plain.txt", max_chars=4)
    seen["append"] = await io.append_text("tree/plain.txt", "++")
    seen["removed"] = (await io.remove("tree/plain.txt"), await io.exists("tree/plain.txt"))
    burst = await asyncio.gather(*[io.sh(f"sleep 0.2; echo {i}") for i in range(16)])
    seen["burst"] = [r.output for r in burst]
    seen["peak"] = io.peak_inflight
    seen["left"] = [p.name for d in (".parts", ".stage") for p in Path(state.task_workdir, d).glob("*")]
    return "summary for the graders"

  async def main():
    async with fe.harness(solve) as url:
      relay = kit_relay.Relay(_LocalExecutor(), workdir=str(work), agent_timeout_sec=120)
      ws = await relay.connect(url)
      return await relay.run(ws, "instruction")

  outcome = run(main())
  assert outcome.status == "completed" and outcome.final_message == "summary for the graders"
  assert outcome.malformed == 0 and not outcome.infra
  assert seen["workdir"] == (str(tmp_path / "task_tmp" / "ple"), True)
  assert seen["sh"] == bridge.ExecResult(4, "hi\nerr\n", False, False)
  assert seen["stat"]["size"] == len(data) and seen["stat"]["is_file"] and seen["missing"] is None
  assert seen["sha"] == hashlib.sha256(data).hexdigest()
  assert seen["read"] and seen["copy"]
  assert seen["small"]["verified"] == seen["large"]["verified"] == "sha256"
  assert (work / "out dir/small.bin").read_bytes() == b"bytes \xff\x00 here\n"
  assert (work / "out dir/large.bin").read_bytes() == data[:400_000]
  assert seen["find"] >= {str(work / "tree" / n) for n in ODD_NAMES}
  assert seen["text"] == "xxxx" and seen["append"] == len("plain.txt") + 3
  assert seen["removed"] == (True, False)
  assert seen["burst"] == [f"{i}\n" for i in range(16)] and seen["peak"] <= 6
  assert seen["left"] == []


# ------------------------------------------- regressions from the I/O review
def test_read_head_and_max_bytes_check_before_transfer(ctx, monkeypatch):
  io, session = ctx.io, ctx.session
  work = Path(ctx.workdir)
  data = blob(300_000)
  (work / "big.bin").write_bytes(data)
  (work / "small.bin").write_bytes(b"tiny")
  (work / "dir").mkdir()

  async def main():
    with pytest.raises(bridge.TaskIOError, match="over the 1000 bytes"):
      await io.read_bytes("big.bin", max_bytes=1000)
    assert kinds(session, "read_file") == []  # refused on the stat: nothing was transferred
    assert await io.read_head("big.bin", 1000) == data[:1000]  # in the exec reply
    assert kinds(session, "read_file") == []
    assert await io.read_head("big.bin", 200_000) == data[:200_000]  # through a part file
    reads = kinds(session, "read_file")
    assert len(reads) == 1 and "/.parts/" in reads[0][1]
    assert await io.read_head("small.bin", 1000) == b"tiny"
    assert await io.read_head("big.bin", 0) == b""
    assert await io.read_head("big.bin", 10**9) == data
    with pytest.raises(bridge.TaskIOError, match="no such file"):
      await io.read_head("nope.bin", 10)
    with pytest.raises(bridge.TaskIOError, match="directory"):
      await io.read_head("dir", 10)
    assert not list(Path(ctx.state.task_workdir, ".parts").glob("*"))
    # no writable place for the part file: one plain read gives the head
    monkeypatch.setattr(io, "task_workdir_writable", False)

    async def nowhere():
      return ctx.state.task_workdir

    monkeypatch.setattr(io, "ensure_task_workdir", nowhere)
    assert await io.read_head("big.bin", 200_000) == data[:200_000]

  run(main())


def test_read_bytes_default_cap_points_to_local_copy(ctx, monkeypatch):
  monkeypatch.setattr(bridge, "READ_BYTES_MAX", 100_000)
  monkeypatch.setattr(fakes, "MAX_READ", 64_000)
  monkeypatch.setattr(bridge, "PART_BYTES", 48_000)
  work = Path(ctx.workdir)
  data = blob(150_000)
  (work / "big.bin").write_bytes(data)
  (work / "ok.bin").write_bytes(data[:90_000])

  async def main():
    with pytest.raises(bridge.TaskIOError, match="local_copy"):
      await ctx.io.read_bytes("big.bin")
    with pytest.raises(bridge.TaskIOError, match="local_copy"):
      await ctx.io.read_text("big.bin")
    assert len(await ctx.io.read_text("big.bin", max_chars=100)) == 100  # only the head is needed
    assert await ctx.io.read_bytes("ok.bin") == data[:90_000]  # in parts, under the cap
    assert await ctx.io.read_bytes("big.bin", max_bytes=200_000) == data  # the caller's own limit
    assert (await ctx.io.local_copy("big.bin")).read_bytes() == data

  run(main())


def test_mirror_notices_kept_mtime_and_local_edits(ctx):
  io, session = ctx.io, ctx.session
  target = Path(ctx.workdir) / "data.csv"
  target.write_text("a,b\n1,2\n")

  async def main():
    local = await io.local_copy("data.csv")
    assert local.stat().st_mode & 0o222 == 0  # read-only for whoever is handed the path
    before = target.stat()
    time.sleep(0.02)
    target.write_text("a,b\n9,9\n")  # same size, and the old mtime put back (cp -p, rsync -t)
    os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert (await io.local_copy("data.csv")).read_text() == "a,b\n9,9\n"
    reads = len(kinds(session, "read_file"))
    assert (await io.local_copy("data.csv")).read_text() == "a,b\n9,9\n"
    assert len(kinds(session, "read_file")) == reads  # still a hit when nothing changed
    os.chmod(local, 0o644)
    time.sleep(0.02)
    local.write_text("a,b\n0,0\n")  # a consumer rewrote the cached copy, same size
    assert (await io.local_copy("data.csv")).read_text() == "a,b\n9,9\n"
    # a write through TaskIO replaces the read-only copy
    await io.write_bytes("data.csv", b"new")
    assert (await io.local_copy("data.csv")).read_bytes() == b"new"

  run(main())


def test_recursive_remove_does_not_follow_links_out_of_the_workdir(ctx):
  io = ctx.io
  work = Path(ctx.workdir)
  (work / "proj").mkdir()
  (work / "proj" / "keep.txt").write_text("deliverable")

  async def main():
    wd = await io.ensure_task_workdir()
    os.symlink(work, Path(wd, "lnk"))
    with pytest.raises(bridge.TaskIOError, match="outside"):
      await io.remove(f"{wd}/lnk/proj", recursive=True)
    assert (work / "proj" / "keep.txt").read_text() == "deliverable"
    assert await io.remove(f"{wd}/lnk", recursive=True)  # the link itself goes, not its target
    assert not Path(wd, "lnk").is_symlink() and (work / "proj" / "keep.txt").exists()
    Path(wd, "sub dir", "x").mkdir(parents=True)
    Path(wd, "sub dir", "x", "f").write_text("1")
    assert await io.remove(f"{wd}/sub dir", recursive=True) and not Path(wd, "sub dir").exists()
    assert await io.remove(f"{wd}/never there", recursive=True)

  run(main())


def test_cancelled_staged_write_leaves_no_staging_file(ctx, monkeypatch):
  monkeypatch.setattr(bridge, "STAGE_OVER", 30_000)
  io, session = ctx.io, ctx.session
  work = Path(ctx.workdir)
  real = session.write_file

  async def slow(path, data, append=False):
    size = await real(path, data, append=append)
    await asyncio.sleep(0.3)
    return size

  monkeypatch.setattr(session, "write_file", slow)

  async def main():
    wd = await io.ensure_task_workdir()
    task = asyncio.ensure_future(io.write_bytes("out.bin", blob(100_000)))
    await asyncio.sleep(0.1)
    assert list(Path(wd, ".stage").glob("*"))  # the staging file is there
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
      await task
    await asyncio.sleep(0.6)
    assert not list(Path(wd, ".stage").glob("*")) and not (work / "out.bin").exists()
    # cleanup_staging clears whatever else is left
    Path(wd, ".stage").mkdir(exist_ok=True)
    Path(wd, ".stage", "old").write_bytes(b"x")
    Path(wd, ".parts").mkdir(exist_ok=True)
    Path(wd, ".parts", "old.3").write_bytes(b"x")
    Path(wd, ".find-abc").write_bytes(b"x")
    Path(wd, "keep.txt").write_bytes(b"x")
    assert await io.cleanup_staging() is True
    assert sorted(p.name for p in Path(wd).iterdir()) == ["keep.txt"]

  run(main())


def test_cleanup_staging_without_a_workdir_is_a_no_op(ctx):
  async def main():
    assert await ctx.io.cleanup_staging() is True

  run(main())
  assert kinds(ctx.session, "exec") == []


def test_text_with_a_lone_surrogate_is_written(ctx):
  work = Path(ctx.workdir)

  async def main():
    info = await ctx.io.write_text("s.txt", "x\ud83dy")
    assert info["size"] == 3
    await ctx.io.append_text("s.txt", "\udc00z")
    await ctx.io.write_bytes("b.txt", "p\ud83dq")

  run(main())
  assert (work / "s.txt").read_bytes() == b"x?y?z" and (work / "b.txt").read_bytes() == b"p?q"


class _Clock:
  def __init__(self, left, hard_stop_sec=300.0):
    self._left, self.hard_stop_sec = left, hard_stop_sec

  def left(self):
    return self._left


def test_exec_ends_before_the_hard_stop_when_a_clock_is_set(ctx, monkeypatch):
  io, session = ctx.io, ctx.session
  seen = []

  async def fake_exec(command, timeout_sec=120):
    seen.append(timeout_sec)
    return {"type": "result", "exit_code": 0, "output": "", "truncated": False, "timed_out": False}

  monkeypatch.setattr(session, "exec", fake_exec)

  async def main():
    await io.sh("true", timeout=600)  # no clock: the task clock alone
    io.clock = _Clock(300 + 200 + bridge.EXEC_MARGIN_SEC)  # 200 s of work left before the hard stop
    await io.sh("true", timeout=600)
    await io.sh("true", timeout=45)
    io.clock = _Clock(300 + 10)  # nearly there: never under the floor
    await io.sh("true", timeout=600)
    io.clock = _Clock(120)  # past the hard stop (close phase): the request stands
    await io.sh("true", timeout=60)
    io.clock = _Clock(None)  # untimed
    await io.sh("true", timeout=600)
    io.clock = object()  # not a clock: ignored
    await io.sh("true", timeout=600)

  run(main())
  assert seen == [600, 200, 45, bridge.HARD_STOP_FLOOR_SEC, 60, 600, 600]


def test_infra_guard_dirs_refuse_reads(ctx):
  io, session = ctx.io, ctx.session
  work = Path(ctx.workdir)
  (work / "grader").mkdir()
  (work / "grader" / "answers.json").write_text("{}")
  (work / "grader2.txt").write_text("fine")
  (work / "docs").mkdir()
  (work / "docs" / "a.txt").write_text("project")

  async def main():
    assert await io.read_text("grader/answers.json") == "{}"  # no list: nothing is refused
    ctx.state.meta["infra_guard_dirs"] = [str(work / "grader") + "/", "", None, 7]
    calls = len(session.calls)
    for call in (lambda: io.read_bytes("grader/answers.json"), lambda: io.read_text(str(work / "grader/answers.json")),
                 lambda: io.read_head("docs/../grader/answers.json", 10), lambda: io.local_copy("grader/answers.json"),
                 lambda: io.read_bytes("grader")):
      with pytest.raises(bridge.TaskIOError, match="application/evaluation infrastructure: not a project file"):
        await call()
    assert len(session.calls) == calls  # refused before any request
    assert await io.read_text("grader2.txt") == "fine"  # a sibling with the same prefix is not inside
    assert await io.read_text("docs/a.txt") == "project"
    ctx.state.meta["infra_guard_dirs"] = ["grader"]  # relative to the task's workdir
    with pytest.raises(bridge.TaskIOError, match="not a project file"):
      await io.read_bytes("grader/answers.json")
    ctx.state.meta["infra_guard_dirs"] = None
    assert await io.read_text("grader/answers.json") == "{}"

  run(main())


def test_fake_session_exec_kills_its_command_on_cancel(tmp_path):
  session = fakes.FakeSession(tmp_path)

  async def main():
    task = asyncio.ensure_future(session.exec("(sleep 0.5; touch late.txt) & sleep 0.5; touch late2.txt"))
    await asyncio.sleep(0.15)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
      await task
    await asyncio.sleep(0.8)

  run(main())
  assert not (tmp_path / "late.txt").exists() and not (tmp_path / "late2.txt").exists()
  assert session.inflight == 0
