# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""Tests for harness/tools/readers.py. Every fixture is generated here with the libraries."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import struct
import time
import zipfile
from pathlib import Path

import pytest

import fakes  # noqa: F401  (also puts the repo root on sys.path)
import taskbridge
from harness import tooling
from harness.tools import readers as R


def run(coro):
  return asyncio.run(coro)


def read(ctx, path, **opts):
  return run(R.extract(ctx, str(path), **opts))


@pytest.fixture
def ctx(tmp_path):
  c = fakes.make_ctx(tmp_path)
  if c.io is None:  # bridge.py not importable: a minimal stand-in with the same interface
    c.io = _LocalIO(c)
  return c


@pytest.fixture
def task(ctx):
  return Path(ctx.workdir)


class _LocalIO:
  """Stand-in for harness.bridge.TaskIO when that module is absent (same calls, local files)."""

  def __init__(self, ctx):
    self.ctx = ctx

  async def stat(self, path):
    if not os.path.exists(path):
      return None
    st = os.stat(path)
    return {"size": st.st_size, "mtime": int(st.st_mtime), "is_file": os.path.isfile(path),
            "is_dir": os.path.isdir(path), "is_link": os.path.islink(path)}

  async def find(self, root, max_depth=6, limit=5000):
    out = []
    root = str(root)
    for base, dirs, files in os.walk(root):
      depth = base[len(root):].count(os.sep) + 1
      if depth > max_depth:
        dirs[:] = []
        continue
      for d in dirs:
        out.append({"path": os.path.join(base, d), "size": 0, "mtime": 0, "type": "d"})
      for f in files:
        p = os.path.join(base, f)
        out.append({"path": p, "size": os.path.getsize(p), "mtime": int(os.path.getmtime(p)), "type": "f"})
    return sorted(out, key=lambda e: e["path"])[:limit]

  async def read_bytes(self, path, max_bytes=None):
    with open(path, "rb") as f:
      return f.read(max_bytes) if max_bytes else f.read()

  async def read_head(self, path, n):
    with open(path, "rb") as f:
      return f.read(n)

  async def local_copy(self, path, refresh=False):
    return Path(path)


# ---------------------------------------------------------------------------
# fixture builders
# ---------------------------------------------------------------------------

def make_pdf(path, pages=3):
  import pymupdf
  doc = pymupdf.open()
  for i in range(pages):
    page = doc.new_page()
    page.insert_text((72, 72), f"Section {i + 1} heading\nFeeder voltage 480 V on page {i + 1}", fontsize=11)
  page = doc[1]
  rows = [["Tag", "kW", "Volt"], ["P-101", "15", "480"], ["P-102", "7.5", "480"]]
  for r, row in enumerate(rows):
    for c, val in enumerate(row):
      rect = pymupdf.Rect(72 + c * 100, 150 + r * 20, 172 + c * 100, 170 + r * 20)
      page.draw_rect(rect)
      page.insert_text((rect.x0 + 4, rect.y1 - 6), val, fontsize=10)
  # an image-only page (a scan)
  pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 200, 260), False)
  pix.clear_with(200)
  scan = doc.new_page()
  scan.insert_image(scan.rect, pixmap=pix)
  doc.set_toc([[1, "Introduction", 1], [1, "Pump schedule", 2]])
  doc.set_metadata({"title": "Pump Station Calc", "author": "A. Engineer"})
  doc.save(str(path))
  doc.close()


def make_long_pdf(path, pages=200, lines=14):
  import pymupdf
  doc = pymupdf.open()
  for i in range(pages):
    page = doc.new_page()
    y = 72
    for k in range(lines):
      page.insert_text((72, y), f"Clause {i + 1}.{k} the design load is {i * 10 + k} kN per metre run TOKEN{i + 1:03d}X{k}", fontsize=9)
      y += 14
  doc.save(str(path))
  doc.close()


def make_xlsx(path):
  import openpyxl
  from openpyxl.comments import Comment
  from openpyxl.workbook.defined_name import DefinedName
  from openpyxl.worksheet.datavalidation import DataValidation
  wb = openpyxl.Workbook()
  ws = wb.active
  ws.title = "Loads"
  ws["A1"] = "Load schedule"
  ws.merge_cells("A1:D1")
  ws.append(["Tag", "Description", "kW", "Design kW [kW]"])
  for i in range(3, 43):
    ws.append([f"P-{100 + i}", "Pump", 1.5 * i, f"=C{i}*1.25"])
  ws["C44"] = "=SUM(C3:C42)"
  ws["C3"].number_format = "0.00"
  ws["A3"].comment = Comment("check tag", "reviewer")
  dv = DataValidation(type="list", formula1='"Yes,No"')
  ws.add_data_validation(dv)
  dv.add("E3:E42")
  ws["AB5"] = "far column"
  ws2 = wb.create_sheet("Basis")
  ws2["B2"] = "Supply voltage 480 V"
  ws2["B3"] = 0.125
  ws2["B3"].number_format = "0.0%"
  ws3 = wb.create_sheet("Hidden data")
  ws3["A1"] = "secret factor"
  ws3.sheet_state = "hidden"
  wb.defined_names["TotalKW"] = DefinedName("TotalKW", attr_text="Loads!$C$44")
  wb.save(str(path))
  # openpyxl stores no cached results: inject two, as Excel would have saved them
  with zipfile.ZipFile(path) as z:
    parts = {n: z.read(n) for n in z.namelist()}
  sheet = parts["xl/worksheets/sheet1.xml"].decode("utf-8")
  assert "<f>C3*1.25</f><v></v>" in sheet or "<f>C3*1.25</f><v/>" in sheet
  sheet = sheet.replace("<f>C3*1.25</f><v></v>", "<f>C3*1.25</f><v>5.625</v>").replace("<f>C3*1.25</f><v/>", "<f>C3*1.25</f><v>5.625</v>")
  sheet = sheet.replace("<f>SUM(C3:C42)</f><v></v>", "<f>SUM(C3:C42)</f><v>1350</v>").replace("<f>SUM(C3:C42)</f><v/>", "<f>SUM(C3:C42)</f><v>1350</v>")
  parts["xl/worksheets/sheet1.xml"] = sheet.encode("utf-8")
  with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
    for n, data in parts.items():
      z.writestr(n, data)


def make_docx(path):
  import docx
  d = docx.Document()
  d.add_heading("Basis of Design", 0)
  d.add_heading("1 Scope", 1)
  d.add_paragraph("The feeder is rated 480 V, three-phase.")
  d.add_paragraph("First bullet", style="List Bullet")
  t = d.add_table(rows=3, cols=3)
  for r in range(3):
    for c in range(3):
      t.cell(r, c).text = f"r{r}c{c}"
  d.sections[0].header.paragraphs[0].text = "ACME Engineers - Project 123"
  d.sections[0].footer.paragraphs[0].text = "Rev B"
  d.add_heading("1.1 Loads", 2)
  d.add_paragraph("Total connected load 125 kW.")
  d.save(str(path))


def make_dxf(path):
  import ezdxf
  doc = ezdxf.new("R2010", setup=True)
  doc.header["$INSUNITS"] = 4
  doc.header["$MEASUREMENT"] = 1
  doc.layers.add("S-BEAM", color=1)
  doc.layers.add("A-ANNO", color=3)
  doc.layers.add("S-DIMS")
  msp = doc.modelspace()
  msp.add_line((0, 0), (6000, 0), dxfattribs={"layer": "S-BEAM"})
  msp.add_lwpolyline([(0, 0), (6000, 0), (6000, 4000), (0, 4000)], close=True, dxfattribs={"layer": "S-BEAM"})
  msp.add_circle((3000, 2000), 250, dxfattribs={"layer": "S-BEAM"})
  msp.add_arc((100, 100), 50, 0, 90, dxfattribs={"layer": "S-BEAM"})
  msp.add_text("GRID A", dxfattribs={"layer": "A-ANNO", "height": 250}).set_placement((100, 4200))
  msp.add_mtext("BEAM B1\\P300x600", dxfattribs={"layer": "A-ANNO", "char_height": 200, "insert": (3000, 2500)})
  msp.add_linear_dim(base=(3000, -500), p1=(0, 0), p2=(6000, 0), dxfattribs={"layer": "S-DIMS"}).render()
  blk = doc.blocks.new("TITLEBLOCK")
  for i, tag in enumerate(("SHEET", "REV", "TITLE")):
    blk.add_attdef(tag, (0, -10 * i))
  blk.add_text("ACME ENGINEERS")
  ref = msp.add_blockref("TITLEBLOCK", (5000, -2000))
  ref.add_auto_attribs({"SHEET": "S-101", "REV": "C", "TITLE": "FRAMING PLAN"})
  pump = doc.blocks.new("PUMP")
  pump.add_circle((0, 0), 100)
  for i in range(3):
    msp.add_blockref("PUMP", (1000 * i, 1000))
  doc.saveas(str(path))


