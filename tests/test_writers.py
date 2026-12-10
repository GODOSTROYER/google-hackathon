# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""Tests for harness/tools/writers.py: every writer round-trips through its reader library."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import sys
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fakes  # noqa: E402  pylint: disable=wrong-import-position

import taskbridge  # noqa: E402  pylint: disable=wrong-import-position
from harness.tools import writers  # noqa: E402  pylint: disable=wrong-import-position


def make(tmp_path, **kw):
  ctx = fakes.make_ctx(tmp_path, **kw)
  assert ctx.io is not None, "harness.bridge must import"
  return ctx


def call(ctx, name, **args):
  handler = {s.name: s for s in writers.specs(ctx)}[name].handler
  return asyncio.run(handler(ctx, args))


def text_of(result):
  return result if isinstance(result, str) else result.text


def contract(ctx, *paths, kinds=None):
  ctx.state.contract["deliverables"] = [
      {"id": f"D{i}", "path": p, "kind": (kinds or {}).get(p, "file")} for i, p in enumerate(paths, 1)]


def task_bytes(ctx, path):
  return Path(path if os.path.isabs(path) else os.path.join(ctx.workdir, path)).read_bytes()


# ---------------------------------------------------------------- tool surface


def test_specs_surface(tmp_path):
  ctx = make(tmp_path)
  specs = {s.name: s for s in writers.specs(ctx)}
  assert set(specs) == {"write_deliverable", "make_zip", "check_deliverable"}
  assert specs["write_deliverable"].access == "write"
  assert specs["make_zip"].access == "write"
  assert specs["check_deliverable"].access == "read"
  for s in specs.values():
    schema = s.schema()
    assert schema["function"]["parameters"]["type"] == "object"
    json.dumps(schema)


def test_exactly_one_mode(tmp_path):
  ctx = make(tmp_path)
  out = f"{ctx.workdir}/output/a.md"
  r = call(ctx, "write_deliverable", path=out)
  assert not r.ok and "exactly one" in r.text
  r = call(ctx, "write_deliverable", path=out, content="# x", from_local="out/a.md")
  assert not r.ok and "exactly one" in r.text
  assert not os.path.exists(out)


# ---------------------------------------------------------------- xlsx


XLSX_SPEC = {
    "sheets": [
        {"name": "Constraint Register", "columns": ["ID", "Requirement", "Demand", "Capacity", "Utilisation"],
         "rows": [["C1", "Bending", 120.5, 200, "=C2/D2"], ["C2", "Shear", 40, 80.0, "=C3/D3"]],
         "cells": {"G1": "Total demand", "G2": "=SUM(C2:C3)"},
         "cached": {"E2": 0.6025, "E3": 0.5, "G2": 160.5},
         "number_formats": {"E": "0.00"}, "widths": {"B": 30}, "freeze": "A2"},
        {"name": "Summary", "rows": [["Governing", "C1"], ["Count", 2]]},
    ],
    "defined_names": {"TotalDemand": "'Constraint Register'!$G$2"},
}


def test_xlsx_roundtrip_numbers_formulas_order(tmp_path):
  import openpyxl
  ctx = make(tmp_path)
  out = f"{ctx.workdir}/output/register.xlsx"
  r = call(ctx, "write_deliverable", path=out, spec=XLSX_SPEC)
  assert r.ok, r.text
  wb = openpyxl.load_workbook(out)
  assert wb.sheetnames == ["Constraint Register", "Summary"]
  ws = wb["Constraint Register"]
  assert [c.value for c in ws[1]][:5] == ["ID", "Requirement", "Demand", "Capacity", "Utilisation"]
  assert ws["C2"].value == 120.5 and ws["C2"].data_type == "n"
  assert ws["D2"].value == 200 and isinstance(ws["D2"].value, int)
  assert ws["E2"].value == "=C2/D2" and ws["E2"].data_type == "f"
  assert ws["G2"].value == "=SUM(C2:C3)"
  assert ws["E2"].number_format == "0.00"
  assert ws.freeze_panes == "A2"
  assert ws.column_dimensions["B"].width == 30
  assert not ws.merged_cells.ranges
  assert wb.defined_names["TotalDemand"].attr_text == "'Constraint Register'!$G$2"
  assert wb["Summary"]["B2"].value == 2
  # cached values make the formulas visible to value readers
  vals = openpyxl.load_workbook(out, data_only=True)["Constraint Register"]
  assert vals["E2"].value == pytest.approx(0.6025) and vals["G2"].value == pytest.approx(160.5)
  import pandas as pd
  df = pd.read_excel(out, sheet_name="Constraint Register")
  assert df["Utilisation"].tolist() == pytest.approx([0.6025, 0.5])
  # receipt and state
  assert "2 sheet(s)" in r.text and "'Constraint Register' 3r x 7c" in r.text
  assert "3 formula" in r.text and "sha256" in r.text
  assert "no cached value" not in r.text
  st = ctx.state.deliverable_status[out]
  assert st["exists"] and st["parsed_ok"] and st["size"] == os.path.getsize(out)
  assert st["sha256"] == hashlib.sha256(task_bytes(ctx, out)).hexdigest()
  events = [json.loads(l) for l in (ctx.state.dir / "events.jsonl").read_text().splitlines()]
  ev = [e for e in events if e["kind"] == "write"][-1]
  assert ev["ok"] is True and ev["fmt"] == "xlsx" and out not in json.dumps(ev)


def test_xlsx_warns_uncached_formulas_and_numeric_text(tmp_path):
  ctx = make(tmp_path)
  out = f"{ctx.workdir}/output/calc.xlsx"
  r = call(ctx, "write_deliverable", path=out, spec={"sheets": [
      {"name": "Calc", "columns": ["Item", "Qty", "Total"], "rows": [["a", "12.5", "=B2*2"], ["b", 3, "'=literal"]]}]})
  assert r.ok
  assert "1 of 1 formula cell(s) have no cached value" in r.text
  assert "hold a number as text (B2 '12.5')" in r.text
  import openpyxl
  ws = openpyxl.load_workbook(out)["Calc"]
  assert ws["C3"].value == "=literal" and ws["C3"].data_type == "s"


def test_xlsx_spec_errors(tmp_path):
  ctx = make(tmp_path)
  out = f"{ctx.workdir}/output/x.xlsx"
  r = call(ctx, "write_deliverable", path=out, spec={"sheets": [{"name": "A/B", "rows": [[1]]}]})
  assert not r.ok and "not valid in Excel" in r.text
  r = call(ctx, "write_deliverable", path=out, spec={"sheets": [{"name": "x" * 32, "rows": [[1]]}]})
  assert not r.ok and "31 characters" in r.text
  r = call(ctx, "write_deliverable", path=out, spec={"sheets": [
      {"name": "S", "columns": ["a", "b"], "rows": [[1, 2, 3]]}]})
  assert not r.ok and "row 1 has 3" in r.text
  r = call(ctx, "write_deliverable", path=out, spec={"sheets": [{"name": "S", "cells": {"A1": "=SUM(A2:A3"}}]})
  assert not r.ok and "unbalanced parentheses" in r.text
  r = call(ctx, "write_deliverable", path=out, content="a,b\n1,2\n")
  assert not r.ok and "binary format" in r.text
  assert not os.path.exists(out)


def _make_template(path):
  import openpyxl
  from openpyxl.styles import Font, PatternFill
  from openpyxl.workbook.defined_name import DefinedName
  from openpyxl.worksheet.datavalidation import DataValidation
  wb = openpyxl.Workbook()
  ws = wb.active
  ws.title = "Cable Schedule"
  ws["A1"] = "Project cable schedule"
  for j, h in enumerate(["Tag", "From", "To", "Size (mm2)", "Length (m)", "Status"], 1):
    c = ws.cell(row=3, column=j, value=h)
    c.font = Font(bold=True, color="FFFFFF")
    c.fill = PatternFill("solid", fgColor="1F4E78")
  ws.cell(row=4, column=4).number_format = "0.0"
  ws["A12"] = "TOTAL"
  ws["E12"] = "=SUM(E4:E11)"
  dv = DataValidation(type="list", formula1='"OK,FAIL"', allow_blank=True)
  ws.add_data_validation(dv)
  dv.add("F4:F11")
  notes = wb.create_sheet("Notes")
  notes["A1"] = "Do not edit this sheet"
  notes["A2"] = 42
  wb.defined_names["ScheduleTotal"] = DefinedName("ScheduleTotal", attr_text="'Cable Schedule'!$E$12")
  os.makedirs(os.path.dirname(path), exist_ok=True)
  wb.save(path)


