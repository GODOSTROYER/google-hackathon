# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""Tests for harness/tools/ledger.py (notebook, ledgers, contract and plan submission)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import fakes  # noqa: E402  pylint: disable=wrong-import-position
from harness import tooling  # noqa: E402
from harness.tools import ledger  # noqa: E402


class LocalIO:
  """Minimal stand-in for bridge.TaskIO over the local filesystem."""

  def __init__(self, state, task_workdir):
    self.state = state
    self._wd = str(task_workdir)
    self.writes = []

  async def stat(self, path):
    if not os.path.lexists(path):
      return None
    st = os.stat(path) if os.path.exists(path) else os.lstat(path)
    return {"size": st.st_size, "mtime": st.st_mtime, "is_file": os.path.isfile(path),
            "is_dir": os.path.isdir(path), "is_link": os.path.islink(path)}

  async def write_bytes(self, path, data, verify=True):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
      f.write(data)
    self.writes.append(path)
    return {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}

  async def ensure_task_workdir(self):
    os.makedirs(self._wd, exist_ok=True)
    self.state.task_workdir = self._wd
    return self._wd


def make(tmp_path, with_io=True, **knobs):
  ctx = fakes.make_ctx(tmp_path, **knobs)
  ctx.io = LocalIO(ctx.state, ctx.cfg.task_workdir) if with_io else None
  return ctx


def tool(ctx, name):
  return {s.name: s for s in ledger.specs(ctx)}[name]


def call(ctx, tool_name, /, **args):
  return asyncio.run(tool(ctx, tool_name).handler(ctx, args))


# ---------------------------------------------------------------- extract_json

def test_extract_json_variants():
  assert ledger.extract_json('{"a": 1}') == {"a": 1}
  assert ledger.extract_json({"a": 1}) == {"a": 1}
  fenced = "Here is the contract:\n```json\n{\"a\": [1, 2,], 'b': True, // note\n \"c\": 1e3,}\n```\nDone."
  assert ledger.extract_json(fenced) == {"a": [1, 2], "b": True, "c": 1000.0}
  assert ledger.extract_json("prefix {'x': None, 'y': 'it\\'s'} suffix") == {"x": None, "y": "it's"}
  assert ledger.extract_json('{"a": {"b": [1, 2, {"c": "cut off he') == {"a": {"b": [1, 2, {"c": "cut off he"}]}}
  assert ledger.extract_json("```\n[1, 2, 3]\n```") == [1, 2, 3]
  assert ledger.extract_json("no json here") is None
  assert ledger.extract_json("") is None
  assert ledger.extract_json(None) is None
  assert ledger.extract_json('"{\\"k\\": 2}"') == {"k": 2}


def test_parse_number():
  assert ledger.parse_number("1,234.5 kN") == (1234.5, "1,234.5 kN", "kN")
  assert ledger.parse_number("12,5")[0] == 12.5
  assert ledger.parse_number("1 234")[0] == 1234.0
  assert ledger.parse_number("−2.5%")[0] == -2.5 and ledger.parse_number("−2.5%")[2] == "%"
  assert ledger.parse_number(7)[0] == 7.0
  assert ledger.parse_number(True)[0] is None
  assert ledger.parse_number("abc")[0] is None
  assert ledger.parse_number(float("nan"))[0] is None


# ---------------------------------------------------------------- validate_contract

MESSY = """Sure, here is the contract.
```json
{
  'task_type': 'Calculation / sizing',
  "discipline": "Electrical power",
  "deliverables": [
    "output/Feeder_Schedule.xlsx",
    {"path": "`/app/output/Design Basis.md`", "required_contents": "Scope; Method; Results", "format": "markdown"},
    {"path": "'/app/output/submission.zip'", "layout": ["calc/book.xlsx", {"member": "report.md", "template": "templates/report.md"}]},
    {"path": "/app/output/drawings/"},
    {"path": "/app/output/Design Basis.md", "required_contents": ["Assumptions"]},
  ],
  "requirements": "Voltage drop within 3 %\\n- Use copper conductors",
  "hard_constraints": [
    {"statement": "Ampacity >= design current", "check": "I_z >= I_b for every feeder", "limit": "I_b"},
    "Voltage drop <= 3 %",
  ],
  "objective": {"statement": "Cheapest compliant design", "direction": "minimise", "metric": "total cost (USD)"},
  "ambiguities": [{"issue": "Ambient temperature not given"}],
  "app_actions": "Send the summary email to the client",
}
```"""


