# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""Tests for harness/tools/linters.py: every check on small generated deliverables."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
import time
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import fakes  # noqa: E402  pylint: disable=wrong-import-position
import taskbridge  # noqa: E402
from harness import state as state_mod  # noqa: E402
from harness import tooling  # noqa: E402
from harness.tools import ledger  # noqa: E402
from harness.tools import linters  # noqa: E402


class LocalIO:
  """Stand-in for bridge.TaskIO: the "task container" is the local filesystem."""

  def __init__(self):
    self.calls = []

  async def stat(self, path):
    self.calls.append(("stat", path))
    if not os.path.lexists(path):
      return None
    link = os.path.islink(path)
    st = os.lstat(path) if link and not os.path.exists(path) else os.stat(path)
    return {"size": st.st_size, "mtime": st.st_mtime, "is_file": os.path.isfile(path),
            "is_dir": os.path.isdir(path), "is_link": link}

  async def exists(self, path):
    return os.path.lexists(path)

  async def find(self, root, max_depth=6, limit=5000):
    self.calls.append(("find", root))
    out = []
    if not os.path.isdir(root):
      return out
    base = root.rstrip("/").count("/")
    for dirpath, dirnames, filenames in os.walk(root):
      depth = dirpath.rstrip("/").count("/") - base
      if depth >= max_depth:
        dirnames[:] = []
        continue
      for name in sorted(dirnames + filenames):
        p = os.path.join(dirpath, name)
        st = os.lstat(p)
        kind = "l" if os.path.islink(p) else ("d" if os.path.isdir(p) else "f")
        out.append({"path": p, "size": st.st_size, "mtime": st.st_mtime, "type": kind})
        if len(out) >= limit:
          return out
    return out

  async def read_bytes(self, path, max_bytes=None):
    with open(path, "rb") as f:
      return f.read() if max_bytes is None else f.read(max_bytes)

  async def sha256(self, path):
    try:
      with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()
    except OSError:
      return None

  async def local_copy(self, path, refresh=False):
    self.calls.append(("local_copy", path))
    return Path(path)


@pytest.fixture(autouse=True, params=["own", "writers"])
def verifier(request, monkeypatch):
  """Every test runs twice: with the linters' own parse check only (as when
  writers.py is absent) and with `writers.verify_file` when that module exists."""
  if request.param == "own":
    async def none(run, path):
      return None
    monkeypatch.setattr(linters, "_verify_with_writers", none)
  else:
    pytest.importorskip("harness.tools.writers")
  return request.param


def make(tmp_path, contract=None, **knobs):
  ctx = fakes.make_ctx(tmp_path, **knobs)
  ctx.io = LocalIO()
  if contract is not None:
    set_contract(ctx, contract)
  return ctx


def set_contract(ctx, contract):
  c, _ = ledger.validate_contract(contract, ctx.workdir)
  ctx.state.contract = c
  return c


def lint(ctx, quick=False, **kw):
  return asyncio.run(linters.run_linters(ctx, quick=quick, **kw))


def has(issues, text, severity=None):
  hits = [i for i in issues if text in i["problem"] and (severity is None or i["severity"] == severity)]
  return bool(hits)


def out_path(ctx, name):
  p = Path(ctx.workdir) / "output" / name
  p.parent.mkdir(parents=True, exist_ok=True)
  return p


def write_xlsx(path, sheets, defined=None):
  import openpyxl  # pylint: disable=import-outside-toplevel
  wb = openpyxl.Workbook()
  wb.remove(wb.active)
  for name, rows in sheets.items():
    ws = wb.create_sheet(name)
    for row in rows:
      ws.append(row)
  for name, ref in (defined or {}).items():
    from openpyxl.workbook.defined_name import DefinedName  # pylint: disable=import-outside-toplevel
    wb.defined_names[name] = DefinedName(name, attr_text=ref)
  wb.save(str(path))


GOOD_ROWS = [
    ["Item", "Description", "Qty", "Amount (USD)"],
    ["A1", "Cable 3x95", 10, 1200.5],
    ["A2", "Cable 3x50", 4, 310.25],
    ["A3", "Breaker 100 A", 2, 489.25],
    ["Total", None, 16, 2000.0],
]


# ---------------------------------------------------------------- clean run

def test_clean_deliverables_pass(tmp_path):
  ctx = make(tmp_path)
  xlsx, md = out_path(ctx, "Schedule.xlsx"), out_path(ctx, "Design Basis.md")
  write_xlsx(xlsx, {"Schedule": GOOD_ROWS})
  md.write_text("# Design Basis\n\n## Scope\nFeeders F1 to F3.\n\n## Results\nTotal cost is 2,000.00 USD.\n\n"
                "| Item | Amount (USD) |\n|---|---|\n| A | 1,500.00 |\n| B | 500.00 |\n| Total | 2,000.00 |\n")
  set_contract(ctx, {
      "deliverables": [{"path": str(xlsx), "required_contents": ["Schedule", "Amount (USD)"]},
                       {"path": str(md), "required_contents": ["Scope", "Results"]}],
      "hard_constraints": [{"statement": "VD max 3 %", "check": "vd <= 3"}],
      "requirements": [{"statement": "state the total", "check": "memo has the total", "hard": True}],
      "objective": {"statement": "min cost", "direction": "min", "metric": "total cost (USD)", "baseline": "x"},
  })
  ctx.state.upsert_constraint({"id": "H1", "statement": "VD max 3 %", "computed": 2.1, "limit": 3, "status": "pass"})
  ctx.state.upsert_constraint({"id": "Q1", "statement": "total stated", "status": "pass", "hard": True})
  ctx.state.upsert_number({"id": "cost", "name": "Total cost", "value": 2000.0, "unit": "USD"})
  ctx.state.upsert_number({"id": "base", "name": "Baseline total cost", "value": 2600.0, "unit": "USD",
                           "deliverable": "none"})
  issues = lint(ctx)
  assert issues == [], linters.render_issues(issues)
  assert linters.render_issues(issues) == "PASS"
  assert ctx.state.deliverable_status[str(xlsx)]["exists"] is True
  assert ctx.state.deliverable_status[str(xlsx)]["parsed_ok"] is True
  assert not (ctx.state.dir / "lint").exists() or not list((ctx.state.dir / "lint").iterdir())


# ---------------------------------------------------------------- a. paths