def test_xlsx_template_fill_keeps_structure(tmp_path):
  import openpyxl
  ctx = make(tmp_path)
  tpl = f"{ctx.workdir}/templates/cable_schedule.xlsx"
  _make_template(tpl)
  out = f"{ctx.workdir}/output/cable_schedule.xlsx"
  r = call(ctx, "write_deliverable", path=out, template=tpl, spec={"sheets": [{
      "name": "cable schedule",  # case differs: the template's own name must survive
      "columns": ["Tag", "Length (m)", "Size (mm2)", "Status"],  # other order than the template
      "rows": [["C-01", 35.5, 16, "OK"], ["C-02", 12, 4, "FAIL"]],
      "cells": {"B4": "MCC-1"}, "cached": {"E12": 47.5}}]})
  assert r.ok, r.text
  wb = openpyxl.load_workbook(out)
  assert wb.sheetnames == ["Cable Schedule", "Notes"]
  ws = wb["Cable Schedule"]
  assert [c.value for c in ws[3]] == ["Tag", "From", "To", "Size (mm2)", "Length (m)", "Status"]
  assert ws["A3"].font.bold and ws["A3"].fill.fgColor.rgb.endswith("1F4E78")
  assert ws["A1"].value == "Project cable schedule"
  assert (ws["A4"].value, ws["B4"].value, ws["D4"].value, ws["E4"].value, ws["F4"].value) == (
      "C-01", "MCC-1", 16, 35.5, "OK")
  assert (ws["A5"].value, ws["D5"].value, ws["E5"].value) == ("C-02", 4, 12)
  assert ws["D5"].number_format == "0.0"  # style of the first data row carried down
  assert ws["A12"].value == "TOTAL" and ws["E12"].value == "=SUM(E4:E11)"
  assert len(ws.data_validations.dataValidation) == 1
  assert wb["Notes"]["A1"].value == "Do not edit this sheet" and wb["Notes"]["A2"].value == 42
  assert wb.defined_names["ScheduleTotal"].attr_text == "'Cable Schedule'!$E$12"
  assert openpyxl.load_workbook(out, data_only=True)["Cable Schedule"]["E12"].value == 47.5
  assert "header row 3, wrote 2 row(s) at rows 4-5" in r.text
  assert "matched the template's sheet 'Cable Schedule'" in r.text
  # the template itself is untouched
  assert openpyxl.load_workbook(tpl)["Cable Schedule"]["A4"].value is None


def test_xlsx_template_errors(tmp_path):
  ctx = make(tmp_path)
  tpl = f"{ctx.workdir}/templates/cable_schedule.xlsx"
  _make_template(tpl)
  out = f"{ctx.workdir}/output/cable_schedule.xlsx"
  r = call(ctx, "write_deliverable", path=out, template=tpl,
           spec={"sheets": [{"name": "Schedule", "rows": [["x"]]}]})
  assert not r.ok and "not in the template" in r.text and "Cable Schedule" in r.text
  r = call(ctx, "write_deliverable", path=out, template=tpl,
           spec={"sheets": [{"name": "Cable Schedule", "columns": ["Tag", "Voltage"], "rows": [["x", 1]]}]})
  assert not r.ok and "['Voltage'] are not in the template's header row 3" in r.text
  rows = [[f"C-{i:02d}", "a", "b", 4, 1.0, "OK"] for i in range(9)]  # only rows 4-11 are free
  r = call(ctx, "write_deliverable", path=out, template=tpl,
           spec={"sheets": [{"name": "Cable Schedule", "rows": rows}]})
  assert not r.ok and "rows 4-11 are free" in r.text and "TOTAL" in r.text
  r = call(ctx, "write_deliverable", path=out, template=f"{ctx.workdir}/templates/none.xlsx",
           spec={"sheets": [{"name": "Cable Schedule", "rows": [["x"]]}]})
  assert not r.ok and "cannot be read" in r.text
  assert not os.path.exists(out)
  # overwriting a header cell is reported loudly
  r = call(ctx, "write_deliverable", path=out, template=tpl,
           spec={"sheets": [{"name": "Cable Schedule", "cells": {"B3": "Origin"}}]})
  assert r.ok and "HEADER cells (B3)" in r.text


# ---------------------------------------------------------------- docx


DOC_SPEC = {
    "title": "Footing Settlement Verification",
    "header": "Project 1234", "footer": "Rev A",
    "blocks": [
        {"h1": "1. Summary"},
        {"p": "The computed settlement is **18 mm**, below the 25 mm limit.\nSecond line."},
        {"h2": "1.1 Inputs"},
        {"bullets": ["Load 450 kN", "Width 2.0 m", ["nested item"]]},
        {"numbered": ["first", "second"]},
        {"numbered": ["again one"]},
        {"table": {"columns": ["Item", "Value", "Unit"], "rows": [["Settlement", 18, "mm"], ["Limit", 25.0, "mm"]],
                   "caption": "Table 1: Results"}},
        {"code": "s = q*B*(1-v**2)/E"},
        {"page_break": True},
        {"h1": "2. Conclusion"},
        {"p": "Acceptable. Check a**2 + b**2 stays literal."},
    ],
}


def test_docx_headings_tables_lists(tmp_path):
  import docx
  ctx = make(tmp_path)
  out = f"{ctx.workdir}/output/memo.docx"
  r = call(ctx, "write_deliverable", path=out, spec=DOC_SPEC)
  assert r.ok, r.text
  doc = docx.Document(out)
  styles = [(p.style.name, p.text) for p in doc.paragraphs if p.text.strip()]
  assert ("Title", "Footing Settlement Verification") in styles
  assert ("Heading 1", "1. Summary") in styles and ("Heading 2", "1.1 Inputs") in styles
  assert ("Heading 1", "2. Conclusion") in styles
  assert ("List Bullet", "Load 450 kN") in styles and ("List Bullet 2", "nested item") in styles
  assert ("List Number", "first") in styles and ("Caption", "Table 1: Results") in styles
  para = next(p for p in doc.paragraphs if p.text.startswith("The computed"))
  assert [run.text for run in para.runs if run.bold] == ["18 mm"]
  assert "a**2 + b**2" in doc.paragraphs[-1].text
  assert len(doc.tables) == 1
  t = doc.tables[0]
  assert [c.text for c in t.rows[0].cells] == ["Item", "Value", "Unit"]
  assert [c.text for c in t.rows[1].cells] == ["Settlement", "18", "mm"]
  assert "tblHeader" in t.rows[0]._tr.xml
  # each numbered list has its own numbering instance (restarts at 1)
  num_ids = [p._p.pPr.numPr.numId.val for p in doc.paragraphs if p.style.name == "List Number"]
  assert num_ids[0] == num_ids[1] != num_ids[2]
  assert doc.sections[0].header.paragraphs[0].text == "Project 1234"
  assert doc.sections[0].footer.paragraphs[0].text.startswith("Rev A")
  assert "PAGE" in doc.sections[0].footer.paragraphs[0]._p.xml
  assert "docx: 4 heading(s)" in r.text and "1 table(s) (3x3)" in r.text
  assert "H1 1. Summary" in r.text


def _make_docx_template(path):
  import docx
  doc = docx.Document()
  doc.add_heading("Review Memo", 0)
  doc.add_paragraph("Date: {{DATE}}")
  p = doc.add_paragraph()
  p.add_run("To: [Reci")
  p.add_run("pient]")  # placeholder split across runs
  doc.add_heading("1. Findings", 1)
  doc.add_paragraph("[Describe the findings here]")
  doc.add_heading("2. Actions", 1)
  t = doc.add_table(rows=3, cols=2)
  t.rows[0].cells[0].text = "Action"
  t.rows[0].cells[1].text = "Owner"
  doc.add_heading("3. Sign-off", 1)
  doc.add_paragraph("Prepared by: ________")
  os.makedirs(os.path.dirname(path), exist_ok=True)
  doc.save(path)


def test_docx_template_replace_sections_append(tmp_path):
  import docx
  ctx = make(tmp_path)
  tpl = f"{ctx.workdir}/templates/Memo_TEMPLATE.docx"
  _make_docx_template(tpl)
  out = f"{ctx.workdir}/output/Memo.docx"
  r = call(ctx, "write_deliverable", path=out, template=tpl, spec={
      "replace": {"{{DATE}}": "5 January 2027", "[Recipient]": "City Engineer", "{{MISSING}}": "x"},
      "sections": {"Findings": [{"p": "Settlement is 18 mm."}, {"bullets": ["within limit"]}]},
      "clear_sections": True,
      "tables": [{"match": "action", "rows": [["Issue memo", "PE"], ["Update log", "EIT"], ["File", "Admin"]]}],
      "blocks": [{"h1": "4. Attachments"}, {"p": "Calc sheet."}]})
  assert r.ok, r.text
  doc = docx.Document(out)
  texts = [p.text for p in doc.paragraphs if p.text.strip()]
  assert texts[:3] == ["Review Memo", "Date: 5 January 2027", "To: City Engineer"]
  i = texts.index("1. Findings")
  assert texts[i + 1: i + 4] == ["Settlement is 18 mm.", "within limit", "2. Actions"]
  assert "[Describe the findings here]" not in texts
  assert texts[-2:] == ["4. Attachments", "Calc sheet."]
  assert doc.paragraphs[0].style.name == "Title"
  t = doc.tables[0]
  assert [[c.text for c in row.cells] for row in t.rows] == [
      ["Action", "Owner"], ["Issue memo", "PE"], ["Update log", "EIT"], ["File", "Admin"]]
  assert "'{{MISSING}}' was NOT found" in r.text
  # without clear_sections the template text under the heading is kept and reported
  r = call(ctx, "write_deliverable", path=out, template=tpl,
           spec={"sections": {"1. findings": [{"p": "Added."}]}})
  assert r.ok and "kept 1 existing paragraph(s)" in r.text
  texts = [p.text for p in docx.Document(out).paragraphs if p.text.strip()]
  i = texts.index("1. Findings")
  assert texts[i + 1: i + 3] == ["[Describe the findings here]", "Added."]
  r = call(ctx, "write_deliverable", path=out, template=tpl, spec={"sections": {"Nope": [{"p": "x"}]}})
  assert not r.ok and "no heading 'Nope'" in r.text and "1. Findings" in r.text


