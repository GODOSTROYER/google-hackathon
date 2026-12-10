# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""Unit tests of the phase modules: the review parser, the gap list, the
contract fallbacks, the build reminders, repair bookkeeping, the final message,
the cleanup and the failure log. The full pipeline is in test_orchestrator.py."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fakes  # noqa: E402  pylint: disable=wrong-import-position
import taskbridge  # noqa: E402

from harness import orchestrator  # noqa: E402
from harness import tooling  # noqa: E402
from harness import tools  # noqa: E402
from harness.phases import build  # noqa: E402
from harness.phases import close  # noqa: E402
from harness.phases import common  # noqa: E402
from harness.phases import contract  # noqa: E402
from harness.phases import failure_log  # noqa: E402
from harness.phases import plan  # noqa: E402
from harness.phases import repair  # noqa: E402
from harness.phases import verify  # noqa: E402
from harness.phases.common import PhaseResult, StepResult  # noqa: E402


@pytest.fixture(autouse=True)
def _fresh_import_cache(monkeypatch):
  monkeypatch.setattr(common, "_BROKEN", {})


def make(tmp_path, instruction="Test task.", registry=True, **kw):
  ctx = fakes.make_ctx(tmp_path, instruction=instruction, **kw)
  ctx.state.task_workdir = str(Path(tmp_path) / "task_tmp" / "ple")
  ctx.tools = tools.build_registry(ctx) if registry else tooling.ToolRegistry()
  return ctx


def deliverable(ctx, rel, ident="D1", kind="file", **extra):
  path = os.path.join(ctx.workdir, rel)
  fmt = rel.rsplit(".", 1)[1] if "." in os.path.basename(rel) else ""
  ctx.state.contract.setdefault("deliverables", []).append(
      {"id": ident, "path": path, "kind": kind, "format": fmt, "required_contents": [], **extra})
  return path


def write(ctx, rel, text="x\n"):
  path = Path(ctx.workdir) / rel
  path.parent.mkdir(parents=True, exist_ok=True)
  path.write_text(text)
  return str(path)


def events(ctx, kind=None):
  path = Path(ctx.state.dir) / "events.jsonl"
  rows = [json.loads(ln) for ln in path.read_text().splitlines()] if path.exists() else []
  return [r for r in rows if kind is None or r.get("kind") == kind]


def with_model(ctx, monkeypatch):
  """A model is present and within budget; the agent loop itself is scripted."""
  ctx.model = object()
  monkeypatch.setattr(common, "budget_ok", lambda ctx: True)
  return ctx


def scripted_agent(monkeypatch, replies):
  """Replaces the guarded agent loop: each call pops a reply (text, stop) and
  may run a side effect first. Returns the list of recorded calls."""
  seen = []

  async def fake_run_agent(ctx, *, role, messages, tools, until, final=False, max_turns=None, on_turn=None):
    seen.append({"role": role, "messages": list(messages), "tools": [t.name for t in tools], "until": until,
                 "final": final, "max_turns": max_turns})
    reply = replies.pop(0) if replies else ("", "answer")
    if callable(reply):
      reply = await reply(ctx)
    text, stop = reply
    messages.append({"role": "assistant", "content": text})
    return StepResult(text, stop, 1, messages)

  monkeypatch.setattr(common, "run_agent", fake_run_agent)
  return seen


# ---------------------------------------------------------------------------
# the review parser
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("text", ["PASS", "pass", "**PASS**", "PASS.", "  PASS\n", "# PASS", "`PASS`",
                                  "PASS\n\nEvery deliverable opens and matches the brief."])
def test_pass_is_recognised(text):
  assert verify.parse_review(text, ["/w/out/a.md"]) == (True, [])


@pytest.mark.parametrize("text", ["PASSED with reservations: the table lacks units", "It does not pass.",
                                  "Mostly fine, pass on section 2 only"])
def test_prose_that_mentions_pass_is_a_finding_not_a_pass(text):
  passed, issues = verify.parse_review(text, [])
  assert passed is False and len(issues) == 1 and issues[0]["problem"]


def test_empty_review_gives_no_verdict():
  assert verify.parse_review("", ["/w/a.md"]) == (False, [])
  assert verify.parse_review("   \n", []) == (False, [])


def test_pipe_format_with_severity_tags():
  paths = ["/w/out/schedule.xlsx", "/w/out/memo.md"]
  text = (
      "1. [blocker] deliverable: /w/out/schedule.xlsx | location: sheet Feeders, row 7 | problem: feeder F-07 "
      "exceeds the hard constraint on voltage drop (3.4 % against 3 %) | fix: use the next cable size\n"
      "2. [major] deliverable: memo.md | location: section 3 | problem: the earthing section is missing | "
      "fix: add it\n"
      "3. [minor] deliverable: /w/out/memo.md | location: title | problem: typo in the title | fix: correct it\n")
  passed, issues = verify.parse_review(text, paths)
  assert passed is False and len(issues) == 3
  first, second, third = issues
  assert first["severity"] == "blocker" and first["deliverable"] == paths[0]
  assert first["location"] == "sheet Feeders, row 7" and first["fix"] == "use the next cable size"
  assert first["problem"].startswith("feeder F-07 exceeds") and first["category"] == "hard_constraint_breach"
  assert second["severity"] == "major" and second["deliverable"] == paths[1]  # matched by file name
  assert second["category"] == "requirement_omitted"
  assert third["severity"] == "minor"
  assert all(i["source"] == "verifier" and i["id"] == "" for i in issues)


def test_bare_pipe_format_and_decimal_numbers_do_not_split_items():
  paths = ["/w/out/calc.md"]
  text = ("1. /w/out/calc.md | section 2 | the load is taken as\n"
          "   2.5 kN where the brief gives 3.5 kN | recompute with 3.5 kN\n"
          "2) calc.md | table 1 | the totals do not add up | sum the column again\n")
  passed, issues = verify.parse_review(text, paths)
  assert not passed and len(issues) == 2
  assert "2.5 kN where the brief gives 3.5 kN" in issues[0]["problem"]
  assert issues[0]["fix"] == "recompute with 3.5 kN" and issues[0]["location"] == "section 2"
  assert issues[1]["category"] == "arithmetic_error" and issues[1]["deliverable"] == paths[0]


def test_labelled_multi_line_items():
  text = ("**1.** Severity: blocker\n"
          "   Deliverable: /w/out/model.ifc\n"
          "   Location: storey 2\n"
          "   Problem: the file does not exist\n"
          "   Fix: export the model to this path\n"
          "\n"
          "**2.** File: report.docx\n"
          "   Issue: no section on assumptions\n"
          "   Remedy: add the section\n")
  passed, issues = verify.parse_review(text, ["/w/out/model.ifc", "/w/out/report.docx"])
  assert not passed and len(issues) == 2
  assert issues[0]["severity"] == "blocker" and issues[0]["deliverable"] == "/w/out/model.ifc"
  assert issues[0]["problem"] == "the file does not exist" and issues[0]["fix"] == "export the model to this path"
  assert issues[0]["category"] == "deliverable_path_wrong"
  assert issues[1]["deliverable"] == "/w/out/report.docx" and issues[1]["fix"] == "add the section"
  assert issues[1]["problem"] == "no section on assumptions"


def test_bullets_and_g_ids_and_plain_prose():
  bullets = "Findings:\n- the drawing has no title block\n- cosmetic: the legend font differs\n"
  _, issues = verify.parse_review(bullets, [])
  assert [i["severity"] for i in issues] == ["major", "minor"]
  assert issues[0]["problem"] == "the drawing has no title block"
  _, issues = verify.parse_review("G1: the memo omits the summary\nG2 - units are missing in table 2\n", [])
  assert len(issues) == 2 and issues[1]["category"] == "unit_error"
  prose = "The schedule is corrupt and cannot be opened; nothing else could be checked."
  passed, issues = verify.parse_review(prose, [])
  assert not passed and len(issues) == 1  # never dropped, even when it cannot be itemised
  assert issues[0]["problem"] == prose and issues[0]["severity"] == "blocker"
  assert issues[0]["category"] == "deliverable_unparseable"


def test_pass_followed_by_numbered_gaps_is_not_a_pass():
  passed, issues = verify.parse_review("PASS\n1. the memo has no date\n", [])
  assert passed is False and len(issues) == 1


CHECK_REPORT = (
    "1. Existence and identity: pass. /w/out/s.xlsx exists, 14 kB.\n"
    "2. Structure: pass. All tabs present.\n"
    "3. Values: pass. Recomputed 40 rows, no mismatch.\n"
    "4. Hard constraints: pass. Minimum margin 4%.\n"
    "5. Objective: pass. 12% below the baseline.\n"
    "6. Coverage of the ask: pass.\n"
    "7. Grader reality: pass.\n"
    "8. Clock: 95 minutes remain; a repair round fits.\n")


@pytest.mark.parametrize("text", [
    CHECK_REPORT + "\nPASS", "PASS\n\n" + CHECK_REPORT, CHECK_REPORT, "**Result: PASS**", "Verdict: PASS",
    "Fixed the two gaps (H3 margin, missing heading) and re-read both files.\n\nPASS"])
def test_a_check_by_check_report_that_passes_is_a_pass(text):
  assert verify.parse_review(text, ["/w/out/s.xlsx"]) == (True, [])


def test_a_failing_check_in_a_check_report_is_the_only_gap():
  text = CHECK_REPORT.replace("4. Hard constraints: pass. Minimum margin 4%.",
                              "4. Hard constraints: FAIL. F-12 ampacity 180 A is below the 200 A limit.")
  for reply in (text, text + "\nPASS", "PASS\n" + text):
    passed, issues = verify.parse_review(reply, ["/w/out/s.xlsx"])
    assert passed is False and len(issues) == 1, reply
    assert "F-12" in issues[0]["problem"] and issues[0]["severity"] == "blocker"
  mixed = "1. Values: pass for 38 rows, but F-12 differs: 3.4 % against 2.9 %\n2. Structure: pass.\n"
  passed, issues = verify.parse_review(mixed, [])
  assert passed is False and len(issues) == 1 and "F-12" in issues[0]["problem"]
  passed, issues = verify.parse_review("1. the memo: passive voice hides who approved the change\n", [])
  assert passed is False and len(issues) == 1