def test_missing_and_near_miss_paths(tmp_path):
  ctx = make(tmp_path)
  out = Path(ctx.workdir) / "output"
  out.mkdir()
  (out / "report.MD").write_text("# r\nbody")  # wrong case
  (out / "calc.xls").write_text("x")  # wrong extension
  other = Path(ctx.workdir) / "work"
  other.mkdir()
  (other / "memo.docx").write_text("x")  # right name, wrong folder
  set_contract(ctx, {"deliverables": [f"{out}/Report.md", f"{out}/calc.xlsx", f"{out}/memo.docx",
                                      f"{out}/nothing.json", f"{ctx.workdir}/nowhere/x.csv"]})
  issues = lint(ctx, quick=True)
  by = {i["deliverable"]: i for i in issues}
  a = by[f"{out}/Report.md"]
  assert a["severity"] == "blocker" and a["category"] == "deliverable_path_wrong"
  assert f"{out}/report.MD" in a["problem"] and "letter case" in a["problem"] and f"{out}/Report.md" in a["problem"]
  assert "different extension" in by[f"{out}/calc.xlsx"]["problem"]
  assert f"{other}/memo.docx" in by[f"{out}/memo.docx"]["problem"]
  assert "written during this run" in by[f"{out}/memo.docx"]["problem"]
  assert by[f"{out}/nothing.json"]["category"] == "requirement_omitted"
  assert "nothing exists" in by[f"{out}/nothing.json"]["problem"]
  assert "does not exist yet" in by[f"{ctx.workdir}/nowhere/x.csv"]["problem"]
  assert [i["id"] for i in issues] == [f"L{n}" for n in range(1, len(issues) + 1)]
  assert ctx.state.deliverable_status[f"{out}/Report.md"]["exists"] is False


def test_symlink_empty_dir_and_stub(tmp_path):
  ctx = make(tmp_path)
  out = Path(ctx.workdir) / "output"
  out.mkdir()
  real = Path(ctx.workdir) / "real.md"
  real.write_text("# real\ncontent")
  os.symlink(real, out / "link.md")
  (out / "empty.csv").write_text("")
  (out / "pkg").mkdir()
  (out / "pkg" / ".keep").write_text("")
  (out / "isdir.json").mkdir()
  stub = out / "solution.py"
  stub.write_text("print('stub')\n")
  old = time.time() - 7200
  os.utime(stub, (old, old))
  set_contract(ctx, {"deliverables": [f"{out}/link.md", f"{out}/empty.csv", {"path": f"{out}/pkg/"},
                                      f"{out}/isdir.json", f"{out}/solution.py"]})
  issues = lint(ctx, quick=True)
  assert has(issues, "is a symlink", "blocker")
  assert has(issues, "is empty (0 bytes)", "blocker")
  assert has(issues, "holds no non-empty file", "blocker")
  assert has(issues, "is a folder but the contract expects a file", "blocker")
  assert has(issues, "has not been modified during this run", "major")
  assert [i["severity"] for i in issues] == sorted([i["severity"] for i in issues], key=linters.SEVERITIES.index)


# ---------------------------------------------------------------- b. parse / zip

def test_unparseable_files(tmp_path):
  ctx = make(tmp_path)
  bad_xlsx, bad_json, bad_py = out_path(ctx, "a.xlsx"), out_path(ctx, "b.json"), out_path(ctx, "c.py")
  bad_xlsx.write_text("this is not a workbook")
  bad_json.write_text('{"a": NaN, }')
  bad_py.write_text("def f(:\n  pass\n")
  set_contract(ctx, {"deliverables": [str(bad_xlsx), str(bad_json), str(bad_py)]})
  issues = lint(ctx, quick=True)
  assert len([i for i in issues if i["category"] == "deliverable_unparseable" and i["severity"] == "blocker"]) == 3
  assert has(issues, "a.xlsx does not open as xlsx") and has(issues, "b.json does not open as json")
  assert has(issues, "c.py does not open as py")
  assert ctx.state.deliverable_status[str(bad_xlsx)]["parsed_ok"] is False


def test_zip_layout_and_members(tmp_path):
  ctx = make(tmp_path)
  zpath = out_path(ctx, "submission.zip")
  with zipfile.ZipFile(zpath, "w") as zf:
    zf.writestr("submission/model.json", '{"ok": true}')  # wrapped in a folder: near miss
    zf.writestr("data.csv", "a,b\n1,2\n")
    zf.writestr("broken.json", "{not json")
    zf.writestr("__MACOSX/._data.csv", "junk")
  set_contract(ctx, {"deliverables": [{"path": str(zpath), "layout": ["model.json", "data.csv", "report.md",
                                                                      "broken.json"]}]})
  issues = lint(ctx, quick=True)
  assert has(issues, "zip member 'model.json' is missing; the archive holds 'submission/model.json'", "blocker")
  assert has(issues, "zip member 'report.md' is missing from the archive", "blocker")
  assert has(issues, "broken.json", "blocker") and any(
      i["category"] == "deliverable_unparseable" and i["severity"] == "blocker" for i in issues)
  assert has(issues, "stray files", "minor")
  assert not has(issues, "'data.csv' is missing")
  # a corrupt archive is one blocker, not a crash
  zpath.write_bytes(b"PK\x03\x04 garbage")
  issues = lint(ctx, quick=True)
  assert has(issues, "does not open as zip", "blocker")
  assert not any(i["location"].startswith("lint:") for i in issues)


def test_verify_file_from_writers_is_used(tmp_path, monkeypatch, verifier):
  import types  # pylint: disable=import-outside-toplevel
  if verifier == "own":
    monkeypatch.undo()  # this test needs the real hook into harness.tools.writers
  ctx = make(tmp_path)
  p = out_path(ctx, "a.md")
  p.write_text("# fine\ntext")
  set_contract(ctx, {"deliverables": [str(p)]})
  fake = types.ModuleType("harness.tools.writers")

  async def verify_file(ctx_, path):
    return {"path": path, "exists": True, "size": 5, "sha256": "ab", "format": "md", "parsed_ok": False,
            "summary": "", "problems": ["writer says no"]}
  fake.verify_file = verify_file
  monkeypatch.setitem(sys.modules, "harness.tools.writers", fake)
  import harness.tools as tools_pkg  # pylint: disable=import-outside-toplevel
  monkeypatch.setattr(tools_pkg, "writers", fake, raising=False)
  issues = lint(ctx, quick=True)
  assert has(issues, "writer says no", "blocker")


# ---------------------------------------------------------------- c. templates

def test_template_conformance_xlsx(tmp_path):
  ctx = make(tmp_path)
  tpl = Path(ctx.workdir) / "templates" / "schedule_TEMPLATE.xlsx"
  tpl.parent.mkdir()
  write_xlsx(tpl, {"Feeder Schedule": [["Project: {{PROJECT}}", None, None, None], [],
                                       ["Feeder ID", "Load (kW)", "Cable Size", "Voltage Drop (%)"]],
                   "Summary": [["Key", "Value"], ["Total cost", None]]},
             defined={"TotalCost": "Summary!$B$2"})
  deliv = out_path(ctx, "schedule.xlsx")
  write_xlsx(deliv, {"Feeder Schedule": [["Project: {{PROJECT}}", None, None, None], [],
                                         ["Feeder ID", "Load (kW)", "Cable size", "VD %"],
                                         ["F1", 10.0, "95 mm2", 1.2], ["F2", 12.0, "50 mm2", 2.2]],
                     "summary": [["Key", "Value"], ["Total cost", 10.0]]})
  set_contract(ctx, {"deliverables": [{"path": str(deliv), "template": str(tpl)}]})
  issues = lint(ctx)
  assert has(issues, "template sheets missing or renamed: 'Summary' (found 'summary'", "major")
  hdr = [i for i in issues if "template header columns missing or renamed" in i["problem"]][0]
  assert "'Cable Size' (found 'Cable size')" in hdr["problem"] and "'Voltage Drop (%)'" in hdr["problem"]
  assert hdr["location"].startswith("Feeder Schedule!")
  assert has(issues, "template defined names missing: TotalCost", "major")
  assert has(issues, "template placeholders are still unfilled", "major")
  # an untouched copy of the template is a blocker
  deliv.write_bytes(tpl.read_bytes())
  issues = lint(ctx)
  assert has(issues, "byte-identical to its template", "blocker")