# ---------------------------------------------------------------- pdf / pptx


def test_pdf_text_extractable_and_long_table_splits(tmp_path):
  import pymupdf
  ctx = make(tmp_path)
  out = f"{ctx.workdir}/output/report.pdf"
  rows = [[f"R{i:03d}", f"Beam line {i} with a fairly long description that has to wrap inside its cell", i * 1.5,
           "OK"] for i in range(160)]
  r = call(ctx, "write_deliverable", path=out, spec={
      "title": "Diaphragm Shear Report", "header": "Job 77", "footer": "Issued for review",
      "blocks": [
          {"h1": "1. Basis"},
          {"p": "Demand ≤ capacity with φ = 0.75 & Δ < 5 mm; stress σ in **MPa**."},
          {"bullets": ["wind governs", "seismic checked"]},
          {"h2": "1.1 Schedule"},
          {"table": {"columns": ["Mark", "Description", "Shear (kN)", "Status"], "rows": rows, "caption": "Table 1"}},
          {"code": "v = V / b"},
          {"h1": "2. Result"},
          {"p": "All lines pass."}]})
  assert r.ok, r.text
  doc = pymupdf.open(out)
  assert doc.page_count >= 4
  text = "\n".join(page.get_text() for page in doc)
  assert "Demand ≤ capacity with φ = 0.75 & Δ < 5 mm" in text
  assert "R000" in text and "R159" in text and "All lines pass." in text
  assert "Page 2" in doc[1].get_text() and "Job 77" in doc[1].get_text()
  # the header row repeats on every page the table spans
  assert all("Shear (kN)" in doc[i].get_text() for i in range(1, doc.page_count - 1))
  assert [t[1] for t in doc.get_toc()] == ["1. Basis", "1.1 Schedule", "2. Result"]
  assert f"pdf: {doc.page_count} page(s)" in r.text and "first heading 'Diaphragm Shear Report'" in r.text


def test_pptx_roundtrip(tmp_path):
  from pptx import Presentation
  ctx = make(tmp_path)
  out = f"{ctx.workdir}/output/deck.pptx"
  r = call(ctx, "write_deliverable", path=out, spec={"slides": [
      {"title": "Options", "bullets": ["A: tower", ["sub point"], "B: dry cooler"], "notes": "speaker"},
      {"title": "Costs", "table": {"columns": ["Option", "LCC"], "rows": [["A", 1.2], ["B", 1.5]]}}]})
  assert r.ok, r.text
  prs = Presentation(out)
  assert [s.shapes.title.text for s in prs.slides] == ["Options", "Costs"]
  table = next(sh for sh in prs.slides[1].shapes if sh.has_table).table
  assert table.cell(1, 1).text == "1.2"
  assert "pptx: 2 slide(s) [Options; Costs], 1 table(s)" in r.text


# ---------------------------------------------------------------- text formats


def test_text_normalised_lf_trailing_newline(tmp_path):
  ctx = make(tmp_path)
  out = f"{ctx.workdir}/output/notes.md"
  r = call(ctx, "write_deliverable", path=out, content="# Title\r\n\r\nBody ≤ 5\r\n## Sub\rlast")
  assert r.ok, r.text
  assert task_bytes(ctx, out) == "# Title\n\nBody ≤ 5\n## Sub\nlast\n".encode("utf-8")
  assert "2 heading(s) [H1 Title; H2 Sub]" in r.text


def test_json_yaml_xml_py_validation_errors(tmp_path):
  ctx = make(tmp_path)
  d = f"{ctx.workdir}/output"
  r = call(ctx, "write_deliverable", path=f"{d}/a.json", content='{"a": 1,\n "b": [1, 2,]}')
  assert not r.ok and "not valid JSON" in r.text and "line 2 column 13" in r.text
  r = call(ctx, "write_deliverable", path=f"{d}/a.json", content='{"a": NaN}')
  assert not r.ok and "NaN is not valid JSON" in r.text
  r = call(ctx, "write_deliverable", path=f"{d}/a.yaml", content="a: 1\nb: [1, 2\nc: 3\n")
  assert not r.ok and "not valid YAML" in r.text and "line" in r.text
  r = call(ctx, "write_deliverable", path=f"{d}/a.xml", content="<root><a></root>")
  assert not r.ok and "not well-formed XML" in r.text and "line 1" in r.text
  r = call(ctx, "write_deliverable", path=f"{d}/solution.py", content="def f(:\n  return 1\n")
  assert not r.ok and "not valid Python" in r.text and "line 1" in r.text
  assert not os.path.exists(d)
  # valid ones are written and digested
  r = call(ctx, "write_deliverable", path=f"{d}/a.json", content='{"design": {"x": 1}, "items": [1, 2]}')
  assert r.ok and "object with 2 key(s): design, items" in r.text
  r = call(ctx, "write_deliverable", path=f"{d}/b.json", spec={"k": [1, 2.5, None]})
  assert r.ok and json.loads(task_bytes(ctx, f"{d}/b.json")) == {"k": [1, 2.5, None]}
  r = call(ctx, "write_deliverable", path=f"{d}/a.yaml", content="a: 1\nb:\n  - x\n")
  assert r.ok and "object with 2 key(s): a, b" in r.text
  r = call(ctx, "write_deliverable", path=f"{d}/a.xml", content="<root><a/><a/><b>t</b></root>")
  assert r.ok and "root <root>" in r.text and "a x2" in r.text
  r = call(ctx, "write_deliverable", path=f"{d}/solution.py", content="import os\n\ndef solve():\n  return 1\n")
  assert r.ok and "compiles; top-level: solve" in r.text
  assert not (Path(ctx.state.work) / "solve").exists()  # compiled only, never executed


def test_csv_ragged_rows_reported_and_allowed(tmp_path):
  ctx = make(tmp_path)
  out = f"{ctx.workdir}/output/schedule.csv"
  bad = "id,desc,value\n1,ok,2\n2,beam, heavy,3\n3,\"quoted, fine\",4\n4,short\n"
  r = call(ctx, "write_deliverable", path=out, content=bad)
  assert not r.ok
  assert "header has 3 columns" in r.text and "row 3 (line 3) has 4" in r.text and "row 5 (line 5) has 2" in r.text
  assert not os.path.exists(out)
  r = call(ctx, "write_deliverable", path=out, content=bad, allow_ragged=True)
  assert r.ok and "ragged" in r.text
  assert task_bytes(ctx, out).decode() == bad
  r = call(ctx, "write_deliverable", path=out, content='a,b\n1,"unclosed\n')
  assert not r.ok and "not valid CSV" in r.text
  r = call(ctx, "write_deliverable", path=out, content="id,value\n1,2.5\n2,3\n")
  assert r.ok and "csv: 2 data row(s) x 2 col(s); header: id | value" in r.text


def test_csv_spec_quotes_fields(tmp_path):
  import csv
  ctx = make(tmp_path)
  out = f"{ctx.workdir}/output/bom.csv"
  r = call(ctx, "write_deliverable", path=out, spec={
      "columns": ["Item", "Description", "Qty", "Cost"],
      "rows": [["A1", 'Cable, 4c "armoured"', 3, 12.5], {"Item": "A2", "Qty": 1}]})
  assert r.ok, r.text
  rows = list(csv.reader(io.StringIO(task_bytes(ctx, out).decode())))
  assert rows == [["Item", "Description", "Qty", "Cost"], ["A1", 'Cable, 4c "armoured"', "3", "12.5"],
                  ["A2", "", "1", ""]]


# ---------------------------------------------------------------- from_local


def test_from_local_publishes_and_is_sandboxed(tmp_path):
  ctx = make(tmp_path)
  work = Path(ctx.state.work)
  (work / "out").mkdir()
  (work / "out" / "result.json").write_text('{"ok": true}\n')
  out = f"{ctx.workdir}/output/result.json"
  r = call(ctx, "write_deliverable", path=out, from_local="out/result.json")
  assert r.ok and task_bytes(ctx, out) == b'{"ok": true}\n'
  r = call(ctx, "write_deliverable", path=out, from_local=str(work / "out" / "result.json"))
  assert r.ok
  secret = tmp_path / "secret.json"
  secret.write_text('{"s": 1}')
  for bad in (str(secret), "../../secret.json", "../secret.json"):
    r = call(ctx, "write_deliverable", path=out, from_local=bad)
    assert not r.ok and ("outside the work dir" in r.text or "does not exist" in r.text), r.text
  (work / "link.json").symlink_to(secret)
  r = call(ctx, "write_deliverable", path=out, from_local="link.json")
  assert not r.ok and "outside the work dir" in r.text
  r = call(ctx, "write_deliverable", path=out, from_local="out/missing.json")
  assert not r.ok and "does not exist" in r.text and "out/result.json" in r.text
  assert task_bytes(ctx, out) == b'{"ok": true}\n'