def test_self_review_source_is_kept():
  _, issues = verify.parse_review("1. the total is wrong", [], source="self")
  assert issues[0]["source"] == "self"


# ---------------------------------------------------------------------------
# the gap list
# ---------------------------------------------------------------------------
def test_merge_orders_dedupes_numbers_and_caps():
  lint = [common.make_issue("the file is empty", severity="blocker", deliverable="/w/a.md"),
          common.make_issue("heading missing", severity="minor", deliverable="/w/a.md")]
  review = [common.make_issue("constraint H1 is breached", severity="blocker", source="verifier"),
            common.make_issue("The file is EMPTY!", severity="major", deliverable="/w/a.md", source="verifier"),
            common.make_issue("table lacks units", severity="major", source="verifier")]
  merged = common.merge_issues(lint, review)
  assert [i["id"] for i in merged] == ["G1", "G2", "G3", "G4"]
  assert [i["problem"] for i in merged] == ["the file is empty", "constraint H1 is breached", "table lacks units",
                                            "heading missing"]
  assert lint[0]["id"] == ""  # the inputs are not changed
  many = [common.make_issue(f"gap number {n}", source="verifier") for n in range(40)]
  capped = common.merge_issues(many)
  assert len(capped) == common.MAX_ISSUES == 15 and capped[-1]["id"] == "G15"
  assert common.merge_issues([], None) == []


def test_render_and_tally_and_clean():
  issues = common.merge_issues([common.make_issue("no title", deliverable="/w/a.md", location="page 1",
                                                  fix="add one", severity="minor")])
  # one renderer for the harness: the linters module's when importable, the built-in one as fallback
  rendered = common.render_issues(issues)
  assert "G1 [minor]" in rendered and "no title" in rendered and "add one" in rendered
  assert common.builtin_render_issues(issues) == "G1 [minor] /w/a.md | page 1 | no title | fix: add one"
  assert common.tally(issues, "severity") == {"minor": 1} and common.tally(issues, "source") == {"lint": 1}
  assert common.render_issues([]) == ""
  long = common.builtin_render_issues([common.make_issue("x" * 600) for _ in range(30)], max_chars=1000)
  assert long.endswith("[gap list cut]") and len(long) < 1100
  assert len(common.render_issues([common.make_issue("x" * 600) for _ in range(30)], max_chars=1000)) < 1100
  cleaned = common.clean_issues(["plain text", {"message": "from a linter", "severity": "BLOCKER",
                                                "category": "not_a_category"}, {"problem": ""}, 7, None])
  assert [c["problem"] for c in cleaned] == ["plain text", "from a linter"]
  assert cleaned[1]["severity"] == "blocker" and cleaned[1]["category"] == "requirement_omitted"


# ---------------------------------------------------------------------------
# verify
# ---------------------------------------------------------------------------
def test_existence_check_finds_missing_empty_folder_and_link(tmp_path):
  ctx = make(tmp_path, registry=False)
  missing = deliverable(ctx, "out/a.md", "D1")
  empty = deliverable(ctx, "out/b.csv", "D2")
  folder = deliverable(ctx, "out/c.json", "D3")
  link = deliverable(ctx, "out/d.txt", "D4")
  good = deliverable(ctx, "out/e.txt", "D5")
  a_dir = deliverable(ctx, "out/pack", "D6", kind="dir")
  write(ctx, "out/b.csv", "")
  os.makedirs(folder)
  os.makedirs(a_dir)
  write(ctx, "elsewhere.txt", "x")
  os.symlink(os.path.join(ctx.workdir, "elsewhere.txt"), link)
  write(ctx, "out/e.txt", "ok")
  issues = asyncio.run(verify.existence_issues(ctx))
  by_path = {i["deliverable"]: i for i in issues}
  assert set(by_path) == {missing, empty, folder, link}
  assert all(i["severity"] == "blocker" and i["source"] == "lint" for i in issues)
  assert by_path[missing]["category"] == "deliverable_path_wrong"
  assert by_path[empty]["category"] == "deliverable_unparseable"
  assert "symbolic link" in by_path[link]["problem"] and "folder" in by_path[folder]["problem"]
  assert ctx.state.deliverable_status[good]["exists"] is True and ctx.state.deliverable_status[good]["size"] == 2


def test_lint_falls_back_to_the_existence_check_when_the_linters_raise(tmp_path, monkeypatch):
  ctx = make(tmp_path)
  path = deliverable(ctx, "out/a.md")
  from harness.tools import linters  # pylint: disable=import-outside-toplevel

  async def boom(ctx, quick=False, budget_sec=120.0):
    raise RuntimeError("linter crashed on /secret/path")

  monkeypatch.setattr(linters, "run_linters", boom)
  issues = asyncio.run(verify.lint(ctx))
  assert [i["deliverable"] for i in issues] == [path] and issues[0]["severity"] == "blocker"
  rows = [f for f in ctx.state.failures if f["tool"] == "linters"]
  assert len(rows) == 1 and "secret" not in rows[0]["note"]


def test_verify_lint_only_stores_issues_and_makes_no_model_call(tmp_path, monkeypatch):
  ctx = make(tmp_path)
  path = deliverable(ctx, "out/a.md")
  seen = scripted_agent(monkeypatch, [])
  result = asyncio.run(verify.run(ctx, until=0.0, lint_only=True))
  assert seen == [] and result.stop == "lint_only" and result.ok is False
  assert ctx.state.issues and ctx.state.issues[0]["id"] == "G1" and ctx.state.issues[0]["deliverable"] == path
  assert ctx.state.meta["verify"]["passed"] is False and ctx.state.meta["verify"]["review"] == 0


def test_fresh_review_starts_a_new_conversation_with_read_only_tools(tmp_path, monkeypatch):
  ctx = make(tmp_path, instruction="Write the memo to out/a.md.")
  with_model(ctx, monkeypatch)
  path = deliverable(ctx, "out/a.md")
  write(ctx, "out/a.md", "# Memo\n\nBody text.\n")
  ctx.convos["worker"] = [{"role": "system", "content": "s"}, {"role": "user", "content": "WORKER-ONLY TEXT"}]
  seen = scripted_agent(monkeypatch, [(f"1. [major] deliverable: {path} | location: end | problem: no date | "
                                       "fix: add the date", "answer")])
  result = asyncio.run(verify.run(ctx, until=0.0))
  assert len(seen) == 1 and seen[0]["role"] == "verifier" and seen[0]["final"] is False
  assert "write_file" not in seen[0]["tools"] and "write_deliverable" not in seen[0]["tools"]
  assert "bash" in seen[0]["tools"] and "read_file" in seen[0]["tools"]
  sent = json.dumps(seen[0]["messages"])
  assert "WORKER-ONLY TEXT" not in sent and "Write the memo to out/a.md." in sent
  review = [i for i in ctx.state.issues if i["source"] == "verifier"]
  assert len(review) == 1 and review[0]["problem"] == "no date" and review[0]["deliverable"] == path
  assert result.ok is False and ctx.state.meta["verify"]["review"] == 1


def test_review_error_is_recorded_and_lint_issues_survive(tmp_path, monkeypatch):
  ctx = make(tmp_path)
  with_model(ctx, monkeypatch)
  deliverable(ctx, "out/a.md")

  async def boom(ctx, **kw):
    raise RuntimeError("agent exploded")

  monkeypatch.setattr(common, "run_agent", boom)
  result = asyncio.run(verify.run(ctx, until=0.0))
  assert result.stop == "error" and ctx.state.issues  # the missing file is still listed
  assert any(f["stage"] == "review" and f["category"] == "protocol_error" for f in ctx.state.failures)


# ---------------------------------------------------------------------------
# the contract phase
# ---------------------------------------------------------------------------
def test_candidate_paths_from_a_brief():
  brief = ("Review the drawings in /w/inputs/drawings/ and the load list `loads.xlsx`. Save the results to "
           "/w/outputs/schedule.xlsx and write a memo named `memo.md`. See /w for the rest. Use `pandas` and "
           "the value `3.5` from the brief.")
  found = contract.candidate_paths(brief, "/w")
  paths = [p for p, _, _ in found]
  assert "/w/outputs/schedule.xlsx" in paths and "/w/memo.md" in paths and "/w/loads.xlsx" in paths
  assert "/w" not in paths and "/w/pandas" not in paths and "/w/3.5" not in paths
  verbs = {p: verb for p, verb, _ in found}
  assert verbs["/w/outputs/schedule.xlsx"] is True and verbs["/w/memo.md"] is True
  assert contract.candidate_paths("", "/w") == []


def test_heuristic_prefers_paths_that_do_not_exist_yet(tmp_path):
  ctx = make(tmp_path, registry=False)
  w = ctx.workdir
  ctx.session.instruction = (f"Read the load list `loads.csv` and the spec {w}/inputs/spec.pdf. Write the "
                             f"schedule to {w}/outputs/schedule.csv and a memo to `memo.md`.")
  ctx.session.task["instruction"] = ctx.session.instruction
  write(ctx, "loads.csv", "a,b\n")
  write(ctx, "inputs/spec.pdf", "%PDF")
  result = asyncio.run(contract.heuristic(ctx))
  paths = [d["path"] for d in result["deliverables"]]
  assert paths == [f"{w}/outputs/schedule.csv", f"{w}/memo.md"]
  assert [d["id"] for d in result["deliverables"]] == ["D1", "D2"]
  assert [d["format"] for d in result["deliverables"]] == ["csv", "md"]
  assert result["notes"] == "heuristic contract"
  assert ctx.state.deliverable_status == {}  # probing candidates is not tracking deliverables


def test_heuristic_keeps_an_existing_file_only_in_an_output_folder(tmp_path):
  ctx = make(tmp_path, registry=False)
  w = ctx.workdir
  ctx.session.instruction = (f"Update the register at {w}/outputs/register.csv with the new rows. The source is "
                             f"{w}/data/source.csv.")
  write(ctx, "outputs/register.csv", "old\n")
  write(ctx, "data/source.csv", "src\n")
  result = asyncio.run(contract.heuristic(ctx))
  assert [d["path"] for d in result["deliverables"]] == [f"{w}/outputs/register.csv"]