def test_validate_contract_messy_input():
  c, problems = ledger.validate_contract(MESSY, workdir="/app")
  assert c["task_type"] == "calculation" and c["discipline"] == "electrical"
  paths = [d["path"] for d in c["deliverables"]]
  assert paths == ["/app/output/Feeder_Schedule.xlsx", "/app/output/Design Basis.md",
                   "/app/output/submission.zip", "/app/output/drawings"]
  assert [d["id"] for d in c["deliverables"]] == ["D1", "D2", "D3", "D4"]
  assert [d["kind"] for d in c["deliverables"]] == ["file", "file", "zip", "dir"]
  assert [d["format"] for d in c["deliverables"]] == ["xlsx", "md", "zip", "dir"]
  # the duplicate path was merged, required contents united, split from a string
  assert c["deliverables"][1]["required_contents"] == ["Scope", "Method", "Results", "Assumptions"]
  layout = c["deliverables"][2]["layout"]
  assert layout[0] == {"member": "calc/book.xlsx", "format": "xlsx", "template": None}
  assert layout[1]["member"] == "report.md" and layout[1]["template"] == "/app/templates/report.md"
  assert [r["id"] for r in c["requirements"]] == ["Q1", "Q2"]
  assert c["requirements"][1]["statement"] == "Use copper conductors"
  assert [h["id"] for h in c["hard_constraints"]] == ["H1", "H2"]
  assert c["objective"]["direction"] == "min"
  assert c["ambiguities"][0]["id"] == "A1" and c["app_actions"][0]["id"] == "M1"
  assert c["app_actions"][0]["action"].startswith("Send the summary")
  text = "\n".join(problems)
  assert "relative path 'output/Feeder_Schedule.xlsx'" in text
  assert "hard constraints without a check" in text and "H2" in text and "H1," not in text
  assert "no baseline" in text
  assert "ambiguities without an adopted reading" in text
  assert "duplicate" in text
  json.dumps(c)  # serialisable


def test_validate_contract_problems():
  c, problems = ledger.validate_contract({"requirements": [{"statement": "x"}]})
  assert any(p.startswith("no deliverables") for p in problems)
  c, problems = ledger.validate_contract(
      {"deliverables": [{"path": "<workdir>/out.xlsx"}, {"path": "/app/a.docx", "format": "pdf"},
                        {"path": "/app/Out/R.md"}, {"path": "/app/out/r.md"}],
       "objective": {"statement": "x", "direction": "sideways"}}, workdir="/app")
  text = "\n".join(problems)
  assert "placeholder" in text
  assert "format says 'pdf'" in text and c["deliverables"][1]["format"] == "docx"
  assert "differ only by letter case" in text
  assert "direction 'sideways' is invalid" in text and c["objective"]["direction"] == "none"
  c, problems = ledger.validate_contract("not json at all")
  assert c["deliverables"] == [] and "could not be parsed" in problems[0]
  c, problems = ledger.validate_contract({"deliverables": ["rel/x.csv"]})
  assert c["deliverables"][0]["path"] == "rel/x.csv" and any("give the absolute path" in p for p in problems)


def test_validate_contract_ids_and_types():
  c, _ = ledger.validate_contract({
      "contract": {
          "deliverables": {"D7": {"path": "/w/a.json"}, "D7b": {"path": "/w/b.csv", "kind": "folder"}},
          "requirements": [{"id": "Q1", "statement": "a", "value": "3.5", "hard": "yes"},
                           {"id": "Q1", "statement": "b", "value": "about 4"},
                           {"statement": "c", "value": 2}],
          "hard_constraints": [{"id": "Q1", "constraint": "h", "test": "t"}],
      }})
  assert [d["id"] for d in c["deliverables"]] == ["D7", "D7b"]
  assert c["deliverables"][1]["kind"] == "dir"
  ids = [r["id"] for r in c["requirements"]]
  assert ids[0] == "Q1" and len(set(ids)) == 3
  assert c["requirements"][0]["value"] == 3.5 and c["requirements"][0]["hard"] is True
  assert c["requirements"][0]["type"] == "quantitative"
  assert c["requirements"][1]["value"] == "about 4" and c["requirements"][1]["type"] == "qualitative"
  # an id used in two sections is made unique
  assert c["hard_constraints"][0]["id"] != "Q1" and c["hard_constraints"][0]["check"] == "t"


# ---------------------------------------------------------------- submit_contract

def test_submit_contract_stores_seeds_and_pushes(tmp_path):
  ctx = make(tmp_path)
  wd = ctx.workdir
  out = call(ctx, "submit_contract", contract=MESSY.replace("/app", wd))
  assert out.startswith("contract stored: 4 deliverables")
  assert "PROBLEMS" in out and "H2" in out
  assert ctx.state.contract["deliverables"][0]["path"] == f"{wd}/output/Feeder_Schedule.xlsx"
  rows = ctx.state.ledger["constraints"]
  assert [(r["id"], r["status"], r["hard"]) for r in rows] == [("H1", "unknown", True), ("H2", "unknown", True)]
  assert len(ctx.state.red_rows()) == 2
  pushed = Path(ctx.state.task_workdir) / "contract.json"
  assert json.loads(pushed.read_text())["deliverables"][0]["id"] == "D1"
  assert json.loads((ctx.state.dir / "contract.json").read_text())["hard_constraints"][1]["id"] == "H2"
  # the template named for the zip member does not exist in the container
  assert "does not exist in the task container" in out
  # resubmitting keeps one seed per constraint and drops seeds of removed constraints
  c2 = json.loads(pushed.read_text())
  c2["hard_constraints"] = c2["hard_constraints"][:1]
  c2["hard_constraints"][0]["statement"] = "Ampacity at least the design current"
  out = call(ctx, "submit_contract", contract=c2)
  rows = ctx.state.ledger["constraints"]
  assert [r["id"] for r in rows] == ["H1"] and rows[0]["statement"].startswith("Ampacity at least")