def make_ifc(path, ducts=3):
  import ifcopenshell
  import ifcopenshell.api
  import numpy as np
  api = ifcopenshell.api.run
  f = api("project.create_file", version="IFC4")
  proj = api("root.create_entity", f, ifc_class="IfcProject", name="Test Project")
  api("unit.assign_unit", f, length={"is_metric": True, "raw": "MILLIMETERS"})
  model = api("context.add_context", f, context_type="Model")
  body = api("context.add_context", f, context_type="Model", context_identifier="Body",
             target_view="MODEL_VIEW", parent=model)
  site = api("root.create_entity", f, ifc_class="IfcSite", name="Site")
  bldg = api("root.create_entity", f, ifc_class="IfcBuilding", name="Data Hall")
  s1 = api("root.create_entity", f, ifc_class="IfcBuildingStorey", name="Level 1")
  s1.Elevation = 0.0
  s2 = api("root.create_entity", f, ifc_class="IfcBuildingStorey", name="Level 2")
  s2.Elevation = 4500.0
  api("aggregate.assign_object", f, relating_object=proj, products=[site])
  api("aggregate.assign_object", f, relating_object=site, products=[bldg])
  api("aggregate.assign_object", f, relating_object=bldg, products=[s1, s2])
  guids = []
  for i in range(ducts):
    d = api("root.create_entity", f, ifc_class="IfcDuctSegment", name=f"DUCT-{i + 1:03d}")
    m = np.eye(4)
    m[0][3], m[2][3] = 1000.0 * i, 3000.0
    api("geometry.edit_object_placement", f, product=d, matrix=m, is_si=False)
    api("spatial.assign_container", f, relating_structure=s1 if i % 2 == 0 else s2, products=[d])
    ps = api("pset.add_pset", f, product=d, name="Pset_DuctSegmentTypeCommon")
    api("pset.edit_pset", f, pset=ps, properties={"Reference": f"SA-{i + 1}", "NominalDiameterOrWidth": 600.0})
    rep = api("geometry.add_wall_representation", f, context=body, length=2.0, height=0.4, thickness=0.6)
    api("geometry.assign_representation", f, product=d, representation=rep)
    guids.append(d.GlobalId)
  wall = api("root.create_entity", f, ifc_class="IfcWall", name="W1")
  api("spatial.assign_container", f, relating_structure=s1, products=[wall])
  f.write(str(path))
  return guids


def make_ply(path, binary=False, n=100):
  header = ["ply", "format " + ("binary_little_endian 1.0" if binary else "ascii 1.0"), f"element vertex {n}",
            "property float x", "property float y", "property float z", "property uchar red",
            "end_header"]
  pts = [(i * 0.1, i * 0.2, 2.5 + (i % 5) * 0.01, i % 255) for i in range(n)]
  with open(path, "wb") as f:
    f.write(("\n".join(header) + "\n").encode("ascii"))
    for x, y, z, r in pts:
      f.write(struct.pack("<fffB", x, y, z, r) if binary else f"{x} {y} {z} {r}\n".encode("ascii"))


def make_png(path, size=(2400, 1200)):
  from PIL import Image, ImageDraw
  im = Image.new("RGB", size, "white")
  draw = ImageDraw.Draw(im)
  draw.rectangle((100, 100, size[0] - 100, size[1] - 100), outline="black", width=5)
  draw.text((150, 150), "SHEET M-101", fill="black")
  im.save(str(path), dpi=(300, 300))


CSV_TEXT = "tag;kw;volts\n" + "".join(f"P-{i};{i * 1.5};480\n" for i in range(1, 51))


# ---------------------------------------------------------------------------
# kind_of / specs
# ---------------------------------------------------------------------------

def test_kind_of_by_extension_and_magic():
  assert R.kind_of("/a/26 05 19.00 10.PDF") == "pdf"
  assert R.kind_of("x.XLSX") == "sheet" and R.kind_of("x.xls") == "sheet"
  assert R.kind_of("a/b.SEC") == "xml"
  assert R.kind_of("model.FCStd") == "fcstd"
  assert R.kind_of("scan.ply") == "cloud"
  assert R.kind_of("mail.eml") == "email"
  assert R.kind_of("lamp.ies") == "text"
  assert R.kind_of("drawing.dwg") == "dwg"
  assert R.kind_of("SHA256SUMS", b"abc123  project/file.pdf\n") == "text"
  assert R.kind_of("controlDict", b"FoamFile\n{\n  version 2.0;\n}\n") == "text"
  assert R.kind_of("mystery", b"%PDF-1.7\n...") == "pdf"
  assert R.kind_of("mystery", b"PK\x03\x04rest") == "archive"
  assert R.kind_of("mystery", bytes(range(256)) * 4) == "binary"
  assert R.kind_of("mystery.bin") == "binary"
  assert R.kind_of("notes.txt", b"\x00\x01\x02\x03\x04\x05" * 100) == "binary"
  assert R.kind_of("mystery", b"<?xml version='1.0'?><a/>") == "xml"
  assert {".pdf", ".xlsx", ".docx", ".dxf", ".ifc", ".csv", ".eml", ".sec", ".md", ".json"} <= R.DOC_EXTENSIONS
  assert ".png" not in R.DOC_EXTENSIONS and ".ply" not in R.DOC_EXTENSIONS


def test_specs_are_read_tools(ctx):
  specs = R.specs(ctx)
  assert [s.name for s in specs] == ["read_any", "find_in_docs", "view_image"]
  for s in specs:
    assert s.access == tooling.READ
    schema = s.schema()
    assert schema["function"]["parameters"]["type"] == "object"
    json.dumps(schema)
  props = specs[0].parameters["properties"]
  assert set(props) == {"path", "pages", "sheet", "cells", "layer", "query", "member", "start", "max_chars"}
  assert specs[0].parameters["required"] == ["path"]


# ---------------------------------------------------------------------------
# PDF
# ---------------------------------------------------------------------------

def test_pdf_pages_table_image_only_and_extract(ctx, task):
  make_pdf(task / "calc.pdf")
  res = read(ctx, task / "calc.pdf")
  assert res.ok
  text = res.text
  assert "| PDF |" in text and "4 pages" in text
  assert "title=Pump Station Calc" in text and "Pump schedule p.2" in text
  assert "[p.1]" in text and "[p.2]" in text and "[p.4]" in text
  assert "| P-101 | 15 | 480 |" in text  # the ruled table came out as a pipe table
  assert "image-only" in text and "view_image(path, page=4)" in text
  assert "-- pages 1-4 of 4 shown" in text
  # the full extract is saved, named in the output and complete
  assert res.full_path and res.full_path in text
  full = Path(res.full_path).read_text()
  assert str(Path(res.full_path)).startswith(str(ctx.state.extracts))
  assert res.full_path.endswith("calc.pdf.txt")
  assert "[p.3]" in full and "Feeder voltage 480 V on page 3" in full

  hits = read(ctx, task / "calc.pdf", query="480 v")
  assert "@ p.1" in hits.text and "@ p.3" in hits.text
  assert "> Feeder voltage 480 V on page 2" in hits.text
  assert "3 matching lines" in hits.text or "4 matching lines" in hits.text or "5 matching lines" in hits.text

  one = read(ctx, task / "calc.pdf", pages="2")
  assert "[p.2]" in one.text and "[p.1]" not in one.text and "pages 2 of 4 shown" in one.text
  none = read(ctx, task / "calc.pdf", pages="9")
  assert not none.ok and none.text.startswith("error:") and "selects nothing" in none.text and "pages 1-4" in none.text


def test_long_pdf_stays_within_cap_and_pages(ctx, task):
  make_long_pdf(task / "standard.pdf", 200)
  t0 = time.monotonic()
  res = read(ctx, task / "standard.pdf", max_chars=6000)
  took = time.monotonic() - t0
  assert res.ok and took < 30
  assert len(res.text) < 6000 + 1200  # the view cap plus the fixed footer lines
  assert "of 200 shown" in res.text and "next: pages='" in res.text
  assert "[p.1]" in res.text and "[p.60]" not in res.text
  # explicit paging and a whole-document query
  far = read(ctx, task / "standard.pdf", pages="150-151", max_chars=6000)
  assert "[p.150]" in far.text and "TOKEN150X3" in far.text
  hit = read(ctx, task / "standard.pdf", query="TOKEN199X7")
  assert "@ p.199" in hit.text and "> Clause 199.7" in hit.text
  full = run(R.extract_text(ctx, str(task / "standard.pdf")))
  assert "[p.200]" in full and "TOKEN200X13" in full
  # a page that does not fit is cut with an exact continuation
  make_long_pdf(task / "dense.pdf", pages=2, lines=50)
  cut = read(ctx, task / "dense.pdf", pages="2", max_chars=1500)
  assert "p.2 cut after line" in cut.text and "TOKEN002X0" in cut.text and "TOKEN002X49" not in cut.text
  import re
  m = re.search(r"pass pages='2', start=(\d+)", cut.text)
  assert m
  rest = read(ctx, task / "dense.pdf", pages="2", start=int(m.group(1)), max_chars=6000)
  assert "TOKEN002X49" in rest.text and "TOKEN002X0 " not in rest.text and "continued from line" in rest.text


# ---------------------------------------------------------------------------
# spreadsheets
# ---------------------------------------------------------------------------

def test_xlsx_summary_formulas_addresses_ranges(ctx, task):
  make_xlsx(task / "loads.xlsx")
  res = read(ctx, task / "loads.xlsx")
  text = res.text
  assert res.ok and "XLSX workbook" in text and "3 sheets" in text
  assert "'Loads'" in text and "'Basis'" in text and "HIDDEN sheet" in text
  assert "defined names (1): TotalKW=Loads!$C$44" in text
  assert "merged (1): A1:D1" in text
  assert 'data validations (1): E3:E42 list "Yes,No"' in text
  assert "A2: Tag | B2: Description | C2: kW | D2: Design kW [kW]" in text
  assert "D3: =C3*1.25 -> 5.625" in text  # formula AND cached value
  assert "D4: =C4*1.25 -> (no cached value)" in text
  assert "<<note: check tag>>" in text
  assert "AB5: far column" in text  # a far-right cell is not dropped
  assert "number formats: C=0.00" in text
  assert "-- all 3 sheets shown" in text or "next: sheet=" in text

  rng = read(ctx, task / "loads.xlsx", sheet="Loads", cells="C40:D44")
  assert "C44: =SUM(C3:C42) -> 1350" in rng.text
  assert "A40:" not in rng.text and "C39:" not in rng.text
  assert "within C40:D44" in rng.text

  basis = read(ctx, task / "loads.xlsx", sheet="2")
  assert "[sheet: Basis]" in basis.text and "B2: Supply voltage 480 V" in basis.text and "B=0.0%" in basis.text

  small = read(ctx, task / "loads.xlsx", max_chars=1500)
  assert "next: sheet='Loads', start=" in small.text and "sheets not shown yet: 'Basis'" in small.text
  nxt = read(ctx, task / "loads.xlsx", sheet="Loads", start=40)
  assert "A40: P-140" in nxt.text and "A39:" not in nxt.text

  hit = read(ctx, task / "loads.xlsx", query="supply voltage")
  assert "@ Basis!B2" in hit.text

  bad = read(ctx, task / "loads.xlsx", sheet="Nope")
  assert not bad.ok and bad.text.startswith("error:") and "no sheet 'Nope'" in bad.text and "'Loads'" in bad.text