def test_from_local_ifc_and_dxf_digests_and_corrupt_refused(tmp_path):
  import ezdxf
  import ifcopenshell
  ctx = make(tmp_path)
  work = Path(ctx.state.work)
  (work / "out").mkdir()
  model = ifcopenshell.file(schema="IFC4")
  model.createIfcProject(ifcopenshell.guid.new(), None, "P")
  for i in range(3):
    model.createIfcWall(ifcopenshell.guid.new(), None, f"W{i}")
  model.createIfcSlab(ifcopenshell.guid.new(), None, "S")
  model.write(str(work / "out" / "model.ifc"))
  out = f"{ctx.workdir}/submission/model.ifc"
  r = call(ctx, "write_deliverable", path=out, from_local="out/model.ifc")
  assert r.ok, r.text
  assert "ifc: schema IFC4" in r.text and "IfcWall 3" in r.text and "IfcSlab 1" in r.text and "IfcProject 1" in r.text
  good = task_bytes(ctx, out)

  (work / "out" / "broken.ifc").write_text("this is not a STEP file\n")
  r = call(ctx, "write_deliverable", path=out, from_local="out/broken.ifc")
  assert not r.ok and "NOT written" in r.text and "ISO-10303-21" in r.text
  assert task_bytes(ctx, out) == good  # the good deliverable survives a bad attempt
  assert ctx.state.failures[-1]["category"] == "deliverable_unparseable"
  assert ctx.state.failures[-1]["stage"] == "writing"
  r = call(ctx, "write_deliverable", path=f"{ctx.workdir}/submission/forced.ifc", from_local="out/broken.ifc",
           force=True)
  assert r.ok and "NOT VERIFIED (forced)" in r.text
  assert ctx.state.deliverable_status[f"{ctx.workdir}/submission/forced.ifc"]["parsed_ok"] is False

  dwg = ezdxf.new("R2010")
  dwg.layers.add("E-POWR")
  msp = dwg.modelspace()
  msp.add_line((0, 0), (10, 0), dxfattribs={"layer": "E-POWR"})
  msp.add_line((0, 1), (10, 1), dxfattribs={"layer": "E-POWR"})
  msp.add_text("PANEL A", dxfattribs={"layer": "0"})
  dwg.saveas(str(work / "out" / "plan.dxf"))
  r = call(ctx, "write_deliverable", path=f"{ctx.workdir}/output/plan.dxf", from_local="out/plan.dxf")
  assert r.ok, r.text
  assert "dxf: R2010" in r.text and "E-POWR" in r.text and "LINE 2" in r.text and "TEXT 1" in r.text
  ok, _, problems = writers.structural_digest("dxf", b"0\nSECTION\n2\nENTITIES\n0\nLINE\n")
  assert not ok and problems


# ---------------------------------------------------------------- path discipline


def test_path_refusals(tmp_path):
  ctx = make(tmp_path)
  w = ctx.workdir
  for bad, word in ((f"{w}/output/../x.md", "'..'"), (f"{w}\\output\\x.md", "backslash"),
                    (f"{w}/output/x.md ", "whitespace"), (f"{w}/out\tput/x.md", "control character"),
                    (f"{w}/output/", "directory"), (f"{w}/output /x.md", "leading or trailing spaces"),
                    ("~/x.md", "no ~")):
    r = call(ctx, "write_deliverable", path=bad, content="# x")
    assert not r.ok and word in r.text, (bad, r.text)
  assert ctx.state.failures[-1]["category"] == "deliverable_path_wrong"
  # the harness's own working folder in the task container is never a deliverable location
  r = call(ctx, "write_deliverable", path=f"{ctx.cfg.task_workdir}/plan.md", content="# x")
  assert not r.ok and "harness's own working folder" in r.text
  assert not list(Path(w).rglob("*.md"))


def test_relative_path_resolves_against_workdir(tmp_path):
  ctx = make(tmp_path)
  os.makedirs(f"{ctx.workdir}/output")
  r = call(ctx, "write_deliverable", path="output/./a.md", content="# x")
  assert r.ok and f"wrote {ctx.workdir}/output/a.md" in r.text
  assert os.path.isfile(f"{ctx.workdir}/output/a.md")
  assert "WARNING" not in r.text  # no contract yet, existing output folder


def test_contract_case_and_extension_mismatch_refused(tmp_path):
  ctx = make(tmp_path)
  w = ctx.workdir
  contract(ctx, f"{w}/output/Constraint_Register.xlsx", f"{w}/output/memo.docx", f"{w}/output/drawings",
           kinds={f"{w}/output/drawings": "dir"})
  r = call(ctx, "write_deliverable", path=f"{w}/output/constraint_register.xlsx", spec=XLSX_SPEC)
  assert not r.ok and "differs only by letter case" in r.text
  assert f"{w}/output/Constraint_Register.xlsx" in r.text and "immutable" in r.text
  r = call(ctx, "write_deliverable", path=f"{w}/output/memo.md", content="# memo")
  assert not r.ok and "differs only by extension" in r.text and f"{w}/output/memo.docx" in r.text
  r = call(ctx, "write_deliverable", path=f"{w}/Output/Drawings/s1.md", content="# s")
  assert not r.ok and "letter case" in r.text and f"{w}/output/drawings/s1.md" in r.text
  r = call(ctx, "write_deliverable", path=f"{w}/output/drawings", content="# s")
  assert not r.ok and "FOLDER" in r.text
  assert not os.path.exists(f"{w}/output") and not os.path.exists(f"{w}/Output")
  # the exact path and a file inside the contracted folder are fine and silent
  r = call(ctx, "write_deliverable", path=f"{w}/output/Constraint_Register.xlsx", spec=XLSX_SPEC)
  assert r.ok and "WARNING" not in r.text and "note:" not in r.text
  r = call(ctx, "write_deliverable", path=f"{w}/output/drawings/s1.md", content="# s")
  assert r.ok and "WARNING" not in r.text


def test_warning_outside_contract(tmp_path):
  ctx = make(tmp_path)
  w = ctx.workdir
  contract(ctx, f"{w}/output/memo.docx")
  r = call(ctx, "write_deliverable", path=f"{w}/work/scratch.md", content="# x")
  assert r.ok and r.text.startswith("WARNING") and "NOT a deliverable path of the contract" in r.text
  assert f"{w}/output/memo.docx" in r.text
  os.makedirs(f"{w}/output", exist_ok=True)
  r = call(ctx, "write_deliverable", path=f"{w}/output/extra.md", content="# x")
  assert r.ok and "WARNING" not in r.text and "not listed in the contract" in r.text
  r = call(ctx, "write_deliverable", path=f"{w}/output/memo_.docx", spec={"blocks": [{"p": "x"}]})
  assert r.ok and "looks like a misspelling" in r.text


def test_sibling_case_clash_refused(tmp_path):
  ctx = make(tmp_path)
  w = ctx.workdir
  os.makedirs(f"{w}/output")
  Path(f"{w}/output/Report.md").write_text("# old\n")
  r = call(ctx, "write_deliverable", path=f"{w}/output/report.md", content="# new")
  if os.path.exists(f"{w}/output/report.md") and len(os.listdir(f"{w}/output")) == 1:
    pytest.skip("case-insensitive filesystem")
  assert not r.ok and "only by letter case" in r.text and "Report.md" in r.text
  assert os.listdir(f"{w}/output") == ["Report.md"]


def test_symlink_target_replaced_by_regular_file(tmp_path):
  ctx = make(tmp_path)
  w = ctx.workdir
  os.makedirs(f"{w}/output")
  elsewhere = Path(w) / "elsewhere.md"
  elsewhere.write_text("# elsewhere\n")
  os.symlink(elsewhere, f"{w}/output/report.md")
  r = call(ctx, "write_deliverable", path=f"{w}/output/report.md", content="# real")
  assert r.ok and "symbolic link" in r.text
  assert not os.path.islink(f"{w}/output/report.md")
  assert elsewhere.read_text() == "# elsewhere\n"


# ---------------------------------------------------------------- backup, read-back, cancel


def test_backup_of_overwritten_starting_file(tmp_path):
  import openpyxl
  ctx = make(tmp_path)
  out = f"{ctx.workdir}/output/cable_schedule.xlsx"
  _make_template(out)  # the deliverable path is pre-populated with the template
  original = task_bytes(ctx, out)
  spec = {"sheets": [{"name": "Cable Schedule", "rows": [["C-01", "A", "B", 16, 35.5, "OK"]]}]}
  r = call(ctx, "write_deliverable", path=out, template=out, spec=spec)
  assert r.ok and "backup/" in r.text
  backups = list((Path(ctx.state.work) / "backup").iterdir())
  assert len(backups) == 1 and backups[0].read_bytes() == original
  assert backups[0].name.endswith("_cable_schedule.xlsx")
  # second write: no new backup; the pristine original is the template only on explicit request, loudly
  r = call(ctx, "write_deliverable", path=out, template=out, spec=spec, from_original=True)
  assert r.ok and r.text.startswith("WARNING") and "DISCARDED" in r.text
  assert len(list((Path(ctx.state.work) / "backup").iterdir())) == 1
  ws = openpyxl.load_workbook(out)["Cable Schedule"]
  assert ws["A4"].value == "C-01" and ws["A5"].value is None