def test_template_conformance_docx_csv_json(tmp_path):
  import docx  # pylint: disable=import-outside-toplevel
  ctx = make(tmp_path)
  tdir = Path(ctx.workdir) / "templates"
  tdir.mkdir()
  t = docx.Document()
  t.add_heading("1. Purpose", level=1)
  t.add_heading("2. Findings", level=1)
  t.add_heading("3. Recommendation", level=1)
  t.save(str(tdir / "memo_TEMPLATE.docx"))
  d = docx.Document()
  d.add_heading("1. Purpose", level=1)
  d.add_paragraph("Review of the submittal.")
  d.add_heading("2. FINDINGS", level=1)
  d.add_paragraph("All good.")
  memo = out_path(ctx, "memo.docx")
  d.save(str(memo))
  (tdir / "reg.csv").write_text("id,clause,value,unit\n")
  reg = out_path(ctx, "reg.csv")
  reg.write_text("id,Clause,value\nR1,4.2,10\n")
  (tdir / "rec.schema.json").write_text(json.dumps({
      "$schema": "http://json-schema.org/draft-07/schema#", "type": "object", "required": ["project", "items"],
      "properties": {"project": {"type": "string"}, "items": {"type": "array", "items": {
          "type": "object", "required": ["id", "size_mm"], "properties": {"size_mm": {"type": "number"}}}}}}))
  rec = out_path(ctx, "rec.json")
  rec.write_text(json.dumps({"project": "P", "items": [{"id": "a", "size_mm": "12"}]}))
  (tdir / "plain.json").write_text(json.dumps({"header": {"rev": "", "date": ""}, "rows": [{"tag": "", "kw": 0}]}))
  plain = out_path(ctx, "plain.json")
  plain.write_text(json.dumps({"header": {"rev": "B"}, "rows": [{"tag": "P-1", "kw": 5}]}))
  set_contract(ctx, {"deliverables": [
      {"path": str(memo), "template": str(tdir / "memo_TEMPLATE.docx")},
      {"path": str(reg), "template": str(tdir / "reg.csv")},
      {"path": str(rec), "template": str(tdir / "rec.schema.json")},
      {"path": str(plain), "template": str(tdir / "plain.json")},
      {"path": str(out_path(ctx, 'x.md')), "template": str(tdir / "gone.md")}]})
  out_path(ctx, "x.md").write_text("# x\nbody")
  issues = lint(ctx)
  assert has(issues, "template headings missing: '3. Recommendation'", "major")
  assert has(issues, "different letter case: '2. Findings'", "minor")
  assert has(issues, "CSV header columns missing or renamed versus the template: 'clause' (found 'Clause'); 'unit'",
             "major")
  assert has(issues, "JSON does not satisfy its schema", "major") and has(issues, "items/0/size_mm")
  assert has(issues, "template JSON keys missing: header.date", "major")
  assert has(issues, "gone.md named in the contract does not exist", "minor")


# ---------------------------------------------------------------- d. unfinished work

def test_placeholders_and_error_values(tmp_path):
  ctx = make(tmp_path)
  md, xlsx, js = out_path(ctx, "memo.md"), out_path(ctx, "calc.xlsx"), out_path(ctx, "rec.json")
  md.write_text("# Memo\n\nThe load is 12 kW.\n\nTODO: add the voltage drop table\n\nCapacity = nan kN, TBD.\n"
                "Lorem ipsum dolor sit amet.\n\n{{CLIENT_NAME}}\n")
  write_xlsx(xlsx, {"Calc": [["Item", "Value", "Note"], ["a", 1.5, "#REF!"], ["b", 2.5, "None"],
                             ["c", 3.5, "ok"], ["d", "nan", "insert value here"]]})
  js.write_text(json.dumps({"a": None, "b": "TBD", "c": {"d": 1}}))
  set_contract(ctx, {"deliverables": [str(md), str(xlsx), str(js)]})
  issues = lint(ctx)
  todo = [i for i in issues if "TODO" in i["problem"]][0]
  assert todo["severity"] == "major" and "line 5" in todo["problem"] and todo["deliverable"] == str(md)
  assert has(issues, "NaN printed as a value", "major") and has(issues, "'TBD' marker", "minor")
  assert has(issues, "lorem ipsum", "major") and has(issues, "unfilled {{...}} field", "major")
  ref = [i for i in issues if "spreadsheet error value" in i["problem"]][0]
  assert "Calc!C2" in ref["problem"] and ref["category"] == "arithmetic_error"
  assert has(issues, "'None' written into a cell", "minor") and has(issues, "'nan' written into a cell", "major")
  assert has(issues, "'insert here' prompt", "minor")  # a whole cell reading "insert value here"
  nulls = [i for i in issues if "empty / null JSON value" in i["problem"]][0]
  assert "(2 places)" in nulls["problem"] and nulls["severity"] == "minor"


# ---------------------------------------------------------------- e. cells

def test_empty_cells_text_numbers_glued_units_and_formulas(tmp_path):
  ctx = make(tmp_path)
  xlsx = out_path(ctx, "sched.xlsx")
  rows = [["Tag", "Load (kW)", "Length (m)", "Size", "Checked by", "Remarks"]]
  for k in range(1, 9):
    rows.append([f"F{k}", 10.0 + k, 5.0 * k, f"{k * 10} mm2", None, None])
  rows[3][1] = "12.5"       # number stored as text (B4)
  rows[5][2] = "25 m"       # unit glued on (C6)
  rows[7][3] = None         # blank where other rows are filled (D8)
  rows.append(["F9", "=1+1", 45.0, "90 mm2", None, None])  # formula without a cached value (B10)
  write_xlsx(xlsx, {"Schedule": rows, "Empty": [["Tag", "Value", "Unit"]]})
  set_contract(ctx, {"deliverables": [str(xlsx)]})
  issues = lint(ctx)
  assert has(issues, "numbers stored as text in 'Schedule': Schedule!B4 '12.5'", "major")
  glued = [i for i in issues if "unit glued on" in i["problem"]][0]
  assert "Schedule!C6 '25 m'" in glued["problem"] and glued["category"] == "unit_error"
  assert has(issues, "columns with a header and no values in 'Schedule' (header read at row 1): 'Checked by' (E)",
             "minor")
  assert has(issues, "empty columns in 'Schedule': 'Remarks'", "minor")
  blank = [i for i in issues if "blank in columns the other rows fill" in i["problem"]][0]
  assert "row 8 (Size)" in blank["problem"]
  formula = [i for i in issues if "formula cells have no stored result" in i["problem"]][0]
  assert "Schedule!B10" in formula["problem"] and formula["severity"] == "major"
  assert has(issues, "'Empty' has a header row and no data rows", "minor")
  assert has(issues, "hold number-plus-unit text in every row: 'Size'", "minor")
  # csv: glued units inside a numeric column
  csvp = out_path(ctx, "loads.csv")
  csvp.write_text("tag,load_kw\nA,10.5\nB,11.0\nC,12 kW\nD,9.25\n")
  set_contract(ctx, {"deliverables": [str(csvp)]})
  issues = lint(ctx)
  assert has(issues, "loads.csv!B4 '12 kW'", "minor")