def test_ods_values(ctx, task):
  import pandas as pd
  pd.DataFrame({"tag": ["P-1", "P-2"], "kw": [1.5, 3.0]}).to_excel(str(task / "t.ods"), engine="odf", index=False, sheet_name="Data")
  res = read(ctx, task / "t.ods")
  assert res.ok and "ODS workbook" in res.text and "A2: P-1 | B2: 1.5" in res.text


# ---------------------------------------------------------------------------
# DOCX / PPTX / ODT
# ---------------------------------------------------------------------------

def test_docx_headings_table_header(ctx, task):
  make_docx(task / "bod.docx")
  res = read(ctx, task / "bod.docx")
  text = res.text
  assert res.ok and "| DOCX |" in text
  assert "[Title] Basis of Design" in text and "[H1] 1 Scope" in text and "[H2] 1.1 Loads" in text
  assert "[List Bullet] First bullet" in text
  assert "[table 1: 3 rows x 3 cols]" in text and "| r1c0 | r1c1 | r1c2 |" in text
  assert "[header] ACME Engineers - Project 123" in text and "[footer] Rev B" in text
  assert "no tracked changes, no comments" in text
  assert "-- all" in text and "lines of the extract shown" in text
  hit = read(ctx, task / "bod.docx", query="connected load")
  assert "> Total connected load 125 kW." in hit.text


def test_docx_tracked_changes_flagged(ctx, task):
  make_docx(task / "rev.docx")
  with zipfile.ZipFile(task / "rev.docx") as z:
    parts = {n: z.read(n) for n in z.namelist()}
  xml = parts["word/document.xml"].decode("utf-8")
  ins = ('<w:ins w:id="1" w:author="QA" w:date="2024-01-01T00:00:00Z"><w:r><w:t>INSERTED</w:t></w:r></w:ins>'
         '<w:del w:id="2" w:author="QA" w:date="2024-01-01T00:00:00Z"><w:r><w:delText>REMOVED</w:delText></w:r></w:del>')
  xml = xml.replace("<w:t>Total connected load 125 kW.</w:t></w:r>", "<w:t>Total connected load 125 kW.</w:t></w:r>" + ins, 1)
  assert "INSERTED" in xml
  parts["word/document.xml"] = xml.encode("utf-8")
  with zipfile.ZipFile(task / "rev.docx", "w") as z:
    for n, data in parts.items():
      z.writestr(n, data)
  res = read(ctx, task / "rev.docx")
  assert "TRACKED CHANGES present" in res.text and "{+INSERTED+}" in res.text and "{-REMOVED-}" in res.text


def test_pptx_and_odt(ctx, task):
  import pptx
  from pptx.util import Inches
  prs = pptx.Presentation()
  slide = prs.slides.add_slide(prs.slide_layouts[1])
  slide.shapes.title.text = "Kickoff"
  slide.placeholders[1].text = "Point one\nPoint two"
  tb = slide.shapes.add_table(2, 2, Inches(1), Inches(4), Inches(4), Inches(1)).table
  for (r, c), v in {(0, 0): "item", (0, 1): "qty", (1, 0): "valve", (1, 1): "4"}.items():
    tb.cell(r, c).text = v
  slide.notes_slide.notes_text_frame.text = "speaker notes here"
  prs.slides.add_slide(prs.slide_layouts[5]).shapes.title.text = "Schedule"
  prs.save(str(task / "deck.pptx"))
  res = read(ctx, task / "deck.pptx")
  assert res.ok and "2 slides" in res.text and "[slide 1] Kickoff" in res.text and "[slide 2] Schedule" in res.text
  assert "| valve | 4 |" in res.text and "[notes] speaker notes here" in res.text
  assert "@ slide 1" in read(ctx, task / "deck.pptx", query="point two").text

  from odf.opendocument import OpenDocumentText
  from odf.text import H, P
  odt = OpenDocumentText()
  odt.text.addElement(H(outlinelevel=1, text="Method statement"))
  odt.text.addElement(P(text="Flush at 1.5 m/s."))
  odt.save(str(task / "ms.odt"))
  res = read(ctx, task / "ms.odt")
  assert res.ok and "[H1] Method statement" in res.text and "Flush at 1.5 m/s." in res.text


# ---------------------------------------------------------------------------
# DXF / DWG
# ---------------------------------------------------------------------------

def test_dxf_summary_texts_dims_inserts_layer(ctx, task):
  make_dxf(task / "S-101.dxf")
  res = read(ctx, task / "S-101.dxf")
  text = res.text
  assert res.ok and "DXF drawing" in text
  assert "units: millimeters ($INSUNITS=4)" in text and "$MEASUREMENT=1 (metric)" in text
  assert "(0, -2000) to (6000, 4200)" in text
  assert "S-BEAM: LINE 1, LWPOLYLINE 1, CIRCLE 1, ARC 1" in text
  assert "TITLEBLOCK: 1 inserts" in text and "attribute tags: SHEET, REV, TITLE" in text
  assert "PUMP: 3 inserts" in text
  assert 'Model | A-ANNO | TEXT | at (100, 4200) h=250 | "GRID A"' in text
  assert '"BEAM B1 / 300x600"' in text
  assert "DIMENSION linear | measurement=6000" in text
  assert "SHEET=S-101; REV=C; TITLE=FRAMING PLAN" in text
  assert "title-block candidates" in text

  layer = read(ctx, task / "S-101.dxf", layer="S-BEAM")
  assert "[layer: S-BEAM]" in layer.text
  assert "Model | LINE | (0, 0) -> (6000, 0) len=6000" in layer.text
  assert "LWPOLYLINE | closed n=4 len=20000 area=24000000" in layer.text
  assert "CIRCLE | c=(3000, 2000) r=250" in layer.text and "ARC | c=(100, 100) r=50 a0=0 a1=90" in layer.text
  assert "GRID A" not in layer.text
  anno = read(ctx, task / "S-101.dxf", layer="a-anno")
  assert "GRID A" in anno.text
  missing = read(ctx, task / "S-101.dxf", layer="NOPE")
  assert not missing.ok and missing.text.startswith("error:")
  assert "no layer 'NOPE'" in missing.text and "S-BEAM" in missing.text
  assert "DXF drawing" in Path(res.full_path).read_text()  # a wrong layer name does not disturb the extract

  hit = read(ctx, task / "S-101.dxf", query="framing plan")
  assert "> " in hit.text and "TITLE=FRAMING PLAN" in hit.text


def test_dwg_says_unparseable_and_names_siblings(ctx, task):
  (task / "A-201.dwg").write_bytes(b"AC1027" + bytes(200))
  (task / "A-201.pdf").write_bytes(b"%PDF-1.4\n")
  res = read(ctx, task / "A-201.dwg")
  assert "cannot be parsed" in res.text and "R2013" in res.text
  assert "A-201.pdf" in res.text


# ---------------------------------------------------------------------------
# IFC
# ---------------------------------------------------------------------------

def test_ifc_tree_counts_class_table_and_element(ctx, task):
  guids = make_ifc(task / "model.ifc")
  res = read(ctx, task / "model.ifc")
  text = res.text
  assert res.ok and "IFC model" in text and "IFC4" in text
  assert "LENGTH=MILLIMETRE" in text and "1 model length unit = 0.001 m" in text
  assert "IfcBuildingStorey 'Level 1'" in text and "elevation=0" in text
  assert "IfcBuildingStorey 'Level 2'" in text and "elevation=4500" in text
  assert "IfcDuctSegment 3" in text and "IfcWall 1" in text
  assert "DUCT-002" in text and "Pset_DuctSegmentTypeCommon{Reference=SA-2; NominalDiameterOrWidth=600}" in text

  table = read(ctx, task / "model.ifc", query="IfcDuctSegment")
  assert "IfcDuctSegment: 3 instances" in table.text
  for g in guids:
    assert g in table.text
  assert "| DUCT-001 | Level 1 |" in table.text and "| DUCT-002 | Level 2 |" in table.text
  assert "(1000, 0, 3000)" in table.text  # placement in model units
  assert "(0, 0, 3000)..(2000, 600, 3400)" in table.text  # bounding box from the geometry kernel
  assert "-- IfcDuctSegment 1-3 of 3 shown (end)" in table.text

  paged = read(ctx, task / "model.ifc", query="IfcDuctSegment", start=3)
  assert "DUCT-003" in paged.text and "DUCT-001" not in paged.text

  one = read(ctx, task / "model.ifc", query=guids[0])
  assert "IfcDuctSegment" in one.text and "Name: DUCT-001" in one.text and "container: Level 1" in one.text

  grep = read(ctx, task / "model.ifc", query="SA-3")
  assert "> " in grep.text and "DUCT-003" in grep.text


