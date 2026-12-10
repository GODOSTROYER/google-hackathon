# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""End-to-end tests of the phase machine: the real orchestrator, agent loop,
model client, tools and prompts, against a scripted model (an HTTP server on
localhost) and a task container played by a temp folder. The last tests run
the same thing through the real WebSocket protocol."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fake_evaluator  # noqa: E402  pylint: disable=wrong-import-position
import fake_model  # noqa: E402
import fakes  # noqa: E402
import taskbridge  # noqa: E402
from fake_model import call, say, slow  # noqa: E402

from harness import model as model_mod  # noqa: E402
from harness import orchestrator  # noqa: E402
from harness.phases import common  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
MODEL = "claude-opus-5-5"


# ---------------------------------------------------------------------------
# the scripted model: one reply queue per role
# ---------------------------------------------------------------------------
def role_of(request: dict) -> str:
  """Which conversation a chat request belongs to, read from its tool list."""
  names = [t["function"]["name"] for t in request.get("tools") or []]
  if request.get("tool_choice") == "none":
    return "wrapup"
  if "write_file" in names:
    return "worker"
  if "submit_contract" in names:
    return "explorer"
  return "verifier"


class Script:
  """A fake-model policy: replies come from the queue of the asking role; an
  empty queue answers `default` (a callable gets the request)."""

  def __init__(self, default="done", **queues):
    self.queues = {k: list(v) for k, v in queues.items()}
    self.default = default
    self.seen: list = []

  def __call__(self, request, index):
    role = role_of(request)
    self.seen.append(role)
    queue = self.queues.get(role)
    if queue:
      return queue.pop(0)
    default = self.default.get(role, "done") if isinstance(self.default, dict) else self.default
    reply = default(request) if callable(default) else default
    return say(reply) if isinstance(reply, str) else reply

  def count(self, role):
    return self.seen.count(role)


class Rig:
  """One task: a temp task folder, a FakeSession, the scripted model."""

  def __init__(self, tmp_path, monkeypatch):
    self.tmp, self.monkeypatch = Path(tmp_path), monkeypatch
    self.task = self.tmp / "task"
    self.task.mkdir()
    self.ctx = None
    self.session = None
    self.fake = None
    self.elapsed = 0.0
    monkeypatch.setenv("PLE_RUN_ROOT", str(self.tmp / "run"))
    monkeypatch.setenv("PLE_TASK_WORKDIR", str(self.tmp / "task_tmp" / "ple"))
    for name in ("REASONING_EFFORT", "MAX_OUTPUT_TOKENS", "PLE_MAX_TURNS", "PLE_VERIFY_LOOP",
                 "PLE_PROMPT_VARIANT", "PLE_TOOL_SURFACE", "PLE_CONTEXT_WINDOW"):
      monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(common, "_BROKEN", {})
    real_build = orchestrator.build_ctx

    def capture(session):
      self.ctx = real_build(session)
      return self.ctx

    monkeypatch.setattr(orchestrator, "build_ctx", capture)
    # commands the fake task container is still running when a run is cut short
    # are ended by `reap` (a real evaluator kills them with the container)
    self.procs: list = []
    spawn = asyncio.create_subprocess_exec

    async def tracked(*args, **kwargs):
      proc = await spawn(*args, **kwargs)
      self.procs.append(proc)
      return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", tracked)

  async def reap(self):
    for proc in self.procs:
      if proc.returncode is None:
        try:
          proc.kill()
        except ProcessLookupError:
          pass
        await proc.wait()

  def path(self, rel):
    return str(self.task / rel)

  def read(self, rel):
    return (self.task / rel).read_text(encoding="utf-8")

  async def solve(self, script, instruction, timeout_sec=3600.0, before=None, during=None):
    """Runs `orchestrator.solve` once; `during(rig)` is an optional coroutine
    function started next to it (to cancel the task, for instance)."""
    async with fake_model.FakeModel(script) as fake:
      self.fake = fake
      self.monkeypatch.setattr(
          orchestrator, "make_model",
          lambda session, cfg, state: model_mod.ModelClient(
              session, cfg, state, client=fake_model.make_client(fake), model_name=MODEL))
      self.session = fakes.FakeSession(self.task, instruction, timeout_sec)
      if before is not None:
        before(self)
      side = asyncio.ensure_future(during(self)) if during is not None else None
      started = time.monotonic()
      try:
        message = await orchestrator.solve(self.session)
      finally:
        self.elapsed = time.monotonic() - started
        if side is not None:
          side.cancel()
          await asyncio.gather(side, return_exceptions=True)
        await self.reap()
      return message

  def run(self, script, instruction, **kw):
    return asyncio.run(self.solve(script, instruction, **kw))

  # ---- what a test reads back
  def phases(self):
    return self.ctx.state.meta.get("phases") or {}

  def failures(self, category=None):
    rows = self.ctx.state.failures
    return [r for r in rows if category is None or r.get("category") == category]

  def log_kinds(self):
    kinds = []
    for entry in self.session.logs:
      if isinstance(entry, str) and entry.startswith("{"):
        try:
          kinds.append(json.loads(entry).get("k"))
        except ValueError:
          pass
    return kinds


@pytest.fixture
def rig(tmp_path, monkeypatch):
  return Rig(tmp_path, monkeypatch)