# ---------------------------------------------------------------- f. required contents

def test_required_contents(tmp_path):
  ctx = make(tmp_path)
  md = out_path(ctx, "basis.md")
  md.write_text("# Design basis\n\n## Scope of work\ntext\n\n## Load Summary\ntext\n\n## Voltage-drop  results\n"
                "The feeder cable sizes were selected for every feeder from the ampacity table.\n")
  xlsx = out_path(ctx, "s.xlsx")
  write_xlsx(xlsx, {"Feeder Schedule": [["Feeder ID", "Size"], ["F1", 95]]})
  set_contract(ctx, {"deliverables": [
      {"path": str(md), "required_contents": ["Scope of work", "Load summary", "Voltage drop results",
                                              "Cost Estimate",
                                              "selected cable sizes for every feeder from the ampacity table",
                                              "a discussion of harmonic distortion limits at the point of coupling"]},
      {"path": str(xlsx), "required_contents": ["Feeder Schedule", "Feeder ID", "Breaker Rating"]}]})
  issues = lint(ctx)
  absent = [i for i in issues if "required contents not found" in i["problem"] and i["deliverable"] == str(md)][0]
  assert absent["severity"] == "major" and "'Cost Estimate'" in absent["problem"]
  assert "Scope of work" not in absent["problem"] and "ampacity" not in absent["problem"]
  loose = [i for i in issues if "not spelled as the brief spells them" in i["problem"]][0]
  assert loose["severity"] == "minor"
  assert "'Load summary' (letter case differs)" in loose["problem"]
  assert "'Voltage drop results' (spacing / punctuation differs)" in loose["problem"]
  assert has(issues, "could not confirm these required contents", "minor") and has(issues, "harmonic distortion")
  assert has(issues, f"required contents not found in {xlsx}: 'Breaker Rating'", "major")


# ---------------------------------------------------------------- g. ledger gate

def test_ledger_gate(tmp_path):
  ctx = make(tmp_path, contract={
      "deliverables": [],
      "app_actions": [],
      "hard_constraints": [{"statement": "VD max 3 %", "check": "c"}, {"statement": "Ampacity", "check": "c"},
                           {"statement": "Clearance", "check": "c"}, {"statement": "Fault level", "check": "c"}],
      "requirements": [{"statement": "cite clauses", "check": "c", "hard": True},
                       {"statement": "use template", "check": "c"}, {"statement": "no check given"}]})
  ctx.io = None
  call = lambda **a: asyncio.run({s.name: s for s in ledger.specs(ctx)}["ledger_constraint"].handler(ctx, a))
  call(id="H1", item="F-02", computed=3.4, limit=3, unit="%", status="fail")
  call(id="H1", item="F-01", computed=2.0, limit=3, unit="%", status="pass")
  ctx.state.upsert_constraint({"id": "H2", "statement": "Ampacity", "status": "unknown", "hard": True})
  call(id="H3", computed=0.9, limit=0.6, unit="m", status="pass")  # contradiction: 'pass' but above the limit
  call(id="S1", statement="Font size", status="fail", hard=False)
  call(id="Q2", status="pass", note="template kept")
  issues = lint(ctx)
  fail = [i for i in issues if "hard constraint FAILS" in i["problem"]][0]
  assert fail["severity"] == "blocker" and fail["category"] == "hard_constraint_breach" and issues[0] is fail
  assert "H1/F-02" in fail["problem"] and "3.4 <= 3 %" in fail["problem"]
  assert has(issues, "hard constraint not checked: H2", "major")
  assert has(issues, "says 'pass' but its numbers breach the limit: H3", "major")
  assert has(issues, "soft constraint fails: S1", "major")
  assert has(issues, "hard constraints of the contract with no ledger row: H4 Fault level", "major")
  req = [i for i in issues if "contract requirements have no recorded check" in i["problem"]][0]
  assert req["severity"] == "major" and "Q1" in req["problem"] and "Q2" not in req["problem"]
  assert "Q3" not in req["problem"]  # no check was defined for it
  assert not has(issues, "H1/F-01")
  # quick mode keeps the ledger gate
  assert {i["problem"] for i in lint(ctx, quick=True)} == {i["problem"] for i in issues}


# ---------------------------------------------------------------- h. totals

def test_totals_reconciliation(tmp_path):
  ctx = make(tmp_path)
  xlsx, md = out_path(ctx, "boq.xlsx"), out_path(ctx, "memo.md")
  bad = [list(r) for r in GOOD_ROWS]
  bad[-1][3] = 2100.0
  sections = [
      ["Item", "Qty", "Cost"],
      ["a", 1, 100.0], ["b", 2, 200.0], ["Subtotal", 3, 300.0],
      ["c", 5, 50.0], ["d", 5, 150.0], ["Subtotal", 10, 200.0],
      ["Grand Total", 13, 500.0],
  ]
  stats = [["Feeder", "Load", "Length"], ["F1", 10.0, 20.0], ["F2", 30.0, 40.0], ["F3", 20.0, 60.0],
           ["Total", 60.0, 40.0]]  # second cell is the average length, not a sum
  keyvalue = [["Parameter", "Value"], ["Voltage", 480], ["Current", 100], ["PF", 0.9], ["Total load", 74.8]]
  write_xlsx(xlsx, {"Bad": bad, "Sections": sections, "Stats": stats, "KV": keyvalue, "Good": GOOD_ROWS})
  md.write_text("# Costs\n\n| Item | Cost (USD) |\n|---|---|\n| Pipe | 1,200.00 |\n| Valve | 300.00 |\n"
                "| **x** | 1.00 |\n| Total | 1,600.00 |\n")
  set_contract(ctx, {"deliverables": [str(xlsx), str(md)]})
  issues = [i for i in lint(ctx) if i["category"] == "arithmetic_error"]
  # 'Total load' in a parameter list is reported softly: it may be a stated value, not a sum
  assert [i["severity"] for i in issues if "'Total load'" in i["problem"]] == ["minor"]
  issues = [i for i in issues if i["severity"] == "major"]
  assert len(issues) == 2, linters.render_issues(issues)
  x = [i for i in issues if i["deliverable"] == str(xlsx)][0]
  assert x["severity"] == "major" and x["location"] == "Bad!D5"
  assert "holds 2,100" in x["problem"] and "sum to 2,000" in x["problem"] and "Bad!D2 to D4" in x["problem"]
  m = [i for i in issues if i["deliverable"] == str(md)][0]
  assert "1,600" in m["problem"] and "1,501" in m["problem"] and "table 1 row 5 col 2" in m["location"]