def test_heuristic_falls_back_to_an_output_folder_from_the_inventory(tmp_path):
  ctx = make(tmp_path, registry=False)
  ctx.session.instruction = "Size the pump and report the result."
  ctx.state.inventory_md = f"Folders:\n- {ctx.workdir}/inputs (12 files)\n- {ctx.workdir}/outputs (empty)\n"
  ctx.state.contract["hard_constraints"] = [{"id": "H1", "statement": "NPSH margin", "limit": "1 m"}]
  result = asyncio.run(contract.heuristic(ctx))
  assert result["deliverables"] == [{
      "id": "D1", "path": f"{ctx.workdir}/outputs", "kind": "dir", "format": "", "required_contents": [],
      "layout": [], "template": None, "grading_surface": ""}]
  assert result["hard_constraints"][0]["id"] == "H1"  # what an earlier partial contract had is kept
  ctx.state.inventory_md = ""
  assert asyncio.run(contract.heuristic(ctx))["deliverables"] == []


def test_normalise_accepts_loose_shapes():
  out = contract.normalise({"contract": {
      "deliverables": ["out/a.md", {"file": "/w/out/b.xlsx", "required_contents": ["Sheet1", 2]},
                       {"path": "out/a.md"}, {"kind": "app_record"}, 7],
      "hard_constraints": ["drop under 3 %", {"id": "H9", "statement": "no clash", "limit": 0}],
      "requirements": ["state the size", {"statement": "name the standard", "hard": "yes", "value": 4}],
      "objective": "least cost"}}, "/w")
  assert [d["path"] for d in out["deliverables"]] == ["/w/out/a.md", "/w/out/b.xlsx", ""]
  assert out["deliverables"][1]["format"] == "xlsx" and out["deliverables"][1]["required_contents"] == ["Sheet1", "2"]
  assert out["deliverables"][2]["kind"] == "app_record"
  assert [h["id"] for h in out["hard_constraints"]] == ["H1", "H9"]
  assert out["hard_constraints"][0]["statement"] == "drop under 3 %"
  assert out["requirements"][0]["statement"] == "state the size" and out["requirements"][1]["hard"] is True
  assert out["objective"]["statement"] == "least cost" and out["objective"]["direction"] == "none"
  assert contract.normalise("nonsense", "/w")["deliverables"] == []
  assert contract.normalise(["a.txt"], "/w")["deliverables"][0]["path"] == "/w/a.txt"


def test_find_json_in_fenced_and_bare_text():
  assert contract.find_json('Here:\n```json\n{"deliverables": [{"path": "/w/a.md"}]}\n```\nDone.') == {
      "deliverables": [{"path": "/w/a.md"}]}
  assert contract.find_json('The contract is {"deliverables": []} as asked.') == {"deliverables": []}
  assert contract.find_json("no json here") is None and contract.find_json("") is None


def test_contract_phase_submitted_through_the_tool(tmp_path, monkeypatch):
  ctx = make(tmp_path, instruction="Write a memo.")
  target = os.path.join(ctx.workdir, "out/memo.md")

  async def submit(ctx):
    await ctx.tools.get("submit_contract").handler(ctx, {"contract": {
        "deliverables": [{"id": "D1", "path": target, "kind": "file", "format": "md"}],
        "hard_constraints": [{"id": "H1", "statement": "drop at most 3 %", "limit": "3 %", "check": "compute"}]}})
    return ("Submitted.", "answer")

  seen = scripted_agent(monkeypatch, [submit])
  result = asyncio.run(contract.run(ctx, until=0.0))
  assert result.ok and result.text == target and len(seen) == 1
  assert seen[0]["role"] == "explorer" and "write_file" not in seen[0]["tools"]
  assert ctx.convos["explorer"][0]["role"] == "system"
  rows = ctx.state.ledger["constraints"]
  assert [r["id"] for r in rows] == ["H1"] and rows[0]["status"] == "unknown"
  assert ctx.session.final_message == f"Work in progress: the deliverables are being written to: {target}."
  assert not ctx.state.failures


def test_contract_phase_fallback_chain_ends_in_the_heuristic(tmp_path, monkeypatch):
  ctx = with_model(make(tmp_path, instruction="Write the result to `out/result.json`."), monkeypatch)
  seen = scripted_agent(monkeypatch, [("I read everything.", "answer"), ("Nothing to add.", "answer")])
  result = asyncio.run(contract.run(ctx, until=0.0))
  assert len(seen) == 2 and seen[1]["max_turns"] == 2
  assert "submit_contract" in seen[1]["messages"][-1]["content"]  # the follow-up asks only for the contract
  assert result.ok is False and result.note == "heuristic contract"
  assert ctx.state.deliverable_paths() == [os.path.join(ctx.workdir, "out/result.json")]
  assert ctx.state.contract["notes"] == "heuristic contract"
  rows = [f for f in ctx.state.failures if f["stage"] == "requirements"]
  assert len(rows) == 1 and rows[0]["category"] == "requirement_omitted" and rows[0]["recovered"] is True


def test_contract_phase_parses_json_from_the_follow_up(tmp_path, monkeypatch):
  ctx = with_model(make(tmp_path, instruction="Write a memo."), monkeypatch)
  target = os.path.join(ctx.workdir, "memo.md")
  seen = scripted_agent(monkeypatch, [
      ("I read everything.", "answer"),
      ('{"deliverables": [{"path": "memo.md", "format": "md"}], "hard_constraints": ["at most 2 pages"]}',
       "answer")])
  result = asyncio.run(contract.run(ctx, until=0.0))
  assert len(seen) == 2 and result.ok and result.note == "contract parsed from the follow-up reply"
  assert ctx.state.deliverable_paths() == [target]
  assert [r["status"] for r in ctx.state.ledger["constraints"]] == ["unknown"]


def test_contract_phase_without_a_model_or_after_a_crash_still_gives_a_contract(tmp_path, monkeypatch):
  ctx = make(tmp_path, instruction="Write the result to `out/result.json`.")
  seen = scripted_agent(monkeypatch, [])
  result = asyncio.run(contract.run(ctx, until=0.0, use_model=False))
  assert seen == [] and result.stop == "skipped" and ctx.state.deliverable_paths()

  ctx = make(tmp_path / "second", instruction="Write the result to `out/result.json`.")

  async def boom(ctx, **kw):
    raise RuntimeError("explorer exploded")

  monkeypatch.setattr(common, "run_agent", boom)
  result = asyncio.run(contract.run(ctx, until=0.0))
  assert result.stop == "error" and ctx.state.contract["notes"] == "heuristic contract"
  assert ctx.state.deliverable_paths() == [os.path.join(ctx.workdir, "out/result.json")]
  assert set(ctx.state.contract) >= {"deliverables", "requirements", "hard_constraints", "objective"}


def test_contract_copy_is_never_written_into_a_deliverable_folder(tmp_path):
  ctx = make(tmp_path, registry=False)
  inside = Path(ctx.workdir) / "out"
  ctx.state.task_workdir = str(inside / "tmp")
  deliverable(ctx, "out", kind="dir")
  asyncio.run(contract._stash(ctx))  # pylint: disable=protected-access
  assert not (inside / "tmp" / "contract.json").exists()
  assert not (inside / "tmp" / "requirements.md").exists()
  ctx.state.task_workdir = str(Path(tmp_path) / "task_tmp" / "ple")
  asyncio.run(contract._stash(ctx))  # pylint: disable=protected-access
  assert json.loads((Path(tmp_path) / "task_tmp" / "ple" / "contract.json").read_text())["deliverables"]
  # the requirement ledger file the prompts name is rendered by the harness from the same contract
  ledger_md = (Path(tmp_path) / "task_tmp" / "ple" / "requirements.md").read_text()
  assert ctx.state.deliverable_paths()[0] in ledger_md and "Deliverables (1" in ledger_md


# ---------------------------------------------------------------------------
# plan
# ---------------------------------------------------------------------------
def test_plan_reply_text_is_taken_when_the_tool_was_not_called(tmp_path, monkeypatch):
  ctx = make(tmp_path)
  deliverable(ctx, "out/a.md")
  ctx.convos["explorer"] = common.conversation("system", "contract turn")
  seen = scripted_agent(monkeypatch, [("1. compute\n2. write D1", "answer")])
  result = asyncio.run(plan.run(ctx, until=0.0))
  assert result.ok and ctx.state.plan_md == "1. compute\n2. write D1"
  assert seen[0]["role"] == "explorer" and len(seen[0]["messages"]) == 3  # the same conversation, one more turn
  assert (Path(ctx.state.task_workdir) / "plan.md").read_text() == "1. compute\n2. write D1"


def test_plan_without_an_explorer_conversation_starts_one(tmp_path, monkeypatch):
  ctx = make(tmp_path)
  seen = scripted_agent(monkeypatch, [("", "error")])
  result = asyncio.run(plan.run(ctx, until=0.0))
  assert result.ok is False and ctx.state.plan_md == ""
  assert seen[0]["messages"][0]["role"] == "system"