def test_submit_contract_rejects_garbage_and_keeps_previous(tmp_path):
  ctx = make(tmp_path, with_io=False)
  call(ctx, "submit_contract", contract={"deliverables": [f"{ctx.workdir}/a.md"]})
  out = call(ctx, "submit_contract", contract="I could not find anything")
  assert out.startswith("error:")
  assert ctx.state.contract["deliverables"][0]["path"].endswith("/a.md")
  assert call(ctx, "submit_contract").startswith("error:")
  # fields passed at the top level are accepted
  out = call(ctx, "submit_contract", deliverables=[f"{ctx.workdir}/b.md"])
  assert ctx.state.contract["deliverables"][0]["path"].endswith("/b.md")
  assert "no blocking problems" in out


def test_submit_contract_never_writes_into_a_deliverable_folder(tmp_path):
  ctx = make(tmp_path)
  ctx.state.task_workdir = f"{ctx.workdir}/output"
  out = call(ctx, "submit_contract", contract={"deliverables": [f"{ctx.workdir}/output/a.md"]})
  assert not ctx.io.writes
  assert "inside the harness working folder" in out


# ---------------------------------------------------------------- numbers ledger

def test_ledger_number(tmp_path):
  ctx = make(tmp_path, with_io=False)
  out = call(ctx, "ledger_number", name="Feeder F1 voltage drop", value="2.10", unit="%", formula="dV/V")
  assert "recorded Feeder F1 voltage drop = 2.10 %" in out
  row = ctx.state.ledger["numbers"][0]
  assert row["value"] == 2.1 and row["text"] == "2.10" and row["unit"] == "%" and row["id"] == row["name"]
  assert call(ctx, "ledger_number", name="x", value="twelve", unit="kN").startswith("error:")
  assert "unit is required" in call(ctx, "ledger_number", name="x", value=3)
  out = call(ctx, "ledger_number", name="Load", value="12.5 kN")
  assert ctx.state.ledger["numbers"][-1]["unit"] == "kN" and ctx.state.ledger["numbers"][-1]["value"] == 12.5
  out = call(ctx, "ledger_number", name="Load", value=13, unit="kN")
  assert "replaced 12.5 kN" in out and len(ctx.state.ledger["numbers"]) == 2
  out = call(ctx, "ledger_number", rows=[{"id": "N1", "name": "a", "value": 1, "unit": "-"},
                                         {"name": "b", "value": "bad", "unit": "m"}])
  assert "recorded 1 numbers" in out and "errors (not recorded)" in out


# ---------------------------------------------------------------- constraint ledger

def test_ledger_constraint_utilisation_and_warning(tmp_path):
  ctx = make(tmp_path, with_io=False)
  out = call(ctx, "ledger_constraint", statement="Voltage drop not to exceed 3 %", computed="2.4", limit="3",
             unit="%", status="pass")
  row = ctx.state.ledger["constraints"][0]
  assert row["utilisation"] == 0.8 and row["status"] == "pass" and row["sense"] == "max" and row["hard"] is True
  assert "WARNING" not in out and "no red rows" in out
  # status says pass but the computed value exceeds the upper limit
  out = call(ctx, "ledger_constraint", id="C9", statement="Deflection limit", computed=31, limit=25, unit="mm",
             status="pass")
  row = ctx.state.ledger["constraints"][1]
  assert row["utilisation"] == 1.24 and "WARNING" in out and "above the limit" in out and row["warning"]
  # a lower limit: utilisation is limit / computed
  out = call(ctx, "ledger_constraint", id="C10", statement="Cover", computed=50, limit=40, unit="mm", sense="min",
             status="pass")
  row = ctx.state.ledger["constraints"][2]
  assert row["utilisation"] == 0.8 and "WARNING" not in out
  out = call(ctx, "ledger_constraint", id="C11", statement="Insulation resistance at least 100 MOhm", computed=80,
             limit=100, status="pass")
  assert ctx.state.ledger["constraints"][3]["sense"] == "min" and "below the minimum" in out
  # missing status is derived; a model-supplied utilisation is kept
  out = call(ctx, "ledger_constraint", id="C12", statement="Stress", computed=120, limit=100, unit="MPa")
  assert ctx.state.ledger["constraints"][4]["status"] == "fail" and "set to 'fail'" in out
  out = call(ctx, "ledger_constraint", id="C13", statement="Util", utilisation=1.3, status="pass")
  assert "WARNING" in out and ctx.state.ledger["constraints"][5]["utilisation"] == 1.3
  tally = ledger.ledger_tally(ctx.state.ledger)
  # a hard row stored as 'pass' whose own numbers breach the limit is red, like a failing one
  assert tally["fail"] == 1 and tally["red"] == ["C9", "C11", "C12", "C13"]
  assert [r["id"] for r in ctx.state.red_rows()] == ["C9", "C11", "C12", "C13"]
  # fixing the row clears the warning
  call(ctx, "ledger_constraint", id="C9", computed=20, limit=25, status="pass")
  row = ctx.state.ledger["constraints"][1]
  assert row["warning"] == "" and row["utilisation"] == 0.8 and row["statement"] == "Deflection limit"
  assert call(ctx, "ledger_constraint", status="pass").startswith("error:")