# ---------------------------------------------------------------- i, j. numbers and objective

def test_numbers_cross_check_and_objective(tmp_path):
  ctx = make(tmp_path)
  md = out_path(ctx, "memo.md")
  md.write_text("# Memo\nThe pump head is 31.4 m and the flow is 12.50 L/s. Power: 5,250 W.\n")
  set_contract(ctx, {"deliverables": [str(md)],
                     "objective": {"statement": "lowest life-cycle cost", "direction": "min",
                                   "metric": "life-cycle cost (USD)", "baseline": "largest pump"}})
  add = ctx.state.upsert_number
  add({"id": "h", "name": "Pump head", "value": 31.4159, "unit": "m"})          # rounded in the memo
  add({"id": "p", "name": "Power", "value": 5.25, "unit": "kW"})                # written in W
  add({"id": "npsh", "name": "NPSH available", "value": 4.73, "unit": "m"})     # never written
  add({"id": "re", "name": "Reynolds number", "value": 181234.0, "unit": "-", "deliverable": "none"})
  issues = lint(ctx)
  num = [i for i in issues if "ledger numbers appear in no deliverable" in i["problem"]][0]
  assert num["severity"] == "minor" and "1 of 3" in num["problem"] and "NPSH available = 4.73 m" in num["problem"]
  assert "Pump head" not in num["problem"] and "Power" not in num["problem"]
  obj = [i for i in issues if i["category"] == "objective_suboptimal"][0]
  assert obj["severity"] == "major" and "objective not evaluated against the naive compliant baseline" in obj["problem"]
  add({"id": "lcc", "name": "Life-cycle cost", "value": 5250, "unit": "USD"})
  obj = [i for i in lint(ctx) if i["category"] == "objective_suboptimal"][0]
  assert obj["severity"] == "minor" and "no baseline value" in obj["problem"]
  add({"id": "lcc0", "name": "Baseline life-cycle cost (largest pump)", "value": 31.4, "unit": "USD"})
  assert not [i for i in lint(ctx) if i["category"] == "objective_suboptimal"]


# ---------------------------------------------------------------- k. hygiene

def test_folder_hygiene(tmp_path):
  ctx = make(tmp_path)
  pkg = Path(ctx.workdir) / "output" / "package"
  pkg.mkdir(parents=True)
  (pkg / "report.md").write_text("# r\nbody")
  (pkg / "~$report.docx").write_text("lock")
  (pkg / "notes.bak").write_text("x")
  (pkg / "build.py").write_text("print(1)\n")
  (pkg / "empty.txt").write_text("")
  (pkg / "Data.csv").write_text("a,b\n1,2\n")
  (pkg / "data.csv").write_text("a,b\n1,2\n")
  os.symlink(pkg / "report.md", pkg / "alias.md")
  old = pkg / "legacy.tmp"
  old.write_text("x")
  past = time.time() - 9000
  os.utime(old, (past, past))  # older than the run: belongs to the project, not flagged
  single = out_path(ctx, "memo.md")
  single.write_text("# m\nbody")
  (single.parent / "scratch.tmp").write_text("x")
  set_contract(ctx, {"deliverables": [{"path": str(pkg), "kind": "dir"}, str(single)]})
  issues = [i for i in lint(ctx) if i["location"] in (str(pkg), str(single.parent))]
  assert has(issues, f"symlinks in the deliverable folder {pkg}", "blocker")
  stray = [i for i in issues if "stray working files in the deliverable folder" in i["problem"]][0]
  assert stray["severity"] == "major" and "~$report.docx" in stray["problem"] and "notes.bak" in stray["problem"]
  assert "legacy.tmp" not in stray["problem"]
  assert has(issues, "helper scripts or logs", "minor") and has(issues, "zero-byte files", "major")
  assert has(issues, "differ only by letter case", "major")
  assert has(issues, f"stray working files in the folder {single.parent}: {single.parent}/scratch.tmp", "minor")


# ---------------------------------------------------------------- l, m. app actions and units

def test_app_actions_and_units(tmp_path):
  ctx = make(tmp_path)
  xlsx = out_path(ctx, "loads.xlsx")
  write_xlsx(xlsx, {"Loads": [["Tag", "Design load (N)", "Span (ft)", "Depth (in)"],
                              ["B1", 12.5, 10.0, 8.0], ["B2", 40.0, 12.0, 10.0]]})
  set_contract(ctx, {"deliverables": [str(xlsx)],
                     "app_actions": [{"app": "mail", "action": "send the memo to the client", "check": "in Sent"},
                                     {"app": "tracker", "action": "close record 14"},
                                     {"app": "calendar", "action": "book the witness test"}]})
  ctx.state.upsert_number({"id": "w", "name": "Design load", "value": 12.5, "unit": "kN"})
  ctx.state.upsert_number({"id": "s", "name": "Span", "value": 3.05, "unit": "m"})
  ctx.state.upsert_number({"id": "t", "name": "Thickness", "value": 200, "unit": "mm"})
  ctx.state.upsert_constraint({"id": "M2", "statement": "record closed", "status": "pass", "hard": False,
                               "note": "read back: status Closed"})
  ctx.state.set_notebook("## Deliverable status\n- M3 calendar entry created, confirmed by read-back\n")
  issues = lint(ctx)
  apps = [i for i in issues if "app action" in i["problem"]]
  assert len(apps) == 1 and apps[0]["severity"] == "major" and "M1 is unverified (mail: send the memo" in apps[0]["problem"]
  clash = [i for i in issues if i["category"] == "unit_error" and "two units of one quantity" in i["problem"]][0]
  assert clash["severity"] == "minor" and clash["fix"].startswith("confirm")
  assert "'Design load' = 12.5" in clash["problem"] and "kN" in clash["problem"] and "N (" in clash["problem"]
  assert has(issues, "one quantity is carried in two units: 'Span'", "minor")
  assert has(issues, "mixed unit systems", "minor")