def memo_contract(target, requirements=True):
  contract = {
      "task_type": "memo", "discipline": "electrical",
      "deliverables": [{"id": "D1", "path": target, "kind": "file", "format": "md",
                        "required_contents": ["Cable size"]}],
      "hard_constraints": [{"id": "H1", "statement": "voltage drop at most 3 %", "source": "brief",
                            "limit": "3 %", "check": "compute the drop"}],
  }
  if requirements:
    contract["requirements"] = [{"id": "Q1", "type": "content", "statement": "state the cable size",
                                 "hard": False, "check": "read the memo"}]
  return contract


MEMO = "# Cable memo\n\nCable size: 16 mm2.\nVoltage drop: 2.1 % (limit 3 %).\n"
MEMO_2 = MEMO + "Earthing conductor: 16 mm2.\n"
PLAN = "1. Compute the voltage drop (H1) and pick the cable size (Q1).\n2. Write the memo D1.\n"
SUMMARY = "The memo sizes the feeder at 16 mm2 with a 2.1 % voltage drop against the 3 % limit."


def staged_script(target, **over):
  """Scenario 1's script; `over` replaces or adds role queues."""
  queues = {
      "explorer": [call("submit_contract", contract=memo_contract(target)), say("Contract submitted."),
                   call("submit_plan", plan_md=PLAN), say("Plan stored.")],
      "worker": [call("write_file", path=target, content=MEMO),
                 call("ledger_constraint", id="H1", computed=2.1, limit=3.0, unit="%", status="pass"),
                 call("ledger_constraint", id="Q1", status="pass", note="the memo states 16 mm2"),
                 say("Wrote the memo: 16 mm2, drop 2.1 % against 3 %.")],
      "verifier": [say("PASS")],
      "wrapup": [say(SUMMARY)],
  }
  queues.update(over)
  return Script(**queues)


def brief(target):
  return f"Size the feeder cable and write a short memo to {target}. The voltage drop must not exceed 3 %."


def sensible(message):
  assert isinstance(message, str) and len(message.strip()) > 40
  assert "Traceback" not in message and "{" not in message[:5]
  assert len(message) <= 6000


# ---------------------------------------------------------------------------
# 1. the happy path
# ---------------------------------------------------------------------------
def test_happy_path_runs_every_phase_and_lists_the_deliverable(rig, capsys):
  target = rig.path("out/memo.md")
  script = staged_script(target)
  message = rig.run(script, brief(target))
  sensible(message)
  assert rig.read("out/memo.md") == MEMO
  assert message.startswith(SUMMARY)
  assert f"- {target} [md]: present, {len(MEMO)} bytes" in message
  assert "Hard constraints: 1 pass, 0 fail, 0 not checked, 0 assumed (of 1)." in message
  assert "MISSING" not in message
  assert rig.session.final_message == message
  state = rig.ctx.state
  assert state.deliverable_paths() == [target]
  assert state.plan_md.strip() == PLAN.strip()
  assert state.issues == [] and state.counters["repair_rounds"] == 0
  assert not state.red_rows()
  phases = rig.phases()
  assert list(phases) == ["probe", "contract", "plan", "build", "verify", "close", "failure_log"]
  assert all(phases[name]["ok"] for name in phases), phases
  # one fresh review, the worker and explorer conversations, one wrap-up call
  assert script.count("verifier") == 1 and script.count("wrapup") == 1
  assert script.count("explorer") == 4 and script.count("worker") == 4
  # harness files went to the harness folder of the task container, not next to the deliverable
  assert sorted(os.listdir(rig.task)) == ["out"] and os.listdir(rig.task / "out") == ["memo.md"]
  assert (rig.tmp / "task_tmp" / "ple" / "contract.json").is_file()
  # stdout carries the phase transitions and exactly one failure summary line
  out = capsys.readouterr().out
  lines = [ln for ln in out.splitlines() if ln.startswith("PHASE ")]
  assert [json.loads(ln[6:])["phase"] for ln in lines] == list(phases) + ["done"]
  summaries = [json.loads(ln[len("FAILURE_SUMMARY "):]) for ln in out.splitlines()
               if ln.startswith("FAILURE_SUMMARY ")]
  assert len(summaries) == 1
  assert summaries[0]["failures"] == 0 and summaries[0]["stopped_by"] == "done"
  assert summaries[0]["deliverables"] == {"contracted": 1, "present": 1}
  assert rig.log_kinds().count("failure_summary") == 1
  rows = [json.loads(ln) for ln in (Path(state.dir) / "failure_log.jsonl").read_text().splitlines()]
  assert len(rows) == 1 and rows[0]["summary"] is True  # no failure rows, only the closing summary
  # the verifier got read-only tools and never the worker's conversation
  review = [r for r in rig.fake.requests if role_of(r) == "verifier"][0]
  assert "write_file" not in json.dumps(review["tools"])
  assert "Wrote the memo" not in json.dumps(review["messages"])