def test_ledger_constraint_items_replace_seed(tmp_path):
  ctx = make(tmp_path, with_io=False)
  call(ctx, "submit_contract", contract={
      "deliverables": [f"{ctx.workdir}/s.xlsx"],
      "hard_constraints": [{"statement": "Ampacity", "check": "Iz >= Ib", "limit": "Ib"},
                           {"statement": "VD max 3 %", "check": "vd <= 3", "limit": "3 %"}],
      "requirements": [{"statement": "Use the 2023 price book", "check": "prices match", "hard": False}]})
  assert [r["id"] for r in ctx.state.red_rows()] == ["H1", "H2"]
  out = call(ctx, "ledger_constraint", rows=[
      {"id": "H2", "item": "F-01", "computed": 2.1, "status": "pass"},
      {"id": "H2", "item": "F-02", "computed": 3.4, "status": "fail"},
      {"id": "Q1", "status": "pass", "note": "all 12 unit prices read from the price book sheet"}])
  rows = {r["id"]: r for r in ctx.state.ledger["constraints"]}
  assert set(rows) == {"H1", "H2/F-01", "H2/F-02", "Q1"}  # the H2 seed was replaced by its item rows
  assert rows["H2/F-01"]["limit"] == 3.0 and rows["H2/F-01"]["unit"] == "%" and rows["H2/F-01"]["utilisation"] == 0.7
  assert rows["H2/F-01"]["statement"] == "VD max 3 %" and rows["H2/F-01"]["ref"] == "H2"
  assert rows["H2/F-02"]["item"] == "F-02" and rows["Q1"]["hard"] is False
  assert "recorded 3 rows" in out and "RED" in out and "H2/F-02 (fail)" in out and "H1 (unknown)" in out
  # updating the seeded row itself clears the seed flag and the placeholder note
  call(ctx, "ledger_constraint", id="H1", status="assumed", note="ambient 30 C assumed")
  rows = {r["id"]: r for r in ctx.state.ledger["constraints"]}
  assert rows["H1"]["seed"] is False and rows["H1"]["note"] == "ambient 30 C assumed"
  assert [r["id"] for r in ctx.state.red_rows()] == ["H2/F-02"]
  saved = json.loads((ctx.state.dir / "ledger.json").read_text())
  assert {r["id"] for r in saved["constraints"]} == set(rows)
  shown = call(ctx, "ledger_show", what="red")
  assert "H2/F-02" in shown and "H2/F-01" not in shown
  assert "CONTRACT" in call(ctx, "ledger_show", what="contract")


# ---------------------------------------------------------------- plan

def test_plan_coverage_and_submit_plan(tmp_path):
  ctx = make(tmp_path)
  call(ctx, "submit_contract", contract={
      "deliverables": [f"{ctx.workdir}/out/schedule.xlsx", f"{ctx.workdir}/out/memo.md"],
      "requirements": [{"statement": f"r{i}", "check": "c"} for i in range(1, 6)],
      "hard_constraints": [{"statement": "h1", "check": "c"}, {"statement": "h2", "check": "c"}],
      "objective": {"statement": "min cost", "direction": "min", "metric": "cost", "baseline": "largest size"},
      "app_actions": [{"app": "mail", "action": "send"}]})
  plan = "1. Build schedule.xlsx (Q1-Q3, H1).\n2. Write the memo for D2 and Q5."
  missing = ledger.plan_coverage(ctx.state.contract, plan)
  assert missing == ["H2", "Q4", "M1"]
  out = call(ctx, "submit_plan", plan_md=plan)
  assert "3 of 10 contract rows are NOT mapped" in out and "H2, Q4, M1" in out
  assert "naive compliant baseline" in out
  assert ctx.state.plan_md == plan
  assert (Path(ctx.state.task_workdir) / "plan.md").read_text() == plan
  full = plan + "\n3. H2 check per feeder; Q4 citations; M1 email; baseline: largest conductor everywhere."
  out = call(ctx, "submit_plan", plan_md=full)
  assert "all 10 contract rows are mapped (unmapped rows: 0)" in out and "never mentions" not in out
  assert call(ctx, "submit_plan", plan_md="  ").startswith("error:")