# ---------------------------------------------------------------------------
# build: the per-turn reminders
# ---------------------------------------------------------------------------
class SteppedClock:
  """A clock whose remaining time the test sets."""

  def __init__(self, left, total=1000.0):
    self.now, self.task_total = left, total
    self.freeze_sec, self.hard_stop_sec = 150.0, 50.0

  def left(self):
    return self.now

  def minutes_left(self):
    return int(self.now // 60)

  def frozen(self):
    return self.now <= self.freeze_sec

  def must_stop(self):
    return self.now <= self.hard_stop_sec

  def can_start(self, until, min_step):
    return self.now - until >= min_step

  def stamp(self):
    return {"t": 0.0, "min_left": round(self.now / 60, 1)}

  def soft_floor(self):
    return 0.0

  def phase_until(self, phase):
    return {"close": self.hard_stop_sec}.get(phase, self.freeze_sec)


def test_hook_nudges_for_a_first_version_at_most_twice(tmp_path):
  ctx = make(tmp_path)
  path = deliverable(ctx, "out/a.md")
  ctx.clock = SteppedClock(1000.0)
  hook = build.Hook(ctx, until=400.0)  # a 600 s window
  assert asyncio.run(hook(ctx, 3, [])) is None  # nothing used yet
  ctx.clock.now = 800.0  # one third used
  assert asyncio.run(hook(ctx, 4, [])) is None
  ctx.clock.now = 780.0  # 37 % used
  first = asyncio.run(hook(ctx, 5, []))
  assert isinstance(first, str) and path in first
  assert asyncio.run(hook(ctx, 6, [])) is None  # the status is not re-checked every turn
  second = asyncio.run(hook(ctx, 10, []))
  assert isinstance(second, str) and path in second
  assert asyncio.run(hook(ctx, 14, [])) is None  # never a third time
  assert [e["what"] for e in events(ctx, "nudge")] == ["deliverable_first", "deliverable_first"]
  assert events(ctx, "nudge_error") == []


def test_hook_is_silent_once_the_deliverable_exists(tmp_path):
  ctx = make(tmp_path)
  deliverable(ctx, "out/a.md")
  write(ctx, "out/a.md", "# first version\n")
  ctx.clock = SteppedClock(1000.0)
  hook = build.Hook(ctx, until=400.0)
  ctx.clock.now = 700.0
  assert asyncio.run(hook(ctx, 5, [])) is None
  assert ctx.state.deliverable_status[os.path.join(ctx.workdir, "out/a.md")]["exists"] is True
  stats = [c for c in ctx.session.calls if c[0] == "exec"]
  assert asyncio.run(hook(ctx, 6, [])) is None
  assert [c for c in ctx.session.calls if c[0] == "exec"] == stats  # known to exist: no further look


def test_hook_notebook_and_red_row_reminders_fire_once(tmp_path):
  ctx = make(tmp_path)
  deliverable(ctx, "out/a.md")
  write(ctx, "out/a.md", "# v1\n")
  ctx.state.upsert_constraint({"id": "H1", "statement": "drop at most 3 %", "status": "unknown", "hard": True})
  ctx.clock = SteppedClock(1000.0)
  hook = build.Hook(ctx, until=400.0)
  assert asyncio.run(hook(ctx, 100, [])) is None  # the hook counts turns from its first call
  assert asyncio.run(hook(ctx, 111, [])) is None
  note = asyncio.run(hook(ctx, 112, []))
  assert isinstance(note, str) and "notebook" in note.lower()
  assert asyncio.run(hook(ctx, 113, [])) is None
  ctx.clock.now = 560.0  # 73 % of the window used
  red = asyncio.run(hook(ctx, 114, []))
  assert isinstance(red, str) and "H1" in red
  assert asyncio.run(hook(ctx, 115, [])) is None
  assert asyncio.run(hook(ctx, 130, [])) is None
  assert [e["what"] for e in events(ctx, "nudge")] == ["notebook", "red_rows"]


def test_hook_without_a_clock_reads_shares_against_turns(tmp_path):
  ctx = make(tmp_path, timeout_sec=None)
  path = deliverable(ctx, "out/a.md")
  ctx.state.notebook = "Facts: none yet."  # keeps the notebook reminder out of this test
  hook = build.Hook(ctx, until=0.0)
  assert asyncio.run(hook(ctx, 0, [])) is None
  assert asyncio.run(hook(ctx, 20, [])) is None  # a third of the 60 reference turns
  nudge = asyncio.run(hook(ctx, 22, []))
  assert isinstance(nudge, str) and path in nudge


def test_hook_swallows_its_own_errors_but_not_cancellation(tmp_path, monkeypatch):
  ctx = make(tmp_path)
  deliverable(ctx, "out/a.md")
  ctx.clock = SteppedClock(1000.0)
  hook = build.Hook(ctx, until=400.0)
  ctx.clock.now = 600.0

  async def boom(ctx, paths=None, timeout=None):
    raise RuntimeError("stat exploded")

  monkeypatch.setattr(common, "stat_deliverables", boom)
  assert asyncio.run(hook(ctx, 5, [])) is None

  async def cancelled(ctx, paths=None, timeout=None):
    raise taskbridge.Cancelled()

  monkeypatch.setattr(common, "stat_deliverables", cancelled)
  with pytest.raises(taskbridge.Cancelled):
    asyncio.run(hook(ctx, 20, []))


def test_build_stores_the_summary_and_reports_the_stop(tmp_path, monkeypatch):
  ctx = make(tmp_path, instruction="Write the memo.")
  deliverable(ctx, "out/a.md")
  seen = scripted_agent(monkeypatch, [("Wrote the memo.", "answer")])
  result = asyncio.run(build.run(ctx, until=0.0))
  assert result == PhaseResult(ok=True, stop="answer", text="Wrote the memo.")
  assert seen[0]["role"] == "worker" and seen[0]["final"] is True and "write_file" in seen[0]["tools"]
  assert ctx.state.meta["worker_summary"] == "Wrote the memo." and ctx.state.meta["worker_role"] == "worker"
  assert ctx.convos["worker"][0]["role"] == "system"
  seen = scripted_agent(monkeypatch, [("", "budget")])
  result = asyncio.run(build.run(ctx, until=0.0))
  assert result.ok is False and result.stop == "budget"
  assert ctx.state.meta["worker_summary"] == "Wrote the memo."  # an empty reply does not erase the summary


# ---------------------------------------------------------------------------
# the guarded agent loop and the prompts door
# ---------------------------------------------------------------------------
def test_run_agent_turns_exceptions_into_results_and_lets_cancellation_out(tmp_path, monkeypatch):
  from harness import agent  # pylint: disable=import-outside-toplevel
  ctx = make(tmp_path)
  ctx.model = object()
  messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"},
              {"role": "assistant", "content": "partial answer"}]

  class BudgetExhausted(Exception):
    pass

  async def boom(ctx, **kw):
    raise RuntimeError("exploded with /private/detail")

  monkeypatch.setattr(agent, "run_agent", boom)
  result = asyncio.run(common.run_agent(ctx, role="worker", messages=messages, tools=[], until=0.0))
  assert result.stop == "error" and result.text == "partial answer"
  row = ctx.state.failures[-1]
  assert row["category"] == "protocol_error" and "RuntimeError" in row["note"] and "private" not in row["note"]

  async def spent(ctx, **kw):
    raise BudgetExhausted("cap")

  monkeypatch.setattr(agent, "run_agent", spent)
  assert asyncio.run(common.run_agent(ctx, role="worker", messages=messages, tools=[], until=0.0)).stop == "budget"

  async def cancelled(ctx, **kw):
    raise taskbridge.Cancelled()

  monkeypatch.setattr(agent, "run_agent", cancelled)
  with pytest.raises(taskbridge.Cancelled):
    asyncio.run(common.run_agent(ctx, role="worker", messages=messages, tools=[], until=0.0))

  ctx.model = None
  result = asyncio.run(common.run_agent(ctx, role="worker", messages=messages, tools=[], until=0.0))
  assert result.stop == "error" and ctx.state.failures[-1]["category"] == "missing_tool"


def test_prompts_fall_back_to_the_built_in_texts(tmp_path, monkeypatch):
  from harness import prompts  # pylint: disable=import-outside-toplevel
  ctx = make(tmp_path, instruction="Size the pump and write `out/pump.md`.")
  path = deliverable(ctx, "out/pump.md")

  def boom(*args, **kw):
    raise KeyError("template missing")

  monkeypatch.setattr(prompts, "system_for", boom)
  monkeypatch.setattr(prompts, "user_for", boom)
  for role in ("explorer", "worker", "verifier", "master", "fallback", "repair"):
    text = common.system_for(role, ctx)
    assert ctx.workdir in text and "{workdir}" not in text and len(text) > 200
  assert "PASS" in common.system_for("verifier", ctx)
  for step in ("contract", "build", "verify", "master", "fallback"):
    assert "Size the pump" in common.user_for(step, ctx, until=0.0), step
  assert "Size the pump" not in common.user_for("plan", ctx, until=0.0, fresh=False)  # a turn of the same talk
  assert "Size the pump" in common.user_for("plan", ctx, until=0.0, fresh=True)
  assert path in common.user_for("deliverable_first", ctx, missing=[path])
  assert "G1 [major] no date" in common.user_for("repair", ctx, fix_list="G1 [major] no date")
  closing = common.user_for("wrapup", ctx, words=250, deliverables={path: {"exists": False}},
                            red_rows=[{"id": "H1", "statement": "drop at most 3 %", "status": "unknown"}])
  assert "250" in closing and f"- {path}: MISSING" in closing and "- H1: drop at most 3 % [unknown]" in closing
  assert common.user_for("no_such_step", ctx) == ""
  assert [e["what"] for e in events(ctx, "prompt_fallback")][:1] == ["system:explorer"]


def test_sealed_drops_an_unanswered_tool_call_tail():
  messages = [
      {"role": "system", "content": "s"}, {"role": "user", "content": "u"},
      {"role": "assistant", "content": None, "tool_calls": [{"id": "a", "type": "function",
                                                             "function": {"name": "bash", "arguments": "{}"}}]},
      {"role": "tool", "tool_call_id": "a", "content": "ok"},
      {"role": "assistant", "content": None, "tool_calls": [
          {"id": "b", "type": "function", "function": {"name": "bash", "arguments": "{}"}},
          {"id": "c", "type": "function", "function": {"name": "bash", "arguments": "{}"}}]},
      {"role": "tool", "tool_call_id": "b", "content": "ok"},
  ]
  out = common.sealed(messages)
  assert len(messages) == 6  # the conversation itself is not touched
  calls = [c["id"] for m in out if m.get("role") == "assistant" for c in m.get("tool_calls") or []]
  answered = [m["tool_call_id"] for m in out if m.get("role") == "tool"]
  assert sorted(calls) == sorted(answered)  # every call left has its result
  assert out[0]["role"] == "system" and out[1]["role"] == "user"


# ---------------------------------------------------------------------------
# repair
# ---------------------------------------------------------------------------
def test_parse_claims():
  text = ("G1 fixed: rewrote the table; verified by re-reading\n"
          "- G2: disputed, the brief allows either unit (section 4)\n"
          "G3 not fixed, no time\n"
          "G12 — wrong gap, the file is there\n"
          "Other remarks about G5.\n")
  assert repair.parse_claims(text) == {"G1": "fixed", "G2": "disputed", "G3": "open", "G12": "disputed"}
  assert repair.parse_claims("") == {}


def reviewed_issue(ctx, path):
  ctx.state.issues = common.merge_issues([common.make_issue(
      "the memo omits the date", severity="major", deliverable=path, source="verifier")])