# ---------------------------------------------------------------------------
# 2. a reviewer gap, one repair round, a clean second review
# ---------------------------------------------------------------------------
def test_verifier_gap_is_repaired_in_one_round(rig):
  target = rig.path("out/memo.md")
  gap = (f"1. [major] deliverable: {target} | location: end of the memo | problem: the memo omits the "
         "earthing conductor size | fix: add a line that states the earthing conductor size")
  script = staged_script(target, verifier=[say(gap), say("PASS")])
  script.queues["worker"] += [
      call("write_file", path=target, content=MEMO_2),
      say("G1 fixed: added the earthing conductor line; verified by reading the file back.")]
  message = rig.run(script, brief(target))
  sensible(message)
  assert rig.read("out/memo.md") == MEMO_2
  state = rig.ctx.state
  assert state.counters["repair_rounds"] == 1
  assert state.issues == []
  assert script.count("verifier") == 2
  assert f"present, {len(MEMO_2)} bytes" in message and "Open review items" not in message
  assert rig.phases()["verify"]["ok"] is False and rig.phases()["repair"]["ok"] is True
  record = state.meta["repair"]
  assert record == [{"round": 1, "listed": 1, "closed": 1, "open": 0, "regressions": 0, "reviewed": True,
                     "stop": "answer", "changed": True}]
  closed = [r for r in rig.failures("requirement_omitted") if r["recovered"]]
  assert len(closed) == 1 and closed[0]["stage"] == "review" and closed[0]["deliverable"] == "D1"
  # the repair turn went into the worker conversation and carried the gap, not a fresh brief
  repair_request = [r for r in rig.fake.requests if role_of(r) == "worker"][4]
  last_user = [m for m in repair_request["messages"] if m["role"] == "user"][-1]
  assert "earthing conductor" in json.dumps(last_user) and "G1" in json.dumps(last_user)
  kinds = rig.log_kinds()
  assert kinds.count("repair_round") == 1 and kinds.count("repair_result") == 1


def test_an_unrepaired_gap_is_reported_in_the_final_message(rig):
  target = rig.path("out/memo.md")
  gap = (f"1. [blocker] deliverable: {target} | location: line 4 | problem: the voltage drop exceeds the "
         "hard constraint | fix: choose a larger cable")
  script = staged_script(target, verifier=[say(gap), say(gap), say(gap)])
  script.queues["worker"] += [say("G1 not fixed: no larger cable is listed."), say("G1 not fixed.")]
  message = rig.run(script, brief(target))
  sensible(message)
  state = rig.ctx.state
  # the round closed nothing and changed nothing: no second round on the same evidence
  assert state.counters["repair_rounds"] == 1
  assert rig.phases()["repair"]["note"] == "repair stopped: the round closed no gap and changed nothing"
  assert len(state.issues) == 1 and state.issues[0]["severity"] == "blocker"
  assert "Open review items" in message and "voltage drop exceeds" in message
  assert any(r["category"] == "hard_constraint_breach" and not r["recovered"] for r in rig.failures())


# ---------------------------------------------------------------------------
# 3. the contract fallback chain
# ---------------------------------------------------------------------------
def test_contract_as_json_in_the_reply_is_adopted(rig):
  target = rig.path("out/memo.md")
  as_text = "Here is the contract.\n```json\n" + json.dumps(memo_contract(target)) + "\n```\n"
  script = staged_script(target)
  script.queues["explorer"] = [say(as_text), call("submit_plan", plan_md=PLAN), say("Plan stored.")]
  message = rig.run(script, brief(target))
  sensible(message)
  assert rig.ctx.state.deliverable_paths() == [target]
  assert rig.phases()["contract"]["note"] == "contract parsed from the reply text"
  assert [r["id"] for r in rig.ctx.state.ledger["constraints"]][0] == "H1"
  assert rig.read("out/memo.md") == MEMO and "present" in message


def test_contract_follow_up_turn_then_submission(rig):
  target = rig.path("out/memo.md")
  script = staged_script(target)
  script.queues["explorer"] = [say("I have read the brief and the inputs."),
                               call("submit_contract", contract=memo_contract(target)), say("Submitted."),
                               call("submit_plan", plan_md=PLAN), say("Plan stored.")]
  message = rig.run(script, brief(target))
  sensible(message)
  assert rig.phases()["contract"]["note"] == "contract submitted on the follow-up turn"
  assert rig.ctx.state.contract.get("notes") != "heuristic contract"
  follow = [r for r in rig.fake.requests if role_of(r) == "explorer"][1]
  assert "submit_contract" in json.dumps(follow["messages"][-1])


def test_no_contract_from_the_model_gives_the_heuristic_contract(rig):
  instruction = ("Read the load list and work out the total demand. Write the result to `out/report.md` "
                 "as a short note.")
  target = rig.path("out/report.md")
  script = Script(
      explorer=[say("I looked at the workspace."), say("There is nothing more to add.")],
      worker=[call("write_file", path=target, content="# Demand\n\nTotal demand: 42 kW.\n"),
              say("Wrote the note: total demand 42 kW.")],
      wrapup=[say("The note reports a total demand of 42 kW.")])
  message = rig.run(script, instruction)
  sensible(message)
  state = rig.ctx.state
  assert state.contract["notes"] == "heuristic contract"
  assert state.deliverable_paths() == [target]
  assert rig.phases()["contract"]["ok"] is False and rig.phases()["contract"]["note"] == "heuristic contract"
  # the first run and exactly one follow-up turn, then the plan: a guessed contract is never a "small task"
  assert script.count("explorer") == 3 and state.meta["trivial"] is False
  assert "plan" not in (state.meta.get("skipped") or {}) and "skipped" not in rig.phases()["plan"]
  assert rig.read("out/report.md").startswith("# Demand")
  assert f"- {target} [md]: present" in message
  rows = [r for r in rig.failures("requirement_omitted") if r["stage"] == "requirements"]
  assert len(rows) == 1 and rows[0]["recovered"] is True
  # the worker was told the guessed path
  first = [r for r in rig.fake.requests if role_of(r) == "worker"][0]
  assert target in json.dumps(first["messages"])