def test_ifc_text_scan_fallback(ctx, task):
  (task / "broken.ifc").write_text(
      "ISO-10303-21;\nHEADER;\nFILE_SCHEMA(('IFC4'));\nENDSEC;\nDATA;\n"
      "#1=IFCBUILDINGSTOREY('abc',$,'Level 9',$,$,$,$,$,.ELEMENT.,12.5);\n#2=IFCWALL('x',$,$);\n#3=GARBAGE((((\n")
  res = read(ctx, task / "broken.ifc")
  assert "text scan only" in res.text and "IFCWALL 1" in res.text and "Level 9" in res.text


# ---------------------------------------------------------------------------
# CSV, XML, JSON, text
# ---------------------------------------------------------------------------

def test_csv_sniff_shape_query(ctx, task):
  (task / "pumps.csv").write_text(CSV_TEXT)
  res = read(ctx, task / "pumps.csv")
  text = res.text
  assert res.ok and "semicolon-delimited" in text and "50 data rows x 3 columns" in text
  assert "header on line 1" in text
  assert "B kw: float64, min 1.5, max 75" in text
  assert "1: tag;kw;volts" in text and "2: P-1;1.5;480" in text
  hit = read(ctx, task / "pumps.csv", query="P-17;")
  assert "> 18: P-17;25.5;480" in hit.text
  # big files are summarised and paged, not dumped
  (task / "hourly.csv").write_text("hour,temp_c,rh\n" + "".join(f"{i},{20 + i % 10},{50 + i % 40}\n" for i in range(8760)))
  big = read(ctx, task / "hourly.csv", max_chars=3000)
  assert "8760 data rows x 3 columns" in big.text and len(big.text) < 4500
  assert "next: start=" in big.text and "8761: 8759,29,89" in big.text  # head and tail of the file
  assert "local copy for python_run" in big.text


def test_xml_regulation_and_sgml_fallback(ctx, task):
  (task / "title29.xml").write_text(
      '<?xml version="1.0"?><ECFR><DIV5 N="1910" TYPE="PART"><HEAD>PART 1910</HEAD>'
      '<DIV8 N="§ 1910.303" TYPE="SECTION"><HEAD>§ 1910.303 General.</HEAD>'
      "<P>(a) <I>Approval.</I> The conductors and equipment shall be approved.</P>"
      "<P>(b) Working space shall be at least 900 mm.</P></DIV8></DIV5></ECFR>", encoding="utf-8")
  res = read(ctx, task / "title29.xml")
  text = res.text
  assert res.ok and "root <ECFR>" in text
  assert '<DIV8 N="§ 1910.303" TYPE="SECTION">' in text
  assert "HEAD: § 1910.303 General." in text
  assert "P: (a) Approval. The conductors and equipment shall be approved." in text
  hit = read(ctx, task / "title29.xml", query="working space")
  assert "> " in hit.text and "900 mm" in hit.text

  (task / "26 05 19.SEC").write_text(
      "<SEC><TTL>SECTION 26 05 19<SCN>26 05 19\n<PRT><TTL>GENERAL\n<SPT><TXT>Conductors shall be copper & rated 600 V."
      "\n<TXT>Minimum size is 12 AWG < 10 AWG.\n")
  sec = read(ctx, task / "26 05 19.SEC")
  assert "Conductors shall be copper" in sec.text and "Minimum size is 12 AWG" in sec.text


def test_html(ctx, task):
  (task / "portal.html").write_text(
      "<html><head><title>Vendor portal</title><script>var x=1;</script></head><body><h2>Chiller CH-1</h2>"
      "<p>Capacity <b>500</b> tons</p><table><tr><th>Model</th><th>kW</th></tr><tr><td>X1</td><td>310</td></tr></table>"
      "</body></html>")
  res = read(ctx, task / "portal.html")
  assert "[H2] Chiller CH-1" in res.text and "Capacity 500 tons" in res.text and "| X1 | 310 |" in res.text
  assert "var x" not in res.text


def test_json_outline_path_and_yaml(ctx, task):
  data = {"project": {"name": "Hall A", "loads": [{"id": i, "kw": i * 2.5, "name": f"L{i}"} for i in range(400)]},
          "sds": 1.25}
  (task / "design.json").write_text(json.dumps(data))
  res = read(ctx, task / "design.json", max_chars=3000)
  text = res.text
  assert "JSON" in text and "$.project.loads: array[400] of dict x400" in text
  assert "$.project.loads[0].kw: 0.0" in text and "$.sds: 1.25" in text
  assert "next: start=" in text
  sub = read(ctx, task / "design.json", query="$.project.loads[3]")
  assert '"kw": 7.5' in sub.text and '"name": "L3"' in sub.text
  hit = read(ctx, task / "design.json", query='"L399"')
  assert "> " in hit.text
  (task / "small.json").write_text('{"a": {"b": [1, 2, 3]}, "unit": "kPa"}')
  small = read(ctx, task / "small.json")
  assert '"unit": "kPa"' in small.text and "the whole document shown" in small.text
  (task / "cfg.yaml").write_text("pump:\n  flow_lps: 12.5\n  stages: [1, 2]\n")
  y = read(ctx, task / "cfg.yaml")
  assert "YAML" in y.text and "flow_lps: 12.5" in y.text
  (task / "broken.json").write_text('{"a": 1,, }')
  b = read(ctx, task / "broken.json")
  assert "not valid JSON" in b.text and '1: {"a": 1,, }' in b.text


def test_text_numbering_paging_encodings_and_unknown_extension(ctx, task):
  (task / "run.log").write_text("".join(f"step {i} residual {1.0 / (i + 1):.6f}\n" for i in range(3000)))
  res = read(ctx, task / "run.log", max_chars=2500)
  text = res.text
  assert "text (utf-8)" in text and "3000 lines" in text
  assert "1: step 0 residual 1.000000" in text
  assert "3000: step 2999" in text  # the tail of a log is shown too
  assert "next: start=" in text and "of 3000 shown" in text
  nxt = read(ctx, task / "run.log", start=1500, max_chars=2000)
  assert "1500: step 1499" in nxt.text and "1499: step" not in nxt.text
  hit = read(ctx, task / "run.log", query="step 2500 ")
  assert "> 2501: step 2500 residual" in hit.text and "  2500: step 2499" in hit.text

  (task / "latin.txt").write_bytes("Durchmesser Ø 300 mm, Höhe 2 m\n".encode("latin-1"))
  assert "Ø 300 mm, Höhe 2 m" in read(ctx, task / "latin.txt").text
  (task / "wide.txt").write_bytes("﻿Temperature 21 °C\nsecond line\n".encode("utf-16-le"))
  assert "Temperature 21 °C" in read(ctx, task / "wide.txt").text
  (task / "case.fds").write_text("&HEAD CHID='room' /\n&MESH IJK=40,40,20 /\n")
  assert "2: &MESH IJK=40,40,20 /" in read(ctx, task / "case.fds").text
  (task / "controlDict").write_text("application simpleFoam;\nendTime 500;\n")
  assert "2: endTime 500;" in read(ctx, task / "controlDict").text


def test_unknown_binary(ctx, task):
  blob = bytes([7, 1, 2, 3, 0, 255, 254, 5]) * 300 + b"HELLO_STRING_12345" + bytes([0, 9, 200]) * 100
  (task / "firmware.bin").write_bytes(blob)
  res = read(ctx, task / "firmware.bin")
  assert "binary file" in res.text and "magic bytes: 07 01 02 03" in res.text and "HELLO_STRING_12345" in res.text


# ---------------------------------------------------------------------------
# email, archives, FreeCAD
# ---------------------------------------------------------------------------

def test_eml_headers_body_attachment_member(ctx, task):
  from email.message import EmailMessage
  msg = EmailMessage()
  msg["From"] = "Pat Lee <pat@example.com>"
  msg["To"] = "design@example.com"
  msg["Subject"] = "RE: Pump schedule Rev C"
  msg["Date"] = "Tue, 05 Mar 2024 10:15:00 +0000"
  msg.set_content("Team,\n\nUse the attached schedule; P-17 moves to 25.5 kW.\n\nPat")
  msg.add_attachment(CSV_TEXT.encode(), maintype="text", subtype="csv", filename="pumps.csv")
  (task / "2024-03-05_schedule.eml").write_bytes(msg.as_bytes())
  res = read(ctx, task / "2024-03-05_schedule.eml")
  text = res.text
  assert res.ok and "email (RFC 822)" in text and "1 attachments" in text
  assert "From: Pat Lee <pat@example.com>" in text and "Subject: RE: Pump schedule Rev C" in text
  assert "P-17 moves to 25.5 kW." in text
  assert "1. pumps.csv (text/csv" in text and "member='pumps.csv'" in text
  att = read(ctx, task / "2024-03-05_schedule.eml", member="pumps.csv")
  assert "schedule.eml!pumps.csv" in att.text and "50 data rows x 3 columns" in att.text
  bad = read(ctx, task / "2024-03-05_schedule.eml", member="nope.xlsx")
  assert not bad.ok and "no member 'nope.xlsx'" in bad.text


def test_zip_listing_and_member(ctx, task):
  make_xlsx(task / "inner.xlsx")
  with zipfile.ZipFile(task / "package.zip", "w") as z:
    z.writestr("data/pumps.csv", CSV_TEXT)
    z.writestr("notes.txt", "see pumps.csv\n")
    z.write(task / "inner.xlsx", "calc/loads.xlsx")
  res = read(ctx, task / "package.zip")
  assert res.ok and "zip archive" in res.text and "3 files" in res.text and "data/pumps.csv |" in res.text
  member = read(ctx, task / "package.zip", member="data/pumps.csv")
  assert "package.zip!data/pumps.csv" in member.text and "semicolon-delimited" in member.text
  by_name = read(ctx, task / "package.zip", member="loads.xlsx", sheet="Loads", cells="A2:D3")
  assert "A2: Tag" in by_name.text and "D3: =C3*1.25 -> 5.625" in by_name.text
  import tarfile
  with tarfile.open(task / "bundle.tar.gz", "w:gz") as t:
    t.add(task / "inner.xlsx", "x/loads.xlsx")
  tar = read(ctx, task / "bundle.tar.gz")
  assert "tar archive" in tar.text and "x/loads.xlsx" in tar.text
  not_member = read(ctx, task / "inner.xlsx", member="xl/workbook.xml")
  assert "workbook" in not_member.text