# ---------------------------------------------------------------- notebook

def test_notebook(tmp_path):
  ctx = make(tmp_path, with_io=False, notebook_max_chars=300)
  text = "## Facts\n- V = 480 V (SLD sheet E-1)\n## Decisions\n## Key numbers\n## Deliverable status\n" \
         "## Open questions\n## Next steps\n"
  out = call(ctx, "notebook", text=text)
  assert out.startswith("notebook saved") and "missing" not in out
  assert ctx.state.notebook == text.strip()
  assert (ctx.state.dir / "notebook.md").read_text() == text.strip()
  out = call(ctx, "notebook", text="x" * 1000)
  assert "CUT at 300" in out and len(ctx.state.notebook) < 400
  before = ctx.state.notebook
  assert call(ctx, "notebook", text="").startswith("error:")
  assert ctx.state.notebook == before
  out = call(ctx, "notebook", text="## Facts\nonly facts")
  assert "sections missing: Decisions" in out


# ---------------------------------------------------------------- rendering and specs

def test_render_contract_and_ledger_fit_budget(tmp_path):
  ctx = make(tmp_path, with_io=False)
  contract = {
      "deliverables": [{"path": f"/app/output/very/long/folder/name/deliverable_{i}.xlsx",
                        "required_contents": [f"Column {k}" for k in range(30)]} for i in range(6)],
      "requirements": [{"statement": "requirement text " * 20, "check": "check text " * 20, "hard": i % 2 == 0}
                       for i in range(80)],
      "hard_constraints": [{"statement": "hard statement " * 20, "check": "c " * 50, "limit": "10"} for _ in range(1)]
      + [{"statement": f"hard {i} " * 10, "check": "c"} for i in range(20)],
      "objective": {"statement": "minimise cost", "direction": "min", "metric": "USD", "baseline": "b"},
  }
  c, _ = ledger.validate_contract(contract)
  text = ledger.render_contract(c, 3000)
  assert len(text) <= 3000
  for d in c["deliverables"]:
    assert d["path"] in text  # paths are never shortened
  assert "H1" in text and "Objective: min" in text
  assert ledger.render_contract({}, 100).startswith("CONTRACT: none")
  assert "shortened" in text.splitlines()[-1]  # a shortened contract says so
  # the governing-document register (notes) and each row's source survive every level of shortening
  big = {
      "deliverables": [{"path": "/app/out/s.xlsx"}],
      "requirements": [{"statement": f"voltage drop of feeder group {i} within the criteria limit " * 2,
                        "source": f"criteria/Design_Criteria_RevC.pdf p.{i}", "check": "vd <= 3 for every row"}
                       for i in range(25)],
      "hard_constraints": [{"statement": f"derated ampacity of every feeder at least the design current, case {i} " * 2,
                            "source": "criteria/Design_Criteria_RevC.pdf p.4", "limit": "Iz >= Ib",
                            "check": "ampacity >= current per row"} for i in range(25)],
      "notes": "GOVERNING: Design_Criteria_RevC.pdf governs over RevB (superseded). " * 6,
  }
  c, _ = ledger.validate_contract(big)
  full = ledger.render_contract(c, 40000)
  assert "shortened" not in full and full.count("GOVERNING") == 6
  for budget in (9000, 6000, 4000):
    text = ledger.render_contract(c, budget)
    assert len(text) <= budget
    assert "Notes: GOVERNING: Design_Criteria_RevC.pdf governs over RevB" in text, budget
    assert text.count("[criteria/Design_Crit") >= 25, budget  # shortened, never dropped
    assert "shortened" in text.splitlines()[-1], budget
  for i in range(150):
    ctx.state.upsert_constraint({"id": f"C{i}", "statement": "statement " * 12, "computed": i, "limit": 100,
                                 "status": "fail" if i == 140 else "pass", "hard": True})
    ctx.state.upsert_number({"id": f"N{i}", "name": f"number {i}", "value": i * 1.5, "unit": "kN"})
  text = ledger.render_ledger(ctx.state.ledger, 2500)
  assert len(text) <= 2500
  lines = text.splitlines()
  assert "RED" in lines[0] and "C140" in lines[0]
  assert lines[2].startswith("! C140")  # red rows first
  assert "NUMBERS (150 rows)" in text
  assert "no red rows" in ledger.render_ledger({"constraints": [], "numbers": []})
  # many items passing one contract constraint fold into a single line with the worst utilisation
  rows = [{"id": f"H1/F-{i:02d}", "ref": "H1", "item": f"F-{i:02d}", "statement": "VD max 3 %", "status": "pass",
           "hard": True, "utilisation": i / 20} for i in range(1, 13)]
  rows.append({"id": "H1/F-13", "ref": "H1", "item": "F-13", "statement": "VD max 3 %", "status": "fail", "hard": True})
  text = ledger.render_ledger({"constraints": rows, "numbers": []})
  assert "H1 | pass x12 items" in text and "worst util 0.6 (F-12)" in text
  assert "! H1/F-13" in text and "H1/F-05" not in text