# ---------------------------------------------------------------------------
# 4. a phase that raises
# ---------------------------------------------------------------------------
def test_a_phase_that_raises_does_not_stop_the_pipeline(rig, monkeypatch):
  from harness.phases import plan  # pylint: disable=import-outside-toplevel

  async def boom(ctx, until):
    raise RuntimeError("plan exploded: secret text that must not reach the log")

  monkeypatch.setattr(plan, "run", boom)
  target = rig.path("out/memo.md")
  script = staged_script(target)
  script.queues["explorer"] = script.queues["explorer"][:2]
  message = rig.run(script, brief(target))
  sensible(message)
  assert rig.phases()["plan"] == {"ok": False, "stop": "error", "note": "raised RuntimeError",
                                  "sec": rig.phases()["plan"]["sec"]}
  assert all(rig.phases()[name]["ok"] for name in ("build", "verify", "close"))
  assert rig.read("out/memo.md") == MEMO and "present" in message
  rows = rig.failures("protocol_error")
  assert len(rows) == 1 and rows[0]["stage"] == "planning"
  assert "phase plan raised RuntimeError" in rows[0]["note"] and "secret" not in json.dumps(rows)
  assert "phase_error" in rig.log_kinds()
  assert "secret" not in json.dumps(rig.session.logs)


def test_a_crashed_pipeline_is_rescued_by_the_fallback_worker(rig, monkeypatch):
  async def boom(ctx):
    raise ValueError("pipeline exploded")

  monkeypatch.setattr(orchestrator, "pipeline", boom)
  target = rig.path("answer.txt")
  script = Script(worker=[call("write_file", path=target, content="42\n"), say("Wrote the answer 42.")],
                  wrapup=[say("The answer file holds 42.")])
  message = rig.run(script, f"Work out the answer and write it to {target}.")
  sensible(message)
  assert rig.read("answer.txt") == "42\n"
  assert list(rig.phases()) == ["fallback", "verify", "close"]
  assert target in message and "Files written" in message
  assert any("boom raised ValueError" in r["note"] for r in rig.failures("protocol_error"))


def test_a_crash_in_every_stage_still_returns_a_message(rig, monkeypatch):
  async def boom(ctx):
    raise ValueError("exploded")

  monkeypatch.setattr(orchestrator, "pipeline", boom)
  monkeypatch.setattr(orchestrator, "rescue", boom)
  message = rig.run(Script(), "Write the result to `out/r.md`.")
  sensible(message)
  assert len(rig.failures("protocol_error")) == 2
  assert rig.session.final_message == message


def test_a_build_that_dies_falls_back_to_a_plain_worker(rig, monkeypatch):
  from harness.phases import build  # pylint: disable=import-outside-toplevel

  async def boom(ctx, until):
    raise RuntimeError("build exploded")

  monkeypatch.setattr(build, "run", boom)
  target = rig.path("out/memo.md")
  script = staged_script(target)
  message = rig.run(script, brief(target))
  sensible(message)
  assert rig.phases()["build"]["stop"] == "error" and rig.phases()["fallback"]["ok"]
  assert rig.read("out/memo.md") == MEMO and "present" in message
  assert script.count("verifier") == 1  # the reviewer still looks at what the fallback built


# ---------------------------------------------------------------------------
# 5. the watchdog
# ---------------------------------------------------------------------------
def test_watchdog_returns_before_the_limit_when_the_model_hangs(rig):
  limit = 6.0
  script = Script(default=lambda request: slow(60, say("too late")))
  message = rig.run(script, "Write the result to `out/report.md`.", timeout_sec=limit)
  assert rig.elapsed < limit, rig.elapsed
  sensible(message)
  state = rig.ctx.state
  assert state.meta["stopped_by"] == "hard_stop" and rig.ctx.freeze.is_set()
  assert rig.session.final_message == message
  assert not (rig.task / "out").exists()
  # deterministic: built from state, with the guessed deliverable reported as missing or nothing claimed
  assert "MISSING" in message or "no file is known to have been written" in message
  assert any(r["category"] == "time_exhausted" for r in rig.failures())
  kinds = rig.log_kinds()
  assert "freeze" in kinds and "hard_stop" in kinds and kinds.count("failure_summary") == 1


def ticking():
  """A worker that never stops: a different harmless command every turn."""
  count = {"n": 0}

  def reply(request):
    count["n"] += 1
    return call("bash", command=f"echo tick {count['n']}")

  return reply


def warp_when(script, role, calls, seconds_left):
  """A side task: once `role` has asked `calls` times, the task clock jumps so
  that only `seconds_left` remain (the deadline moves, nothing sleeps)."""
  async def side(rig):
    while script.count(role) < calls:
      await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)
    rig.session.deadline = time.monotonic() + seconds_left

  return side