def test_repair_round_closes_a_gap_after_a_fresh_review(tmp_path, monkeypatch):
  ctx = make(tmp_path)
  with_model(ctx, monkeypatch)
  path = deliverable(ctx, "out/a.md")
  write(ctx, "out/a.md", "# Memo\n")
  ctx.convos["worker"] = common.conversation("system", "build turn")
  reviewed_issue(ctx, path)
  seen = scripted_agent(monkeypatch, [("G1 fixed: added the date.", "answer"), ("PASS", "answer")])
  result = asyncio.run(repair.run(ctx, until=0.0))
  assert result.ok and ctx.state.issues == [] and ctx.state.counters["repair_rounds"] == 1
  assert [s["role"] for s in seen] == [repair._role(ctx), "verifier"]  # pylint: disable=protected-access
  assert seen[0]["final"] is False and "G1 [major]" in seen[0]["messages"][-1]["content"]
  assert len(seen[0]["messages"]) == 3  # appended to the worker conversation
  rows = [f for f in ctx.state.failures if f["recovered"]]
  assert len(rows) == 1 and rows[0]["deliverable"] == "D1" and rows[0]["detected_by"] == "review"
  assert rows[0]["attempt"] == 1 and path not in json.dumps(rows)


def test_repair_stops_after_two_rounds_and_keeps_the_open_gap(tmp_path, monkeypatch):
  ctx = make(tmp_path)
  with_model(ctx, monkeypatch)
  path = deliverable(ctx, "out/a.md")
  write(ctx, "out/a.md", "# Memo\n")
  ctx.convos["worker"] = common.conversation("system", "build turn")
  reviewed_issue(ctx, path)
  again = f"1. [major] deliverable: {path} | location: top | problem: the memo omits the date | fix: add it"
  edits = iter(["# Memo\n\nv1\n", "# Memo\n\nv2 longer\n"])

  async def edit(ctx):
    write(ctx, "out/a.md", next(edits))  # each round changes the file, so it counts as progress
    return ("G1 fixed.", "answer")

  seen = scripted_agent(monkeypatch, [edit, (again, "answer"), edit, (again, "answer"), ("unused", "answer")])
  result = asyncio.run(repair.run(ctx, until=0.0))
  assert len(seen) == 4 and ctx.state.counters["repair_rounds"] == 2
  assert result.ok is False and len(ctx.state.issues) == 1 and ctx.state.issues[0]["id"] == "G1"
  assert [r["closed"] for r in ctx.state.meta["repair"]] == [0, 0]
  assert [r["changed"] for r in ctx.state.meta["repair"]] == [True, True]


def test_repair_stops_when_a_round_closes_nothing_and_changes_nothing(tmp_path, monkeypatch):
  ctx = make(tmp_path)
  with_model(ctx, monkeypatch)
  path = deliverable(ctx, "out/a.md")
  write(ctx, "out/a.md", "# Memo\n")
  ctx.convos["worker"] = common.conversation("system", "build turn")
  reviewed_issue(ctx, path)
  again = f"1. [major] deliverable: {path} | location: top | problem: the memo omits the date | fix: add it"
  seen = scripted_agent(monkeypatch, [("G1 fixed.", "answer"), (again, "answer"), ("unused", "answer")])
  result = asyncio.run(repair.run(ctx, until=0.0))
  assert len(seen) == 2 and ctx.state.counters["repair_rounds"] == 1
  assert ctx.state.meta["repair"][0]["changed"] is False
  assert result.ok is False and result.note == "repair stopped: the round closed no gap and changed nothing"


def test_repair_without_a_review_trusts_fixed_and_disputed_claims(tmp_path, monkeypatch):
  ctx = make(tmp_path, verify_loop="self-check")
  with_model(ctx, monkeypatch)
  path = deliverable(ctx, "out/a.md")
  write(ctx, "out/a.md", "# Memo\n")
  ctx.convos["worker"] = common.conversation("system", "build turn")
  ctx.state.issues = common.merge_issues([
      common.make_issue("no date", deliverable=path, source="self"),
      common.make_issue("wrong unit in table 2", deliverable=path, source="self"),
      common.make_issue("no revision table", deliverable=path, source="self")])
  seen = scripted_agent(monkeypatch, [("G1 fixed: added.\nG2 disputed: the brief asks for kW.\nG3 not fixed.",
                                       "answer"), ("G1 not fixed.", "answer")])
  asyncio.run(repair.run(ctx, until=0.0))
  assert [s["role"] for s in seen if s["role"] == "verifier"] == []
  assert [i["problem"] for i in ctx.state.issues] == ["no revision table"]
  categories = sorted(f["category"] for f in ctx.state.failures if f["recovered"])
  assert categories == ["requirement_omitted", "review_false_positive"]


def test_repair_records_a_regression_and_a_closed_lint_gap(tmp_path, monkeypatch):
  ctx = make(tmp_path)
  with_model(ctx, monkeypatch)
  first = deliverable(ctx, "out/a.md", "D1")
  second = deliverable(ctx, "out/b.md", "D2")
  write(ctx, "out/b.md", "# B\n")
  ctx.convos["worker"] = common.conversation("system", "build turn")
  ctx.state.issues = asyncio.run(verify.existence_issues(ctx))
  ctx.state.issues = common.merge_issues(ctx.state.issues)
  assert [i["deliverable"] for i in ctx.state.issues] == [first]

  async def swap_files(ctx):
    write(ctx, "out/a.md", "# A\n")
    os.remove(second)
    return ("G1 fixed.", "answer")

  monkeypatch.setattr(verify, "lint",
                      lambda ctx, quick=False, path_only=False, until=None: verify.existence_issues(ctx))
  scripted_agent(monkeypatch, [swap_files, ("G1 not fixed", "error")])
  result = asyncio.run(repair.run(ctx, until=0.0))
  assert [i["deliverable"] for i in ctx.state.issues] == [second] and result.ok is False
  first_round = ctx.state.meta["repair"][0]
  assert first_round["closed"] == 1 and first_round["regressions"] == 1 and first_round["reviewed"] is False
  assert any(f["category"] == "repair_regression" and f["deliverable"] == "D2" for f in ctx.state.failures)
  assert result.note == "repair stopped: error"


def test_repair_starts_a_fresh_worker_when_the_build_conversation_is_unusable(tmp_path, monkeypatch):
  ctx = make(tmp_path, instruction="Write the memo to out/a.md.")
  with_model(ctx, monkeypatch)
  path = deliverable(ctx, "out/a.md")
  ctx.state.meta["worker_stop"] = "error"
  ctx.convos["worker"] = common.conversation("system", "a build turn that died")
  ctx.state.issues = common.merge_issues([common.make_issue("the file is missing", severity="blocker",
                                                            deliverable=path)])
  seen = scripted_agent(monkeypatch, [("G1 not fixed", "budget")])
  asyncio.run(repair.run(ctx, until=0.0))
  sent = seen[0]["messages"]
  assert seen[0]["role"] == "worker" and len(sent) == 2
  assert "Write the memo to out/a.md." in sent[1]["content"] and "G1 [blocker]" in sent[1]["content"]
  assert "a build turn that died" not in json.dumps(sent)


# ---------------------------------------------------------------------------
# close: the final message
# ---------------------------------------------------------------------------
def test_compose_lists_every_deliverable_with_its_state(tmp_path):
  ctx = make(tmp_path, registry=False)
  here = deliverable(ctx, "out/a.md", "D1")
  gone = deliverable(ctx, "out/b.xlsx", "D2")
  empty = deliverable(ctx, "out/c.csv", "D3")
  folder = deliverable(ctx, "out/pack", "D4", kind="dir")
  ctx.state.deliverable_status = {
      here: {"exists": True, "size": 2048, "is_file": True},
      gone: {"exists": False},
      empty: {"exists": True, "size": 0, "is_file": True},
      folder: {"exists": True, "is_dir": True, "size": 4096},
  }
  message = close.compose(ctx, "Two of four deliverables are complete.")
  lines = message.split("\n")
  assert lines[0] == "Two of four deliverables are complete." and lines[2] == "Deliverables:"
  assert f"- {here} [md]: present, 2,048 bytes" in lines
  assert f"- {gone} [xlsx]: MISSING" in lines
  assert f"- {empty} [csv]: present but EMPTY" in lines
  assert f"- {folder}: present (folder)" in lines
  flagged = close.compose(ctx, "s", {here: "the heading differs from the brief"})
  assert f"- {here} [md]: present, 2,048 bytes; check: the heading differs from the brief" in flagged


def test_compose_reports_constraints_gaps_assumptions_and_open_items(tmp_path):
  ctx = make(tmp_path, registry=False)
  path = deliverable(ctx, "out/a.md")
  ctx.state.deliverable_status = {path: {"exists": True, "size": 10}}
  ctx.state.upsert_constraint({"id": "H1", "statement": "voltage drop at most 3 %", "status": "pass",
                               "hard": True, "computed": 2.1, "limit": 3})
  ctx.state.upsert_constraint({"id": "H2", "statement": "cable loading under 100 %", "status": "fail",
                               "hard": True, "computed": 104, "limit": 100, "unit": "%", "item": "F-07"})
  ctx.state.upsert_constraint({"id": "H3", "statement": "fault level checked", "status": "unknown", "hard": True})
  ctx.state.upsert_constraint({"id": "H4", "statement": "ambient 40 C", "status": "assumed", "hard": True})
  ctx.state.upsert_constraint({"id": "Q9", "statement": "soft preference", "status": "fail", "hard": False})
  ctx.state.contract["ambiguities"] = [{"id": "A1", "issue": "which revision governs",
                                        "adopted": "revision C", "why": "latest date"}]
  ctx.state.issues = common.merge_issues([
      common.make_issue("table 2 has no units", severity="major", deliverable=path, source="verifier"),
      common.make_issue("typo", severity="minor", deliverable=path, source="verifier")])
  message = close.compose(ctx, "Summary.")
  assert "Hard constraints: 1 pass, 1 fail, 1 not checked, 1 assumed (of 4)." in message
  assert "- H2 [F-07]: cable loading under 100 % (computed 104 against limit 100 %): NOT MET" in message
  assert "- H3: fault level checked: not verified" in message
  assert "- H4: ambient 40 C: assumed" in message
  assert "Q9" not in message
  assert "Open review items" in message and "table 2 has no units" in message
  assert "revision C" in message and "which revision governs" in message