def test_zip_example_template_and_directory_deliverable(tmp_path):
  ctx = make(tmp_path)
  example = Path(ctx.workdir) / "docs" / "example_submission.zip"
  example.parent.mkdir()
  with zipfile.ZipFile(example, "w") as zf:
    zf.writestr("model/design.json", "{}")
    zf.writestr("README.md", "# example")
  zpath = out_path(ctx, "submission.zip")
  with zipfile.ZipFile(zpath, "w") as zf:
    zf.writestr("model/design.json", '{"a": 1}')
  pkg = Path(ctx.workdir) / "output" / "pkg"
  (pkg / "calc").mkdir(parents=True)
  (pkg / "calc" / "bad.json").write_text("{oops")
  (pkg / "notes.md").write_text("# Notes\nTBD\n")
  set_contract(ctx, {"deliverables": [{"path": str(zpath), "template": str(example)},
                                      {"path": str(pkg), "kind": "dir", "required_contents": ["Notes", "Results"]}]})
  issues = lint(ctx)
  assert has(issues, "members of the example zip are missing from the deliverable zip: README.md", "major")
  assert has(issues, f"{pkg}/calc/bad.json does not open as json", "major")
  assert has(issues, "'TBD' marker", "minor")
  assert has(issues, f"required contents not found in {pkg}: 'Results'", "major")


def test_task_clock_offset_is_measured(tmp_path):
  """File times are on the task container's clock: a container running an hour
  behind must not make fresh deliverables look like untouched stubs."""
  ctx = make(tmp_path)
  md = out_path(ctx, "memo.md")
  md.write_text("# Memo\nbody\n")
  (md.parent / "debug.log").write_text("x")
  behind = time.time() - 3600
  for f in (md, md.parent / "debug.log"):
    os.utime(f, (behind, behind))

  class Res:
    exit_code = 0
    output = f"{int(behind)}\n"

  async def sh(command, timeout=None):
    return Res()
  ctx.io.sh = sh
  set_contract(ctx, {"deliverables": [str(md)]})
  issues = lint(ctx)
  assert not has(issues, "has not been modified during this run")
  assert has(issues, "debug.log", "minor")  # still recognised as written during this run
  assert abs(ctx.state.meta["task_clock_skew"] + 3600) < 30
  # without the offset the same file is reported as a possible stub
  ctx.state.meta.pop("task_clock_skew")
  del ctx.io.sh
  assert has(lint(ctx), "has not been modified during this run", "major")


# ---------------------------------------------------------------- orchestration

def test_quick_runs_only_paths_parse_ledger(tmp_path, monkeypatch):
  ctx = make(tmp_path)
  md = out_path(ctx, "memo.md")
  md.write_text("# Memo\nTODO finish\n")
  (md.parent / "junk.tmp").write_text("x")
  set_contract(ctx, {"deliverables": [{"path": str(md), "required_contents": ["Missing Section"]}],
                     "hard_constraints": [{"statement": "h", "check": "c"}],
                     "objective": {"statement": "s", "direction": "min", "metric": "cost", "baseline": "b"}})
  full = lint(ctx)
  quick = lint(ctx, quick=True)
  assert has(full, "TODO") and has(full, "Missing Section") and has(full, "junk.tmp") and has(full, "objective")
  assert [i["problem"] for i in quick] == ["hard constraints of the contract with no ledger row: H1 h"]
  ran = []
  for name, fn, in_quick in linters._CHECKS:  # pylint: disable=protected-access
    assert in_quick == (name in ("paths", "parse", "ledger"))
    ran.append(name)
  assert len(ran) == 13


def test_crashing_check_is_contained(tmp_path, monkeypatch):
  ctx = make(tmp_path)
  md = out_path(ctx, "memo.md")
  md.write_text("# Memo\nTODO finish\n")
  set_contract(ctx, {"deliverables": [str(md)]})

  async def boom(run):
    raise ZeroDivisionError("bug in a check")
  checks = tuple((n, boom if n in ("cells", "ledger") else f, q) for n, f, q in linters._CHECKS)  # pylint: disable=protected-access
  monkeypatch.setattr(linters, "_CHECKS", checks)
  issues = lint(ctx)
  notes = [i for i in issues if i["location"].startswith("lint:")]
  assert {i["location"] for i in notes} == {"lint:cells", "lint:ledger"}
  assert all(i["severity"] == "minor" and i["category"] == "tool_call_error" for i in notes)
  assert has(issues, "TODO", "major")  # the other checks still reported


def test_time_budget_returns_what_finished(tmp_path, monkeypatch):
  ctx = make(tmp_path)
  md = out_path(ctx, "memo.md")
  md.write_text("# Memo\nTODO finish\n")
  set_contract(ctx, {"deliverables": [str(md)]})

  async def slow(run):
    await asyncio.sleep(30)
    return []
  checks = tuple((n, slow if n == "totals" else f, q) for n, f, q in linters._CHECKS)  # pylint: disable=protected-access
  monkeypatch.setattr(linters, "_CHECKS", checks)
  t0 = time.monotonic()
  issues = lint(ctx, budget_sec=1.0)
  assert time.monotonic() - t0 < 10
  note = [i for i in issues if i["category"] == "time_exhausted"][0]
  assert "checks not finished: totals" in note["problem"] and note["severity"] == "minor"
  assert has(issues, "TODO", "major")


class BrokenIO:
  def __init__(self, exc):
    self.exc = exc

  def __getattr__(self, name):
    async def fail(*a, **k):
      raise self.exc
    return fail


def test_path_check(tmp_path):
  ctx = make(tmp_path)
  good, missing = out_path(ctx, "a.md"), out_path(ctx, "b.md")
  good.write_text("# a\nbody")
  set_contract(ctx, {"deliverables": [str(good), str(missing)]})
  issues = asyncio.run(linters.path_check(ctx))
  assert len(issues) == 1 and issues[0]["severity"] == "blocker" and issues[0]["deliverable"] == str(missing)
  assert len(ctx.state.deliverable_status[str(good)]["sha256"]) == 64
  # unreadable file: exists but cannot be read back
  async def no_hash(path):
    return None
  ctx.io.sha256 = no_hash
  issues = asyncio.run(linters.path_check(ctx))
  assert has(issues, "exists but cannot be read back", "blocker")


def test_path_check_never_raises(tmp_path):
  ctx = make(tmp_path, contract={"deliverables": ["/x/a.md", "/x/b.zip", {"path": "/x/d", "kind": "dir"}]})
  for broken in (BrokenIO(RuntimeError("socket closed")), BrokenIO(taskbridge.TaskError("exec failed")),
                 BrokenIO(OSError("boom")), BrokenIO(asyncio.TimeoutError())):
    ctx.io = broken
    issues = asyncio.run(linters.path_check(ctx))
    assert len(issues) == 3 and all(i["severity"] == "minor" and i["id"] for i in issues)
    assert all("could not check" in i["problem"] for i in issues)
    full = lint(ctx)  # the full run is contained too
    assert all(isinstance(i, dict) for i in full)
  ctx.io = None
  issues = asyncio.run(linters.path_check(ctx))
  assert len(issues) == 1 and "no task io" in issues[0]["problem"]
  ctx.state.contract = None  # even a broken state object does not raise
  assert isinstance(asyncio.run(linters.path_check(ctx)), list)
  ctx.state.contract = state_mod.empty_contract()
  issues = asyncio.run(linters.path_check(ctx))
  assert has(issues, "lists no deliverables", "major")