def test_template_is_target_keeps_earlier_fills_and_edits(tmp_path):
  import openpyxl
  ctx = make(tmp_path)
  p = f"{ctx.workdir}/output/form.xlsx"
  os.makedirs(os.path.dirname(p))
  wb = openpyxl.Workbook()
  wb.active.title = "A"
  wb.create_sheet("B")
  for ws in wb:
    ws["A1"], ws["B1"] = "k", "v"
  wb.save(p)
  contract(ctx, p)
  assert call(ctx, "write_deliverable", path=p, template=p, spec={"sheets": [{"name": "A", "cells": {"A2": "x"}}]}).ok
  r = call(ctx, "write_deliverable", path=p, template=p, spec={"sheets": [{"name": "B", "cells": {"A2": "y"}}]})
  assert r.ok and "earlier writes" in r.text
  wb = openpyxl.load_workbook(p)
  assert wb["A"]["A2"].value == "x" and wb["B"]["A2"].value == "y"  # the first fill survives
  wb["A"]["A5"] = "bash-edit"
  wb.save(p)
  r = call(ctx, "write_deliverable", path=p, template=p, spec={"sheets": [{"name": "B", "cells": {"A3": "z"}}]})
  assert r.ok and "changes are kept" in r.text
  assert openpyxl.load_workbook(p)["A"]["A5"].value == "bash-edit"


def test_xlsx_template_size_cap(tmp_path, monkeypatch):
  ctx = make(tmp_path)
  p = f"{ctx.workdir}/in/t.xlsx"
  os.makedirs(os.path.dirname(p))
  data, _ = writers._build_xlsx({"sheets": [{"name": "S", "columns": ["a"], "rows": [[1]]}]})
  Path(p).write_bytes(data)
  monkeypatch.setattr(writers, "MAX_XLSX_TEMPLATE", len(data) - 1)
  r = call(ctx, "write_deliverable", path="output/o.xlsx", template=p, spec={"sheets": [{"name": "S", "rows": [[2]]}]})
  assert not r.ok and "python_run" in r.text and not os.path.exists(f"{ctx.workdir}/output/o.xlsx")