def test_specs_shape(tmp_path):
  ctx = make(tmp_path, with_io=False)
  specs = ledger.specs(ctx)
  assert [s.name for s in specs] == ["notebook", "ledger_number", "ledger_constraint", "ledger_show",
                                     "submit_contract", "submit_plan"]
  for s in specs:
    assert s.access == tooling.MEMORY
    schema = s.schema()
    json.dumps(schema)
    assert schema["function"]["parameters"]["type"] == "object"
    assert len(s.description) < 900
  reg = tooling.ToolRegistry()
  reg.extend(specs)
  assert len(reg.for_role("worker")) == 6 and not reg.for_role("verifier")


def test_handlers_survive_odd_arguments(tmp_path):
  ctx = make(tmp_path, with_io=False)
  for name in ("notebook", "ledger_number", "ledger_constraint", "ledger_show", "submit_contract", "submit_plan"):
    for args in ({}, {"text": None, "value": [], "rows": "x", "contract": 5, "plan_md": 7, "what": {}, "id": {}}):
      out = asyncio.run(tool(ctx, name).handler(ctx, dict(args)))
      assert isinstance(out, str) and out


def test_push_failure_is_contained_and_cancel_propagates(tmp_path):
  import taskbridge  # pylint: disable=import-outside-toplevel
  ctx = make(tmp_path)

  async def boom(path, data, verify=True):
    raise RuntimeError("disk full")
  ctx.io.write_bytes = boom
  out = call(ctx, "submit_contract", contract={"deliverables": [f"{ctx.workdir}/a.md"]})
  assert out.startswith("contract stored") and "copy:" not in out

  async def cancelled(path, data, verify=True):
    raise taskbridge.Cancelled()
  ctx.io.write_bytes = cancelled
  with pytest.raises(taskbridge.Cancelled):
    call(ctx, "submit_plan", plan_md="step 1")


# ---------------------------------------------------------------- review fixes

def _row(ctx, **args):
  out = call(ctx, "ledger_constraint", **args)
  rows = ctx.state.ledger["constraints"]
  return (rows[-1] if rows else None), out


@pytest.mark.parametrize("statement,computed,limit", [
    ("Factor of safety shall not be less than 1.5", "1.2", "1.5"),
    ("Cover shall be no less than 40 mm", "30", "40"),
    ("Minimum clearance shall not be below 3 m", "2.5", "3"),
    ("Capacity shall be greater than 100 kW", "90", "100"),
    ("Slope of more than 2% required", "1", "2"),
    ("Finished floor must be above flood level 12.3 m", "12.0", "12.3"),
    ("Capacity shall exceed the demand", "90", "100"),
])
def test_minimum_wordings_are_not_read_as_maximum(tmp_path, statement, computed, limit):
  ctx = make(tmp_path, with_io=False)
  row, out = _row(ctx, statement=statement, computed=computed, limit=limit)
  assert row["sense"] == "min" and row["status"] == "fail" and "RED" in out
  # the stated status never picks the sense: a claimed pass is stored, flagged and red
  ctx = make(tmp_path / "b", with_io=False)
  row, out = _row(ctx, statement=statement, computed=computed, limit=limit, status="pass")
  assert row["sense"] == "min" and row["warning"] and "below the minimum" in out
  assert ledger.ledger_tally(ctx.state.ledger)["red"] == [row["id"]] and ctx.state.red_rows()


@pytest.mark.parametrize("statement", [
    "Voltage drop shall not exceed 3 %", "Deflection not to exceed L/360", "Load no more than 80 A",
    "THD less than 5 %", "Settlement at most 25 mm", "Fill not greater than 40 %"])
def test_maximum_wordings(tmp_path, statement):
  assert ledger.sense_from_text(statement) == "max"
  ctx = make(tmp_path, with_io=False)
  row, _ = _row(ctx, statement=statement, computed="2", limit="3")
  assert row["status"] == "pass" and row["sense"] == "max"