def test_hard_stop_reports_what_is_on_disk(rig, monkeypatch):
  """One hour limit (freeze at 540 s left, hard stop at 180 s left): the clock
  jumps to 100 s left while a model call hangs."""
  monkeypatch.setattr(orchestrator, "POLL_SEC", 0.05)
  target = rig.path("out/memo.md")
  script = staged_script(target)
  script.queues["worker"] = [call("write_file", path=target, content=MEMO), slow(60, say("too late"))]
  script.queues["wrapup"] = []
  script.default = lambda request: slow(60, say("too late"))
  message = rig.run(script, brief(target), during=warp_when(script, "worker", 2, 100.0))
  assert rig.elapsed < 8.0, rig.elapsed
  sensible(message)
  assert rig.read("out/memo.md") == MEMO
  assert rig.ctx.state.meta["stopped_by"] == "hard_stop" and rig.ctx.freeze.is_set()
  assert f"- {target} [md]: present, {len(MEMO)} bytes" in message
  # the hard constraint was never checked, and the message says so
  assert "1 not checked" in message and "- H1: voltage drop at most 3 %: not verified" in message
  assert rig.session.final_message == message
  assert "close" not in rig.phases()
  rows = rig.failures("time_exhausted")
  assert len(rows) == 1 and rows[0]["detected_by"] == "timeout" and rows[0]["recovered"] is False
  assert any(r["category"] == "constraint_missed" and r["requirement_id"] == "H1" for r in rig.failures())


def test_freeze_stops_the_build_and_the_rest_runs_without_new_work(rig, monkeypatch):
  """The clock jumps past the freeze threshold while the worker is still
  calling tools: the build wraps up, no reviewer and no repair start, the
  lint and the close run."""
  monkeypatch.setattr(orchestrator, "POLL_SEC", 0.05)
  target = rig.path("out/memo.md")
  script = staged_script(target)
  script.queues["worker"] = [call("write_file", path=target, content=MEMO)]
  script.queues["wrapup"] = []
  script.default = {"worker": ticking(), "wrapup": lambda request: say(SUMMARY)}
  message = rig.run(script, brief(target), during=warp_when(script, "worker", 4, 400.0))
  assert rig.elapsed < 10.0, rig.elapsed
  sensible(message)
  state, phases = rig.ctx.state, rig.phases()
  assert rig.ctx.freeze.is_set() and state.meta["stopped_by"] == "freeze"
  assert phases["build"]["stop"] in ("frozen", "wrap_up")  # the step's own window is over too
  assert phases["verify"]["stop"] == "lint_only" and phases["close"]["stop"] == "done"
  assert script.count("verifier") == 0
  assert "repair" not in phases or phases["repair"] == {"skipped": "frozen: closing"}
  assert message.startswith(SUMMARY)
  assert f"- {target} [md]: present, {len(MEMO)} bytes" in message and "1 not checked" in message
  rows = rig.failures("time_exhausted")
  assert len(rows) == 1 and rows[0]["recovered"] is True and rows[0]["stage"] == "closeout"
  assert "freeze" in rig.log_kinds() and "hard_stop" not in rig.log_kinds()


# ---------------------------------------------------------------------------
# 6. cancel
# ---------------------------------------------------------------------------
def test_cancel_mid_build_returns_promptly_with_a_message(rig):
  target = rig.path("out/memo.md")
  script = staged_script(target)
  script.queues["worker"] = [call("write_file", path=target, content=MEMO), call("bash", command="sleep 4")]
  marks = {}

  async def cancel_later(rig):
    while script.count("worker") < 2:
      await asyncio.sleep(0.02)
    await asyncio.sleep(0.3)  # the sleep is running in the task container now
    marks["at"] = time.monotonic()
    rig.session.cancelled.set()

  started = time.monotonic()
  message = rig.run(script, brief(target), during=cancel_later)
  took = time.monotonic() - marks["at"]
  assert took < 2.0, took
  assert time.monotonic() - started < 6.0
  sensible(message)
  assert rig.ctx.state.meta["stopped_by"] == "cancel"
  assert rig.read("out/memo.md") == MEMO
  assert f"- {target} [md]: present" in message
  assert rig.session.final_message == message
  assert "close" not in rig.phases()  # no phase ran after the cancel
  assert any(r["category"] == "time_exhausted" and r["stage"] == "protocol" for r in rig.failures())


def test_a_request_that_raises_cancelled_ends_the_run_with_a_message(rig):
  """The evaluator's cancel as the task I/O sees it: every request raises."""
  target = rig.path("out/memo.md")
  script = staged_script(target)
  script.queues["worker"] = [call("write_file", path=target, content=MEMO), call("bash", command="echo next")]

  def arm(rig):
    real = rig.session.exec

    async def exec_(command, timeout_sec=120):
      if command.endswith("echo next"):
        raise taskbridge.Cancelled()
      return await real(command, timeout_sec)

    rig.session.exec = exec_

  started = time.monotonic()
  message = rig.run(script, brief(target), before=arm)
  assert time.monotonic() - started < 5.0
  sensible(message)
  assert rig.ctx.state.meta["stopped_by"] == "cancel"
  assert f"- {target} [md]: present" in message