def test_cancellation_propagates(tmp_path):
  ctx = make(tmp_path, contract={"deliverables": ["/x/a.md"]})
  ctx.io = BrokenIO(taskbridge.Cancelled())
  with pytest.raises(taskbridge.Cancelled):
    asyncio.run(linters.path_check(ctx))
  with pytest.raises(taskbridge.Cancelled):
    lint(ctx)

  async def outer():
    ctx.io = LocalIO()

    async def hang(path):
      await asyncio.sleep(60)
    ctx.io.stat = hang
    task = asyncio.ensure_future(linters.run_linters(ctx))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
      await task
  asyncio.run(outer())


def test_render_issues_and_lint_tool(tmp_path):
  assert linters.render_issues([]) == "PASS" and linters.render_issues(None) == "PASS"
  ctx = make(tmp_path)
  md = out_path(ctx, "memo.md")
  md.write_text("# Memo\nTODO finish\n")
  set_contract(ctx, {"deliverables": [str(md), str(out_path(ctx, "gone.xlsx"))]})
  spec = linters.specs(ctx)[0]
  assert spec.name == "lint" and spec.access == tooling.READ
  json.dumps(spec.schema())
  text = asyncio.run(spec.handler(ctx, {}))
  lines = text.splitlines()
  assert lines[0].startswith("2 gaps (1 blocker, 1 major)")
  assert lines[1].startswith("L1 [blocker]") and "gone.xlsx" in lines[1] and "FIX:" in lines[1]
  assert lines[2].startswith("L2 [major]") and "TODO" in lines[2]
  assert asyncio.run(spec.handler(ctx, {"quick": True})).count("\n") == 1
  many = [{"id": f"L{i}", "severity": "minor", "deliverable": "/a/b.md", "location": "x", "problem": "p" * 300,
           "fix": "f" * 200, "source": "lint", "category": "unit_error"} for i in range(60)]
  clipped = linters.render_issues(many, 2000)
  assert len(clipped) <= 2000 and "more gaps not shown" in clipped
  for issue in lint(ctx):
    assert set(issue) == {"id", "severity", "deliverable", "location", "problem", "fix", "source", "category"}
    assert issue["source"] == "lint" and issue["category"] in state_mod.FAILURE_CATEGORIES


def test_issue_cap(tmp_path):
  raw = [linters._issue("minor", f"problem {i}") for i in range(100)]  # pylint: disable=protected-access
  raw.append(linters._issue("blocker", "the important one"))  # pylint: disable=protected-access
  done = linters._finish(raw)  # pylint: disable=protected-access
  assert len(done) == linters.MAX_ISSUES and done[0]["problem"] == "the important one"
  assert "further findings were dropped" in done[-1]["problem"]


def test_with_real_bridge_when_present(tmp_path):
  bridge = pytest.importorskip("harness.bridge")
  ctx = fakes.make_ctx(tmp_path)
  if ctx.io is None:
    pytest.skip("bridge present but TaskIO could not be built")
  assert isinstance(ctx.io, bridge.TaskIO)
  md = out_path(ctx, "memo.md")
  md.write_text("# Memo\nTODO finish\n")
  os.symlink(md, md.parent / "link.md")
  set_contract(ctx, {"deliverables": [str(md), str(md.parent / "link.md"), str(md.parent / "Missing.csv")]})
  issues = lint(ctx)
  assert has(issues, "is a symlink", "blocker") and has(issues, "deliverable is missing", "blocker")
  assert has(issues, "TODO", "major")
  issues = asyncio.run(linters.path_check(ctx))
  assert len([i for i in issues if i["severity"] == "blocker"]) == 2


# ---------------------------------------------------------------- review regressions

def test_correct_tables_raise_no_false_findings(tmp_path):
  """Units row under the header, total-like labels, title block and sign-off rows,
  phase / kW-kVA columns, parallel runs and fractional sizes, spare rows."""
  ctx = make(tmp_path)
  out = Path(ctx.workdir) / "output"
  out.mkdir(parents=True, exist_ok=True)
  books = {
      "units": {"Schedule": [["Tag", "Description", "Load", "Voltage", "Length", "VD"], ["", "", "A", "V", "m", "%"]]
                + [[f"F-{i:02d}", f"Feeder {i}", 100 + i, 480, 30 + i, 1.2 + i / 10] for i in range(8)]},
      "total": {"BOM": [["Item", "Description", "Qty", "Amount (USD)"]]
                + [[f"A{i}", f"thing {i}", i + 1, 100.0 * (i + 1)] for i in range(8)]
                + [["Total Cost", "", None, 3600.0]]},
      "title": {"Schedule": [["Project", "Substation A", "Rev", "B", "Date", "2026-01-05", "By", "JD"], [],
                             ["Tag", "Description", "Load (A)", "Length (m)"]]
                + [[f"F-{i:02d}", f"Feeder {i}", 100 + i, 30 + i] for i in range(8)]},
      "phases": {"Panel": [["Circuit", "Description", "Load (Phase A)", "Load (Phase B)", "Load (Phase C)"]]
                 + [[f"C{i}", f"Motor {i}", 12.5 + i, 12.5 + i, 12.5 + i] for i in range(8)]},
      "kwkva": {"Panel": [["Circuit", "Description", "Load (kW)", "Load (kVA)"]]
                + [[f"C{i}", f"Heater {i}", 12.5 + i, 12.5 + i] for i in range(8)]},
      "sizes": {"Feeders": [["Feeder", "From", "To", "Size (mm2)", "Pipe (in)"]]
                + [[f"F{i}", "MSB", f"DB{i}", s, p] for i, (s, p) in
                   enumerate(zip([95, 120, "2x150", 185, 240, "2x240", 70, 50, "3x300", 150],
                                 [1, 2, "3/4", 4, 6, "1/2", 3, 8, 2, 1]))]},
      "spare": {"Panel": [["Circuit", "Description", "Breaker (A)", "Load (kVA)", "Cable"]]
                + [[f"C{i}", f"Load {i}", 100, 12.5 + i, "4C 35"] for i in range(9)] + [["C9", "SPARE", 100, None, None]]},
      "footer": {"Schedule": [["Tag", "Load (A)", "Length (m)"]] + [[f"F{i}", 100 + i, 30 + i] for i in range(6)]
                 + [[], ["Prepared by", "J. Doe", "Checked by", "A. Roe", "Date", "2026-01-05"]]},
  }
  for name, sheets in books.items():
    write_xlsx(out / f"{name}.xlsx", sheets)
  (out / "proc.md").write_text("# Flushing\n\n1. The system is to be filled with treated water.\n"
                               "2. Punch-list items are to be completed by the contractor.\n"
                               "3. Insert the corrosion coupon here per detail 5.\n")
  tp = Path(ctx.workdir) / "templates"
  tp.mkdir()
  (tp / "memo.md").write_text("# Memo\n\n| Item | Value<br>(kN) |\n|---|---|\n| <item name> | <VALUE> |\n\nH<sub>2</sub>O\n")
  (out / "memo.md").write_text("# Memo\n\n| Item | Value<br>(kN) |\n|---|---|\n| Beam B1 | 12.5 |\n\nH<sub>2</sub>O\n")
  set_contract(ctx, {"deliverables": [str(out / f"{n}.xlsx") for n in books]
                     + [str(out / "proc.md"), {"path": str(out / "memo.md"), "template": str(tp / "memo.md")}]})
  issues = lint(ctx)
  assert not issues, linters.render_issues(issues)
  # the same template with its slots left in place is still caught
  (out / "memo.md").write_text((tp / "memo.md").read_text() + "\nfilled\n")
  assert has(lint(ctx), "template placeholders are still unfilled: '<item name>', '<VALUE>'", "major")