def test_fcstd_document(ctx, task):
  doc = ('<?xml version="1.0" encoding="utf-8"?><Document SchemaVersion="4" ProgramVersion="0.21.2" FileVersion="1">'
         '<Properties Count="1"><Property name="Label" type="App::PropertyString"><String value="Bracket"/></Property></Properties>'
         '<Objects Count="1"><Object type="Part::Box" name="Box" id="1"/></Objects>'
         '<ObjectData Count="1"><Object name="Box"><Properties Count="2">'
         '<Property name="Length" type="App::PropertyLength"><Float value="120"/></Property>'
         '<Property name="Placement" type="App::PropertyPlacement"><PropertyPlacement Px="1" Py="2" Pz="3" Q0="0" Q1="0" Q2="0" Q3="1"/></Property>'
         "</Properties></Object></ObjectData></Document>")
  with zipfile.ZipFile(task / "bracket.FCStd", "w") as z:
    z.writestr("Document.xml", doc)
    z.writestr("GuiDocument.xml", "<Document/>")
    z.writestr("Box.Shape.brp", "CASCADE")
  res = read(ctx, task / "bracket.FCStd")
  assert res.ok and "FreeCAD document" in res.text and "Box (Part::Box)" in res.text
  assert "[object Box] type=Part::Box" in res.text and "Length (Length) = 120" in res.text and "Px=1, Py=2, Pz=3" in res.text


# ---------------------------------------------------------------------------
# point clouds, images
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("binary", [False, True])
def test_ply_ascii_and_binary(ctx, task, binary):
  make_ply(task / "scan.ply", binary=binary, n=100)
  res = read(ctx, task / "scan.ply")
  text = res.text
  assert res.ok and "PLY point cloud" in text and "100 vertex" in text
  assert ("format binary_little_endian" if binary else "format ascii") in text
  assert "bounding box: min (0, 0, 2.5) max (9.9, 19.8, 2.54) size (9.9, 19.8, 0.04)" in text
  assert "x: 0 |" in text and "red:" in text
  assert "load: numpy." in text


def test_xyz_points(ctx, task):
  (task / "survey.xyz").write_text("".join(f"{i} {i * 2} {100 + i * 0.5}\n" for i in range(20)))
  res = read(ctx, task / "survey.xyz")
  assert "20 points" in res.text and "min (0, 0, 100) max (19, 38, 109.5)" in res.text


def test_pcd_ascii_and_binary(ctx, task):
  import numpy as np
  pts = np.array([[i * 0.1, i * 0.2, 1.0 + i * 0.01, i] for i in range(50)], dtype="<f4")
  hdr = ("# .PCD v0.7\nVERSION 0.7\nFIELDS x y z intensity\nSIZE 4 4 4 4\nTYPE F F F F\nCOUNT 1 1 1 1\n"
         "WIDTH 50\nHEIGHT 1\nVIEWPOINT 0 0 0 1 0 0 0\nPOINTS 50\n")
  (task / "a.pcd").write_text(hdr + "DATA ascii\n" + "".join(" ".join(f"{v:g}" for v in r) + "\n" for r in pts))
  (task / "b.pcd").write_bytes((hdr + "DATA binary\n").encode() + pts.tobytes())
  for name, mode in (("a.pcd", "ascii"), ("b.pcd", "binary")):
    res = read(ctx, task / name)
    assert res.ok and f"PCD point cloud" in res.text and f"DATA {mode}" in res.text and "50 points" in res.text
    assert "fields x,y,z,intensity" in res.text
    assert "bounding box: min (0, 0, 1) max (4.9, 9.8, 1.49) size (4.9, 9.8, 0.49)" in res.text
    assert "intensity: 0 |" in res.text
  assert "numpy.fromfile(" in read(ctx, task / "b.pcd").text


def test_las_header_and_points(ctx, task):
  n = 30
  h = bytearray(227)
  h[0:4] = b"LASF"
  h[24], h[25] = 1, 2
  struct.pack_into("<H", h, 94, 227)
  struct.pack_into("<I", h, 96, 227)
  h[104] = 0
  struct.pack_into("<H", h, 105, 20)
  struct.pack_into("<I", h, 107, n)
  struct.pack_into("<3d", h, 131, 0.01, 0.01, 0.01)
  struct.pack_into("<3d", h, 155, 1000.0, 2000.0, 50.0)
  struct.pack_into("<6d", h, 179, 1002.9, 1000.0, 2005.8, 2000.0, 50.29, 50.0)
  body = b"".join(struct.pack("<iiiHBBbBH", i * 10, i * 20, i, 100 + i, 0, 2, 0, 0, 0) for i in range(n))
  (task / "scan.las").write_bytes(bytes(h) + body)
  res = read(ctx, task / "scan.las")
  assert res.ok and "LAS point cloud" in res.text and "LAS 1.2" in res.text and "30 points" in res.text
  assert "scale (0.01, 0.01, 0.01), offset (1000.0, 2000.0, 50.0)" in res.text
  assert "bounding box: min (1000, 2000, 50) max (1002.9, 2005.8, 50.29) size (2.9, 5.8, 0.29)" in res.text


def test_stl_and_obj_meshes(ctx, task):
  (task / "a.stl").write_text("solid part\nfacet normal 0 0 1\nouter loop\nvertex 0 0 0\nvertex 10 0 0\n"
                              "vertex 0 20 0\nendloop\nendfacet\nendsolid part\n")
  tri = struct.pack("<12fH", 0, 0, 1, 0, 0, 0, 10, 0, 0, 0, 20, 5, 0)
  (task / "b.stl").write_bytes(b"binary stl".ljust(80, b" ") + struct.pack("<I", 2) + tri * 2)
  (task / "c.obj").write_text("# cube\no Cube\nv 0 0 0\nv 1 0 0\nv 1 2 0\nv 0 2 3\nf 1 2 3\nf 1 3 4\n")
  a = read(ctx, task / "a.stl")
  assert a.ok and "STL mesh (ASCII)" in a.text and "1 triangles" in a.text and "max (10, 20, 0)" in a.text
  b = read(ctx, task / "b.stl")
  assert b.ok and "STL mesh (binary)" in b.text and "2 triangles" in b.text and "size (10, 20, 5)" in b.text
  c = read(ctx, task / "c.obj")
  assert c.ok and "OBJ mesh" in c.text and "4 vertices" in c.text and "2 faces" in c.text and "Cube" in c.text
  assert "bounding box: min (0, 0, 0) max (1, 2, 3)" in c.text


def test_svg_text_and_render(ctx, task):
  (task / "plate.svg").write_text(
      '<svg xmlns="http://www.w3.org/2000/svg" width="200mm" height="100mm" viewBox="0 0 200 100"><title>Plate</title>'
      '<g id="holes"><circle cx="20" cy="20" r="5"/><rect x="0" y="0" width="200" height="100"/></g>'
      '<text x="10" y="90">M8 x 4 HOLES</text></svg>')
  res = read(ctx, task / "plate.svg")
  assert res.ok and "SVG drawing" in res.text and "width=200mm" in res.text and "viewBox=0 0 200 100" in res.text
  assert "[title] Plate" in res.text and "[text at (10, 90)] M8 x 4 HOLES" in res.text and "circle 1" in res.text
  img = run(R.view_image(ctx, {"path": str(task / "plate.svg")}))
  assert img.text and (img.images or not img.ok)  # rendered, or a plain reason when it cannot be


def test_mbox_listing_and_message(ctx, task):
  import mailbox
  box = mailbox.mbox(str(task / "rfis.mbox"))
  for i in range(3):
    m = mailbox.mboxMessage()
    m["From"], m["To"], m["Subject"] = f"a{i}@example.com", "b@example.com", f"RFI {i} pump head"
    m["Date"] = "Mon, 01 Jan 2024 10:00:00 +0000"
    m.set_payload(f"Body of message {i}: head is {30 + i} m\n")
    box.add(m)
  box.flush()
  box.close()
  res = read(ctx, task / "rfis.mbox")
  assert res.ok and "mbox mailbox" in res.text and "3 messages" in res.text
  assert "[message 2] Mon, 01 Jan 2024 10:00:00 +0000 | a1@example.com | RFI 1 pump head" in res.text
  one = read(ctx, task / "rfis.mbox", member="2")
  assert "Subject: RFI 1 pump head" in one.text and "head is 31 m" in one.text
  assert "fewer than 9 messages" in read(ctx, task / "rfis.mbox", member="9").text


def test_large_files_parse_in_a_child_process(ctx, task, monkeypatch):
  make_docx(task / "big.docx")
  monkeypatch.setattr(R, "CHILD_SIZE", 100)
  calls = []
  real = R._in_child

  async def spy(fn_name, job, scratch, timeout, env=None):
    calls.append(fn_name)
    assert env is not None and not any("KEY" in k or "TOKEN" in k for k in env)  # pyrun's child whitelist
    return await real(fn_name, job, scratch, timeout, env)

  monkeypatch.setattr(R, "_in_child", spy)
  res = read(ctx, task / "big.docx")
  assert calls == ["read"] and res.ok and "DOCX" in res.text and Path(res.full_path).is_file()

  async def dead(fn_name, job, scratch, timeout, env=None):
    return None, "the parser process ended with code -9"

  monkeypatch.setattr(R, "_in_child", dead)
  make_pdf(task / "big.pdf")
  killed = read(ctx, task / "big.pdf")
  assert not killed.ok and "could not be parsed as pdf: the parser process ended with code -9" in killed.text