def test_readback_mismatch_is_an_error(tmp_path):
  ctx = make(tmp_path)
  out = f"{ctx.workdir}/output/a.md"
  real_write = ctx.io.write_bytes

  async def truncating(path, data, verify=True):
    return await real_write(path, data[: len(data) // 2], verify=False)

  ctx.io.write_bytes = truncating
  r = call(ctx, "write_deliverable", path=out, content="# heading\n\nSome body text.\n")
  assert not r.ok and "differ from the bytes written" in r.text and "NOT verified" in r.text
  assert ctx.state.failures[-1]["stage"] == "writing"
  assert ctx.state.deliverable_status[out]["sha256"] != hashlib.sha256(b"# heading\n\nSome body text.\n").hexdigest()


def test_write_failure_is_reported_not_raised(tmp_path):
  ctx = make(tmp_path)

  async def failing(path, data, verify=True):
    raise RuntimeError("disk full")

  ctx.io.write_bytes = failing
  r = call(ctx, "write_deliverable", path=f"{ctx.workdir}/output/a.md", content="# x")
  assert not r.ok and "write failed" in r.text and "disk full" in r.text


def test_cancelled_propagates(tmp_path):
  ctx = make(tmp_path)

  async def cancelled(path, data, verify=True):
    raise taskbridge.Cancelled()

  ctx.io.write_bytes = cancelled
  with pytest.raises(taskbridge.Cancelled):
    call(ctx, "write_deliverable", path=f"{ctx.workdir}/output/a.md", content="# x")


# ---------------------------------------------------------------- make_zip


def _zip_members(ctx):
  work = Path(ctx.state.work)
  (work / "out").mkdir(exist_ok=True)
  data, _ = writers._build_xlsx({"sheets": [{"name": "S", "columns": ["a"], "rows": [[1]]}]})
  (work / "out" / "register.xlsx").write_bytes(data)
  os.makedirs(f"{ctx.workdir}/output", exist_ok=True)
  Path(f"{ctx.workdir}/output/design.json").write_text('{"x": 1}\n')
  return [
      {"name": "register.xlsx", "from_local": "out/register.xlsx"},
      {"name": "data/design.json", "from_task": f"{ctx.workdir}/output/design.json"},
      {"name": "README.md", "content": "# Submission\n"},
      {"name": ".DS_Store", "content": "junk"},
  ]


def test_make_zip_deterministic_and_clean(tmp_path):
  ctx = make(tmp_path)
  out = f"{ctx.workdir}/output/submission.zip"
  members = _zip_members(ctx)
  r = call(ctx, "make_zip", path=out, members=members)
  assert r.ok, r.text
  first = task_bytes(ctx, out)
  os.remove(out)
  r2 = call(ctx, "make_zip", path=out, members=list(reversed(members)))
  assert r2.ok and task_bytes(ctx, out) == first  # byte-identical, whatever the input order
  with zipfile.ZipFile(out) as zf:
    assert zf.namelist() == ["README.md", "data/design.json", "register.xlsx"]
    assert zf.testzip() is None
    for info in zf.infolist():
      assert info.date_time == (1980, 1, 1, 0, 0, 0) and info.compress_type == zipfile.ZIP_DEFLATED
      assert not info.is_dir() and not info.filename.startswith("/")
    assert zf.read("data/design.json") == b'{"x": 1}\n'
  assert "zip: 3 member(s)" in r.text and "register.xlsx" in r.text and "ok (" in r.text
  assert "dropped OS metadata member(s): .DS_Store" in r.text
  assert ctx.state.deliverable_status[out]["parsed_ok"]
  r = call(ctx, "make_zip", path=out, members=members[:3], keep_order=True)
  with zipfile.ZipFile(out) as zf:
    assert zf.namelist() == ["register.xlsx", "data/design.json", "README.md"]


def test_make_zip_member_errors(tmp_path):
  ctx = make(tmp_path)
  out = f"{ctx.workdir}/output/submission.zip"
  for members, word in (
      ([{"name": "/abs.md", "content": "x"}], "absolute name"),
      ([{"name": "a/../b.md", "content": "x"}], "'..' segment"),
      ([{"name": "a.md", "content": "x"}, {"name": "A.md", "content": "y"}], "only by letter case"),
      ([{"name": "a.md", "content": "x"}, {"name": "a.md", "content": "y"}], "duplicate member name"),
      ([{"name": "a.md"}], "exactly one of"),
      ([{"name": "a.json", "content": "{bad"}], "not valid JSON"),
      ([{"name": "a.md", "from_local": "../../x"}], "work dir"),
      ([{"name": "a.md", "from_task": f"{ctx.workdir}/nope.md"}], "does not exist"),
      ([], "non-empty list")):
    r = call(ctx, "make_zip", path=out, members=members)
    assert not r.ok and word in r.text, (members, r.text)
  # a member that does not parse as its extension blocks the zip
  r = call(ctx, "make_zip", path=out, members=[{"name": "calc.xlsx", "content": "a,b\n1,2\n"}])
  assert not r.ok and "binary format" in r.text
  work = Path(ctx.state.work)
  (work / "fake.xlsx").write_text("not a workbook")
  r = call(ctx, "make_zip", path=out, members=[{"name": "calc.xlsx", "from_local": "fake.xlsx"}])
  assert not r.ok and "NOT written" in r.text and "member calc.xlsx" in r.text
  assert not os.path.exists(out)
  r = call(ctx, "make_zip", path=f"{ctx.workdir}/output/../x.zip", members=[{"name": "a.md", "content": "x"}])
  assert not r.ok and "'..'" in r.text


def test_make_zip_layout_from_folder_and_zip(tmp_path):
  ctx = make(tmp_path)
  w = ctx.workdir
  out = f"{w}/output/submission.zip"
  members = _zip_members(ctx)[:3]
  tdir = Path(w) / "templates"
  (tdir / "data").mkdir(parents=True)
  (tdir / "register_template.xlsx").write_bytes(b"x")
  (tdir / "data" / "Design.json").write_text("{}")
  (tdir / "calc_book.xlsx").write_bytes(b"x")
  (tdir / "README.txt").write_text("how to use")
  r = call(ctx, "make_zip", path=out, members=members, layout_from=f"{w}/templates")
  assert not r.ok and "NOT written" in r.text
  assert "'calc_book.xlsx' is missing" in r.text
  assert "'data/Design.json' expected but the zip has 'data/design.json' (letter case differs)" in r.text
  assert "register_template.xlsx" not in r.text.split("(layout vs")[0]  # template-named member is matched
  assert not os.path.exists(out)
  r = call(ctx, "make_zip", path=out, members=members, layout_from=f"{w}/templates", allow_missing=True)
  assert r.ok and "layout vs folder" in r.text and "NOT matching" in r.text and "extra: README.md" in r.text
  # an example zip with directory entries: same names pass, and directory entries are reproduced
  example = Path(w) / "example_submission.zip"
  with zipfile.ZipFile(example, "w") as zf:
    zf.writestr("data/", b"")
    zf.writestr("data/design.json", b"{}")
    zf.writestr("register.xlsx", b"x")
    zf.writestr("README.md", b"x")
  r = call(ctx, "make_zip", path=out, members=members, layout_from=str(example))
  assert r.ok, r.text
  assert "3 matched, 0 missing, 0 misnamed, 0 extra" in r.text
  with zipfile.ZipFile(out) as zf:
    assert zf.namelist() == ["README.md", "data/", "data/design.json", "register.xlsx"]
  r = call(ctx, "make_zip", path=out, members=members, layout_from=f"{w}/nope")
  assert not r.ok and "does not exist" in r.text


def test_make_zip_uses_contract_layout_and_folder_members(tmp_path):
  ctx = make(tmp_path)
  w = ctx.workdir
  out = f"{w}/output/submission.zip"
  members = _zip_members(ctx)[:3]
  ctx.state.contract["deliverables"] = [{"id": "D1", "path": out, "kind": "zip", "layout": [
      {"member": "register.xlsx"}, {"member": "design.json"}, {"member": "narrative.md"}]}]
  r = call(ctx, "make_zip", path=out, members=members)
  assert not r.ok and "the contract's layout" in r.text and "'narrative.md' is missing" in r.text
  assert "'design.json' expected but the zip has 'data/design.json' (folder differs)" in r.text
  # folder sources: every file under the folder, names relative to it, the zip itself excluded
  pkg = Path(ctx.state.work) / "pkg"
  (pkg / "sub").mkdir(parents=True)
  (pkg / "narrative.md").write_text("# N\n")
  (pkg / "sub" / "x.csv").write_text("a,b\n1,2\n")
  ctx.state.contract["deliverables"] = []
  r = call(ctx, "make_zip", path=out, members=[{"name": "", "from_local": "pkg"},
                                              {"name": "task", "from_task": f"{w}/output"}])
  assert r.ok, r.text
  with zipfile.ZipFile(out) as zf:
    assert zf.namelist() == ["narrative.md", "sub/x.csv", "task/design.json"]


def test_compare_layout_pure():
  cmp = writers.compare_layout(
      ["a.xlsx", "Data/b.csv", "c.json", "extra.txt", "d.csv"],
      ["a.xlsx", "data/b.csv", "sub/c.json", "d.xlsx", "e.md", ".keep", "__MACOSX/x", "dir/"])
  assert cmp["matched"] == 1 and cmp["missing"] == ["e.md"] and cmp["extra"] == ["extra.txt"]
  assert ("data/b.csv", "Data/b.csv", "letter case differs") in cmp["misplaced"]
  assert ("sub/c.json", "c.json", "folder differs") in cmp["misplaced"]
  assert ("d.xlsx", "d.csv", "extension differs") in cmp["misplaced"]
  cmp = writers.compare_layout(["cost_estimate.xlsx"], ["Cost_Estimate_TEMPLATE_v2.xlsx", "README.txt"], folder=True)
  assert cmp["renamed"] == [("Cost_Estimate_TEMPLATE_v2.xlsx", "cost_estimate.xlsx")] and not cmp["missing"]


# ---------------------------------------------------------------- verify_file / check_deliverable


def test_verify_file_corrupt_missing_empty_dir(tmp_path):
  ctx = make(tmp_path)
  w = ctx.workdir
  os.makedirs(f"{w}/output/sub")
  good, _ = writers._build_xlsx({"sheets": [{"name": "S", "columns": ["a"], "rows": [[1]]}]})
  Path(f"{w}/output/good.xlsx").write_bytes(good)
  Path(f"{w}/output/cut.xlsx").write_bytes(good[: len(good) // 2])
  Path(f"{w}/output/text.xlsx").write_text("a,b\n1,2\n")
  Path(f"{w}/output/bad.zip").write_bytes(b"PK\x03\x04 this is not a zip")
  Path(f"{w}/output/bad.pdf").write_bytes(b"%PDF-1.4\n1 0 obj\n<< broken")
  Path(f"{w}/output/fake.pdf").write_text("just text")
  Path(f"{w}/output/empty.md").write_bytes(b"")
  Path(f"{w}/output/latin.md").write_bytes("caf\xe9".encode("latin-1"))
  Path(f"{w}/output/sub/n.md").write_text("# n\n")
  Path(f"{w}/output/.keep").write_bytes(b"")

  def vf(name):
    return asyncio.run(writers.verify_file(ctx, f"{w}/output/{name}"))

  res = vf("good.xlsx")
  assert res["exists"] and res["parsed_ok"] and res["format"] == "xlsx" and res["size"] == len(good)
  assert res["sha256"] == hashlib.sha256(good).hexdigest() and "'S' 2r x 1c" in res["summary"]
  assert set(res) >= {"path", "exists", "size", "sha256", "format", "parsed_ok", "summary", "problems"}
  for name, word in (("cut.xlsx", "parse failed"), ("text.xlsx", "not a real .xlsx"), ("bad.zip", "not a zip archive"),
                     ("fake.pdf", "not a real .pdf"), ("empty.md", "empty")):
    res = vf(name)
    assert res["exists"] and not res["parsed_ok"], name
    assert any(word in p for p in res["problems"]), (name, res["problems"])
  res = vf("latin.md")  # a single-byte encoding is a problem line, not an unreadable file
  assert res["exists"] and res["parsed_ok"] and any("not UTF-8" in p for p in res["problems"]), res
  res = vf("bad.pdf")
  assert res["exists"] and not res["parsed_ok"] and res["problems"]
  res = vf("missing.docx")
  assert not res["exists"] and not res["parsed_ok"] and res["problems"] == ["file does not exist"]
  res = asyncio.run(writers.verify_file(ctx, f"{w}/output"))
  assert res["exists"] and res["is_dir"] and res["format"] == "dir" and res["parsed_ok"]
  names = [os.path.relpath(f["path"], f"{w}/output") for f in res["files"]]
  assert "good.xlsx" in names and "sub/n.md" in names
  assert "empty file(s): empty.md" in "; ".join(res["problems"])
  os.makedirs(f"{w}/hollow")
  Path(f"{w}/hollow/.keep").write_bytes(b"")
  res = asyncio.run(writers.verify_file(ctx, f"{w}/hollow"))
  assert res["exists"] and not res["parsed_ok"]
  # nothing above is contracted or tracked, so deliverable_status stays clean
  assert ctx.state.deliverable_status == {}


def test_verify_file_updates_status_for_contracted_paths(tmp_path):
  ctx = make(tmp_path)
  out = f"{ctx.workdir}/output/memo.md"
  contract(ctx, out)
  res = asyncio.run(writers.verify_file(ctx, out))
  assert not res["exists"] and ctx.state.deliverable_status[out]["exists"] is False
  os.makedirs(os.path.dirname(out))
  Path(out).write_text("# Memo\n\nBody.\n")  # as if written by bash
  res = asyncio.run(writers.verify_file(ctx, "output/memo.md"))  # relative to the workdir
  assert res["path"] == out and res["parsed_ok"]
  st = ctx.state.deliverable_status[out]
  assert st["exists"] and st["parsed_ok"] and st["size"] == 14 and "1 heading(s)" in st["summary"]


def test_check_deliverable_tool(tmp_path):
  ctx = make(tmp_path)
  w = ctx.workdir
  contract(ctx, f"{w}/output/Register.csv")
  os.makedirs(f"{w}/output")
  Path(f"{w}/output/Register.csv").write_text("id,v\n1,2\n2,3,4\n")
  Path(f"{w}/output/broken.json").write_text("{nope")
  r = call(ctx, "check_deliverable", path=f"{w}/output/Register.csv")
  assert r.ok and "parsed ok" in r.text and "contract: deliverable D1" in r.text
  assert "ragged rows" in r.text and "row 3 (line 3) has 3" in r.text
  r = call(ctx, "check_deliverable", path="output/register.csv")
  assert "does not exist" in r.text or "contracted path is" in r.text
  r = call(ctx, "check_deliverable", path=f"{w}/output/broken.json")
  assert "NOT PARSEABLE" in r.text and "json parse failed" in r.text
  r = call(ctx, "check_deliverable", path=f"{w}/output")
  assert "dir: 2 file(s)" in r.text and "- Register.csv: ok" in r.text and "- broken.json: NOT PARSEABLE" in r.text
  r = call(ctx, "check_deliverable", path=f"{w}/output/none.md")
  assert not r.ok and "does not exist" in r.text


def test_structural_digest_is_pure_and_never_raises():
  for fmt in ("xlsx", "docx", "pdf", "pptx", "zip", "ifc", "dxf", "json", "yaml", "xml", "csv", "py", "png", "xls",
              "weird", ""):
    ok, summary, problems = writers.structural_digest(fmt, b"\x00\x01garbage\xff" * 20)
    assert isinstance(ok, bool) and isinstance(summary, str) and isinstance(problems, list)
    if fmt in ("xlsx", "docx", "pdf", "pptx", "zip", "ifc", "dxf", "json", "yaml", "xml", "csv", "py", "png", "xls"):
      assert not ok and problems, fmt
    assert writers.structural_digest(fmt, b"")[0] is False
  assert writers.fmt_of("/a/b/NN NN 10.00 10.PDF") == "pdf" and writers.fmt_of("/a/.keep") == ""
  assert writers.fmt_of("/a/x.schema.json") == "json" and writers.fmt_of("/a/README") == ""


# ---------------------------------------------------------------- markdown content, lenient spec forms


MEMO_MD = """# Shoring Design Verification

To: City Engineer
From: Geotechnical Reviewer
Date: 5 January 2027

## 1. Findings

The wall embedment is **4.2 m**, which meets the 4.0 m minimum. Check a*b*c stays literal.

- Groundwater at 2.1 m (boring `B-3`)
- Surcharge 12 kPa
  - traffic lane only

1. Revise sheet S-201
2. Resubmit

| Item | Computed | Limit | Status |
|------|---------:|:-----:|--------|
| Embedment (m) | 4.2 | 4.0 | **PASS** |
| FS overturning | 1.62 | 1.50 | PASS |

```
FS = Mr / Mo = 1.62
```

## 2. Decision

Approved as noted.
"""


def test_markdown_content_becomes_real_docx_and_pdf(tmp_path):
  import docx
  import pymupdf
  ctx = make(tmp_path)
  out = f"{ctx.workdir}/output/memo.docx"
  r = call(ctx, "write_deliverable", path=out, content=MEMO_MD)
  assert r.ok, r.text
  assert "read as Markdown" in r.text and "docx: 3 heading(s)" in r.text and "1 table(s) (3x4)" in r.text
  doc = docx.Document(out)
  styles = [(p.style.name, p.text) for p in doc.paragraphs if p.text.strip()]
  assert styles[0] == ("Heading 1", "Shoring Design Verification")
  assert ("Heading 2", "1. Findings") in styles and ("Heading 2", "2. Decision") in styles
  assert ("Normal", "To: City Engineer\nFrom: Geotechnical Reviewer\nDate: 5 January 2027") in styles
  assert ("List Bullet", "Groundwater at 2.1 m (boring B-3)") in styles
  assert ("List Bullet 2", "traffic lane only") in styles
  assert ("List Number", "Revise sheet S-201") in styles
  para = next(p for p in doc.paragraphs if p.text.startswith("The wall"))
  assert [x.text for x in para.runs if x.bold] == ["4.2 m"] and "a*b*c" in para.text
  t = doc.tables[0]
  assert [c.text for c in t.rows[0].cells] == ["Item", "Computed", "Limit", "Status"]
  assert [c.text for c in t.rows[1].cells] == ["Embedment (m)", "4.2", "4.0", "PASS"]
  assert any("FS = Mr / Mo = 1.62" == p.text for p in doc.paragraphs)
  assert not any("|" in p.text or p.text.startswith("#") for p in doc.paragraphs)

  out_pdf = f"{ctx.workdir}/output/memo.pdf"
  r = call(ctx, "write_deliverable", path=out_pdf, content=MEMO_MD)
  assert r.ok, r.text
  pdf = pymupdf.open(out_pdf)
  text = "\n".join(page.get_text() for page in pdf)
  assert "Embedment (m)" in text and "FS = Mr / Mo = 1.62" in text and "|---" not in text
  assert [t[1] for t in pdf.get_toc()] == ["Shoring Design Verification", "1. Findings", "2. Decision"]
  # markdown inside a spec and under a template heading
  tpl = f"{ctx.workdir}/templates/Memo_TEMPLATE.docx"
  _make_docx_template(tpl)
  r = call(ctx, "write_deliverable", path=out, template=tpl, spec={
      "clear_sections": True, "sections": {"1. Findings": [{"md": "Settlement **18 mm**.\n\n- ok\n- fine"}]}})
  assert r.ok, r.text
  texts = [p.text for p in docx.Document(out).paragraphs if p.text.strip()]
  i = texts.index("1. Findings")
  assert texts[i + 1: i + 5] == ["Settlement 18 mm.", "ok", "fine", "2. Actions"]


def test_md_to_blocks_pure():
  blocks = writers.md_to_blocks("Intro line\n\n### Deep\n1) one\n2) two\n- other list\n\n> quoted\n\n---\nlast")
  assert blocks == [{"p": "Intro line"}, {"h3": "Deep"}, {"numbered": ["one", "two"]}, {"bullets": ["other list"]},
                    {"p": "quoted", "italic": True}, {"p": "last"}]
  blocks = writers.md_to_blocks("| a | b |\n|---|---|\n| 1 | x \\| y |\n| 2 |\nafter")
  assert blocks == [{"table": {"columns": ["a", "b"], "rows": [["1", "x | y"], ["2", ""]]}}, {"p": "after"}]


def test_xlsx_lenient_forms_cell_objects_and_sheet_map(tmp_path):
  import openpyxl
  ctx = make(tmp_path)
  out = f"{ctx.workdir}/output/calc.xlsx"
  r = call(ctx, "write_deliverable", path=out, spec=json.dumps({"sheets": {
      "Inputs": {"rows": [{"Name": "L", "Value": 6.5}, {"Name": "w", "Value": 12}]},
      "Calc": {"cells": {"A1": "M (kNm)", "B1": {"formula": "Inputs!B3*Inputs!B2^2/8", "value": 63.375,
                                               "number_format": "0.0"}, "B2": {"value": 7}}}}}))
  assert r.ok, r.text
  wb = openpyxl.load_workbook(out)
  assert wb.sheetnames == ["Inputs", "Calc"]
  assert [c.value for c in wb["Inputs"][1]] == ["Name", "Value"] and wb["Inputs"]["B2"].value == 6.5
  assert wb["Calc"]["B1"].value == "=Inputs!B3*Inputs!B2^2/8" and wb["Calc"]["B1"].number_format == "0.0"
  assert openpyxl.load_workbook(out, data_only=True)["Calc"]["B1"].value == pytest.approx(63.375)
  assert wb["Calc"]["B2"].value == 7 and "no cached value" not in r.text
  r = call(ctx, "write_deliverable", path=out, spec={"sheets": [{"name": "S", "cells": {"A1": [1, 2]}}]})
  assert not r.ok and "a cell takes one value" in r.text
  r = call(ctx, "write_deliverable", path=out, spec={"sheets": [{"name": "S", "cells": {"A1": "=Nope!A1"}}]})
  assert r.ok and "refers to sheet 'Nope' that is not in the workbook" in r.text


def test_xlsx_digest_streaming_mode(tmp_path, monkeypatch):
  data, _ = writers._build_xlsx(XLSX_SPEC)
  normal = writers.structural_digest("xlsx", data)
  monkeypatch.setattr(writers, "MIB", 1)  # every workbook is now "big": the read-only path is used
  streamed = writers.structural_digest("xlsx", data)
  assert streamed[0] and normal[0]
  assert "'Constraint Register' 3r x 7c (4 numeric, 3 formula, 10 text, 4 empty)" in streamed[1]


def test_dangling_symlink_and_extensionless_contract_folder(tmp_path):
  ctx = make(tmp_path)
  w = ctx.workdir
  os.makedirs(f"{w}/submission")
  os.symlink(f"{w}/nowhere/model.md", f"{w}/submission/notes.md")  # dangling: stat says "missing"
  contract(ctx, f"{w}/submission", kinds={f"{w}/submission": ""})
  r = call(ctx, "write_deliverable", path=f"{w}/submission/notes.md", content="# n")
  assert r.ok and "symbolic link" in r.text and "WARNING" not in r.text
  assert not os.path.islink(f"{w}/submission/notes.md") and not os.path.exists(f"{w}/nowhere")
  assert ctx.state.deliverable_status[f"{w}/submission/notes.md"]["parsed_ok"]


# ---------------------------------------------------------------- review fixes (regressions)


def test_extension_sibling_written_with_warning_and_force(tmp_path):
  ctx = make(tmp_path)
  w = ctx.workdir
  contract(ctx, f"{w}/output/report.docx", f"{w}/output/data.json")
  # a convertible alias before the contracted file exists: refused, but force is honoured
  r = call(ctx, "write_deliverable", path=f"{w}/output/report.md", content="# r")
  assert not r.ok and "does not exist yet" in r.text
  r = call(ctx, "write_deliverable", path=f"{w}/output/report.md", content="# r", force=True)
  assert r.ok and r.text.startswith("WARNING") and "differs only by extension" in r.text
  # once the contracted file exists, a legitimate sibling (report.pdf next to report.docx) is written
  assert call(ctx, "write_deliverable", path=f"{w}/output/report.docx", content="# r").ok
  r = call(ctx, "write_deliverable", path=f"{w}/output/report.pdf", content="# r")
  assert r.ok and r.text.startswith("WARNING") and os.path.exists(f"{w}/output/report.pdf")
  # a non-convertible sibling is written with a warning even before the contracted file exists
  r = call(ctx, "write_deliverable", path=f"{w}/output/data.csv", content="a\n1\n")
  assert r.ok and r.text.startswith("WARNING")


def test_existing_non_deliverable_file_not_overwritten_without_force(tmp_path):
  ctx = make(tmp_path)
  w = ctx.workdir
  os.makedirs(f"{w}/input")
  Path(f"{w}/input/data.csv").write_text("a,b\n1,2\n")
  contract(ctx, f"{w}/output/report.md")
  r = call(ctx, "write_deliverable", path=f"{w}/input/data.csv", content="z\n9\n")
  assert not r.ok and "force" in r.text and Path(f"{w}/input/data.csv").read_text() == "a,b\n1,2\n"
  r = call(ctx, "write_deliverable", path=f"{w}/input/data.csv", content="z\n9\n", force=True)
  assert r.ok and str(Path(ctx.state.work) / "backup") in r.text  # the backup path is named in full
  # a file this run wrote can be replaced freely; so can a contracted deliverable that pre-exists
  assert call(ctx, "write_deliverable", path=f"{w}/input/data.csv", content="z\n8\n").ok
  os.makedirs(f"{w}/output")
  Path(f"{w}/output/report.md").write_text("# old\n")
  assert call(ctx, "write_deliverable", path=f"{w}/output/report.md", content="# new").ok


def test_failed_readback_restores_previous_and_is_unverified(tmp_path):
  ctx = make(tmp_path)
  out = f"{ctx.workdir}/output/a.md"
  assert call(ctx, "write_deliverable", path=out, content="# first version\n").ok
  real_write = ctx.io.write_bytes

  async def truncating(path, data, verify=True):
    if data.startswith(b"# second"):
      data = data[: len(data) // 2]
    return await real_write(path, data, verify=False)

  ctx.io.write_bytes = truncating
  r = call(ctx, "write_deliverable", path=out, content="# second version, longer than the first\n")
  assert not r.ok and "previous file was put back" in r.text
  assert Path(out).read_text() == "# first version\n"
  assert "put back" in "; ".join(ctx.state.deliverable_status[out]["problems"])
  # no previous version: the cut file is recorded as an unverified write, never parsed_ok
  out2 = f"{ctx.workdir}/output/b.md"
  r = call(ctx, "write_deliverable", path=out2, content="# second file that gets cut\n")
  assert not r.ok
  st = ctx.state.deliverable_status[out2]
  assert st["parsed_ok"] is False and "unverified write" in st["summary"]


def test_docx_unstyled_headings_section_span(tmp_path):
  import docx
  ctx = make(tmp_path)
  w = ctx.workdir
  os.makedirs(f"{w}/in")
  d = docx.Document()
  for h in ["1. Introduction", "2. Method", "3. Results"]:
    d.add_paragraph().add_run(h).bold = True
    d.add_paragraph(f"[placeholder for {h}]")
  t = d.add_table(rows=2, cols=2)
  t.rows[0].cells[0].text = "Sign"
  d.add_paragraph("plain closing words")
  d.save(f"{w}/in/plain.docx")
  for clear in (False, True):
    r = call(ctx, "write_deliverable", path=f"output/p{clear}.docx", template="in/plain.docx",
             spec={"sections": {"Method": [{"p": "NEW"}]}, "clear_sections": clear})
    assert r.ok, r.text
    o = docx.Document(io.BytesIO(task_bytes(ctx, f"output/p{clear}.docx")))
    texts = [p.text for p in o.paragraphs]
    assert texts.index("NEW") == texts.index("2. Method") + (1 if clear else 2)
    assert "3. Results" in texts and "[placeholder for 3. Results]" in texts and len(o.tables) == 1
    assert ("[placeholder for 2. Method]" in texts) != clear
  assert "REMOVED 1 paragraph" in r.text
  # a plain-paragraph anchor has no determinable span: clear_sections is refused, plain fill goes right after
  r = call(ctx, "write_deliverable", path="output/q.docx", template="in/plain.docx",
           spec={"sections": {"plain closing words": [{"p": "X"}]}, "clear_sections": True})
  assert not r.ok and "cannot be told" in r.text
  r = call(ctx, "write_deliverable", path="output/q.docx", template="in/plain.docx",
           spec={"sections": {"plain closing words": [{"p": "X"}]}})
  assert r.ok and "nothing was removed" in r.text


def test_make_zip_and_layout_refuse_cut_listing(tmp_path):
  ctx = make(tmp_path)
  w = ctx.workdir
  os.makedirs(f"{w}/big/deep/a/b/c/d/e/f/g/h/i")
  for i in range(5):
    Path(f"{w}/big/f{i}.txt").write_text("x")
  Path(f"{w}/big/deep/a/b/c/d/e/f/g/h/i/leaf.txt").write_text("x")
  r = call(ctx, "make_zip", path="o/deep.zip", members=[{"from_task": f"{w}/big"}])
  assert r.ok and "deep/a/b/c/d/e/f/g/h/i/leaf.txt" in zipfile.ZipFile(f"{w}/o/deep.zip").namelist()
  real_find = ctx.io.find

  async def cut(root, max_depth=6, limit=5000, prune=()):
    res = await real_find(root, max_depth=max_depth, limit=3, prune=prune)
    return res

  ctx.io.find = cut
  r = call(ctx, "make_zip", path="o/cut.zip", members=[{"from_task": f"{w}/big"}])
  assert not r.ok and "was cut" in r.text and not os.path.exists(f"{w}/o/cut.zip")
  r = call(ctx, "make_zip", path="o/cut.zip", members=[{"content": "x", "name": "a.txt"}], layout_from=f"{w}/big")
  assert not r.ok and "cut" in r.text
  res = asyncio.run(writers.verify_file(ctx, f"{w}/big"))
  assert any("listing was cut" in p for p in res["problems"])


def test_md_loose_lists_and_sublist_style():
  blocks = writers.md_to_blocks("1. one\n\n2. two\n\n   more\n\n3. three\n   - sub a\n   - sub b\n\nPara")
  assert blocks == [{"numbered": ["one", "two more", "three", {"bullets": ["sub a", "sub b"]}]}, {"p": "Para"}]
  assert writers.md_to_blocks("- a\n  1. x\n  2. y\n- b") == [{"bullets": ["a", {"numbered": ["x", "y"]}, "b"]}]
  assert writers.md_to_blocks("| A | B |\n| - | - |\n| 1 | 2 |") == [{"table": {"columns": ["A", "B"], "rows": [["1", "2"]]}}]
  assert writers._list_items(["a", {"numbered": ["x"]}], 1, with_kind=True) == [(0, "a", None), (1, "x", "numbered")]


def test_docx_italic_and_sublist_styles(tmp_path):
  import docx
  ctx = make(tmp_path)
  r = call(ctx, "write_deliverable", path="output/i.docx", content="Some *italic* and **bold** text\n\n- a\n  1. x\n")
  assert r.ok
  o = docx.Document(io.BytesIO(task_bytes(ctx, "output/i.docx")))
  runs = [(r.text, r.italic, r.bold) for r in o.paragraphs[0].runs]
  assert ("italic", True, None) in runs and ("bold", None, True) in runs
  assert [p.style.name for p in o.paragraphs[1:3]] == ["List Bullet", "List Number 2"]


def test_literal_backslash_n_keeps_latex(tmp_path):
  ctx = make(tmp_path)
  tex = r"$\nabla \cdot u = 0, \nu \nabla^2 u \neq 0, \tau = \theta$"
  assert call(ctx, "write_deliverable", path="o/l.txt", content=tex).ok
  assert task_bytes(ctx, "o/l.txt").decode().strip() == tex
  assert call(ctx, "write_deliverable", path="o/m.md", content=r"# T\n\nline one\nline two\ttab").ok
  assert task_bytes(ctx, "o/m.md").decode() == "# T\n\nline one\nline two\\ttab\n"


def test_xlsx_formula_plausibility_and_nonfinite_cached(tmp_path):
  import openpyxl
  ctx = make(tmp_path)
  r = call(ctx, "write_deliverable", path="output/n.xlsx", spec={"sheets": [{
      "name": "T", "cells": {"A1": "=1/0", "A2": "= 5 kN", "A3": "=== note ===", "A4": "=SUM(B1:B3) * 2"},
      "cached": {"A1": float("nan")}}]})
  assert r.ok and "NaN/Infinity" in r.text
  ws = openpyxl.load_workbook(f"{ctx.workdir}/output/n.xlsx")["T"]
  assert [ws[c].data_type for c in ("A1", "A2", "A3", "A4")] == ["f", "s", "s", "f"]
  assert b"<v>nan</v>" not in zipfile.ZipFile(f"{ctx.workdir}/output/n.xlsx").read("xl/worksheets/sheet1.xml")


def test_xlsx_iso_date_into_date_formatted_template_cell(tmp_path):
  import datetime as dt
  import openpyxl
  ctx = make(tmp_path)
  os.makedirs(f"{ctx.workdir}/in")
  wb = openpyxl.Workbook()
  ws = wb.active
  ws.title = "T"
  ws.append(["Name", "Date"])
  ws["B2"].number_format = "yyyy-mm-dd"
  wb.save(f"{ctx.workdir}/in/y.xlsx")
  r = call(ctx, "write_deliverable", path="output/y.xlsx", template="in/y.xlsx",
           spec={"sheets": [{"name": "T", "columns": ["Name", "Date"], "rows": [["a", "2024-05-01"]]}]})
  assert r.ok
  cell = openpyxl.load_workbook(f"{ctx.workdir}/output/y.xlsx")["T"]["B2"]
  assert cell.value == dt.datetime(2024, 5, 1)


def test_pdf_missing_glyphs_warned(tmp_path):
  ctx = make(tmp_path)
  r = call(ctx, "write_deliverable", path="output/g.pdf", content="# T\n\nkanji 漢字 here")
  assert r.ok and r.text.startswith("WARNING") and "U+6F22" in r.text


def test_docx_template_keeps_author(tmp_path):
  import docx
  ctx = make(tmp_path)
  os.makedirs(f"{ctx.workdir}/in")
  d = docx.Document()
  d.core_properties.author = "Template Owner"
  d.add_heading("Scope", 1)
  d.save(f"{ctx.workdir}/in/t.docx")
  assert call(ctx, "write_deliverable", path="output/t.docx", template="in/t.docx",
              spec={"sections": {"Scope": [{"p": "x"}]}}).ok
  assert docx.Document(f"{ctx.workdir}/output/t.docx").core_properties.author == "Template Owner"


def test_ifc_probe_child_gets_whitelisted_env(monkeypatch):
  seen = {}

  def fake_run(cmd, **kw):
    seen.update(kw)
    raise writers.subprocess.TimeoutExpired(cmd, 1)

  monkeypatch.setenv("SECRET_TOKEN_FOR_TEST", "x")
  monkeypatch.setattr(writers.subprocess, "run", fake_run)
  writers._ifc_probe(b"ISO-10303-21;")
  assert seen.get("env") is not None and "SECRET_TOKEN_FOR_TEST" not in seen["env"]