def test_compose_without_a_summary_or_a_contract(tmp_path):
  ctx = make(tmp_path, registry=False)
  nothing = close.compose(ctx)
  assert "no file is known to have been written" in nothing and "Deliverables" not in nothing
  ctx.state.meta["files_written"] = [os.path.join(ctx.workdir, "notes.txt")]
  written = close.compose(ctx)
  assert "Files written:" in written and f"- {os.path.join(ctx.workdir, 'notes.txt')}: written" in written
  path = deliverable(ctx, "out/a.md")
  ctx.state.deliverable_status = {path: {"exists": False}}
  assert close.compose(ctx).startswith("0 of 1 contracted deliverables are on disk")
  ctx.state.deliverable_status = {path: {"exists": True, "size": 5}}
  assert close.compose(ctx).startswith("All 1 contracted deliverables are on disk")
  ctx.state.meta["worker_summary"] = "The worker's own words."
  assert close.compose(ctx).startswith("The worker's own words.")


def test_compose_is_capped_and_keeps_the_deliverable_block(tmp_path):
  ctx = make(tmp_path, registry=False)
  for n in range(40):
    path = deliverable(ctx, f"out/file_{n:02d}.csv", f"D{n + 1}")
    ctx.state.deliverable_status[path] = {"exists": n % 2 == 0, "size": 100}
  summary = " ".join(f"word{n}" for n in range(5000))
  message = close.compose(ctx, summary)
  assert len(message) <= close.MAX_FINAL_CHARS == 6000
  assert "Deliverables:" in message and "file_00.csv [csv]: present" in message
  # the tail of a long list is counted, not dropped, in the three states
  assert "- and 10 more (5 of them missing, 0 not checked)" in message
  assert "[...]" in message
  words = len(message.split("\n\n")[0].split())
  assert words <= int(ctx.cfg.final_message_words * close.WORD_SLACK) + 2


def test_trim_words_cuts_at_a_sentence_end():
  text = " ".join(["One sentence here."] * 200)
  cut = close.trim_words(text, 100)
  assert cut.endswith(". [...]") and len(cut.split()) <= 152
  assert close.trim_words("short text", 100) == "short text"


def test_cleanup_stops_only_marked_jobs_and_deletes_no_project_file(tmp_path):
  ctx = make(tmp_path)
  deliverable(ctx, "out/a.md")
  kept = write(ctx, "out/a.md", "# keep\n")
  stray = write(ctx, "out/harness_scratch.json", "{}")
  users = write(ctx, "out/users_own_notes.txt", "the model wrote this")
  outside = write(ctx, "work/scratch.json", "{}")
  ctx.state.meta["harness_files"] = [stray, outside, kept, "relative.txt"]

  async def go():
    bash = ctx.tools.get("bash").handler
    marked = await bash(ctx, {"command": "nohup sleep 60 > /dev/null 2>&1 &\necho pid $!"})
    plain = await ctx.io.sh("nohup sleep 61 > /dev/null 2>&1 &\necho pid $!", 30)
    pids = [int(text.split("pid")[1].split()[0]) for text in (marked.text, plain.output)]
    done = await close.cleanup(ctx)
    await asyncio.sleep(0.2)
    return pids, done

  pids, done = asyncio.run(go())
  try:
    assert done["jobs"] == 1 and done["strays"] == 0
    assert not os.path.exists(f"/proc/{pids[0]}") or "sleep" not in Path(f"/proc/{pids[0]}/cmdline").read_text()
    assert os.path.exists(f"/proc/{pids[1]}")  # a process without the marker is left alone
  finally:
    for pid in pids:  # only the two sleeps this test started
      try:
        os.kill(pid, 9)
      except ProcessLookupError:
        pass
  # cleanup sweeps only the bridge's staging and the harness's own known names:
  # a file listed anywhere else (even under the old "harness_files" key) stays
  assert os.path.exists(stray)
  assert os.path.exists(kept) and os.path.exists(users) and os.path.exists(outside)


def test_close_composes_from_disk_and_records_a_missing_deliverable(tmp_path):
  ctx = make(tmp_path)
  here = deliverable(ctx, "out/a.md", "D1")
  gone = deliverable(ctx, "out/b.md", "D2")
  write(ctx, "out/a.md", "# Memo\n\nBody.\n")
  ctx.state.meta["worker_summary"] = "Wrote the memo; the second file was not produced."
  result = asyncio.run(close.run(ctx, until=0.0))
  assert result.stop == "done" and result.ok is False and result.note == "summary: deterministic"
  message = result.text
  assert message == ctx.session.final_message
  assert message.startswith("Wrote the memo; the second file was not produced.")
  assert f"- {here} [md]: present, 14 bytes" in message and f"- {gone} [md]: MISSING" in message
  rows = [f for f in ctx.state.failures if f["stage"] == "closeout"]
  assert [(f["category"], f["deliverable"], f["recovered"]) for f in rows] == [("deliverable_path_wrong", "D2", False)]


class WrapModel:
  """Stands in for the model client in the closing-summary call."""

  pin_effort = True

  def __init__(self, outcome):
    self.outcome, self.calls = outcome, []

  async def complete(self, messages, tools=None, *, role, tool_choice="auto", timeout=None, effort=None):
    self.calls.append({"messages": messages, "tools": tools, "role": role, "tool_choice": tool_choice,
                       "timeout": timeout, "effort": effort})
    if isinstance(self.outcome, BaseException):
      raise self.outcome
    return type("Reply", (), {"text": self.outcome})()


def closing_ctx(tmp_path, outcome):
  ctx = make(tmp_path)
  path = deliverable(ctx, "out/a.md")
  write(ctx, "out/a.md", "# Memo\n")
  ctx.model = WrapModel(outcome)
  ctx.state.meta["worker_role"] = "worker"
  ctx.convos["worker"] = common.conversation("system", "build turn") + [
      {"role": "assistant", "content": None, "tool_calls": [
          {"id": "t1", "type": "function", "function": {"name": "bash", "arguments": "{}"}}]}]
  return ctx, path


def test_close_asks_for_one_summary_with_no_tools_on_a_valid_conversation(tmp_path):
  ctx, path = closing_ctx(tmp_path, "The memo is complete and states the cable size.")
  result = asyncio.run(close.run(ctx, until=0.0))
  assert result.note == "summary: wrap-up call"
  assert result.text.startswith("The memo is complete and states the cable size.")
  assert f"- {path} [md]: present" in result.text
  (sent,) = ctx.model.calls
  assert sent["role"] == "wrapup" and sent["tool_choice"] == "none"
  assert sent["effort"] == ctx.cfg.effort_for("worker")  # the conversation's own level, not a new one
  assert {t["function"]["name"] for t in sent["tools"]} == {s.name for s in ctx.tools.for_role("worker")}
  roles = [m["role"] for m in sent["messages"]]
  assert roles[-1] == "user" and not sent["messages"][-2].get("tool_calls")  # the dangling call was sealed off
  assert len(ctx.convos["worker"]) == 3  # the worker conversation itself is left alone
  assert 0 < sent["timeout"] <= ctx.cfg.wrap_up_sec


def test_close_survives_a_failed_or_slow_summary_call(tmp_path):
  ctx, path = closing_ctx(tmp_path, RuntimeError("endpoint down"))
  ctx.state.meta["worker_summary"] = "The worker's last words."
  result = asyncio.run(close.run(ctx, until=0.0))
  assert result.stop == "done" and result.text.startswith("The worker's last words.")
  assert f"- {path} [md]: present" in result.text
  assert any(f["tool"] == "wrapup" and f["stage"] == "closeout" for f in ctx.state.failures)

  class Partial(asyncio.TimeoutError):
    partial_text = "A long partial summary. " * 30

  ctx, _ = closing_ctx(tmp_path / "second", Partial())
  result = asyncio.run(close.run(ctx, until=0.0))
  assert result.text.startswith("A long partial summary.")  # a long partial answer is better than none


def test_close_makes_no_model_call_when_told_not_to_or_out_of_time(tmp_path):
  ctx, _ = closing_ctx(tmp_path, "unused")
  result = asyncio.run(close.run(ctx, until=0.0, deterministic=True))
  assert ctx.model.calls == [] and result.note == "summary: deterministic"
  ctx, _ = closing_ctx(tmp_path / "second", "unused")
  ctx.clock = SteppedClock(60.0)  # 10 s above the hard stop
  assert close.wrapup_allowance(ctx) == 0.0
  result = asyncio.run(close.run(ctx, until=0.0))
  assert ctx.model.calls == [] and result.stop == "done"
  ctx.clock.now = 400.0
  assert close.wrapup_allowance(ctx) == min(ctx.cfg.wrap_up_sec, 350.0)
  ctx, _ = closing_ctx(tmp_path / "third", "unused")
  ctx.state.meta.update(trivial=True, worker_summary="done")
  result = asyncio.run(close.run(ctx, until=0.0))
  assert ctx.model.calls == [] and result.text.startswith("done\n\nDeliverables:")


def test_close_still_returns_a_message_when_its_own_steps_raise(tmp_path, monkeypatch):
  ctx = make(tmp_path)
  path = deliverable(ctx, "out/a.md")
  ctx.state.deliverable_status = {path: {"exists": True, "size": 12}}

  async def boom(ctx, path_only=False, quick=False):
    raise RuntimeError("lint exploded")

  monkeypatch.setattr(verify, "lint", boom)
  result = asyncio.run(close.run(ctx, until=0.0))
  assert result.stop == "error" and f"- {path} [md]: present, 12 bytes" in result.text
  assert ctx.session.final_message == result.text