def test_handler_cancellation_leaves_the_message_and_propagates(rig):
  """taskbridge cancels the handler task 2 s after the evaluator's cancel: the
  best message must already be in `session.final_message`."""
  target = rig.path("out/memo.md")
  script = staged_script(target)
  script.queues["worker"] = [call("write_file", path=target, content=MEMO), call("bash", command="sleep 4")]

  async def go():
    async with fake_model.FakeModel(script) as fake:
      rig.monkeypatch.setattr(
          orchestrator, "make_model",
          lambda session, cfg, state: model_mod.ModelClient(
              session, cfg, state, client=fake_model.make_client(fake), model_name=MODEL))
      session = fakes.FakeSession(rig.task, brief(target), 3600.0)
      work = asyncio.ensure_future(orchestrator.solve(session))
      while script.count("worker") < 2:
        await asyncio.sleep(0.02)
      await asyncio.sleep(0.2)
      at = time.monotonic()
      work.cancel()
      with pytest.raises(asyncio.CancelledError):
        await work
      took = time.monotonic() - at
      await rig.reap()
      return session, took

  session, took = asyncio.run(go())
  assert took < 2.5, took
  assert f"- {target} [md]: present" in session.final_message
  assert rig.ctx.state.meta["stopped_by"] == "cancel"


# ---------------------------------------------------------------------------
# 7. the model budget runs out during the build
# ---------------------------------------------------------------------------
def test_budget_exhaustion_in_build_still_closes(rig, monkeypatch):
  monkeypatch.setenv("PLE_MAX_TURNS", "9")
  target = rig.path("out/memo.md")
  script = staged_script(target)
  script.queues["worker"] = [call("write_file", path=target, content=MEMO)]
  script.default = {"worker": lambda request: call("bash", command="echo again"),
                    "wrapup": lambda request: say(SUMMARY)}
  message = rig.run(script, brief(target))
  sensible(message)
  phases = rig.phases()
  assert phases["build"]["stop"] in ("budget", "turn_cap", "wrap_up"), phases["build"]
  assert phases["close"]["stop"] == "done" and "failure_log" in phases
  assert phases["verify"]["stop"] == "lint_only"
  assert script.count("verifier") == 0  # no reviewer once the budget is gone
  assert "repair" not in phases or "skipped" in phases["repair"]
  assert rig.read("out/memo.md") == MEMO
  assert f"- {target} [md]: present" in message and "1 not checked" in message
  assert len(rig.fake.requests) <= 9 + model_mod.ModelClient.RESERVE_CALLS
  assert rig.session.final_message == message


# ---------------------------------------------------------------------------
# 8. a smoke-sized task
# ---------------------------------------------------------------------------
def test_smoke_task_writes_the_file_in_a_few_calls(rig):
  instruction = (f"Create a file named `hello.txt` in the current working directory (`{rig.task}`) whose entire "
                 "content is the single line:\n\nHELLO\n\nDo not create any other files. When the file exists, "
                 "reply with the word done and stop.")
  target = rig.path("hello.txt")
  contract = {"task_type": "unknown", "discipline": "unknown",
              "deliverables": [{"id": "D1", "path": target, "kind": "file", "format": "txt"}]}
  script = Script(explorer=[call("submit_contract", contract=contract), say("Contract submitted.")],
                  worker=[call("write_file", path=target, content="HELLO\n"), say("done")])
  message = rig.run(script, instruction)
  assert rig.read("hello.txt").strip() == "HELLO"
  assert os.listdir(rig.task) == ["hello.txt"]  # nothing else in the workdir
  assert len(rig.fake.requests) == 4, script.seen
  assert rig.ctx.state.meta["trivial"] is True
  assert message.startswith("done") and f"- {target} [txt]: present, 6 bytes" in message
  phases = rig.phases()
  assert "skipped" in phases["plan"] and phases["verify"]["stop"] == "lint_only"
  assert "repair" not in phases and phases["close"]["ok"]
  assert rig.elapsed < 10.0


def test_smoke_task_without_a_contract_still_writes_the_file(rig):
  """The same task when the explorer says nothing useful: the heuristic
  contract names the file and the worker writes it."""
  instruction = (f"Create a file named `hello.txt` in the current working directory (`{rig.task}`) whose entire "
                 "content is the single line:\n\nHELLO\n\nDo not create any other files. When the file exists, "
                 "reply with the word done and stop.")
  target = rig.path("hello.txt")
  script = Script(worker=[call("write_file", path=target, content="HELLO\n"), say("done")])
  message = rig.run(script, instruction)
  assert rig.read("hello.txt").strip() == "HELLO"
  assert rig.ctx.state.deliverable_paths() == [target]
  assert f"- {target} [txt]: present" in message


# ---------------------------------------------------------------------------
# 9. optional modules missing
# ---------------------------------------------------------------------------
OPTIONAL = ("harness.tools.pyrun", "harness.tools.inventory", "harness.tools.readers", "harness.tools.writers",
            "harness.tools.linters", "harness.tools.ledger", "harness.tools.mcp")


def test_pipeline_runs_with_every_optional_tool_module_missing(rig, monkeypatch):
  for name in OPTIONAL:
    monkeypatch.setitem(sys.modules, name, None)  # importing it now raises ImportError
  target = rig.path("out/memo.md")
  as_text = "```json\n" + json.dumps(memo_contract(target, requirements=False)) + "\n```"
  script = Script(
      # no submit_contract tool exists: explorer and worker share one tool-less shape, told apart by the queue
      worker=[call("write_file", path=target, content=MEMO), say("Wrote the memo: 16 mm2.")],
      verifier=[say(as_text), say("Plan: compute, then write D1."), say("PASS")],
      wrapup=[say(SUMMARY)])
  message = rig.run(script, brief(target))
  sensible(message)
  assert rig.ctx.tools.names() == ["bash", "read_file", "write_file"]
  missing = {r["tool"] for r in rig.failures("missing_tool")}
  assert {"pyrun", "inventory", "readers", "writers", "linters", "ledger"} <= missing
  state = rig.ctx.state
  assert state.deliverable_paths() == [target]
  assert [r["id"] for r in state.ledger["constraints"]] == ["H1"]  # seeded by the built-in normaliser
  assert rig.read("out/memo.md") == MEMO
  assert f"- {target} [md]: present" in message
  assert "1 not checked" in message  # no ledger tool: the constraint stays unverified and is declared
  assert rig.phases()["close"]["ok"]