def test_false_negatives_found(tmp_path):
  ctx = make(tmp_path)
  out = Path(ctx.workdir) / "output"
  out.mkdir(parents=True, exist_ok=True)
  rows = [["Item", "Description", "Qty", "Amount (USD)"]] + [[f"A{i}", f"thing {i}", i + 1, 100.0 * (i + 1)]
                                                             for i in range(8)]
  for n, label in enumerate(["Total Cost", "Project Total", "Total Amount (USD)"]):
    write_xlsx(out / f"t{n}.xlsx", {"BOM": rows + [[label, "x", 1, 9999.0]]})
  write_xlsx(out / "text.xlsx", {"S": [["Tag", "Description", "Qty", "Rating (A)"]]
                                 + [[f"A{i}", f"thing {i}", str(i + 1), str(100 * (i + 1))] for i in range(8)]})
  (out / "report.md").write_text("# Report\n\nValue 12.5 kN.\n")
  (out / "report_draft_v1.md").write_text("# draft\n")
  (out / "debug.png").write_bytes(b"x")
  set_contract(ctx, {"deliverables": [str(out / f"t{n}.xlsx") for n in range(3)]
                     + [str(out / "text.xlsx"), str(out / "report.md")],
                     "app_actions": [{"id": "M1", "app": "mail", "action": "send email", "check": "sent folder"},
                                     {"id": "M2", "app": "tracker", "action": "close record", "check": "read"},
                                     {"id": "M3", "app": "cal", "action": "create event", "check": "read"}]})
  ctx.state.notebook = ("## Next steps\n- M1 email to client NOT sent yet\n- M2 tracking record: not done\n"
                        "- M3 incomplete\n")
  issues = lint(ctx)
  for label in ("Total Cost", "Project Total", "Total Amount (USD)"):
    assert has(issues, f"the row labelled '{label}' holds 9,999", "major"), label
  assert has(issues, "numbers stored as text in 'S': S!C2 '1'", "major")
  assert has(issues, "look like working copies", "minor") and has(issues, "report_draft_v1.md")
  assert len([i for i in issues if "app action" in i["problem"] and "unverified" in i["problem"]]) == 3


def test_fetch_failure_is_not_an_unopenable_file(tmp_path):
  ctx = make(tmp_path)
  xlsx = out_path(ctx, "s.xlsx")
  write_xlsx(xlsx, {"S": [["Tag", "Load (A)"], ["F1", 1.0]]})
  set_contract(ctx, {"deliverables": [str(xlsx)]})

  async def slow(path, refresh=False):
    raise asyncio.TimeoutError()
  ctx.io.local_copy = slow
  for quick in (True, False):
    issues = lint(ctx, quick=quick)
    assert not [i for i in issues if i["severity"] != "minor"], linters.render_issues(issues)
    assert [i for i in issues if i["category"] == "time_exhausted" and "content was not checked" in i["problem"]]
    assert not has(issues, "does not open")


def test_unextractable_text_is_could_not_be_read_not_unopenable(tmp_path, monkeypatch):
  """readers.extract_text answers "" when its parser failed: a minor "not checked", never a blocker
  and never "required contents missing"."""
  from harness.tools import readers  # pylint: disable=import-outside-toplevel
  ctx = make(tmp_path)
  deck = out_path(ctx, "deck.pptx")
  import pptx  # pylint: disable=import-outside-toplevel
  prs = pptx.Presentation()
  prs.slides.add_slide(prs.slide_layouts[5]).shapes.title.text = "Load summary"
  prs.save(str(deck))  # a valid deck: only the text extract fails
  set_contract(ctx, {"deliverables": [{"path": str(deck), "required_contents": ["Load summary"]}]})

  async def nothing(ctx, path):
    return ""
  monkeypatch.setattr(readers, "extract_text", nothing)
  issues = lint(ctx)
  assert [i for i in issues if i["category"] == "time_exhausted" and "content was not checked" in i["problem"]], \
      linters.render_issues(issues)
  assert not has(issues, "does not open") and not has(issues, "Load summary")
  assert not [i for i in issues if i["severity"] in ("blocker", "major")], linters.render_issues(issues)


def test_read_back_failure_in_verify_file_is_not_unparseable(tmp_path):
  """writers.verify_file failing to read the file back gives no parse verdict (parsed_ok None)."""
  from harness.tools import writers  # pylint: disable=import-outside-toplevel
  ctx = make(tmp_path)
  md = out_path(ctx, "memo.md")
  md.write_text("# Memo\n\nScope\n")
  set_contract(ctx, {"deliverables": [str(md)]})
  real = ctx.io.read_bytes

  async def broken(path, max_bytes=None):
    if path == str(md):
      raise OSError("bridge read failed")
    return await real(path, max_bytes)
  ctx.io.read_bytes = broken
  res = asyncio.run(writers.verify_file(ctx, str(md)))
  assert res["exists"] and res["parsed_ok"] is None
  assert ctx.state.deliverable_status[str(md)]["parsed_ok"] is None
  issues = lint(ctx)
  assert not has(issues, "does not open"), linters.render_issues(issues)
  assert ctx.state.deliverable_status[str(md)].get("parsed_ok") is not False


def test_parse_cache_and_dxf_cap(tmp_path, monkeypatch):
  p = tmp_path / "a.csv"
  p.write_text("a,b\n1,2\n")
  first = linters._parse_local(p, "csv", "x")  # pylint: disable=protected-access
  calls = []
  monkeypatch.setattr(linters, "_parse_csv", lambda *a: calls.append(a))
  again = linters._parse_local(p, "csv", "y")  # pylint: disable=protected-access
  assert not calls and again.label == "y" and again.sheets == first.sheets  # served from the cache
  monkeypatch.setattr(linters, "MAX_DXF_BYTES", 10)
  d = tmp_path / "big.dxf"
  d.write_text("  0\nSECTION\n  2\nHEADER\n" + "x" * 100)
  doc = linters._parse_local(d, "dxf", str(d))  # pylint: disable=protected-access
  assert doc.handled and not doc.error and "not checked" in doc.note