# ---------------------------------------------------------------------------
# the failure log
# ---------------------------------------------------------------------------
def test_failure_rows_carry_no_task_text(tmp_path):
  ctx = make(tmp_path, registry=False)
  path = deliverable(ctx, "out/Client Tender Schedule.xlsx", "D1")
  row = failure_log.normalise(ctx, {
      "stage": "review", "category": "arithmetic_error", "requirement_id": "the total in cell B7",
      "deliverable": path, "detected_by": "review", "attempt": "2", "recovered": 1, "minutes_left": 12.345,
      "tool": "python_run", "note": f"mismatch in {path} against /app/inputs/BoQ rev C.pdf and notes.txt"})
  assert row["deliverable"] == "D1" and row["requirement_id"] is None
  assert row["attempt"] == 2 and row["recovered"] is True and row["minutes_left"] == 12.3
  assert row["note"] == "mismatch in <path> against <path> rev <path> and <path>"
  own = failure_log.normalise(ctx, {"note": "phase plan raised KeyError at plan.py:48 (see results.csv:3)"})
  assert own["note"] == "phase plan raised KeyError at plan.py:48 (see <path>)"
  assert set(row) == {"ts", "elapsed_sec", "stage", "category", "requirement_id", "deliverable", "detected_by",
                      "attempt", "recovered", "minutes_left", "tool", "note"}
  odd = failure_log.normalise(ctx, {"stage": "nonsense", "category": "made_up", "detected_by": "me",
                                    "attempt": "x", "deliverable": "some file name.docx", "requirement_id": "H3"})
  assert (odd["stage"], odd["category"], odd["detected_by"]) == ("protocol", "tool_call_error", "tool_error")
  assert odd["attempt"] == 1 and odd["deliverable"] is None and odd["requirement_id"] == "H3"


def test_derive_adds_open_gaps_red_rows_and_the_stop_reason(tmp_path):
  ctx = make(tmp_path, registry=False)
  path = deliverable(ctx, "out/a.md", "D1")
  ctx.state.issues = common.merge_issues([common.make_issue(
      "the drop exceeds the limit", severity="blocker", deliverable=path, source="verifier",
      category="hard_constraint_breach")])
  ctx.state.upsert_constraint({"id": "H1", "statement": "drop", "status": "fail", "hard": True})
  ctx.state.upsert_constraint({"id": "H2", "statement": "loading", "status": "unknown", "hard": True})
  ctx.state.counters["repair_rounds"] = 2
  ctx.state.meta["stopped_by"] = "hard_stop"
  failure_log.derive(ctx)
  got = [(f["stage"], f["category"], f["requirement_id"], f["deliverable"], f["detected_by"], f["attempt"])
         for f in ctx.state.failures]
  assert ("review", "hard_constraint_breach", None, "D1", "review", 3) in got
  assert ("closeout", "hard_constraint_breach", "H1", None, "self_check", 1) in got
  assert ("closeout", "constraint_missed", "H2", None, "self_check", 1) in got
  assert ("protocol", "time_exhausted", None, None, "timeout", 1) in got
  assert not any(f["recovered"] for f in ctx.state.failures)


def test_emit_writes_the_log_once_and_prints_one_summary_line(tmp_path, capsys):
  ctx = make(tmp_path, registry=False)
  path = deliverable(ctx, "out/a.md", "D1")
  ctx.state.deliverable_status = {path: {"exists": True, "size": 3}}
  ctx.state.failure("calculation", "tool_call_error", detected_by="tool_error", tool="python_run",
                    note="a tool failed", recovered=True)
  ctx.state.failure("review", "requirement_omitted", detected_by="review", deliverable=path, note="open")
  summary = failure_log.emit(ctx)
  again = failure_log.emit(ctx)
  assert again == summary
  out = [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("FAILURE_SUMMARY ")]
  assert len(out) == 1
  printed = json.loads(out[0][len("FAILURE_SUMMARY "):])
  assert printed["failures"] == 2 and printed["recovered"] == 1 and printed["recovered_rate"] == 0.5
  assert printed["counts_by_category"] == {"tool_call_error": 1, "requirement_omitted": 1}
  assert printed["counts_by_stage"] == {"calculation": 1, "review": 1}
  assert printed["deliverables"] == {"contracted": 1, "present": 1} and printed["stopped_by"] == "done"
  assert printed["knobs"] == ctx.cfg.knobs()
  lines = (Path(ctx.state.dir) / "failure_log.jsonl").read_text().splitlines()
  rows = [json.loads(ln) for ln in lines]
  assert len(rows) == 3 and rows[-1]["summary"] is True and rows[1]["deliverable"] == "D1"
  assert str(tmp_path) not in "\n".join(lines)  # no path of the task in the log
  frame = failure_log.frame(summary)
  assert "knobs" not in frame and frame["failures"] == 2 and len(json.dumps(frame)) < 4000


def test_failure_log_phase_sends_one_log_frame(tmp_path, capsys):
  ctx = make(tmp_path, registry=False)
  result = asyncio.run(failure_log.run(ctx, until=0.0))
  assert result.ok and result.stop == "done"
  frames = [json.loads(t) for t in ctx.session.logs if isinstance(t, str) and '"failure_summary"' in t]
  assert len(frames) == 1 and frames[0]["failures"] == 0 and frames[0]["costliest_category"] is None
  capsys.readouterr()


# ---------------------------------------------------------------------------
# orchestrator pieces
# ---------------------------------------------------------------------------
def test_small_task_is_decided_from_the_contract_shape(tmp_path):
  ctx = make(tmp_path, instruction="Create hello.txt containing HELLO.", registry=False)
  deliverable(ctx, "hello.txt")
  ctx.state.meta["phases"] = {"contract": {"ok": True}}
  assert asyncio.run(orchestrator.is_small_task(ctx)) is True
  # never small on a guess: the heuristic contract, a failed contract phase, or no deliverables
  ctx.state.contract["notes"] = "heuristic contract"
  assert asyncio.run(orchestrator.is_small_task(ctx)) is False
  ctx.state.contract["notes"] = ""
  ctx.state.meta["phases"] = {"contract": {"ok": False}}
  assert asyncio.run(orchestrator.is_small_task(ctx)) is False
  ctx.state.meta["phases"] = {"contract": {"ok": True}}
  saved = ctx.state.contract["deliverables"]
  ctx.state.contract["deliverables"] = []
  assert asyncio.run(orchestrator.is_small_task(ctx)) is False
  ctx.state.contract["deliverables"] = saved
  assert asyncio.run(orchestrator.is_small_task(ctx)) is True
  ctx.state.contract["hard_constraints"] = [{"id": "H1", "statement": "x"}]
  assert asyncio.run(orchestrator.is_small_task(ctx)) is False
  ctx.state.contract["hard_constraints"] = []
  ctx.state.contract["objective"] = {"statement": "least cost", "direction": "min"}
  assert asyncio.run(orchestrator.is_small_task(ctx)) is False
  ctx.state.contract["objective"] = {"statement": "", "direction": "none"}
  ctx.state.contract["deliverables"][0]["format"] = "xlsx"
  assert asyncio.run(orchestrator.is_small_task(ctx)) is False
  ctx.state.contract["deliverables"][0]["format"] = "txt"
  deliverable(ctx, "second.txt", "D2")
  assert asyncio.run(orchestrator.is_small_task(ctx)) is False
  ctx.state.contract["deliverables"].pop()
  for n in range(40):  # a real project workspace is never a small task
    write(ctx, f"inputs/file_{n}.txt")
  assert asyncio.run(orchestrator.is_small_task(ctx)) is False


def test_small_task_needs_a_short_brief(tmp_path):
  ctx = make(tmp_path, instruction="Write hello.txt. " + "Background detail. " * 200, registry=False)
  deliverable(ctx, "hello.txt")
  ctx.state.meta["phases"] = {"contract": {"ok": True}}
  assert asyncio.run(orchestrator.is_small_task(ctx)) is False


def test_emergency_message_never_fails(tmp_path, monkeypatch):
  ctx = make(tmp_path, registry=False)
  path = deliverable(ctx, "out/a.md")
  ctx.state.deliverable_status = {path: {"exists": True, "size": 9}}
  assert f"- {path} [md]: present, 9 bytes" in orchestrator.emergency_message(ctx)

  def boom(ctx, summary="", problems=None):
    raise RuntimeError("compose exploded")

  monkeypatch.setattr(close, "compose", boom)
  ctx.session.final_message = "Work in progress: something."
  assert orchestrator.emergency_message(ctx) == "Work in progress: something."
  ctx.session.final_message = ""
  assert orchestrator.emergency_message(ctx) == orchestrator.NO_MESSAGE


def test_run_phase_guards_records_and_refreshes_the_fallback_message(tmp_path, monkeypatch, capsys):
  ctx = make(tmp_path, registry=False)
  path = deliverable(ctx, "out/a.md")
  ctx.state.deliverable_status = {path: {"exists": True, "size": 9}}

  async def boom(ctx, until):
    raise KeyError("/secret/file name.txt")

  monkeypatch.setattr(plan, "run", boom)
  result = asyncio.run(orchestrator.run_phase(ctx, "plan", 100.0))
  assert result.ok is False and result.stop == "error" and result.note == "raised KeyError"
  assert ctx.state.meta["phases"]["plan"]["stop"] == "error" and ctx.state.phase == "plan"
  assert f"- {path} [md]: present" in ctx.session.final_message
  row = ctx.state.failures[-1]
  assert row["stage"] == "planning" and row["category"] == "protocol_error"
  assert "secret" not in json.dumps(ctx.state.failures) and "secret" not in json.dumps(ctx.session.logs)
  lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("PHASE ")]
  assert json.loads(lines[0][6:])["phase"] == "plan"

  async def cancelled(ctx, until):
    raise taskbridge.Cancelled()

  monkeypatch.setattr(plan, "run", cancelled)
  with pytest.raises(taskbridge.Cancelled):
    asyncio.run(orchestrator.run_phase(ctx, "plan", 100.0))


def test_supervise_freezes_then_hard_stops_on_the_clock(tmp_path, monkeypatch):
  monkeypatch.setattr(orchestrator, "POLL_SEC", 0.02)
  ctx = make(tmp_path, registry=False)
  ctx.clock = SteppedClock(1000.0)
  ctx.state.set_phase("build")

  async def go():
    work = asyncio.ensure_future(asyncio.sleep(30))
    watch = asyncio.ensure_future(orchestrator.supervise(ctx, work))
    await asyncio.sleep(0.1)
    assert not watch.done() and not ctx.freeze.is_set()
    ctx.clock.now = 140.0  # past the freeze threshold
    await asyncio.sleep(0.1)
    assert ctx.freeze.is_set() and not watch.done()
    ctx.clock.now = 40.0  # past the hard stop
    verdict = await asyncio.wait_for(watch, 2)
    work.cancel()
    await asyncio.gather(work, return_exceptions=True)
    return verdict

  assert asyncio.run(go()) == "hard_stop"
  assert ctx.state.meta["stopped_by"] == "freeze"  # `drive` replaces it with the hard stop