def test_unclear_sense_is_asked_for_not_guessed(tmp_path):
  ctx = make(tmp_path, with_io=False)
  # both a minimum and a maximum in the wording: never decided from the status
  for status in (None, "pass"):
    args = {"statement": "Minimum insulation resistance within the test record", "computed": "50", "limit": "100"}
    if status:
      args["status"] = status
    row, out = _row(ctx, **args)
    assert row["status"] == "unknown" and "sense='min'" in out and "RED" in out
  # no wording at all and no status: a pass is not invented from an assumed upper limit
  row, out = _row(ctx, statement="Factor of safety against sliding 1.5 required", computed="1.2", limit="1.5")
  assert row["status"] == "unknown" and "sense='max'" in out and "sense='min'" in out
  # ... while a breach of the documented default (upper limit) is still a fail
  row, out = _row(ctx, statement="Stress", computed="120", limit="100")
  assert row["status"] == "fail" and "sense='min'" in out
  # an explicit sense settles it
  row, out = _row(ctx, statement="Factor of safety against overturning 1.5 required", computed="1.2", limit="1.5",
                  sense="min")
  assert row["status"] == "fail" and row["sense"] == "min"
  # the contract's sense is used for its rows
  ctx = make(tmp_path / "c", with_io=False)
  call(ctx, "submit_contract", contract={"deliverables": [f"{ctx.workdir}/a.xlsx"], "hard_constraints": [
      {"statement": "Sliding factor of safety 1.5", "limit": "1.5", "sense": "min", "check": "FS >= 1.5"}]})
  assert ctx.state.contract["hard_constraints"][0]["sense"] == "min"
  row, _ = _row(ctx, id="H1", item="W1", computed="1.2")
  assert row["status"] == "fail" and row["sense"] == "min"


@pytest.mark.parametrize("args,needle", [
    ({"computed": "0.05", "limit": "3%"}, "percentage"),
    ({"computed": "5%", "limit": "0.03"}, "percentage"),
    ({"computed": "750 V", "limit": "0.6 kV"}, "'V' but the limit is in 'kV'"),
    ({"computed": "45000 mm", "limit": "30 m"}, "'mm' but the limit is in 'm'"),
    ({"computed": "25", "limit": "0.02 m", "unit": "mm"}, "limit is in 'm' but the row's unit is 'mm'"),
    ({"computed": "50 mΩ", "limit": "100 MΩ"}, "unit mismatch"),
])
def test_unit_mismatch_is_unknown_with_a_reason(tmp_path, args, needle):
  for status in (None, "pass"):
    ctx = make(tmp_path / str(status), with_io=False)
    extra = {"status": status} if status else {}
    row, out = _row(ctx, statement="Value shall not exceed the limit", **args, **extra)
    assert row["status"] == "unknown" and row["utilisation"] is None
    assert "unit mismatch" in out and needle in out and "RED" in out


def test_limit_forms_that_are_not_one_number(tmp_path):
  ctx = make(tmp_path, with_io=False)
  for limit in ("0.95-1.05", "6 to 8", "0.95 – 1.05 pu"):
    out = call(ctx, "ledger_constraint", statement="Voltage within range", computed="0.90", limit=limit)
    assert out.startswith("error:") and "two rows" in out and not ctx.state.ledger["constraints"]
  # a limit whose trailing text is not a unit is kept as text and never compared
  row, out = _row(ctx, statement="Ampacity shall not exceed the limit", computed="110",
                  limit="125% of 80 A = 100 A")
  assert row["status"] == "unknown" and isinstance(row["limit"], str) and "not read as a number" in out
  # a contract limit with its unit still serves a bare computed number
  ctx = make(tmp_path / "b", with_io=False)
  call(ctx, "submit_contract", contract={"deliverables": [f"{ctx.workdir}/a.xlsx"], "hard_constraints": [
      {"statement": "Voltage drop shall not exceed 3 %", "limit": "3 %", "check": "vd <= 3"}]})
  row, out = _row(ctx, id="H1", item="F1", computed="2.1")
  assert row["status"] == "pass" and row["limit"] == 3.0 and row["unit"] == "%"
  row, out = _row(ctx, id="H1", item="F2", computed="0.05")
  assert "fraction" in out and "5 %" in out


def test_contract_keeps_same_statement_with_other_limit_or_item(tmp_path):
  c, problems = ledger.validate_contract({
      "deliverables": ["/w/a.xlsx"],
      "hard_constraints": [
          {"statement": "Minimum clear cover", "limit": "40 mm", "item": "footing", "check": "c >= 40"},
          {"statement": "Minimum clear cover", "limit": "25 mm", "item": "slab", "check": "c >= 25"},
          {"statement": "Minimum clear cover", "limit": "25 mm", "item": "slab", "check": "c >= 25"},
          {"name": "VD limit", "limit": "3 %", "check": "vd <= 3"}, {"id": "H9", "check": "nothing stated"}],
      "requirements": [{"statement": "Design temperature", "value": "40", "unit": "C", "hard": "critical"},
                       {"statement": "Design temperature", "value": "-10", "unit": "C", "hard": "low"}]}, "/w")
  assert [(h["statement"], h["limit"]) for h in c["hard_constraints"]] == [
      ("Minimum clear cover", "40 mm"), ("Minimum clear cover", "25 mm"), ("VD limit", "3 %")]
  assert [(q["value"], q["hard"]) for q in c["requirements"]] == [(40.0, True), (-10.0, False)]
  assert any("H9" in p and "no statement (dropped)" in p for p in problems)