def test_pipeline_runs_without_the_prompts_module_and_without_a_model(rig, monkeypatch):
  monkeypatch.setitem(sys.modules, "harness.prompts", None)

  def no_model(session, cfg, state):
    raise RuntimeError("no model endpoint configured")

  async def go():
    rig.session = fakes.FakeSession(rig.task, "Write the result to `out/report.md`.", 3600.0)
    return await orchestrator.solve(rig.session)

  monkeypatch.setattr(orchestrator, "make_model", no_model)
  message = asyncio.run(go())
  sensible(message)
  assert rig.ctx.model is None
  assert rig.ctx.state.contract["notes"] == "heuristic contract"
  assert f"- {rig.path('out/report.md')} [md]: MISSING" in message
  phases = rig.phases()
  assert "skipped" in phases["build"] and phases["close"]["stop"] == "done"
  assert any(r["tool"] == "model" for r in rig.failures("missing_tool"))


def test_built_in_prompts_carry_the_task_when_the_prompts_module_is_missing(rig, monkeypatch):
  monkeypatch.setitem(sys.modules, "harness.prompts", None)
  target = rig.path("out/memo.md")
  script = staged_script(target)
  message = rig.run(script, brief(target))
  sensible(message)
  assert rig.read("out/memo.md") == MEMO and "present" in message
  first = rig.fake.requests[0]["messages"]
  assert first[0]["role"] == "system" and brief(target) in json.dumps(first)
  assert rig.phases()["close"]["ok"]


# ---------------------------------------------------------------------------
# configuration cells
# ---------------------------------------------------------------------------
def test_master_variant_runs_one_loop_then_lint_and_close(rig, monkeypatch):
  monkeypatch.setenv("PLE_PROMPT_VARIANT", "master")
  target = rig.path("out/memo.md")
  script = Script(worker=[call("write_file", path=target, content=MEMO), say("Wrote the memo.")],
                  wrapup=[say(SUMMARY)])
  message = rig.run(script, brief(target))
  sensible(message)
  phases = rig.phases()
  assert list(phases) == ["probe", "master", "verify", "repair", "close", "failure_log"]
  assert phases["repair"] == {"skipped": "this configuration has no repair round"}
  assert script.count("verifier") == 0 and script.count("explorer") == 0
  assert rig.read("out/memo.md") == MEMO and target in message


def test_verify_loop_none_skips_review_and_repair(rig, monkeypatch):
  monkeypatch.setenv("PLE_VERIFY_LOOP", "none")
  target = rig.path("out/memo.md")
  script = staged_script(target)
  message = rig.run(script, brief(target))
  sensible(message)
  assert script.count("verifier") == 0
  assert rig.phases()["verify"]["stop"] == "lint_only" and "present" in message


def test_self_check_reviews_in_the_worker_conversation(rig, monkeypatch):
  monkeypatch.setenv("PLE_VERIFY_LOOP", "self-check")
  target = rig.path("out/memo.md")
  script = staged_script(target)
  script.queues["worker"].append(say("PASS"))
  message = rig.run(script, brief(target))
  sensible(message)
  assert script.count("verifier") == 0 and script.count("worker") == 5
  assert rig.ctx.state.meta["verify"]["passed"] is True and rig.ctx.state.issues == []


def test_bash_surface_runs_with_the_three_plain_tools(rig, monkeypatch):
  monkeypatch.setenv("PLE_TOOL_SURFACE", "bash")
  target = rig.path("out/memo.md")
  as_text = json.dumps(memo_contract(target, requirements=False))
  script = Script(worker=[call("bash", command=f"mkdir -p {rig.task}/out && printf 'Cable size: 16 mm2\\n' > {target}"),
                          say("Wrote the memo with bash.")],
                  verifier=[say(as_text), say("Plan: write D1."), say("PASS")],
                  wrapup=[say(SUMMARY)])
  message = rig.run(script, brief(target))
  sensible(message)
  assert rig.ctx.tools.names() == ["bash", "read_file", "write_file"]
  assert rig.read("out/memo.md") == "Cable size: 16 mm2\n"
  assert f"- {target} [md]: present, 19 bytes" in message


# ---------------------------------------------------------------------------
# 10. the entry point
# ---------------------------------------------------------------------------
def test_selfcheck_exits_zero():
  env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
  done = subprocess.run([sys.executable, str(ROOT / "serve.py"), "--selfcheck"], cwd=str(ROOT), env=env,
                        capture_output=True, text=True, timeout=120, check=False)
  assert done.returncode == 0, done.stdout + done.stderr
  assert "selfcheck: ok" in done.stdout