def test_supervise_reports_done_and_cancel(tmp_path, monkeypatch):
  monkeypatch.setattr(orchestrator, "POLL_SEC", 0.02)
  ctx = make(tmp_path, registry=False)

  async def done():
    work = asyncio.ensure_future(asyncio.sleep(0.05))
    return await orchestrator.supervise(ctx, work)

  assert asyncio.run(done()) == "done"

  async def cancel():
    work = asyncio.ensure_future(asyncio.sleep(30))
    asyncio.get_running_loop().call_later(0.05, ctx.session.cancelled.set)
    verdict = await asyncio.wait_for(orchestrator.supervise(ctx, work), 2)
    work.cancel()
    await asyncio.gather(work, return_exceptions=True)
    return verdict

  assert asyncio.run(cancel()) == "cancelled"


def test_probe_failure_leaves_a_minimal_inventory(tmp_path, monkeypatch):
  from harness.phases import probe  # pylint: disable=import-outside-toplevel
  ctx = make(tmp_path, registry=False)
  ctx.state.task_workdir = ""
  write(ctx, "inputs/loads.csv", "a,b\n")

  async def boom(ctx, **kw):
    raise OSError("probe exploded")

  monkeypatch.setattr(probe, "run", boom)
  result = asyncio.run(orchestrator.run_probe(ctx, until=0.0))
  assert result.ok is False and result.note == "minimal inventory"
  assert "loads.csv" in ctx.state.inventory_md and ctx.state.task_workdir
  assert any(f["tool"] == "probe" and f["stage"] == "inventory" for f in ctx.state.failures)


def test_tools_are_prepared_even_when_a_service_hangs_or_the_registry_breaks(tmp_path, monkeypatch):
  monkeypatch.setattr(orchestrator, "SERVICES_START_SEC", 0.1)
  ctx = make(tmp_path, registry=False)

  async def hang(ctx):
    await asyncio.sleep(30)

  monkeypatch.setattr(tools, "start_services", hang)
  asyncio.run(orchestrator._prepare_tools(ctx))  # pylint: disable=protected-access
  assert {"bash", "read_file", "write_file"} <= set(ctx.tools.names())
  assert [f["tool"] for f in ctx.state.failures] == ["services"]

  def boom(ctx):
    raise RuntimeError("registry exploded")

  ctx = make(tmp_path / "second", registry=False)
  monkeypatch.setattr(tools, "build_registry", boom)

  async def fine(ctx):
    return None

  monkeypatch.setattr(tools, "start_services", fine)
  asyncio.run(orchestrator._prepare_tools(ctx))  # pylint: disable=protected-access
  assert ctx.tools.names() == ["bash", "read_file", "write_file"]  # the plain tools as a last resort
  assert [f["tool"] for f in ctx.state.failures] == ["registry"]


# ---------------------------------------------------------------------------
# review fixes: verdicts written as sentences, steps that gave no verdict
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("text", ["PASS - all deliverables verified against the brief.",
                                  "PASS. The memo states the cable size and the drop is within the limit.",
                                  "No gaps found.", "No gaps found", "All checks passed.", "**Verdict: PASS**",
                                  "I opened the memo and recomputed the drop; everything matches.\n\nPASS"])
def test_pass_written_as_a_sentence_is_a_pass(text):
  assert verify.parse_review(text, ["/w/out/memo.md"]) == (True, [])


@pytest.mark.parametrize("text", ["Let me open the memo and check the cable size first.",
                                  "I will now open the memo."])
def test_narration_without_a_gap_or_a_fail_word_is_no_verdict(text):
  assert verify.parse_review(text, ["/w/out/memo.md"]) == (False, [])


@pytest.mark.parametrize("stop", ["error", "cancelled", "skipped", ""])
def test_a_review_step_that_did_not_answer_gives_no_verdict(tmp_path, stop):
  ctx = make(tmp_path, registry=False)
  deliverable(ctx, "out/memo.md")
  narration = StepResult("1. the memo lacks the earthing size | fix: add it", stop, 1, [])
  assert verify._verdict(ctx, narration, "verifier") == (stop, False, [])  # pylint: disable=protected-access


def test_a_cut_review_counts_only_when_it_itemises(tmp_path):
  ctx = make(tmp_path, registry=False)
  deliverable(ctx, "out/memo.md")
  prose = StepResult("Let me check the memo; it is missing a heading I think", "wrap_up", 1, [])
  assert verify._verdict(ctx, prose, "verifier") == ("wrap_up", False, [])  # pylint: disable=protected-access
  listed = StepResult("1. the memo lacks the earthing size | fix: add it", "wrap_up", 1, [])
  stop, passed, found = verify._verdict(ctx, listed, "verifier")  # pylint: disable=protected-access
  assert stop == "wrap_up" and passed is False and len(found) == 1


# ---------------------------------------------------------------------------
# review fixes: three deliverable states
# ---------------------------------------------------------------------------
def test_status_has_three_states_and_unchecked_is_never_missing(tmp_path):
  ctx = make(tmp_path, registry=False)
  here = deliverable(ctx, "out/a.md", "D1")
  gone = deliverable(ctx, "out/b.md", "D2")
  unknown = deliverable(ctx, "out/c.md", "D3")
  ctx.state.deliverable_status = {here: {"exists": True, "size": 3}, gone: {"exists": False, "size": 0},
                                  unknown: {"exists": None, "size": 0}}
  assert [common.state_of(ctx.state.deliverable_status.get(p)) for p in (here, gone, unknown)] == [
      "present", "missing", "unknown"]
  assert common.state_of(None) == "unknown"
  message = close.compose(ctx, "Summary.")
  assert f"- {here} [md]: present, 3 bytes" in message
  assert f"- {gone} [md]: MISSING" in message and f"- {unknown} [md]: not checked" in message
  stale = close.compose(ctx, "Summary.", fresh=False)
  assert "MISSING" not in stale and "not found when last checked" in stale


def test_a_stat_that_gets_no_answer_records_not_checked(tmp_path, monkeypatch):
  ctx = make(tmp_path, registry=False)
  path = deliverable(ctx, "out/a.md")

  async def no_answer(ctx, path):
    return False, None

  monkeypatch.setattr(common, "_io_stat", no_answer)
  status = asyncio.run(common.stat_deliverables(ctx))
  assert common.state_of(status[path]) == "unknown"
  assert asyncio.run(verify.existence_issues(ctx)) == []  # not checked is not "does not exist"
  ctx.state.deliverable_status[path] = {"exists": True, "size": 4}
  status = asyncio.run(common.stat_deliverables(ctx))
  assert common.state_of(status[path]) == "present"  # what was known stays


# ---------------------------------------------------------------------------
# review fixes: the heuristic contract, time boxes, the contract floor
# ---------------------------------------------------------------------------
def test_heuristic_skips_a_bare_name_that_the_inventory_shows_elsewhere(tmp_path):
  ctx = make(tmp_path, registry=False)
  w = ctx.workdir
  ctx.session.instruction = "Use `loads.csv` to work out the demand and write `report.md`."
  ctx.session.task["instruction"] = ctx.session.instruction
  write(ctx, "data/loads.csv", "a,b\n")
  ctx.state.inventory_md = "Files:\n- data/loads.csv (4 bytes)\n"
  result = asyncio.run(contract.heuristic(ctx))
  assert [d["path"] for d in result["deliverables"]] == [f"{w}/report.md"]


def test_step_box_never_reaches_past_the_hard_stop(tmp_path):
  ctx = make(tmp_path, registry=False, timeout_sec=100.0)
  hard = ctx.clock.hard_stop_sec
  box = common.step_box(ctx, 60.0, 0.25)
  assert 1.0 <= box <= (ctx.clock.left() - hard) * 0.25 + 0.01
  untimed = make(tmp_path / "untimed", registry=False, timeout_sec=None)
  assert common.step_box(untimed, 60.0) == 60.0


class _Clock:
  """A clock whose start-up overran the contract window of a long task."""
  task_total = total = 3600.0
  hard_stop_sec = 180.0
  freeze_sec = 540.0

  def __init__(self, left):
    self._left = left

  def left(self):
    return self._left

  def phase_until(self, phase):
    return {"probe": 3500.0, "contract": 3400.0, "plan": 3200.0, "build": 1200.0}.get(phase, 600.0)

  def can_start(self, until, min_step):
    return self._left - until >= min_step


def test_contract_phase_gets_a_floor_window_when_start_up_overran(tmp_path):
  ctx = make(tmp_path, registry=False)
  ctx.clock = _Clock(3390.0)  # past the contract threshold, but most of the task is ahead
  until = orchestrator._contract_until(ctx)  # pylint: disable=protected-access
  assert until < 3390.0 and 3390.0 - until >= 4 * common.min_step(ctx) and until >= 1200.0
  ctx.clock = _Clock(3500.0)  # the normal case: the phase's own threshold
  assert orchestrator._contract_until(ctx) == 3400.0  # pylint: disable=protected-access
  ctx.clock = _Clock(1000.0)  # most of the task is gone: no floor
  assert orchestrator._contract_until(ctx) == 3400.0  # pylint: disable=protected-access


def test_build_ctx_gives_the_bridge_the_task_clock(tmp_path, monkeypatch):
  class IO:
    clock = None

  monkeypatch.setattr(orchestrator, "make_io", lambda session, cfg, state: IO())
  monkeypatch.setattr(orchestrator, "make_model", lambda session, cfg, state: object())
  monkeypatch.setenv("PLE_RUN_ROOT", str(tmp_path / "run"))
  session = fakes.FakeSession(tmp_path / "task", "Test task.", 600.0, None)
  ctx = orchestrator.build_ctx(session)
  assert ctx.io.clock is ctx.clock


def test_a_finished_task_nobody_awaits_has_its_exception_read():
  async def body():
    async def boom():
      raise RuntimeError("nobody waits for this")

    task = asyncio.ensure_future(boom())
    task.add_done_callback(orchestrator._observe)  # pylint: disable=protected-access
    await asyncio.sleep(0.01)
    return task

  task = asyncio.run(body())
  assert task.done() and task._log_traceback is False  # pylint: disable=protected-access