def test_png_metadata_and_view_image(ctx, task):
  from PIL import Image
  make_png(task / "M-101.png")
  res = read(ctx, task / "M-101.png")
  assert res.ok and "2400x1200 px" in res.text and "300 dpi" in res.text and "view_image" in res.text

  shot = run(R.view_image(ctx, {"path": str(task / "M-101.png")}))
  assert shot.ok and len(shot.images) == 1 and shot.images[0]["mime"] == "image/png"
  data = base64.b64decode(shot.images[0]["data_b64"])
  assert data.startswith(b"\x89PNG") and len(data) <= R.IMAGE_MAX_BYTES
  assert Image.open(io.BytesIO(data)).size == (1600, 800)
  assert "image 2400x1200 px" in shot.text and "scale hint" in shot.text

  zoom = run(R.view_image(ctx, {"path": str(task / "M-101.png"), "region": "0,0,0.5,0.5"}))
  assert Image.open(io.BytesIO(base64.b64decode(zoom.images[0]["data_b64"]))).size == (1200, 600)
  assert "region 0,0,0.5,0.5" in zoom.text
  bad = run(R.view_image(ctx, {"path": str(task / "M-101.png"), "region": "left half"}))
  assert not bad.ok and not bad.images and "region must be" in bad.text


def test_view_image_pdf_dxf_and_no_vision(ctx, task):
  from PIL import Image
  make_pdf(task / "calc.pdf")
  make_dxf(task / "S-101.dxf")
  page = run(R.view_image(ctx, {"path": str(task / "calc.pdf"), "page": 2}))
  assert page.ok and page.images and "p.2 of 4" in page.text and "text layer" in page.text
  im = Image.open(io.BytesIO(base64.b64decode(page.images[0]["data_b64"])))
  assert max(im.size) == 1600
  crop = run(R.view_image(ctx, {"path": str(task / "calc.pdf"), "page": 2, "region": "0,0,0.5,0.25"}))
  assert crop.ok and "region 0,0,0.5,0.25" in crop.text
  beyond = run(R.view_image(ctx, {"path": str(task / "calc.pdf"), "page": 99}))
  assert not beyond.ok and "pages 1-4" in beyond.text

  dxf = run(R.view_image(ctx, {"path": str(task / "S-101.dxf")}))
  assert dxf.ok and dxf.images and "layout 'Model'" in dxf.text
  assert base64.b64decode(dxf.images[0]["data_b64"]).startswith(b"\x89PNG")

  wrong = run(R.view_image(ctx, {"path": str(task / "calc.pdf").replace("calc.pdf", "nope.pdf")}))
  assert not wrong.ok and "does not exist" in wrong.text

  ctx.cfg.vision = False
  off = run(R.view_image(ctx, {"path": str(task / "calc.pdf")}))
  assert off.images == [] and "not available" in off.text and "read_any" in off.text
  ctx.cfg.vision = True

  class NoVision:
    supports_vision = False
  ctx.model = NoVision()
  off = run(R.view_image(ctx, {"path": str(task / "calc.pdf")}))
  assert off.images == [] and "does not accept images" in off.text


# ---------------------------------------------------------------------------
# robustness
# ---------------------------------------------------------------------------

GARBAGE = bytes([0, 1, 2, 3, 254, 255, 17, 128]) * 400 + b"SOME_READABLE_STRING" + bytes(range(256)) * 4


@pytest.mark.parametrize("name", [
    "bad.pdf", "bad.xlsx", "bad.xls", "bad.ods", "bad.docx", "bad.pptx", "bad.odt", "bad.dxf", "bad.ifc",
    "bad.zip", "bad.png", "bad.ply", "bad.FCStd", "bad.eml", "bad.msg", "bad.tar", "bad.las", "bad.pcd",
])
def test_corrupt_binary_files_fall_back(ctx, task, name):
  (task / name).write_bytes(GARBAGE)
  res = read(ctx, task / name)
  assert isinstance(res, tooling.ToolResult) and res.text
  assert "could not be parsed as" in res.text  # the one-line reason
  assert "SOME_READABLE_STRING" in res.text  # the strings-level view
  assert not res.ok
  hit = read(ctx, task / name, query="readable_string")
  assert "SOME_READABLE_STRING" in hit.text
  if name in ("bad.pdf", "bad.png", "bad.dxf"):
    shot = run(R.view_image(ctx, {"path": str(task / name)}))
    assert not shot.ok and not shot.images