def test_contract_odd_shapes(tmp_path):
  c, problems = ledger.validate_contract(
      {"deliverables": {"/w/out/a.xlsx": "cable schedule", "/w/out/b.md": "memo"}}, "/w")
  assert [d["path"] for d in c["deliverables"]] == ["/w/out/a.xlsx", "/w/out/b.md"]
  c, problems = ledger.validate_contract({"deliverables": ["/app/output/r.docx", "/w/out/x.csv"]}, "/w")
  notes = [p for p in problems if "outside the task workdir" in p]
  assert len(notes) == 1 and notes[0].startswith("note:") and "/app/output/r.docx" in notes[0]


def test_cut_contract_text_is_announced(tmp_path):
  full = json.dumps({"deliverables": [{"path": "/w/out/a.xlsx"}, {"path": "/w/out/b.docx"}],
                     "hard_constraints": [{"statement": "VD shall not exceed 3%", "limit": "3 %", "check": "x"}]})
  info = {}
  assert ledger.extract_json(full, info) and not info
  for n in (60, 75, 110, len(full) - 2):
    info = {}
    assert ledger.extract_json(full[:n], info) is not None and info.get("cut") is True
    _, problems = ledger.validate_contract(full[:n], "/w")
    assert "CUT" in problems[0]
  _, problems = ledger.validate_contract("```json\n" + full + "\n```", "/w")
  assert not any("CUT" in p for p in problems)
  ctx = make(tmp_path, with_io=False)
  out = call(ctx, "submit_contract", contract=full[:75])
  assert "PROBLEMS" in out and "CUT" in out and "no blocking problems" not in out


def test_resubmitted_contract_moves_rows_with_their_constraint(tmp_path):
  ctx = make(tmp_path, with_io=False)
  vd = {"statement": "Voltage drop shall not exceed 3%", "limit": "3 %", "check": "vd<=3"}
  amp = {"statement": "Ampacity at least the design current", "check": "Iz>=Ib"}
  sc = {"statement": "Short-circuit withstand at least the fault level", "check": "Icw>=Ik"}
  deliv = [f"{ctx.workdir}/o.xlsx"]
  call(ctx, "submit_contract", contract={"deliverables": deliv, "hard_constraints": [vd, amp]})
  call(ctx, "ledger_constraint", rows=[{"id": "H1", "item": "F1", "computed": "2.1"},
                                       {"id": "H2", "item": "F1", "computed": "120", "limit": "100"}])
  out = call(ctx, "submit_contract", contract={"deliverables": deliv, "hard_constraints": [sc, vd, amp]})
  rows = {r["id"]: r for r in ctx.state.ledger["constraints"]}
  assert set(rows) == {"H1", "H2/F1", "H3/F1"} and "moved" in out
  assert rows["H1"]["seed"] and rows["H1"]["status"] == "unknown" and "Short-circuit" in rows["H1"]["statement"]
  assert rows["H2/F1"]["ref"] == "H2" and "Voltage drop" in rows["H2/F1"]["statement"]
  assert rows["H3/F1"]["ref"] == "H3" and [r["id"] for r in ctx.state.red_rows()] == ["H1"]
  # a constraint removed while its id passes to another one: its rows are detached, not re-used
  call(ctx, "submit_contract", contract={"deliverables": deliv, "hard_constraints": [vd, amp]})
  rows = {r["id"]: r for r in ctx.state.ledger["constraints"]}
  assert set(rows) == {"H1/F1", "H2/F1"} and "Voltage drop" in rows["H1/F1"]["statement"]
  # a reworded constraint keeps its rows
  call(ctx, "submit_contract", contract={"deliverables": deliv, "hard_constraints": [
      {**vd, "statement": "Voltage drop must not exceed 3 percent"}, amp]})
  assert {r["id"] for r in ctx.state.ledger["constraints"]} == {"H1/F1", "H2/F1"}


def test_batch_rows_must_be_objects(tmp_path):
  ctx = make(tmp_path, with_io=False)
  out = call(ctx, "ledger_constraint", rows=["H1 pass", "H2 pass"])
  assert out.startswith("error: `rows` must be a list of objects")


def test_schema_size_budget(tmp_path):
  ctx = make(tmp_path, with_io=False)
  sizes = {s.name: len(json.dumps(s.schema(), separators=(",", ":"), ensure_ascii=False)) for s in ledger.specs(ctx)}
  assert sum(sizes.values()) < 8200, sizes  # was 9,671 before the trim
  props = {s.name: s.parameters["properties"] for s in ledger.specs(ctx)}
  assert props["ledger_constraint"]["rows"]["items"] == {"type": "object"}
  hard = props["submit_contract"]["contract"]["properties"]["hard_constraints"]["items"]["properties"]
  assert hard["sense"]["enum"] == ["max", "min"]