def test_submission_files_are_consistent():
  import yaml  # pylint: disable=import-outside-toplevel
  from harness import config  # pylint: disable=import-outside-toplevel
  sub = yaml.safe_load((ROOT / "submission.yaml").read_text())
  assert set(sub) >= {"name", "model_api", "install", "serve"}
  assert "serve.py" in sub["serve"] and "--selfcheck" in sub["install"]
  knobs = json.loads((ROOT / "harness_config.json").read_text())
  assert knobs.pop("cell_id") == "default"
  assert knobs == config.Config().knobs()
  ignored = (ROOT / ".gitignore").read_text().split()
  assert ".venv/" in ignored and "requirements.in" not in ignored


# ---------------------------------------------------------------------------
# through the wire: the real WebSocket protocol and the real model client
# ---------------------------------------------------------------------------
@pytest.fixture
def wire(tmp_path, monkeypatch):
  rig = Rig(tmp_path, monkeypatch)
  for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
    monkeypatch.delenv(name, raising=False)
  monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
  monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
  monkeypatch.setenv("MODEL_NAME", MODEL)
  monkeypatch.setenv("OPENAI_API_KEY", "test-key")
  return rig


def test_wire_happy_path_ends_with_a_done_frame(wire, monkeypatch):
  target = wire.path("out/memo.md")
  script = staged_script(target)

  async def go():
    async with fake_model.FakeModel(script) as fake:
      monkeypatch.setenv("OPENAI_BASE_URL", fake.base_url)
      async with fake_evaluator.harness(orchestrator.solve) as url:
        evaluator = fake_evaluator.FakeEvaluator(url, wire.task, brief(target), timeout_sec=120.0)
        return await evaluator.run()

  result = asyncio.run(go())
  assert result.status == "done", (result.status, result.error_message)
  sensible(result.final_message)
  assert result.final_message.startswith(SUMMARY)
  assert f"- {target} [md]: present, {len(MEMO)} bytes" in result.final_message
  assert wire.read("out/memo.md") == MEMO
  assert result.malformed == 0 and result.max_inflight <= 8
  assert len(result.usage_frames) == len(script.seen)
  assert all(frame["model"] == MODEL for frame in result.usage_frames)
  assert any('"k": "failure_summary"' in text for text in result.logs)
  assert wire.ctx.state.counters["repair_rounds"] == 0


def test_wire_cancel_mid_build_still_sends_done(wire, monkeypatch):
  target = wire.path("out/memo.md")
  script = staged_script(target)
  script.queues["worker"] = [call("write_file", path=target, content=MEMO), call("bash", command="sleep 30")]

  async def go():
    async with fake_model.FakeModel(script) as fake:
      monkeypatch.setenv("OPENAI_BASE_URL", fake.base_url)
      async with fake_evaluator.harness(orchestrator.solve) as url:
        evaluator = fake_evaluator.FakeEvaluator(url, wire.task, brief(target), timeout_sec=120.0)

        async def cancel_when_building():
          while script.count("worker") < 2:
            await asyncio.sleep(0.02)
          await asyncio.sleep(0.3)
          evaluator.cancel()

        side = asyncio.ensure_future(cancel_when_building())
        try:
          return await evaluator.run()
        finally:
          side.cancel()
          await asyncio.gather(side, return_exceptions=True)

  result = asyncio.run(go())
  assert result.status == "timeout"
  assert result.done_after_cancel is True
  assert result.cancel_to_done_sec is not None and result.cancel_to_done_sec < 2.0, result.cancel_to_done_sec
  sensible(result.final_message)
  assert f"- {target} [md]: present" in result.final_message
  assert wire.read("out/memo.md") == MEMO
  assert wire.ctx.state.meta["stopped_by"] == "cancel"


def test_wire_task_with_an_app_server_reports_the_app_actions(wire, monkeypatch):
  received = []

  def update_record(arguments):
    received.append(arguments)
    return "record updated"

  stub = fake_evaluator.McpStub({"update_record": {
      "fn": update_record, "description": "Update the status of a record.",
      "inputSchema": {"type": "object", "required": ["record_id", "status"],
                      "properties": {"record_id": {"type": "string"}, "status": {"type": "string"}}}}}).start()
  target = wire.path("note.md")
  contract = {"deliverables": [{"id": "D1", "path": target, "kind": "file", "format": "md"}]}
  script = Script(
      explorer=[call("submit_contract", contract=contract), say("Contract submitted.")],
      worker=[fake_model.calls([("call_tool", {"name": "update_record",
                                               "arguments": {"record_id": "R-1", "status": "closed"}})]),
              call("write_file", path=target, content="# Note\n\nRecord R-1 was closed.\n"),
              say("Closed record R-1 in the app and wrote the note.")])
  instruction = f"Close record R-1 in the records app, then write a short note about it to {target}."

  async def go():
    async with fake_model.FakeModel(script) as fake:
      monkeypatch.setenv("OPENAI_BASE_URL", fake.base_url)
      async with fake_evaluator.harness(orchestrator.solve) as url:
        evaluator = fake_evaluator.FakeEvaluator(url, wire.task, instruction, timeout_sec=120.0,
                                                 mcp_servers=[stub.server])
        return await evaluator.run()

  try:
    result = asyncio.run(go())
  finally:
    stub.stop()
  assert result.status == "done", (result.status, result.error_message)
  assert received == [{"record_id": "R-1", "status": "closed"}]
  message = result.final_message
  sensible(message)
  assert message.startswith("Closed record R-1 in the app and wrote the note.")
  assert f"- {target} [md]: present" in message
  assert "App actions:" in message and "update_record" in message
  assert wire.ctx.mcp is not None and wire.ctx.tools.get("call_tool") is not None