def test_truncated_real_files_fall_back(ctx, task):
  make_pdf(task / "ok.pdf")
  make_xlsx(task / "ok.xlsx")
  make_dxf(task / "ok.dxf")
  for name in ("ok.pdf", "ok.xlsx", "ok.dxf"):
    data = (task / name).read_bytes()
    (task / ("cut_" + name)).write_bytes(data[: len(data) // 3])
    res = read(ctx, task / ("cut_" + name))
    assert res.text and isinstance(res.ok, bool)
  assert "could not be parsed as sheet" in read(ctx, task / "cut_ok.xlsx").text


def test_missing_empty_directory_and_relative_paths(ctx, task):
  make_docx(task / "Basis of Design RevB.docx")
  res = read(ctx, task / "Basis of Design RevA.docx")
  assert not res.ok and "does not exist" in res.text and "Basis of Design RevB.docx" in res.text
  (task / "output").mkdir()
  (task / "output" / ".keep").write_bytes(b"")
  assert "empty file (0 bytes)" in read(ctx, task / "output" / ".keep").text
  listing = read(ctx, task)
  assert "directory" in listing.text and "output/" in listing.text and "Basis of Design RevB.docx |" in listing.text
  rel = read(ctx, "Basis of Design RevB.docx")  # relative to the workdir
  assert rel.ok and "[Title] Basis of Design" in rel.text
  assert not read(ctx, "").ok


def test_cancel_propagates_and_missing_io_is_an_error(ctx, task):
  make_docx(task / "a.docx")

  async def boom(path):
    raise taskbridge.Cancelled()

  original = ctx.io.stat
  ctx.io.stat = boom
  with pytest.raises(taskbridge.Cancelled):
    read(ctx, task / "a.docx")
  with pytest.raises(taskbridge.Cancelled):
    run(R.view_image(ctx, {"path": str(task / "a.docx")}))
  ctx.io.stat = original
  io_obj, ctx.io = ctx.io, None
  res = read(ctx, task / "a.docx")
  assert not res.ok and res.text.startswith("error:")
  assert run(R.extract_text(ctx, str(task / "a.docx"))) == ""
  assert not run(R.find_in_docs(ctx, {"query": "x"})).ok
  ctx.io = io_obj


def test_reader_exception_never_escapes(ctx, task, monkeypatch):
  make_docx(task / "a.docx")

  def explode(req):
    raise RuntimeError("parser blew up")

  monkeypatch.setitem(R._READERS, "docx", explode)
  res = read(ctx, task / "a.docx")
  assert not res.ok and "could not be parsed as docx: RuntimeError: parser blew up" in res.text


def test_stalled_parser_times_out_to_strings_view(ctx, task, monkeypatch):
  make_docx(task / "a.docx")

  def stall(req):
    time.sleep(3.0)
    return R._Out(head="never", lines=[])

  monkeypatch.setitem(R._READERS, "docx", stall)
  monkeypatch.setattr(R, "JOB_GRACE_SEC", 0.5)
  monkeypatch.setattr(R, "_budget", lambda ctx: 0.5)
  t0 = time.monotonic()
  res = read(ctx, task / "a.docx")
  assert time.monotonic() - t0 < 2.9
  assert not res.ok and "did not finish within" in res.text


# ---------------------------------------------------------------------------
# cache
# ---------------------------------------------------------------------------

def _events(ctx, kind):
  path = Path(ctx.state.dir) / "events.jsonl"
  rows = [json.loads(l) for l in path.read_text().splitlines() if l.strip()]
  return [r for r in rows if r.get("kind") == kind]


def test_extract_cache_reused_and_invalidated(ctx, task, monkeypatch):
  make_docx(task / "bod.docx")
  calls = {"n": 0}
  real = R._READERS["docx"]

  def counting(req):
    calls["n"] += 1
    return real(req)

  monkeypatch.setitem(R._READERS, "docx", counting)
  first = read(ctx, task / "bod.docx")
  assert calls["n"] == 1 and _events(ctx, "read")[-1]["cached"] is False
  reads_before = sum(1 for kind, _ in ctx.session.calls if kind == "read_file")
  second = read(ctx, task / "bod.docx")
  third = read(ctx, task / "bod.docx", query="connected load")
  text = run(R.extract_text(ctx, str(task / "bod.docx")))
  assert calls["n"] == 1  # parsed once; views, queries and extract_text come from the cached extract
  assert second.text == first.text and "125 kW" in third.text and "[H1] 1 Scope" in text
  assert _events(ctx, "read")[-1]["cached"] is True
  assert sum(1 for kind, _ in ctx.session.calls if kind == "read_file") == reads_before  # mirror reused too
  meta = json.loads(Path(first.full_path + ".meta.json").read_text())
  assert meta["complete"] and meta["kind"] == "docx"

  # the file changes in the task container: the extract is rebuilt
  time.sleep(1.1)
  import docx
  d = docx.Document(str(task / "bod.docx"))
  d.add_paragraph("Addendum: load revised to 140 kW.")
  d.save(str(task / "bod.docx"))
  again = read(ctx, task / "bod.docx")
  assert calls["n"] == 2 and "load revised to 140 kW" in again.text


# ---------------------------------------------------------------------------
# find_in_docs
# ---------------------------------------------------------------------------

def _workspace(task):
  (task / "specs").mkdir()
  (task / "drawings").mkdir()
  (task / "superseded").mkdir()
  make_pdf(task / "specs" / "calc.pdf")
  make_xlsx(task / "specs" / "loads.xlsx")
  make_docx(task / "specs" / "bod.docx")
  make_dxf(task / "drawings" / "S-101.dxf")
  (task / "superseded" / "notes.txt").write_text("Old basis: supply 415 V\nSuperseded by Rev B (480 V).\n")
  (task / "specs" / "pumps.csv").write_text(CSV_TEXT)
  make_png(task / "drawings" / "photo.png", (300, 200))


def test_find_in_docs_groups_locations_glob_regex(ctx, task):
  _workspace(task)
  res = run(R.find_in_docs(ctx, {"query": "480 V"}))
  text = res.text
  assert res.ok and "find_in_docs '480 V':" in text
  lines = text.splitlines()
  files = [l for l in lines if l.startswith("/")]
  assert files[0].startswith(str(task / "specs" / "pumps.csv")) is False  # '480 V' with a space is not in the csv
  assert files[0].startswith(str(task / "specs" / "calc.pdf"))  # most hits first
  assert "  p.1 | Feeder voltage 480 V on page 1" in text
  assert "  Basis!B2 | B2: Supply voltage 480 V" in text
  assert any(l.strip().startswith("L") and "480 V, three-phase" in l for l in lines)
  assert "  L2 | Superseded by Rev B (480 V)." in text
  assert "non-document files" in text  # the png was not searched

  only = run(R.find_in_docs(ctx, {"query": "480 V", "glob": "*.xlsx"}))
  assert "loads.xlsx" in only.text and "calc.pdf" not in only.text
  folder = run(R.find_in_docs(ctx, {"query": "480", "glob": "superseded"}))
  assert "notes.txt" in folder.text and "calc.pdf" not in folder.text
  absolute = run(R.find_in_docs(ctx, {"query": "FRAMING", "glob": str(task / "drawings" / "*.dxf")}))
  assert "S-101.dxf | 2 hits" in absolute.text and "TITLE=FRAMING PLAN" in absolute.text

  rx = run(R.find_in_docs(ctx, {"query": r"4[18][05]\s*V", "regex": True}))
  assert "415 V" in rx.text and "480 V" in rx.text
  bad = run(R.find_in_docs(ctx, {"query": "(", "regex": True}))
  assert not bad.ok and "invalid regular expression" in bad.text
  words = run(R.find_in_docs(ctx, {"query": "load connected"}))
  assert "lines containing every word" in words.text and "Total connected load 125 kW." in words.text
  none = run(R.find_in_docs(ctx, {"query": "zzzz-not-there"}))
  assert "no hits" in none.text
  capped = run(R.find_in_docs(ctx, {"query": "P-", "max_hits": 5}))
  assert "... +" in capped.text and "more: read_any(" in capped.text


def test_find_in_docs_repeat_uses_cache(ctx, task, monkeypatch):
  _workspace(task)
  parsed = []
  real = R._run_job

  def spy(job):
    parsed.append(job["name"])
    return real(job)

  monkeypatch.setattr(R, "_run_job", spy)
  first = run(R.find_in_docs(ctx, {"query": "480 V"}))
  n_parsed = len(parsed)
  assert n_parsed >= 5
  reads = sum(1 for kind, _ in ctx.session.calls if kind == "read_file")
  calls = len(ctx.session.calls)
  t0 = time.monotonic()
  second = run(R.find_in_docs(ctx, {"query": "480 V"}))
  third = run(R.find_in_docs(ctx, {"query": "framing plan"}))
  assert time.monotonic() - t0 < 5
  assert second.text == first.text and "S-101.dxf" in third.text
  assert len(parsed) == n_parsed  # nothing was parsed again
  assert sum(1 for kind, _ in ctx.session.calls if kind == "read_file") == reads  # nothing fetched again
  assert len(ctx.session.calls) - calls <= 4  # one listing per search, no per-file round trips
  assert _events(ctx, "find_in_docs")[-1]["cached"] >= 5


def test_find_in_docs_size_cap_and_inventory(ctx, task, monkeypatch):
  _workspace(task)
  monkeypatch.setattr(R, "FIND_FILE_CAP", 3000)
  res = run(R.find_in_docs(ctx, {"query": "480"}))
  assert "skipped as too large" in res.text and "notes.txt" in res.text
  monkeypatch.setattr(R, "FIND_FILE_CAP", 60 << 20)
  notes = task / "superseded" / "notes.txt"
  st = os.stat(notes)
  row = {"path": str(notes), "size": st.st_size, "mtime": int(st.st_mtime), "family": "text", "roles": []}
  ctx.state.meta["inventory"] = {"files": [row]}
  inv = run(R.find_in_docs(ctx, {"query": "480"}))
  assert "in 1 of 1 documents searched" in inv.text and "calc.pdf" not in inv.text

  # the full row list on disk wins over the capped list kept in state
  pdf = task / "specs" / "calc.pdf"
  rows = [row, {"path": str(pdf), "size": pdf.stat().st_size, "mtime": int(pdf.stat().st_mtime)}]
  full = Path(ctx.state.dir) / "inventory_files.json"
  full.write_text(json.dumps(rows))
  ctx.state.meta["inventory"] = {"files": [row], "files_path": str(full)}
  both = run(R.find_in_docs(ctx, {"query": "480"}))
  assert "in 2 of 2 documents searched" in both.text and "calc.pdf" in both.text

  # folders marked as infrastructure are never swept
  ctx.state.meta["infra_dirs"] = [str(task / "specs")]
  safe = run(R.find_in_docs(ctx, {"query": "480"}))
  assert "calc.pdf" not in safe.text and "infrastructure folders were not searched" in safe.text
  ctx.state.meta.pop("inventory")
  swept = run(R.find_in_docs(ctx, {"query": "480"}))  # same rule when the tree is listed directly
  assert "calc.pdf" not in swept.text and "loads.xlsx" not in swept.text and "notes.txt" in swept.text


def test_find_in_docs_skips_loose_app_files_but_searches_the_overlay(ctx, task):
  """infra_dirs holds only an app's subfolders; app-root files (tools/uv.lock) must not be swept,
  while documents under the app's files/ overlay are project documents."""
  app = task / "tools"
  (app / "files" / "inbox").mkdir(parents=True)
  (app / "uv.lock").write_text("pin = 'needle-7731'\n")
  (app / "README.md").write_text("needle-7731 app readme\n")
  (app / "files" / "inbox" / "memo.txt").write_text("client memo needle-7731\n")
  ctx.state.meta["inventory"] = {"app_dirs": [str(app)]}
  res = run(R.find_in_docs(ctx, {"query": "needle-7731", "glob": str(app) + "/**"}))
  assert "memo.txt" in res.text, res.text
  assert "uv.lock" not in res.text and "README.md" not in res.text, res.text
  assert "infrastructure folders were not searched" in res.text


def test_extract_text_api(ctx, task):
  make_xlsx(task / "loads.xlsx")
  text = run(R.extract_text(ctx, str(task / "loads.xlsx")))
  assert "[sheet: Loads]" in text and "C44: =SUM(C3:C42) -> 1350" in text and "[sheet: Hidden data]" in text
  assert run(R.extract_text(ctx, str(task / "missing.xlsx"))) == ""


# ---------------------------------------------------------------------------
# review fixes (one regression test each)
# ---------------------------------------------------------------------------

def _body(res):
  return "\n".join(l for l in res.text.split("\n") if not l.startswith(("full text", "local copy")))


def test_concurrent_pdf_calls_never_interleave_the_extract(ctx, task, monkeypatch):
  import re
  import pymupdf
  p = task / "slow.pdf"
  doc = pymupdf.open()
  for i in range(60):
    doc.new_page().insert_text((50, 60), f"PAGE{i + 1:04d} UNIQ{i + 1:04d}", fontsize=9)
  doc.save(str(p))
  doc.close()
  real = R._pdf_page_lines

  def slow(*a, **k):
    time.sleep(0.02)
    return real(*a, **k)

  monkeypatch.setattr(R, "_pdf_page_lines", slow)
  monkeypatch.setattr(R, "PDF_EXTRACT_BUDGET_SEC", 0.5)

  async def later(delay, **opts):
    await asyncio.sleep(delay)
    return await R.extract(ctx, str(p), **opts)

  async def both():  # a partial extract, then a page view starts while a query is still extending it
    await later(0, pages="1")
    await asyncio.gather(later(0, query="UNIQ0059"), later(0.3, pages="1"), later(0.6, pages="2"))

  run(both())
  for _ in range(10):
    if read(ctx, p, query="UNIQ0060").text.count("PAGE0060"):
      break
  ep = R._extract_path_for(ctx, str(p))
  marks = [int(x) for x in re.findall(r"^\[p\.(\d+)\]", Path(ep).read_text(encoding="utf-8"), re.M)]
  assert marks == list(range(1, 61))
  assert not [n for n in os.listdir(os.path.dirname(ep)) if n.endswith(".tmp")]


def test_xml_entities_and_inline_elements_keep_their_text(ctx, task):
  (task / "a.sec").write_text('<SEC><TXT>Plate <MET>50 mm</MET><ENG>2 inch</ENG> min, 5 &amp; 6 at 200&deg;F.</TXT></SEC>')
  (task / "b.xml").write_text('<?xml version="1.0"?><!DOCTYPE r [<!ENTITY co "ACME Corp">'
                              '<!ENTITY x SYSTEM "file:///etc/hostname">]><r><t>by &co; Ltd &x; end</t></r>')
  a = _body(read(ctx, task / "a.sec"))
  assert "TXT: Plate 50 mm 2 inch min, 5 & 6 at 200&deg;F." in a
  b = _body(read(ctx, task / "b.xml"))
  assert "t: by ACME Corp Ltd &x; end" in b


def test_small_numbers_keep_significant_digits():
  assert R._num(0.00012345) == "0.00012345" and R._num(0.00635, 3) == "0.00635"
  assert R._pt((0.0127, 0.00635, 0)) == "(0.0127, 0.00635)"
  assert R._num(1234567.123456) == "1234567.1235" and R._ifc_val(0.000235) == "0.000235"
  assert R._cell_text(float("inf")) == "inf" and R._cell_text(1234567890.12345) == "1234567890.12345"


def test_docx_content_controls_math_and_symbols(ctx, task):
  import re
  import docx
  d = docx.Document()
  t = d.add_table(rows=2, cols=2)
  t.rows[0].cells[0].text, t.rows[0].cells[1].text = "H0", "H1"
  t.rows[1].cells[0].text, t.rows[1].cells[1].text = "V0", "V1"
  p = task / "s.docx"
  d.save(str(p))
  with zipfile.ZipFile(p) as z:
    files = {n: z.read(n) for n in z.namelist()}
  x = files["word/document.xml"].decode()
  m = re.search(r"<w:tc>(?:(?!<w:tc>).)*?V1.*?</w:tc>", x, re.S)
  x = x.replace(m.group(0), "<w:sdt><w:sdtContent>" + m.group(0).replace("V1", "SDTCELL 99") + "</w:sdtContent></w:sdt>")
  x = x.replace("<w:sectPr", '<w:customXml w:element="c"><w:p><w:r><w:t>CUSTOM 5</w:t></w:r></w:p></w:customXml>'
                '<w:p><w:r><w:t xml:space="preserve">Eq: </w:t></w:r><m:oMath xmlns:m="http://schemas.openxmlformats.org/'
                'officeDocument/2006/math"><m:r><m:t>M/S=250</m:t></m:r></m:oMath></w:p>'
                '<w:p><w:r><w:t>Temp 20</w:t></w:r><w:r><w:sym w:font="Symbol" w:char="F0B0"/></w:r>'
                '<w:r><w:t>C</w:t></w:r></w:p><w:sectPr', 1)
  files["word/document.xml"] = x.encode()
  with zipfile.ZipFile(p, "w") as z:
    for n, b in files.items():
      z.writestr(n, b)
  text = _body(read(ctx, p))
  assert "| V0 | SDTCELL 99 |" in text and "CUSTOM 5" in text and "Eq: M/S=250" in text and "Temp 20°C" in text


def test_sheet_rows_past_the_cell_cap_are_read_or_declared(ctx, task, monkeypatch):
  import openpyxl
  monkeypatch.setattr(R, "SHEET_CELL_CAP", 1000)
  wb = openpyxl.Workbook()
  ws = wb.active
  for r in range(1, 301):
    ws.append([r + 0.5] + [r] * 9)
  ws.cell(300, 1, "LASTROW MARK")
  p = task / "cap.xlsx"
  wb.save(str(p))
  parsed = []
  real = R._xlsx_sheets
  monkeypatch.setattr(R, "_xlsx_sheets", lambda req: parsed.append(1) or real(req))
  rng = read(ctx, p, cells="A299:C300")
  assert "A300: LASTROW MARK" in rng.text and "read directly" in rng.text
  q = read(ctx, p, query="LASTROW")
  assert "NOT read" in q.text and "python_run" in q.text
  read(ctx, p, sheet="Sheet", start=50)
  assert len(parsed) == 1  # later views reuse the parsed workbook


def test_big_workbooks_parse_in_a_child(ctx, task, monkeypatch):
  make_xlsx(task / "loads.xlsx")
  monkeypatch.setattr(R, "SHEET_CHILD_SIZE", 100)
  calls = []
  real = R._in_child

  async def spy(fn_name, job, scratch, timeout, env=None):
    calls.append(job["kind"])
    return await real(fn_name, job, scratch, timeout, env)

  monkeypatch.setattr(R, "_in_child", spy)
  res = read(ctx, task / "loads.xlsx")
  assert calls == ["sheet"] and res.ok and "[sheet: Loads]" in res.text


def test_long_lines_say_they_were_cut_and_big_json_parses(ctx, task, monkeypatch):
  (task / "long.txt").write_text("head\n" + "x" * 5000 + "TAILMARK\nend\n")
  short = read(ctx, task / "long.txt")
  assert "TAILMARK" not in short.text and "long line(s) cut" in short.text
  assert "TAILMARK" in read(ctx, task / "long.txt", max_chars=80000).text
  monkeypatch.setattr(R, "TEXT_READ_CAP", 2000)
  (task / "big.json").write_text(json.dumps({"rows": [{"i": i, "v": i * 0.5} for i in range(400)]}))
  res = read(ctx, task / "big.json")
  assert "JSON (utf-8)" in res.text and "not valid" not in res.text
  monkeypatch.setattr(R, "DATA_PARSE_CAP", 3000)
  (task / "big2.json").write_text(json.dumps({"rows": [{"i": i} for i in range(400)]}))
  res = read(ctx, task / "big2.json")
  assert "too large to parse as JSON" in res.text and "not valid" not in res.text


def test_find_in_docs_restats_inventory_and_sees_new_files(ctx, task):
  (task / "a.txt").write_text("pressure ALPHA 10 bar\n")
  st = os.stat(task / "a.txt")
  ctx.state.meta["inventory"] = {"files": [{"path": str(task / "a.txt"), "size": st.st_size,
                                            "mtime": int(st.st_mtime) - 5}]}
  assert "ALPHA" in run(R.find_in_docs(ctx, {"query": "pressure"})).text
  (task / "a.txt").write_text("pressure BETA_ 10 bar\n")  # same size, new content
  os.utime(task / "a.txt", (st.st_atime + 3, st.st_mtime + 3))
  (task / "new.md").write_text("pressure GAMMA 5 bar\n")
  os.utime(task / "new.md", (st.st_atime + 3, st.st_mtime + 3))
  res = run(R.find_in_docs(ctx, {"query": "pressure"}))
  assert "BETA_" in res.text and "ALPHA" not in res.text and "GAMMA" in res.text


def test_ifc_over_the_pset_cap_says_property_values_are_not_searchable(ctx, task, monkeypatch):
  p = task / "m.ifc"
  make_ifc(p, ducts=3)
  monkeypatch.setattr(R, "IFC_PSET_PRODUCTS", 1)
  job = {"local": str(p), "name": str(p), "kind": "ifc", "size": p.stat().st_size, "budget": 30.0,
         "geom": False, "extract_path": R._extract_path_for(ctx, str(p))}
  res = R._run_job(job)
  assert "property sets are NOT in the text extract" in res["text"]
  res = R._run_job({**job, "query": "SA-2"})
  assert "property sets are NOT in the text extract" in res["text"]


def test_dxf_dimension_shows_dimlfac_scaled_value(ctx, task):
  import ezdxf
  doc = ezdxf.new("R2010", setup=True)
  doc.dimstyles.new("MM", dxfattribs={"dimlfac": 1000.0})
  doc.modelspace().add_linear_dim(base=(0, 2), p1=(0, 0), p2=(3, 0), dimstyle="MM").render()
  doc.saveas(str(task / "d.dxf"))
  assert 'measurement=3 displayed="3000" (DIMLFAC=1000)' in read(ctx, task / "d.dxf").text


def test_semicolon_csv_with_decimal_commas(ctx, task):
  rows = ["Punkt;Laenge;Kraft"] + [f"P{i};{i},5;{1000 + i},25" for i in range(1, 40)]
  (task / "eu.csv").write_bytes("\r\n".join(rows).encode("cp1252"))
  text = read(ctx, task / "eu.csv").text
  assert "semicolon-delimited" in text and "decimal comma" in text and "B Laenge: float64, min 1.5" in text


def test_same_named_attachments_and_member_cleanup(ctx, task):
  from email.message import EmailMessage
  m = EmailMessage()
  m["From"], m["Subject"] = "a@x.org", "two files"
  m.set_content("body")
  m.add_attachment(b"a,b\n1,2\n", maintype="text", subtype="csv", filename="data.csv")
  m.add_attachment(b"a,b\n3,4\n", maintype="text", subtype="csv", filename="data.csv")
  (task / "m.eml").write_bytes(m.as_bytes())
  first = read(ctx, task / "m.eml", member="data.csv")
  second = read(ctx, task / "m.eml", member="data (2).csv")
  assert "min 1, max 1" in first.text and "min 3, max 3" in second.text
  assert "min 3, max 3" in read(ctx, task / "m.eml", member="2").text
  members = Path(ctx.state.work) / "_members"
  assert not members.exists() or not any(members.iterdir())


def test_find_in_docs_reports_a_timed_out_parse_as_not_searched(ctx, task, monkeypatch):
  make_docx(task / "spec.docx")
  (task / "n.txt").write_text("nothing here\n")
  real = R._in_thread

  async def fake(fn, arg, timeout):
    if fn is R._run_job and isinstance(arg, dict) and arg.get("kind") == "docx":
      return None  # the parse did not finish
    return await real(fn, arg, timeout)

  monkeypatch.setattr(R, "_in_thread", fake)
  res = run(R.find_in_docs(ctx, {"query": "zzz-nothing"}))
  assert "not searched" in res.text and "parse timed out" in res.text and "spec.docx" in res.text
  assert "of 1 documents searched" in res.text


def test_infrastructure_refusal_is_a_clean_error(ctx, task):
  (task / "grading").mkdir()
  (task / "grading" / "check.py").write_text("print(1)\n")
  ctx.state.meta["infra_guard_dirs"] = [str(task / "grading")]
  res = read(ctx, task / "grading" / "check.py")
  assert not res.ok and res.text.startswith("error:") and "infrastructure" in res.text and "cannot fetch" not in res.text
