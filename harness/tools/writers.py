# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""The writing layer: build deliverables with real libraries, publish, read back.

A deliverable at the wrong path, unparseable, or structurally unlike the
template the project provides scores zero, so every write goes through one
pipeline:

  path discipline -> build bytes in the serve container -> format check ->
  backup of a starting file -> `ctx.io.write_bytes` -> read the bytes back from
  the task container -> structural digest -> `state.deliverable_status`.

Tools (see `specs`): `write_deliverable`, `make_zip` (access WRITE) and
`check_deliverable` (access READ). Programmatic API: `verify_file`,
`structural_digest`, `compare_layout`, `fmt_of`.

Heavy libraries (openpyxl, python-docx, reportlab, pymupdf, python-pptx, ezdxf,
ifcopenshell, lxml, yaml) are imported inside the functions that need them.
"""

from __future__ import annotations

import asyncio
import csv
import datetime
import hashlib
import io
import json
import math
import posixpath
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import warnings
import zipfile
from pathlib import Path
from typing import Any

from harness.state import digest as _state_digest
from harness.tooling import READ, WRITE, ToolResult, ToolSpec, params

MIB = 1024 * 1024
MAX_DELIVERABLE = 95 * MIB  # one deliverable file (docs/artifacts.md)
FULL_READBACK = 48 * MIB  # larger files are verified by size + sha256 only
MAX_BACKUP = 64 * MIB
BACKUP_BUDGET = 200 * MIB
ZIP_EPOCH = (1980, 1, 1, 0, 0, 0)
MAX_PARSE = 80 * MIB  # larger files are sniffed, not parsed
MAX_XLSX_TEMPLATE = 15 * MIB  # openpyxl needs about 100x the file size in memory
FIND_DEPTH = 40  # folder listings for zips and layouts; a cut listing is an error, never silent

_OS_JUNK_NAMES = {".ds_store", "thumbs.db", "desktop.ini"}
_OUTPUT_LIKE = {
    "output", "outputs", "out", "submission", "submissions", "deliverable",
    "deliverables", "result", "results",
}
_BINARY_FORMATS = {
    "xlsx", "xlsm", "xltx", "xls", "docx", "doc", "pdf", "pptx", "ppt", "zip",
    "png", "jpg", "jpeg", "gif", "bmp", "tif", "tiff", "webp", "ods", "odt",
    "odp", "fcstd", "7z", "gz", "tar", "dwg", "rvt",
}
_NUMERIC_TEXT = re.compile(r"^[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?%?$")
_BOLD_RE = re.compile(r"(?<![\w)\]*])\*\*(?=\S)(.+?)(?<=\S)\*\*(?![\w(\[*])")
_CELL_RE = re.compile(r"^\$?([A-Za-z]{1,3})\$?([1-9][0-9]{0,6})$")
_COL_RE = re.compile(r"^[A-Za-z]{1,3}$")
_RANGE_RE = re.compile(r"^\$?[A-Za-z]{1,3}\$?[1-9][0-9]{0,6}:\$?[A-Za-z]{1,3}\$?[1-9][0-9]{0,6}$")
_SHEET_BAD = re.compile(r"[\[\]:*?/\\]")
_XL_ILLEGAL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_TEMPLATE_TOKEN = re.compile(r"(?i)[\s_.-]*template(?:[\s_-]*v?\d+)?[\s_.-]*")


# a literal backslash-n that stands for a line break, not the start of a TeX command (\\nabla, \\nu, \\neq ...)
_ESCAPED_NL = re.compile(
    r"(?:\\r)?\\n(?!(?:abla|u|eq|e|eg|i|ot|otin|ewline|olimits|onumber|ormalsize|geq|leq|mid|parallel|sim|cong|exists"
    r"|earrow|warrow|atural|ewcommand|oindent|ewpage|leftarrow|rightarrow|subseteq|supseteq|less|gtr|prec|succ"
    r"|vdash|Vdash|otag|obreak|opagebreak|ormalfont|ewenvironment|umberline|ull)(?![A-Za-z]))")
_ITALIC_RE = re.compile(r"(?<![\w*\\])\*(?=[^\s*])([^*\n]+?)(?<=[^\s*])\*(?![\w*])")


class SpecError(ValueError):
  """A problem in the model's arguments; the message goes back to the model."""


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------


def fmt_of(path: str) -> str:
  """Lower-case extension of `path` without the dot ("" when there is none)."""
  name = posixpath.basename(str(path or ""))
  if "." not in name.lstrip("."):
    return ""
  return name.rsplit(".", 1)[1].lower()


def _sha(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()


def _clip(text: Any, limit: int) -> str:
  text = str(text)
  return text if len(text) <= limit else text[: max(1, limit - 1)] + "…"


def _is_cancel(exc: BaseException) -> bool:
  """True for `taskbridge.Cancelled` (an Exception subclass that must propagate)."""
  tb = sys.modules.get("taskbridge")
  cancelled = getattr(tb, "Cancelled", None) if tb else None
  if cancelled is not None and isinstance(exc, cancelled):
    return True
  return type(exc).__name__ == "Cancelled"


def _err(text: str) -> ToolResult:
  return ToolResult(text=text if text.startswith("error:") else f"error: {text}", ok=False)


def _elapsed(ctx) -> float:
  try:
    return round(time.monotonic() - ctx.state.t0, 1)
  except Exception:  # pylint: disable=broad-exception-caught
    return 0.0


def _cache(ctx) -> dict:
  """Per-run private store on the state object: path locks, pristine originals, sizes we wrote."""
  store = ctx.state.__dict__.get("_writers")
  if store is None:
    store = {"locks": {}, "originals": {}, "written": {}, "sha": {}}
    ctx.state.__dict__["_writers"] = store
  return store


def _sniff(data: bytes) -> str:
  """What the leading bytes look like, for error messages."""
  head = data[:4096]
  if not head:
    return "empty"
  if head.startswith(b"PK\x03\x04") or head.startswith(b"PK\x05\x06"):
    return "a zip container (xlsx/docx/pptx/zip)"
  if head.startswith(b"%PDF"):
    return "a PDF"
  if head.startswith(b"\xd0\xcf\x11\xe0"):
    return "a legacy Office (OLE) file"
  if head.startswith(b"\x89PNG"):
    return "a PNG image"
  if head.startswith(b"\xff\xd8\xff"):
    return "a JPEG image"
  if head.startswith(b"ISO-10303-21"):
    return "an IFC/STEP text file"
  try:
    text = head.decode("utf-8")
  except UnicodeDecodeError:
    return "binary data"
  s = text.lstrip("﻿ \t\r\n")
  low = s[:200].lower()
  if low.startswith(("<!doctype html", "<html")):
    return "HTML text"
  if s.startswith("<"):
    return "XML text"
  if s.startswith(("{", "[")):
    return "JSON text"
  return "plain text"


def _decode(data: bytes, lenient: bool = False) -> tuple[str, list]:
  """UTF-8 text of `data` plus problems; raises ValueError when it is not UTF-8.

  `lenient` (plain text and CSV): a single-byte encoding is a problem to report,
  not a file that cannot be read.
  """
  problems = []
  if data.startswith((b"\xff\xfe", b"\xfe\xff")):
    raise ValueError("file is UTF-16 (byte-order mark found); deliverable text must be UTF-8")
  try:
    text = data.decode("utf-8")
  except UnicodeDecodeError as exc:
    if not lenient or b"\x00" in data[:4096]:
      raise ValueError(f"not valid UTF-8 text (byte offset {exc.start})") from None
    text = data.decode("cp1252", "replace")
    problems.append(f"not UTF-8 text (first bad byte at offset {exc.start}; read as Windows-1252): "
                    "a UTF-8 reader fails on it")
  if text.startswith("﻿"):
    text = text[1:]
    problems.append("starts with a UTF-8 byte-order mark")
  if "\x00" in text:
    problems.append("contains NUL characters")
  return text, problems


def _cell_text(value: Any) -> str:
  """Display text of a table cell in a document."""
  if value is None:
    return ""
  if isinstance(value, bool):
    return "Yes" if value else "No"
  if isinstance(value, float):
    if value != value or value in (math.inf, -math.inf):
      return ""
    return format(value, ".10g")
  if isinstance(value, (dict, list)):
    return json.dumps(value, ensure_ascii=False)
  return str(value)


def _norm(text: Any) -> str:
  return " ".join(str(text if text is not None else "").split()).casefold()


# --------------------------------------------------------------------------
# structural digests (pure functions over bytes)
# --------------------------------------------------------------------------


def _xlsx_formula_cache(data: bytes) -> tuple[int, int]:
  """(formula cells, formula cells without a cached value) from the sheet XML."""
  total = missing = 0
  with zipfile.ZipFile(io.BytesIO(data)) as zf:
    budget = 120 * MIB
    for info in zf.infolist():
      if not re.match(r"xl/worksheets/[^/]+\.xml$", info.filename):
        continue
      budget -= info.file_size
      if budget < 0:
        break
      xml = zf.read(info)
      for m in re.finditer(rb"<c\b[^>]*>\s*<f\b(?:[^>]*/>|[^>]*>.*?</f>)\s*(<v>[^<]+</v>|<is>)?", xml, re.S):
        total += 1
        if not m.group(1):
          missing += 1
  return total, missing


def _sheet_stats(ws, read_only: bool) -> dict:
  st = {"num": 0, "formula": 0, "text": 0, "date": 0, "bool": 0, "error": 0,
        "max_row": 0, "max_col": 0, "numeric_text": [], "errors": [], "first_row": None, "header": []}
  top_rows: dict = {}  # row -> {col: value} for the first rows, to show the header

  def visit(row, col, cell):
    value = cell.value
    if value is None or (isinstance(value, str) and value == ""):
      return
    st["max_row"] = max(st["max_row"], row)
    st["max_col"] = max(st["max_col"], col)
    if row <= 40 and col <= 60:
      top_rows.setdefault(row, {})[col] = value
    dtype = getattr(cell, "data_type", "")
    if dtype == "f" or (isinstance(value, str) and value.startswith("=") and dtype != "s") or (
        not isinstance(value, (str, int, float, bool, datetime.date, datetime.time, datetime.timedelta))):
      st["formula"] += 1
    elif dtype == "e":
      st["error"] += 1
      if len(st["errors"]) < 3:
        st["errors"].append(f"{cell.coordinate} {value}")
    elif isinstance(value, bool):
      st["bool"] += 1
    elif isinstance(value, (int, float)):
      st["num"] += 1
    elif isinstance(value, str):
      st["text"] += 1
      s = value.strip()
      if _NUMERIC_TEXT.match(s) and not (len(s) > 1 and s[0] == "0" and s[1].isdigit()):
        st["numeric_text"].append((cell.coordinate, s))
      elif s.startswith("#") and s in ("#REF!", "#DIV/0!", "#VALUE!", "#NAME?", "#N/A", "#NUM!", "#NULL!"):
        st["error"] += 1
        if len(st["errors"]) < 3:
          st["errors"].append(f"{cell.coordinate} {s}")
    else:
      st["date"] += 1

  cells = None if read_only else getattr(ws, "_cells", None)
  if isinstance(cells, dict):
    for (row, col), cell in cells.items():
      visit(row, col, cell)
  else:
    seen = 0
    for row in ws.iter_rows():
      for cell in row:
        seen += 1
        r, c = getattr(cell, "row", None), getattr(cell, "column", None)
        if r is not None and c is not None:
          visit(r, c, cell)
      if seen > 3_000_000:
        break
  if top_rows:
    first = min(top_rows)
    pick = next((r for r in sorted(top_rows) if len(top_rows[r]) >= 2), first)
    st["first_row"] = pick
    st["header"] = [top_rows[pick][c] for c in sorted(top_rows[pick])][:8]
  return st


def _d_xlsx(fmt: str, data: bytes):
  if not data.startswith(b"PK"):
    return False, f"{fmt}: not a workbook", [
        f"not a real .{fmt} file: an .{fmt} is a zip container but these bytes look like {_sniff(data)}"]
  import openpyxl  # pylint: disable=import-outside-toplevel
  big = len(data) > 8 * MIB
  with warnings.catch_warnings():
    warnings.simplefilter("ignore")
    wb = openpyxl.load_workbook(io.BytesIO(data), read_only=big, data_only=False)
  problems, parts = [], []
  try:
    sheets = wb.worksheets
    if not sheets:
      return False, f"{fmt}: no worksheets", ["workbook has no worksheets"]
    for ws in sheets:
      st = _sheet_stats(ws, big)
      name = ws.title
      area = st["max_row"] * st["max_col"]
      filled = st["num"] + st["formula"] + st["text"] + st["date"] + st["bool"]
      if not filled:
        parts.append(f"'{name}' empty")
        problems.append(f"sheet '{name}' is empty")
        continue
      counts = f"{st['num']} numeric, {st['formula']} formula, {st['text']} text"
      if st["date"]:
        counts += f", {st['date']} date"
      if st["bool"]:
        counts += f", {st['bool']} bool"
      counts += f", {max(0, area - filled)} empty"
      head = " | ".join(_clip(_cell_text(v), 24) for v in st["header"])
      merged = getattr(getattr(ws, "merged_cells", None), "ranges", None)
      if merged:
        counts += f", {len(merged)} merged range(s)"
      parts.append(f"'{name}' {st['max_row']}r x {st['max_col']}c ({counts}) row {st['first_row']}: {_clip(head, 110)}")
      if name != name.strip():
        problems.append(f"sheet name '{name}' has leading or trailing spaces")
      if st["numeric_text"]:
        ex = ", ".join(f"{a} '{v}'" for a, v in st["numeric_text"][:3])
        problems.append(
            f"sheet '{name}': {len(st['numeric_text'])} cell(s) hold a number as text ({ex}); "
            "quantities must be numeric cells")
      if st["error"]:
        problems.append(f"sheet '{name}': {st['error']} error value(s) ({', '.join(st['errors'])})")
    n_sheets = len(sheets)
  finally:
    try:
      wb.close()
    except Exception:  # pylint: disable=broad-exception-caught
      pass
  try:
    total, missing = _xlsx_formula_cache(data)
    if missing:
      problems.append(
          f"{missing} of {total} formula cell(s) have no cached value: a reader that takes values "
          "(pandas, openpyxl data_only) sees them empty; supply them with \"cached\" or write the numbers")
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  shown = parts[:12] + ([f"+{len(parts) - 12} more sheets"] if len(parts) > 12 else [])
  return True, f"{fmt}: {n_sheets} sheet(s): " + "; ".join(shown), problems


def _d_xls(fmt: str, data: bytes):
  import xlrd  # pylint: disable=import-outside-toplevel
  book = xlrd.open_workbook(file_contents=data)
  parts = [f"'{s.name}' {s.nrows}r x {s.ncols}c" for s in book.sheets()]
  return True, f"xls: {len(parts)} sheet(s): " + "; ".join(parts[:12]), []


def _d_docx(fmt: str, data: bytes):
  if not data.startswith(b"PK"):
    return False, "docx: not a document", [
        f"not a real .docx file: a .docx is a zip container but these bytes look like {_sniff(data)}"]
  import docx  # pylint: disable=import-outside-toplevel
  doc = docx.Document(io.BytesIO(data))
  heads, paras, words = [], 0, 0
  for p in doc.paragraphs:
    text = p.text.strip()
    if not text:
      continue
    paras += 1
    words += len(text.split())
    try:
      style = p.style.name or ""
    except Exception:  # pylint: disable=broad-exception-caught
      style = ""
    if style.startswith("Heading") or style == "Title":
      tag = "Title" if style == "Title" else "H" + (style.split()[-1] if style.split()[-1].isdigit() else "")
      heads.append(f"{tag} {_clip(text, 50)}")
  tables = []
  for t in doc.tables:
    try:
      tables.append(f"{len(t.rows)}x{len(t.columns)}")
      for row in t.rows:
        for cell in row.cells:
          words += len(cell.text.split())
    except Exception:  # pylint: disable=broad-exception-caught
      tables.append("?")
  problems = []
  if not paras and not tables:
    problems.append("document has no text")
  elif not heads and paras > 6:
    problems.append("no heading styles used (headings are plain paragraphs)")
  shown = "; ".join(heads[:14]) + (f"; +{len(heads) - 14} more" if len(heads) > 14 else "")
  summary = (f"docx: {len(heads)} heading(s) [{shown}], {len(tables)} table(s)"
             + (f" ({', '.join(tables[:8])})" if tables else "") + f", {paras} paragraphs, {words} words")
  return bool(paras or tables), summary, problems


def _d_pdf(fmt: str, data: bytes):
  if b"%PDF" not in data[:1024]:
    return False, "pdf: not a PDF", [f"not a real .pdf file: these bytes look like {_sniff(data)}"]
  import pymupdf  # pylint: disable=import-outside-toplevel
  try:
    pymupdf.TOOLS.mupdf_display_errors(False)
    pymupdf.TOOLS.mupdf_display_warnings(False)
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  doc = pymupdf.open(stream=data, filetype="pdf")
  try:
    if doc.needs_pass:
      return False, "pdf: encrypted", ["PDF is password protected"]
    pages = doc.page_count
    if pages <= 0:
      return False, "pdf: no pages", ["PDF has no pages (damaged or truncated file)"]
    chars, blank, heading = 0, 0, ""
    for i in range(min(pages, 300)):
      page = doc[i]
      text = page.get_text("text")
      n = len(text.strip())
      chars += n
      if not n:
        blank += 1
      if i == 0 and n:
        best = (0.0, "")
        try:
          for block in page.get_text("dict").get("blocks", []):
            for line in block.get("lines", []):
              spans = line.get("spans", [])
              txt = "".join(s.get("text", "") for s in spans).strip()
              size = max((s.get("size", 0.0) for s in spans), default=0.0)
              if txt and size > best[0] + 0.01:
                best = (size, txt)
        except Exception:  # pylint: disable=broad-exception-caught
          pass
        heading = best[1] or text.strip().splitlines()[0]
    toc = []
    try:
      toc = [t[1] for t in doc.get_toc()][:10]
    except Exception:  # pylint: disable=broad-exception-caught
      pass
  finally:
    doc.close()
  problems = []
  if chars == 0:
    problems.append("no extractable text: the pages are images or empty, so a text grader reads nothing")
  elif blank:
    problems.append(f"{blank} page(s) have no extractable text")
  summary = f"pdf: {pages} page(s), {chars:,} chars of text, first heading '{_clip(heading, 70)}'"
  if toc:
    summary += ", outline: " + "; ".join(_clip(t, 40) for t in toc)
  return True, summary, problems


def _d_pptx(fmt: str, data: bytes):
  if not data.startswith(b"PK"):
    return False, "pptx: not a presentation", [f"not a real .pptx file: these bytes look like {_sniff(data)}"]
  from pptx import Presentation  # pylint: disable=import-outside-toplevel
  prs = Presentation(io.BytesIO(data))
  titles, tables = [], 0
  for slide in prs.slides:
    title = ""
    try:
      if slide.shapes.title is not None:
        title = slide.shapes.title.text_frame.text.strip()
    except Exception:  # pylint: disable=broad-exception-caught
      pass
    titles.append(_clip(title or "(untitled)", 40))
    tables += sum(1 for sh in slide.shapes if getattr(sh, "has_table", False))
  if not titles:
    return False, "pptx: no slides", ["presentation has no slides"]
  return True, f"pptx: {len(titles)} slide(s) [{'; '.join(titles[:12])}], {tables} table(s)", []


def _csv_rows(text: str, delimiter: str):
  reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True)
  rows = []
  for row in reader:
    rows.append((reader.line_num, row))
  return rows


def _csv_report(text: str, delimiter: str) -> dict:
  """Shape of CSV text: header, counts, rows whose field count differs."""
  rows = _csv_rows(text, delimiter)
  blank = [i + 1 for i, (_, r) in enumerate(rows) if not r or all(not c.strip() for c in r) and len(r) <= 1]
  data = [(i + 1, line, r) for i, (line, r) in enumerate(rows) if (i + 1) not in set(blank)]
  header = data[0][2] if data else []
  ragged = [(i, line, len(r)) for i, line, r in data[1:] if len(r) != len(header)]
  return {"rows": len(data), "header": header, "ragged": ragged, "blank": blank}


def _ragged_text(rep: dict) -> str:
  shown = ", ".join(f"row {i} (line {line}) has {n}" for i, line, n in rep["ragged"][:10])
  more = f" (+{len(rep['ragged']) - 10} more)" if len(rep["ragged"]) > 10 else ""
  return f"header has {len(rep['header'])} columns but {shown}{more} fields"


def _d_csv(fmt: str, data: bytes):
  text, problems = _decode(data, lenient=True)
  if not text.strip():
    return False, f"{fmt}: empty", ["file has no rows"]
  delimiter = "\t" if fmt == "tsv" else ","
  first = text.splitlines()[0]
  if fmt != "tsv" and first.count(",") == 0:
    for cand in (";", "\t", "|"):
      if first.count(cand) >= 1:
        problems.append(f"no commas in the header; fields look separated by {cand!r}")
        delimiter = cand
        break
  try:
    rep = _csv_report(text, delimiter)
  except csv.Error as exc:
    return False, f"{fmt}: malformed", [f"CSV syntax error: {exc} (an unbalanced or stray quote)"]
  header = rep["header"]
  if rep["ragged"]:
    problems.append("ragged rows: " + _ragged_text(rep))
  if rep["blank"]:
    problems.append(f"{len(rep['blank'])} blank row(s) (first at row {rep['blank'][0]})")
  names = [h.strip() for h in header]
  if any(not h for h in names):
    problems.append("header has empty column name(s)")
  dup = sorted({h for h in names if h and names.count(h) > 1})
  if dup:
    problems.append("duplicate column name(s): " + ", ".join(dup[:5]))
  head = " | ".join(_clip(h, 24) for h in header[:14]) + (f" | +{len(header) - 14} more" if len(header) > 14 else "")
  return True, f"{fmt}: {max(0, rep['rows'] - 1)} data row(s) x {len(header)} col(s); header: {head}", problems


def _json_load(text: str):
  """Strict JSON: NaN/Infinity rejected; returns (value, duplicate keys)."""
  dups: list = []

  def pairs(items):
    out = {}
    for k, v in items:
      if k in out and len(dups) < 5:
        dups.append(k)
      out[k] = v
    return out

  def constant(name):
    raise ValueError(f"{name} is not valid JSON (use null or a number)")

  return json.loads(text, object_pairs_hook=pairs, parse_constant=constant), dups


def _shape(value: Any) -> str:
  if isinstance(value, dict):
    keys = list(value)
    return (f"object with {len(keys)} key(s): " + ", ".join(_clip(k, 30) for k in keys[:14])
            + (f", +{len(keys) - 14} more" if len(keys) > 14 else ""))
  if isinstance(value, list):
    inner = ""
    if value and isinstance(value[0], dict):
      inner = "; first item keys: " + ", ".join(_clip(k, 30) for k in list(value[0])[:12])
    return f"array of {len(value)} item(s){inner}"
  return f"scalar {type(value).__name__}"


def _d_json(fmt: str, data: bytes):
  text, problems = _decode(data)
  value, dups = _json_load(text)
  if dups:
    problems.append("duplicate key(s): " + ", ".join(map(str, dups)))
  return True, f"{fmt}: {_shape(value)}", problems


def _d_jsonl(fmt: str, data: bytes):
  text, problems = _decode(data)
  n, first = 0, None
  for i, line in enumerate(text.splitlines(), 1):
    if not line.strip():
      continue
    try:
      value, _ = _json_load(line)
    except ValueError as exc:
      return False, f"{fmt}: malformed", [f"line {i} is not valid JSON: {exc}"]
    n += 1
    first = value if first is None else first
  if not n:
    return False, f"{fmt}: empty", ["no JSON lines"]
  return True, f"{fmt}: {n} record(s); first: {_shape(first)}", problems


def _d_yaml(fmt: str, data: bytes):
  text, problems = _decode(data)
  import yaml  # pylint: disable=import-outside-toplevel
  try:
    docs = list(yaml.safe_load_all(text))
  except yaml.constructor.ConstructorError as exc:
    nodes = [n for n in yaml.compose_all(text, Loader=yaml.SafeLoader) if n is not None]
    if not nodes:
      return False, f"{fmt}: empty", ["YAML document is empty"]
    problems.append("custom YAML tag(s): syntax checked only (" + _clip(getattr(exc, "problem", "") or exc, 80) + ")")
    return True, f"{fmt}: {len(nodes)} document(s) with custom tags", problems
  if not docs or all(d is None for d in docs):
    return False, f"{fmt}: empty", ["YAML document is empty"]
  extra = f" ({len(docs)} documents)" if len(docs) > 1 else ""
  return True, f"{fmt}: {_shape(docs[0])}{extra}", problems


def _d_xml(fmt: str, data: bytes):
  import xml.etree.ElementTree as ET  # pylint: disable=import-outside-toplevel
  root = ET.fromstring(data)
  tag = root.tag.rsplit("}", 1)[-1]
  kids: dict = {}
  for child in root:
    k = str(child.tag).rsplit("}", 1)[-1]
    kids[k] = kids.get(k, 0) + 1
  total = sum(1 for _ in root.iter())
  inner = ", ".join(f"{k} x{n}" for k, n in list(kids.items())[:10])
  return True, f"{fmt}: root <{tag}>, {total} element(s); children: {inner or 'none'}", []


def _d_html(fmt: str, data: bytes):
  text, problems = _decode(data)
  if not re.search(r"<[a-zA-Z!][^>]*>", text):
    problems.append("no HTML tags found")
  m = re.search(r"(?is)<title[^>]*>(.*?)</title>", text)
  heads = len(re.findall(r"(?i)<h[1-6]\b", text))
  tables = len(re.findall(r"(?i)<table\b", text))
  plain = re.sub(r"(?s)<(script|style)\b.*?</\1>|<[^>]+>", " ", text)
  return bool(text.strip()), (
      f"{fmt}: title '{_clip(m.group(1).strip(), 60) if m else ''}', {heads} heading(s), {tables} table(s), "
      f"{len(plain.split())} words"), problems


def _d_text(fmt: str, data: bytes):
  text, problems = _decode(data, lenient=True)
  if not text.strip():
    return False, f"{fmt or 'text'}: blank", ["file has only whitespace"]
  lines = text.splitlines()
  summary = f"{fmt or 'text'}: {len(lines)} line(s), {len(text.split())} words"
  if fmt in ("md", "markdown"):
    heads, fenced, table_rows = [], False, 0
    for line in lines:
      if line.lstrip().startswith(("```", "~~~")):
        fenced = not fenced
      elif not fenced:
        m = re.match(r"^(#{1,6})\s+(.*\S)", line)
        if m:
          heads.append(f"H{len(m.group(1))} {_clip(m.group(2).strip('# '), 50)}")
        elif line.lstrip().startswith("|"):
          table_rows += 1
    shown = "; ".join(heads[:14]) + (f"; +{len(heads) - 14} more" if len(heads) > 14 else "")
    summary += f", {len(heads)} heading(s) [{shown}], {table_rows} table line(s)"
    if fenced:
      problems.append("unclosed code fence")
  else:
    summary += f"; first line: {_clip(next((l for l in lines if l.strip()), ''), 80)}"
  return True, summary, problems


def _d_py(fmt: str, data: bytes):
  text, problems = _decode(data)
  import ast  # pylint: disable=import-outside-toplevel
  with warnings.catch_warnings():
    warnings.simplefilter("ignore")
    try:
      tree = ast.parse(text)
    except SyntaxError as exc:
      return False, "py: syntax error", [f"Python syntax error at line {exc.lineno}: {exc.msg}"]
  names = [n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]
  return True, f"py: {len(text.splitlines())} line(s), compiles; top-level: {', '.join(names[:14]) or 'none'}", problems


def _zip_name_problems(names: list) -> list:
  problems, seen = [], {}
  for n in names:
    if n.startswith("/") or re.match(r"^[A-Za-z]:", n):
      problems.append(f"absolute member name: {n}")
    if "\\" in n:
      problems.append(f"backslash in member name: {n}")
    if ".." in n.split("/"):
      problems.append(f"member name with '..': {n}")
    base = n.rstrip("/").rsplit("/", 1)[-1]
    if n.startswith("__MACOSX/") or base.lower() in _OS_JUNK_NAMES or base.startswith("._"):
      problems.append(f"OS metadata member: {n}")
    key = n.casefold()
    if key in seen:
      problems.append(f"duplicate member name: {n}" if seen[key] == n else
                      f"members differ only by letter case: {seen[key]} / {n}")
    seen[key] = n
  return problems[:12]


def _d_zip(fmt: str, data: bytes, depth: int = 0):
  if not zipfile.is_zipfile(io.BytesIO(data)):
    return False, f"{fmt}: not a zip archive", [f"not a zip archive: these bytes look like {_sniff(data)}"]
  with zipfile.ZipFile(io.BytesIO(data)) as zf:
    infos = zf.infolist()
    bad = zf.testzip()
    if bad:
      return False, f"{fmt}: corrupt member", [f"zip member fails its CRC check: {bad}"]
    files = [i for i in infos if not i.is_dir()]
    dirs = [i for i in infos if i.is_dir()]
    problems = _zip_name_problems([i.filename for i in infos])
    ok, parts = True, []
    budget = 150 * MIB
    for info in files[:60]:
      line = f"{info.filename} {info.file_size:,} B"
      mfmt = fmt_of(info.filename)
      if depth == 0 and mfmt in _DIGESTERS and mfmt != "zip" and 0 < info.file_size <= 40 * MIB and budget > 0:
        budget -= info.file_size
        m_ok, m_sum, m_prob = structural_digest(mfmt, zf.read(info))
        if m_ok:
          line += " ok (" + _clip(m_sum.split(": ", 1)[-1], 70) + ")"
        else:
          ok = False
          line += " UNPARSEABLE"
          problems.append(f"member {info.filename}: " + _clip("; ".join(m_prob) or m_sum, 220))
      elif info.file_size == 0:
        line += " (empty)"
      parts.append(line)
    if len(files) > 60:
      parts.append(f"+{len(files) - 60} more")
  if not files:
    return False, f"{fmt}: no members", ["zip archive has no file members"]
  total = sum(i.file_size for i in files)
  extra = f", {len(dirs)} directory entries" if dirs else ""
  return ok, f"{fmt}: {len(files)} member(s), {total:,} B unpacked{extra}: " + "; ".join(parts), problems


_IFC_SCRIPT = r"""
import json, sys
out = {"ok": False}
try:
  import ifcopenshell
  f = ifcopenshell.open(sys.argv[1])
  out["schema"] = str(f.schema)
  counts, products, n = {}, {}, 0
  for e in f:
    n += 1
    t = e.is_a()
    counts[t] = counts.get(t, 0) + 1
    if n <= 400000 and e.is_a("IfcProduct"):
      products[t] = products.get(t, 0) + 1
  out.update(ok=n > 0, n=n, counts=counts, products=products)
  try:
    out["log"] = str(ifcopenshell.get_log())[-1500:]
  except Exception:
    out["log"] = ""
except Exception as exc:
  out["error"] = (type(exc).__name__ + ": " + str(exc))[:300]
print("\n@@" + json.dumps(out))
"""


def _child_env() -> dict:
  """Whitelisted environment for a child process: no credentials, no proxy variables."""
  try:
    from harness.tools import pyrun  # pylint: disable=import-outside-toplevel
    return dict(pyrun.child_env(_ENV_CTX.get("ctx")))
  except Exception:  # pylint: disable=broad-exception-caught
    import os  # pylint: disable=import-outside-toplevel
    path = os.environ.get("PATH") or "/usr/local/bin:/usr/bin:/bin"
    exe_dir = os.path.dirname(sys.executable)
    if exe_dir and exe_dir not in path.split(os.pathsep):
      path = exe_dir + os.pathsep + path
    return {"PATH": path, "HOME": "/tmp", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
            "PYTHONIOENCODING": "utf-8", "PYTHONDONTWRITEBYTECODE": "1"}


_ENV_CTX: dict = {}  # {"ctx": the run's Ctx} once a tool handler ran: one run per server process


def _ifc_probe(data: bytes) -> dict | None:
  """Opens the model with ifcopenshell in a child process (a parser crash must not kill the server)."""
  try:
    env = _child_env()
    tmp_dir = env.get("TMPDIR")
    try:
      if tmp_dir:
        Path(tmp_dir).mkdir(parents=True, exist_ok=True)
    except OSError:
      tmp_dir = None
    with tempfile.NamedTemporaryFile(suffix=".ifc", delete=True, dir=tmp_dir) as tmp:
      tmp.write(data)
      tmp.flush()
      proc = subprocess.run(
          [sys.executable, "-c", _IFC_SCRIPT, tmp.name], capture_output=True, timeout=240, check=False,
          env=env, stdin=subprocess.DEVNULL)
    out = proc.stdout.decode("utf-8", "replace")
    if "@@" not in out:
      return None
    return json.loads(out.rsplit("@@", 1)[1])
  except (OSError, ValueError, subprocess.SubprocessError):
    return None


def _d_ifc(fmt: str, data: bytes):
  head = data[:4096].decode("latin-1")
  if "ISO-10303-21" not in head:
    return False, "ifc: not a STEP file", [
        f"not an IFC (STEP) file: it must start with ISO-10303-21; but these bytes look like {_sniff(data)}"]
  problems = []
  m = re.search(rb"FILE_SCHEMA\s*\(\s*\(\s*'([^']*)'", data[:200_000])
  schema = m.group(1).decode("latin-1") if m else ""
  counts: dict = {}
  for em in re.finditer(rb"^[ \t]*#\d+\s*=\s*([A-Za-z0-9_]+)\s*\(", data, re.M):
    key = em.group(1).upper()
    counts[key] = counts.get(key, 0) + 1
  total = sum(counts.values())
  products: dict = {}
  probe = _ifc_probe(data)
  if probe is None:
    problems.append("ifcopenshell check did not complete; counts come from a text scan")
  elif probe.get("error") or not probe.get("ok"):
    reason = probe.get("error") or _clip(" ".join(str(probe.get("log", "")).split()), 300) or "no entities"
    return False, "ifc: ifcopenshell cannot load the model", [f"ifcopenshell cannot load the model: {reason}"]
  else:
    schema = probe.get("schema") or schema
    counts = probe.get("counts") or counts
    products = probe.get("products") or {}
    loaded = int(probe.get("n") or 0)
    if total and loaded < total:
      problems.append(f"ifcopenshell loaded {loaded} of {total} entity lines (the others are invalid)")
    log = [l for l in str(probe.get("log", "")).splitlines() if "error" in l.lower()]
    if log:
      problems.append(f"ifcopenshell reported {len(log)} error(s): " + _clip(re.sub(r"\[[^\]]*\]\s*", "", log[0]), 160))
    total = loaded or total
  if not total or not schema:
    return False, "ifc: no entities", ["IFC file has no schema or no entities in its DATA section"]
  low = {k.lower(): v for k, v in counts.items()}
  spatial = ", ".join(f"{k} {low.get(k.lower(), 0)}" for k in ("IfcProject", "IfcSite", "IfcBuilding", "IfcBuildingStorey"))
  if not low.get("ifcproject"):
    problems.append("no IfcProject entity")
  pick = products or counts
  top = ", ".join(f"{k} {v}" for k, v in sorted(pick.items(), key=lambda kv: (-kv[1], kv[0]))[:14])
  label = "products" if products else "entities by type"
  return True, f"ifc: schema {schema}, {total:,} entities ({spatial}); {label}: {top}", problems


def _d_dxf(fmt: str, data: bytes):
  import ezdxf  # pylint: disable=import-outside-toplevel
  problems = []
  doc = None
  if data.startswith(b"AutoCAD Binary DXF"):
    strict_error = "binary DXF"
  else:
    try:
      text = data.decode("utf-8")
    except UnicodeDecodeError:
      text = data.decode("cp1252", "replace")
    try:
      doc = ezdxf.read(io.StringIO(text))
      strict_error = ""
    except Exception as exc:  # pylint: disable=broad-exception-caught
      strict_error = f"{type(exc).__name__}: {_clip(exc, 160)}"
  ok = True
  if doc is None:
    from ezdxf import recover  # pylint: disable=import-outside-toplevel
    try:
      doc, auditor = recover.read(io.BytesIO(data))
    except Exception as exc:  # pylint: disable=broad-exception-caught
      return False, "dxf: cannot be loaded", [
          f"ezdxf cannot load the drawing: {strict_error or type(exc).__name__}; recover mode also fails: {_clip(exc, 120)}"]
    if strict_error != "binary DXF":
      ok = False
      problems.append(f"ezdxf.readfile fails ({strict_error}); the drawing loads only in recover mode "
                      f"({len(auditor.errors)} unrecoverable error(s)): rewrite it with ezdxf")
  layers = [l.dxf.name for l in doc.layers]
  msp = doc.modelspace()
  types: dict = {}
  by_layer: dict = {}
  n = 0
  for e in msp:
    n += 1
    types[e.dxftype()] = types.get(e.dxftype(), 0) + 1
    layer = getattr(e.dxf, "layer", "0")
    by_layer[layer] = by_layer.get(layer, 0) + 1
  if not n:
    problems.append("modelspace has no entities")
  tops = ", ".join(f"{k} {v}" for k, v in sorted(types.items(), key=lambda kv: (-kv[1], kv[0]))[:12])
  lays = ", ".join(f"{k} {v}" for k, v in sorted(by_layer.items(), key=lambda kv: (-kv[1], kv[0]))[:12])
  names = ", ".join(_clip(l, 30) for l in layers[:20]) + (f", +{len(layers) - 20} more" if len(layers) > 20 else "")
  summary = (f"dxf: {doc.acad_release} ({doc.dxfversion}), {len(layers)} layer(s): {names}; "
             f"modelspace {n} entities: {tops or 'none'}; by layer: {lays or 'none'}")
  return ok, summary, problems


_IMAGE_MAGIC = {
    "png": (b"\x89PNG\r\n\x1a\n",), "jpg": (b"\xff\xd8\xff",), "jpeg": (b"\xff\xd8\xff",),
    "gif": (b"GIF87a", b"GIF89a"), "bmp": (b"BM",), "tif": (b"II*\x00", b"MM\x00*"),
    "tiff": (b"II*\x00", b"MM\x00*"), "webp": (b"RIFF",),
}


def _d_image(fmt: str, data: bytes):
  if not data.startswith(_IMAGE_MAGIC.get(fmt, (b"",))):
    return False, f"{fmt}: not an image", [f"not a real .{fmt} image: these bytes look like {_sniff(data)}"]
  dims = ""
  if fmt == "png" and len(data) >= 24:
    dims = f" {int.from_bytes(data[16:20], 'big')}x{int.from_bytes(data[20:24], 'big')} px"
  else:
    try:
      from PIL import Image  # pylint: disable=import-outside-toplevel
      with Image.open(io.BytesIO(data)) as im:
        dims = f" {im.width}x{im.height} px"
    except Exception:  # pylint: disable=broad-exception-caught
      dims = ""
  return True, f"{fmt}: image{dims}", []


def _d_odf(fmt: str, data: bytes):
  ok = zipfile.is_zipfile(io.BytesIO(data))
  if not ok:
    return False, f"{fmt}: not an OpenDocument file", [
        f"not an OpenDocument (zip) file: looks like {_sniff(data)}"]
  with zipfile.ZipFile(io.BytesIO(data)) as zf:
    names = zf.namelist()
  if "content.xml" not in names:
    return False, f"{fmt}: no content.xml", ["OpenDocument file has no content.xml member"]
  return True, f"{fmt}: OpenDocument file, {len(names)} member(s) (content not inspected)", []


def _d_fcstd(fmt: str, data: bytes):
  if not zipfile.is_zipfile(io.BytesIO(data)):
    return False, "fcstd: not a FreeCAD document", [f"not a FreeCAD (zip) document: looks like {_sniff(data)}"]
  with zipfile.ZipFile(io.BytesIO(data)) as zf:
    names = zf.namelist()
    if "Document.xml" not in names:
      return False, "fcstd: no Document.xml", ["FreeCAD document has no Document.xml member"]
    xml = zf.read("Document.xml")
  objects = len(re.findall(rb"<Object\s+type=", xml))
  return True, f"fcstd: {len(names)} member(s), {objects} object(s) declared in Document.xml", []


def _d_unknown(fmt: str, data: bytes):
  label = fmt or "file"
  try:
    text = data[:200_000].decode("utf-8")
    if "\x00" not in text:
      first = next((l for l in text.splitlines() if l.strip()), "")
      return True, f"{label}: text, {len(data.splitlines()):,} line(s); first line: {_clip(first, 80)}", []
  except UnicodeDecodeError:
    pass
  return True, f"{label}: binary, {len(data):,} B (looks like {_sniff(data)}); no parser for this format", []


_DIGESTERS = {
    "xlsx": _d_xlsx, "xlsm": _d_xlsx, "xltx": _d_xlsx, "xls": _d_xls,
    "docx": _d_docx, "pdf": _d_pdf, "pptx": _d_pptx,
    "csv": _d_csv, "tsv": _d_csv,
    "json": _d_json, "geojson": _d_json, "jsonl": _d_jsonl, "ndjson": _d_jsonl,
    "yaml": _d_yaml, "yml": _d_yaml,
    "xml": _d_xml, "svg": _d_xml, "kml": _d_xml, "gml": _d_xml, "xsd": _d_xml,
    "html": _d_html, "htm": _d_html,
    "md": _d_text, "markdown": _d_text, "txt": _d_text, "rst": _d_text, "log": _d_text,
    "py": _d_py, "zip": _d_zip, "ifc": _d_ifc, "dxf": _d_dxf, "fcstd": _d_fcstd,
    "png": _d_image, "jpg": _d_image, "jpeg": _d_image, "gif": _d_image, "bmp": _d_image,
    "tif": _d_image, "tiff": _d_image, "webp": _d_image,
    "ods": _d_odf, "odt": _d_odf, "odp": _d_odf,
}


def structural_digest(fmt: str, data: bytes) -> tuple[bool, str, list]:
  """Parses `data` as `fmt` with the library that reads that format.

  Returns `(ok, summary, problems)`. `ok` is False only when the bytes cannot be
  read as the format at all; `problems` also carries warnings about content a
  grader may trip on (numbers as text, formulas without values, ragged rows).
  Pure and blocking: call it through `asyncio.to_thread`.
  """
  fmt = str(fmt or "").lower().lstrip(".")
  if not data:
    return False, "empty file (0 bytes)", ["file is empty (0 bytes)"]
  if len(data) > MAX_PARSE:
    return True, f"{fmt or 'file'}: {len(data):,} B, too large to parse here (looks like {_sniff(data)})", [
        "not parsed: file is larger than the verification limit"]
  fn = _DIGESTERS.get(fmt, _d_unknown)
  try:
    ok, summary, problems = fn(fmt, data)
    return bool(ok), str(summary), [str(p) for p in problems]
  except Exception as exc:  # pylint: disable=broad-exception-caught
    if _is_cancel(exc):
      raise
    detail = _clip(" ".join(str(exc).split()), 240)
    return False, f"{fmt}: cannot be parsed", [
        f"{fmt} parse failed: {type(exc).__name__}: {detail} (the bytes look like {_sniff(data)})"]


# --------------------------------------------------------------------------
# text builders (content mode)
# --------------------------------------------------------------------------


def _context(text: str, pos: int) -> str:
  return _clip(text[max(0, pos - 40): pos + 40].replace("\n", "\\n"), 90)


def _validate_text(fmt: str, text: str, allow_ragged: bool) -> list:
  """Raises SpecError when `text` is not valid `fmt`; returns notes."""
  notes: list = []
  if fmt in ("json", "geojson"):
    try:
      _, dups = _json_load(text)
    except json.JSONDecodeError as exc:
      raise SpecError(
          f"content is not valid JSON: {exc.msg} at line {exc.lineno} column {exc.colno} "
          f"(near: {_context(text, exc.pos)}). Nothing was written.") from None
    except ValueError as exc:
      raise SpecError(f"content is not valid JSON: {exc}. Nothing was written.") from None
    if dups:
      notes.append("duplicate JSON key(s): " + ", ".join(map(str, dups)))
  elif fmt in ("jsonl", "ndjson"):
    for i, line in enumerate(text.splitlines(), 1):
      if line.strip():
        try:
          _json_load(line)
        except ValueError as exc:
          raise SpecError(f"line {i} is not valid JSON: {exc}. Nothing was written.") from None
  elif fmt in ("yaml", "yml"):
    import yaml  # pylint: disable=import-outside-toplevel
    try:
      try:
        docs = list(yaml.safe_load_all(text))
      except yaml.constructor.ConstructorError as exc:
        docs = [n for n in yaml.compose_all(text, Loader=yaml.SafeLoader) if n is not None]
        notes.append("custom YAML tag(s): only the syntax was checked ("
                     + _clip(getattr(exc, "problem", "") or exc, 80) + ")")
    except yaml.YAMLError as exc:
      mark = getattr(exc, "problem_mark", None)
      where = f" at line {mark.line + 1} column {mark.column + 1}" if mark is not None else ""
      what = getattr(exc, "problem", None) or str(exc)
      raise SpecError(f"content is not valid YAML: {_clip(what, 200)}{where}. Nothing was written.") from None
    if not docs or all(d is None for d in docs):
      raise SpecError("content is an empty YAML document. Nothing was written.")
  elif fmt in ("xml", "svg", "kml", "gml", "xsd"):
    import xml.etree.ElementTree as ET  # pylint: disable=import-outside-toplevel
    try:
      ET.fromstring(text.encode("utf-8"))
    except ET.ParseError as exc:
      line, col = getattr(exc, "position", (0, 0))
      raise SpecError(
          f"content is not well-formed XML: {exc.msg if hasattr(exc, 'msg') else exc} "
          f"(line {line}, column {col}). Nothing was written.") from None
  elif fmt in ("csv", "tsv"):
    delimiter = "\t" if fmt == "tsv" else ","
    try:
      rep = _csv_report(text, delimiter)
    except csv.Error as exc:
      raise SpecError(
          f"content is not valid CSV: {exc} (check for an unbalanced double quote). Nothing was written.") from None
    if rep["rows"] == 0:
      raise SpecError("content has no CSV rows. Nothing was written.")
    if rep["ragged"]:
      msg = _ragged_text(rep)
      if not allow_ragged:
        raise SpecError(
            f"CSV rows have different column counts: {msg}. Quote fields that contain the delimiter, or pass "
            "spec {\"columns\": [...], \"rows\": [[...]]} and let the tool quote; "
            "pass \"allow_ragged\": true only if the brief wants this layout. Nothing was written.")
      notes.append("ragged CSV written as asked: " + msg)
    if len(rep["header"]) == 1 and fmt == "csv" and any(c in rep["header"][0] for c in ";\t|"):
      notes.append("only 1 column with ',' as the delimiter: the header contains another separator")
  elif fmt == "py":
    with warnings.catch_warnings():
      warnings.simplefilter("ignore")
      try:
        compile(text, "<deliverable>", "exec", dont_inherit=True)
      except SyntaxError as exc:
        raise SpecError(
            f"content is not valid Python: {exc.msg} at line {exc.lineno}"
            f"{': ' + _clip((exc.text or '').strip(), 80) if exc.text else ''}. Nothing was written.") from None
      except ValueError as exc:
        raise SpecError(f"content is not valid Python source: {exc}. Nothing was written.") from None
  return notes


def _build_text(fmt: str, content: Any, allow_ragged: bool = False) -> tuple[bytes, list]:
  """Normalised, validated UTF-8 bytes for a text deliverable."""
  notes: list = []
  if not isinstance(content, str):
    if fmt in ("json", "geojson") and isinstance(content, (dict, list)):
      content = json.dumps(content, indent=2, ensure_ascii=False, allow_nan=False)
    elif fmt in ("yaml", "yml") and isinstance(content, (dict, list)):
      import yaml  # pylint: disable=import-outside-toplevel
      content = yaml.safe_dump(content, sort_keys=False, allow_unicode=True, default_flow_style=False)
    else:
      raise SpecError(f"content must be a string of text (got {type(content).__name__})")
  if fmt in _BINARY_FORMATS:
    raise SpecError(
        f".{fmt} is a binary format: text content cannot make a valid .{fmt} file. "
        + ("Pass spec instead." if fmt in ("xlsx", "xlsm", "pptx") else
           "Build it with python_run and publish it with from_local."))
  text = content.replace("\r\n", "\n").replace("\r", "\n")
  if text.startswith("﻿"):
    text = text[1:]
  if fmt in ("md", "markdown", "txt", "csv", "tsv") and "\n" not in text.strip() and len(
      _ESCAPED_NL.findall(text)) >= 3:
    text = _ESCAPED_NL.sub("\n", text)
    notes.append("content had literal \\n sequences and no line breaks: they were turned into line breaks")
  if not text.strip():
    raise SpecError("content is empty. Nothing was written.")
  if not text.endswith("\n"):
    text += "\n"
  notes += _validate_text(fmt, text, allow_ragged)
  try:
    data = text.encode("utf-8")
  except UnicodeEncodeError as exc:
    raise SpecError(f"content has characters that are not valid UTF-8 (position {exc.start})") from None
  return data, notes


def _table_rows(columns: Any, rows: Any, where: str) -> tuple[list, list]:
  """Normalises {"columns", "rows"} to (header list, list of row lists)."""
  if columns is not None and not (isinstance(columns, list) and all(not isinstance(c, (list, dict)) for c in columns)):
    raise SpecError(f"{where}: \"columns\" must be a list of header texts")
  cols = [_cell_text(c) for c in (columns or [])]
  if rows is None:
    rows = []
  if not isinstance(rows, list):
    raise SpecError(f"{where}: \"rows\" must be a list of rows")
  out = []
  for i, row in enumerate(rows, 1):
    if isinstance(row, dict):
      if not cols:
        cols = [str(k) for k in row]
      lookup = {_norm(c): j for j, c in enumerate(cols)}
      line = [None] * len(cols)
      for k, v in row.items():
        j = lookup.get(_norm(k))
        if j is None:
          raise SpecError(f"{where}: row {i} has key '{k}' that is not one of the columns {cols}")
        line[j] = v
      out.append(line)
    elif isinstance(row, list):
      out.append(list(row))
    else:
      raise SpecError(f"{where}: row {i} must be a list of cell values (or an object keyed by column)")
  if cols:
    wrong = [(i, len(r)) for i, r in enumerate(out, 1) if len(r) > len(cols)]
    if wrong:
      shown = ", ".join(f"row {i} has {n}" for i, n in wrong[:8])
      raise SpecError(f"{where}: {len(cols)} columns but {shown} values")
    out = [r + [None] * (len(cols) - len(r)) for r in out]
  return cols, out


def _build_csv(fmt: str, spec: dict) -> tuple[bytes, list]:
  if not isinstance(spec, dict) or "rows" not in spec:
    raise SpecError('a .csv spec is {"columns": [...], "rows": [[...]]}')
  cols, rows = _table_rows(spec.get("columns"), spec.get("rows"), fmt)
  if not cols and not rows:
    raise SpecError("the csv spec has no columns and no rows")
  width = len(cols) or len(rows[0])
  wrong = [i for i, r in enumerate(rows, 1) if len(r) != width]
  if wrong:
    raise SpecError(f"csv rows have different lengths: rows {wrong[:10]} do not have {width} values")
  buf = io.StringIO(newline="")
  writer = csv.writer(buf, delimiter="\t" if fmt == "tsv" else ",", lineterminator="\n")
  if cols:
    writer.writerow(cols)
  for row in rows:
    writer.writerow(["" if v is None else ("true" if v else "false") if isinstance(v, bool) else (
        repr(v) if isinstance(v, float) else json.dumps(v) if isinstance(v, (dict, list)) else v) for v in row])
  return buf.getvalue().encode("utf-8"), []


# --------------------------------------------------------------------------
# xlsx builder
# --------------------------------------------------------------------------


def _xl_value(value: Any, notes: list) -> tuple[Any, bool]:
  """(cell value, force-text flag). Numbers stay numbers; '=...' strings become formulas."""
  if value is None or isinstance(value, bool):
    return value, False
  if isinstance(value, (int, float)):
    if isinstance(value, float) and (value != value or value in (math.inf, -math.inf)):
      if "NaN/Infinity values were written as empty cells" not in notes:
        notes.append("NaN/Infinity values were written as empty cells")
      return None, False
    return value, False
  if isinstance(value, (dict, list)):
    value = json.dumps(value, ensure_ascii=False)
  text = _XL_ILLEGAL.sub("", str(value))
  if text.startswith("'=") or text.startswith("'+") or text.startswith("'-"):
    return text[1:], True
  if len(text) > 32767:
    notes.append("a cell text was cut at Excel's 32,767 character limit")
    text = text[:32767]
  return text, False


_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?)?$")


def _plausible_formula(text: str) -> bool:
  """True when '=...' text reads as a spreadsheet formula, not prose or a banner such as '=== note ==='."""
  body = text[1:].strip()
  if not body or not re.match(r"""[A-Za-z0-9_$(+\-'".@{]""", body):
    return False
  bare = re.sub(r'"[^"]*"', '""', body)
  bare = re.sub(r"'[^']*'!", "S!", bare)
  return not re.search(r"[\w.%)]\s+[\w(]", bare)  # two operands with only a space between: prose


def _check_formula(formula: str, where: str, sheet_names: set, notes: list) -> None:
  body = formula[1:]
  if not body.strip():
    raise SpecError(f"{where}: empty formula")
  stripped = re.sub(r'"[^"]*"', '""', body)
  if stripped.count("(") != stripped.count(")"):
    raise SpecError(f"{where}: unbalanced parentheses in formula {_clip(formula, 60)}")
  if stripped.count('"') % 2:
    raise SpecError(f"{where}: unbalanced double quote in formula {_clip(formula, 60)}")
  for ref in re.findall(r"'([^']+)'!", stripped) + re.findall(r"(?<![\w'.])([A-Za-z_][\w.]*)!", stripped):
    if ref not in sheet_names and len(notes) < 40:
      notes.append(f"{where}: formula refers to sheet '{ref}' that is not in the workbook")


def _find_header(ws, columns: list | None, header_row: Any, name: str) -> tuple[int, dict, list]:
  """Header row of a template sheet: (row number, {normalised text: column}, texts in order)."""
  max_col = min(ws.max_column or 1, 300)

  def row_texts(r):
    out = []
    for c in range(1, max_col + 1):
      v = ws.cell(row=r, column=c).value
      if v is not None and str(v).strip():
        out.append((c, str(v)))
    return out

  if header_row is not None:
    try:
      r = int(header_row)
    except (TypeError, ValueError):
      raise SpecError(f"sheet '{name}': header_row must be a row number") from None
    if r < 1:
      raise SpecError(f"sheet '{name}': header_row must be 1 or more")
    best = r
  else:
    best, best_score = None, 0
    wanted = {_norm(c) for c in columns or []}
    for r in range(1, min(ws.max_row or 1, 40) + 1):
      texts = row_texts(r)
      if wanted:
        score = len(wanted & {_norm(t) for _, t in texts})
        if score > best_score and score >= max(1, math.ceil(0.5 * len(wanted))):
          best, best_score = r, score
      else:
        strings = [t for c, t in texts if isinstance(ws.cell(row=r, column=c).value, str)]
        if len(strings) >= 2:
          best = r
          break
    if best is None:
      if wanted:
        preview = "; ".join(
            f"row {r}: " + " | ".join(_clip(t, 20) for _, t in row_texts(r)[:10])
            for r in range(1, min(ws.max_row or 1, 6) + 1) if row_texts(r))
        raise SpecError(
            f"sheet '{name}': no header row in the template matches the given columns. "
            f"The template's first rows are: {preview or '(empty sheet)'}")
      best = next((r for r in range(1, min(ws.max_row or 1, 40) + 1) if row_texts(r)), 1)
  texts = row_texts(best)
  colmap: dict = {}
  for c, t in texts:
    colmap.setdefault(_norm(t), c)
  return best, colmap, texts


def _fill_sheet(ws, sh: dict, existing: bool, notes: list, cached_all: dict, sheet_names: set) -> None:
  from openpyxl.cell.cell import MergedCell  # pylint: disable=import-outside-toplevel
  from openpyxl.styles import Font  # pylint: disable=import-outside-toplevel
  from openpyxl.styles.numbers import is_date_format  # pylint: disable=import-outside-toplevel
  from openpyxl.utils import column_index_from_string, get_column_letter  # pylint: disable=import-outside-toplevel
  import copy  # pylint: disable=import-outside-toplevel

  name = ws.title
  where = f"sheet '{name}'"
  columns, rows = _table_rows(sh.get("columns"), sh.get("rows"), where)
  cells = sh.get("cells") or {}
  if not isinstance(cells, dict):
    raise SpecError(f"{where}: \"cells\" must be an object of A1 address -> value")
  touched: dict = {}

  def put(r: int, c: int, value: Any):
    cell = ws.cell(row=r, column=c)
    if isinstance(cell, MergedCell):
      rng = next((str(m) for m in ws.merged_cells.ranges if cell.coordinate in m), "a merged range")
      raise SpecError(f"{where}: {cell.coordinate} is inside merged range {rng}; write to its top-left cell")
    number_format = None
    if isinstance(value, dict):  # {"formula": "=A1*2", "value": 4.2, "number_format": "0.0"}
      keys = {str(k).lower(): v for k, v in value.items()}
      number_format = keys.get("number_format") or keys.get("format")
      formula = keys.get("formula", keys.get("f"))
      if isinstance(formula, str) and formula.strip():
        result = keys.get("value", keys.get("cached", keys.get("v")))
        if result is not None and not isinstance(result, (dict, list)):
          cached_all.setdefault(name, {})[cell.coordinate] = result
        value = formula if formula.startswith("=") else "=" + formula
      elif "value" in keys or "v" in keys:
        value = keys.get("value", keys.get("v"))
      else:
        raise SpecError(f"{where}: {cell.coordinate} must be a number, a text, a formula text or "
                        '{"formula": "=...", "value": its result}')
    if isinstance(value, (dict, list)):
      raise SpecError(f"{where}: {cell.coordinate} holds a list or object; a cell takes one value")
    val, as_text = _xl_value(value, notes)
    if isinstance(val, str) and val.startswith("=") and not as_text:
      if _plausible_formula(val):
        _check_formula(val, f"{where} {cell.coordinate}", sheet_names, notes)
      else:
        as_text = True
        if len(notes) < 40:
          notes.append(f"{where} {cell.coordinate}: '{_clip(val, 30)}' does not read as a formula: written as text")
    if existing and isinstance(val, str) and not as_text and _ISO_DATE.match(val) and cell.number_format and (
        is_date_format(cell.number_format)):  # an ISO date into a date-formatted template cell: a real date
      try:
        val = datetime.datetime.fromisoformat(val.replace(" ", "T"))
      except ValueError:
        pass
    old = cell.value
    if existing and old is not None and old != val:
      touched[cell.coordinate] = old
    cell.value = val
    if as_text:
      cell.data_type = "s"
    if number_format:
      cell.number_format = str(number_format)
    return cell

  header_row, first_data = 0, 1
  if not existing:
    if columns:
      bold = Font(bold=True)
      for j, text in enumerate(columns, 1):
        ws.cell(row=1, column=j, value=text).font = bold
      header_row, first_data = 1, 2
    for i, row in enumerate(rows):
      for j, value in enumerate(row, 1):
        if value is not None:
          put(first_data + i, j, value)
  elif rows:
    header_row, colmap, texts = _find_header(ws, columns or None, sh.get("header_row"), name)
    if columns:
      missing = [c for c in columns if _norm(c) not in colmap]
      if missing:
        raise SpecError(
            f"{where}: column(s) {missing} are not in the template's header row {header_row}, which reads: "
            + " | ".join(_clip(t, 24) for _, t in texts[:30]) + ". Use the template's column names.")
      targets = [colmap[_norm(c)] for c in columns]
    else:
      start = texts[0][0] if texts else 1
      targets = [start + j for j in range(max(len(r) for r in rows))]
    scan_cols = range(1, min(ws.max_column or 1, 300) + 1)

    def row_empty(r):
      return all(ws.cell(row=r, column=c).value in (None, "") for c in scan_cols)

    max_row = ws.max_row or header_row
    if sh.get("start_row") is not None:
      try:
        first_data = int(sh["start_row"])
      except (TypeError, ValueError):
        raise SpecError(f"{where}: start_row must be a row number") from None
      if first_data <= header_row:
        raise SpecError(f"{where}: start_row {first_data} is not below the header row {header_row}")
    else:
      first_data = header_row + 1
      while first_data <= max_row and not row_empty(first_data):
        first_data += 1
      block_end = first_data
      while block_end <= max_row and row_empty(block_end):
        block_end += 1
      if block_end <= max_row and len(rows) > block_end - first_data:
        holder = next((str(ws.cell(row=block_end, column=c).value) for c in scan_cols
                       if ws.cell(row=block_end, column=c).value not in (None, "")), "")
        raise SpecError(
            f"{where}: {len(rows)} rows do not fit under the header: rows {first_data}-{block_end - 1} are free "
            f"but row {block_end} already holds '{_clip(holder, 30)}'. Place them deliberately with "
            "\"start_row\" or \"cells\".")
    style_row = header_row + 1
    for i, row in enumerate(rows):
      for j, value in enumerate(row):
        if value is None:
          continue
        cell = put(first_data + i, targets[j], value)
        src = ws.cell(row=style_row, column=targets[j])
        if first_data + i != style_row and not cell.has_style and src.has_style:
          cell._style = copy.copy(src._style)  # pylint: disable=protected-access
    notes.append(f"{where}: header row {header_row}, wrote {len(rows)} row(s) at rows "
                 f"{first_data}-{first_data + len(rows) - 1}")
    if first_data > header_row + 1 and sh.get("start_row") is None:
      notes.append(f"{where}: rows {header_row + 1}-{first_data - 1} keep the template's own content")

  if existing and not rows and cells:
    try:  # only to tell the model when a fill hits the template's header row
      header_row = _find_header(ws, None, sh.get("header_row"), name)[0]
    except SpecError:
      header_row = 0
  for addr, value in cells.items():
    m = _CELL_RE.match(str(addr).strip())
    if not m:
      raise SpecError(f"{where}: '{addr}' is not an A1 cell address")
    put(int(m.group(2)), column_index_from_string(m.group(1).upper()), value)

  cached = sh.get("cached") or {}
  if not isinstance(cached, dict):
    raise SpecError(f"{where}: \"cached\" must be an object of A1 address -> value of that formula cell")
  for addr, value in cached.items():
    m = _CELL_RE.match(str(addr).strip())
    if not m:
      raise SpecError(f"{where}: cached key '{addr}' is not an A1 cell address")
    coord = f"{m.group(1).upper()}{m.group(2)}"
    cell = ws[coord]
    if cell.data_type != "f":
      notes.append(f"{where}: cached value for {coord} ignored (that cell holds no formula)")
    elif value is not None and not isinstance(value, (dict, list)):
      cached_all.setdefault(name, {})[coord] = value

  last_row = max(ws.max_row or 1, first_data)
  for key, fmt in (sh.get("number_formats") or {}).items():
    k = str(key).strip().replace("$", "")
    if _COL_RE.match(k):
      col = column_index_from_string(k.upper())
      for r in range(max(1, header_row + 1), last_row + 1):
        cell = ws.cell(row=r, column=col)
        if not isinstance(cell, MergedCell):
          cell.number_format = str(fmt)
    elif _CELL_RE.match(k):
      ws[k.upper()].number_format = str(fmt)
    elif _RANGE_RE.match(k):
      for row in ws[k.upper()]:
        for cell in row:
          if not isinstance(cell, MergedCell):
            cell.number_format = str(fmt)
    else:
      raise SpecError(f"{where}: number_formats key '{key}' must be a column letter, a cell or a range")
  widths = sh.get("widths") or {}
  for key, width in widths.items():
    k = str(key).strip().upper()
    if not _COL_RE.match(k) or not isinstance(width, (int, float)):
      raise SpecError(f"{where}: widths must map a column letter to a number")
    ws.column_dimensions[k].width = float(width)
  if not existing and not widths:
    sizes: dict = {}
    for row in ws.iter_rows(min_row=1, max_row=min(ws.max_row or 1, 300)):
      for cell in row:
        if cell.value is not None:
          sizes[cell.column] = max(sizes.get(cell.column, 0), len(_cell_text(cell.value)))
    for col, size in sizes.items():
      ws.column_dimensions[get_column_letter(col)].width = float(min(60, max(8, size + 2)))
  if sh.get("freeze"):
    if not _CELL_RE.match(str(sh["freeze"])):
      raise SpecError(f"{where}: freeze must be a cell address such as A2")
    ws.freeze_panes = str(sh["freeze"]).upper()
  for rng in sh.get("merge") or []:
    if not _RANGE_RE.match(str(rng)):
      raise SpecError(f"{where}: merge entries must be ranges such as A1:D1")
    ws.merge_cells(str(rng).upper())

  if touched:
    hdr = [a for a in touched if header_row and _CELL_RE.match(a) and int(_CELL_RE.match(a).group(2)) == header_row]
    shown = ", ".join(f"{a} (was '{_clip(touched[a], 20)}')" for a in list(touched)[:5])
    notes.append(f"{where}: replaced {len(touched)} existing template cell(s): {shown}"
                 + (f"; {len(hdr)} of them are HEADER cells ({', '.join(hdr[:5])})" if hdr else ""))


def _inject_cached(data: bytes, cached_all: dict, notes: list) -> bytes:
  """Stores computed values next to formulas so value readers (pandas, data_only) see them."""
  from lxml import etree  # pylint: disable=import-outside-toplevel
  main = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
  rel_ns = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
  zin = zipfile.ZipFile(io.BytesIO(data))
  wbx = etree.fromstring(zin.read("xl/workbook.xml"))
  rels = etree.fromstring(zin.read("xl/_rels/workbook.xml.rels"))
  targets = {r.get("Id"): r.get("Target") for r in rels}
  paths = {}
  for sheet in wbx.iter(f"{{{main}}}sheet"):
    target = targets.get(sheet.get(f"{{{rel_ns}}}id")) or ""
    paths[sheet.get("name")] = target.lstrip("/") if target.startswith("/") else "xl/" + target
  patched, done, skipped = {}, 0, 0
  for name, cmap in cached_all.items():
    path = paths.get(name)
    if not path or path not in zin.namelist():
      continue
    root = etree.fromstring(zin.read(path))
    for c in root.iter(f"{{{main}}}c"):
      value = cmap.get(c.get("r"))
      if value is None or c.find(f"{{{main}}}f") is None:
        continue
      if isinstance(value, float) and not math.isfinite(value):
        skipped += 1
        continue
      v = c.find(f"{{{main}}}v")
      if v is None:
        v = etree.SubElement(c, f"{{{main}}}v")
      if isinstance(value, bool):
        c.set("t", "b")
        v.text = "1" if value else "0"
      elif isinstance(value, (int, float)):
        c.attrib.pop("t", None)
        v.text = repr(value)
      else:
        c.set("t", "str")
        v.text = str(value)
      done += 1
    patched[path] = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)
  out = io.BytesIO()
  with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zout:
    for info in zin.infolist():
      zout.writestr(info, patched.get(info.filename) or zin.read(info), compress_type=zipfile.ZIP_DEFLATED)
  zin.close()
  notes.append(f"{done} formula cell(s) carry a cached value")
  if skipped:
    notes.append(f"{skipped} cached value(s) were NaN/Infinity and were left out (no valid cell value)")
  return out.getvalue()


def _build_xlsx(spec: dict, template: bytes | None = None, keep_vba: bool = False) -> tuple[bytes, list]:
  import openpyxl  # pylint: disable=import-outside-toplevel
  notes: list = []
  if not isinstance(spec, dict):
    raise SpecError('an .xlsx spec is {"sheets": [{"name": ..., "columns": [...], "rows": [[...]]}]}')
  if "sheets" not in spec and any(k in spec for k in ("rows", "cells", "columns")):
    spec = {"sheets": [spec], "defined_names": spec.get("defined_names")}
  sheets = spec.get("sheets")
  if isinstance(sheets, dict) and sheets and all(isinstance(v, dict) for v in sheets.values()):
    sheets = [{**v, "name": v.get("name") or k} for k, v in sheets.items()]
  if not isinstance(sheets, list) or not sheets or not all(isinstance(s, dict) for s in sheets):
    raise SpecError('an .xlsx spec needs "sheets": a non-empty list of {"name", "columns", "rows", "cells"}')
  if template is not None:
    try:
      with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        wb = openpyxl.load_workbook(io.BytesIO(template), keep_vba=keep_vba)
    except Exception as exc:  # pylint: disable=broad-exception-caught
      raise SpecError(f"the template is not a readable workbook: {type(exc).__name__}: {_clip(exc, 160)}") from None
    wb.template = False
    try:
      with zipfile.ZipFile(io.BytesIO(template)) as zf:
        lost = sorted({n.split("/")[1] for n in zf.namelist()
                       if n.startswith(("xl/charts/", "xl/media/", "xl/pivotTables/", "xl/drawings/"))})
      if lost:
        notes.append("the template holds " + ", ".join(lost) + " that openpyxl cannot carry over")
    except (zipfile.BadZipFile, IndexError):
      pass
  else:
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
  template_names = list(wb.sheetnames)
  plan, seen = [], set()
  for i, sh in enumerate(sheets, 1):
    name = sh.get("name")
    if not isinstance(name, str) or not name.strip():
      if template is not None and len(sheets) == 1 and len(template_names) == 1:
        name = template_names[0]
      else:
        raise SpecError(f"sheets[{i}] needs a \"name\"")
    if name.casefold() in seen:
      raise SpecError(f"sheet name '{name}' is used twice (sheet names are unique, ignoring case)")
    seen.add(name.casefold())
    existing = None
    if template is not None:
      existing = next((n for n in template_names if n == name), None) or next(
          (n for n in template_names if _norm(n) == _norm(name)), None)
      if existing is None and not sh.get("new"):
        raise SpecError(
            f"sheet '{name}' is not in the template, whose sheets are: {template_names}. Use the template's "
            "sheet name, or add \"new\": true to that sheet to append a new sheet.")
      if existing is not None and existing != name:
        notes.append(f"sheet '{name}' matched the template's sheet '{existing}' (the template's name is kept)")
    if existing is None:
      if len(name) > 31 or _SHEET_BAD.search(name) or name.startswith("'") or name.endswith("'"):
        raise SpecError(
            f"sheet name '{name}' is not valid in Excel (at most 31 characters, none of [ ] : * ? / \\). "
            "It is not shortened for you because sheet names are checked exactly.")
    plan.append((name, existing, sh))
  all_names = set(template_names) | {n for n, e, _ in plan if e is None}
  cached_all: dict = {}
  for name, existing, sh in plan:
    ws = wb[existing] if existing is not None else wb.create_sheet(title=name)
    _fill_sheet(ws, sh, existing is not None, notes, cached_all, all_names)
  names = spec.get("defined_names") or {}
  if not isinstance(names, dict):
    raise SpecError('"defined_names" must be an object of name -> reference, e.g. {"Total": "\'Summary\'!$B$10"}')
  if names:
    from openpyxl.workbook.defined_name import DefinedName  # pylint: disable=import-outside-toplevel
    for key, ref in names.items():
      if not re.match(r"^[A-Za-z_\\][A-Za-z0-9_.\\]*$", str(key)) or _CELL_RE.match(str(key)):
        raise SpecError(f"defined name '{key}' is not a valid Excel name")
      wb.defined_names[str(key)] = DefinedName(str(key), attr_text=str(ref).lstrip("="))
  if template is not None and wb.sheetnames[: len(template_names)] != template_names:
    raise SpecError("internal error: the template's sheet order changed; nothing was written")
  buf = io.BytesIO()
  wb.save(buf)
  data = buf.getvalue()
  if cached_all:
    data = _inject_cached(data, cached_all, notes)
  return data, notes


# --------------------------------------------------------------------------
# document blocks (docx, pdf)
# --------------------------------------------------------------------------

_BLOCK_KEYS = ("h1", "h2", "h3", "h4", "p", "bullets", "numbered", "table", "code", "image", "page_break")
_TYPE_ALIASES = {
    "paragraph": "p", "text": "p", "para": "p", "bullet_list": "bullets", "list": "bullets", "ul": "bullets",
    "ol": "numbered", "ordered_list": "numbered", "numbered_list": "numbered", "pagebreak": "page_break",
    "pre": "code", "figure": "image",
}


_MD_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$")
_MD_ITEM = re.compile(r"^(\s*)([-*+]|\d{1,3}[.)])\s+(.*)$")


def _md_inline(text: str) -> str:
  text = re.sub(r"(?i)<br\s*/?>", "\n", text.rstrip())
  text = re.sub(r"`([^`\n]+)`", r"\1", text)
  text = re.sub(r"(?<![\w_])__(?=\S)(.+?)(?<=\S)__(?![\w_])", r"**\1**", text)
  text = re.sub(r"(?<!!)\[([^\]\n]+)\]\((https?://[^)\s]+)\)", r"\1 (\2)", text)
  return text[:-1].rstrip() if text.endswith("\\") else text


def _md_cells(line: str) -> list:
  s = line.strip()
  if s.startswith("|"):
    s = s[1:]
  if s.endswith("|") and not s.endswith("\\|"):
    s = s[:-1]
  return [_md_inline(c.strip().replace("\\|", "|")) for c in re.split(r"(?<!\\)\|", s)]


def md_to_blocks(text: str) -> list:
  """Markdown to document blocks: headings, paragraphs, lists, pipe tables, code fences.

  Single line breaks inside a paragraph are kept as line breaks (address and
  signature blocks stay as written). Inline `**bold**` is rendered by the
  writers; other inline marks are left as they are.
  """
  lines = str(text).replace("\r\n", "\n").replace("\r", "\n").split("\n")
  blocks: list = []
  para: list = []

  def flush():
    if para:
      blocks.append({"p": "\n".join(para)})
      para.clear()

  i = 0
  while i < len(lines):
    line = lines[i]
    s = line.strip()
    if s.startswith(("```", "~~~")):
      flush()
      fence, code, j = s[:3], [], i + 1
      while j < len(lines) and not lines[j].strip().startswith(fence):
        code.append(lines[j])
        j += 1
      if code:
        blocks.append({"code": "\n".join(code)})
      i = j + 1
      continue
    if not s or re.match(r"^(-{3,}|\*{3,}|_{3,})$", s):
      flush()
      i += 1
      continue
    m = re.match(r"^(#{1,6})\s+(.*?)\s*#*\s*$", s)
    if m and m.group(2):
      flush()
      blocks.append({f"h{min(4, len(m.group(1)))}": _md_inline(m.group(2)).replace("**", "")})
      i += 1
      continue
    if "|" in s and i + 1 < len(lines) and "-" in lines[i + 1] and "|" in lines[i + 1] and (
        _MD_TABLE_SEP.match(lines[i + 1])):
      flush()
      cols, rows, j = _md_cells(s), [], i + 2
      while j < len(lines) and lines[j].strip() and "|" in lines[j]:
        cells = _md_cells(lines[j])
        if len(cells) > len(cols):
          cells = cells[: len(cols) - 1] + [" | ".join(cells[len(cols) - 1:])]
        rows.append(cells + [""] * (len(cols) - len(cells)))
        j += 1
      blocks.append({"table": {"columns": cols, "rows": rows}})
      i = j
      continue
    m = _MD_ITEM.match(line)
    if m:
      flush()
      ordered, base, items, j = m.group(2)[0].isdigit(), len(m.group(1).expandtabs(4)), [], i
      while j < len(lines):
        if not lines[j].strip():
          # a loose list: blank lines between items; it goes on when the next text is an item or indented
          k = j
          while k < len(lines) and not lines[k].strip():
            k += 1
          nxt = _MD_ITEM.match(lines[k]) if k < len(lines) else None
          if k < len(lines) and items and (
              (nxt and (len(nxt.group(1).expandtabs(4)) >= base + 2 or nxt.group(2)[0].isdigit() == ordered))
              or (not nxt and len(lines[k]) - len(lines[k].lstrip(" \t")) >= base + 2)):
            j = k
            continue
          break
        mm = _MD_ITEM.match(lines[j])
        if mm:
          indent = len(mm.group(1).expandtabs(4))
          item = _md_inline(mm.group(3))
          if indent >= base + 2 and items:
            sub_kind = "numbered" if mm.group(2)[0].isdigit() else "bullets"
            if isinstance(items[-1], dict):
              items[-1][next(iter(items[-1]))].append(item)
            else:
              items.append({sub_kind: [item]})
          elif mm.group(2)[0].isdigit() != ordered:
            break
          else:
            items.append(item)
        elif lines[j][:1] in (" ", "\t") and items:
          extra = _md_inline(lines[j].strip())
          if isinstance(items[-1], dict):
            items[-1][next(iter(items[-1]))][-1] += " " + extra
          else:
            items[-1] += " " + extra
        else:
          break
        j += 1
      blocks.append({"numbered" if ordered else "bullets": items})
      i = j
      continue
    if s.startswith(">"):
      flush()
      blocks.append({"p": _md_inline(s.lstrip("> ")), "italic": True})
      i += 1
      continue
    para.append(_md_inline(s))
    i += 1
  flush()
  return blocks


def _expand_md(blocks: list) -> list:
  """Replaces {"md": "markdown"} blocks by the blocks the markdown stands for."""
  out = []
  for block in blocks:
    if isinstance(block, dict) and isinstance(block.get("md", block.get("markdown")), str) and not any(
        k in block for k in _BLOCK_KEYS):
      out += md_to_blocks(block.get("md", block.get("markdown")))
    else:
      out.append(block)
  return out


def _norm_block(block: Any, i: int) -> tuple[str, Any, dict]:
  """(kind, payload, options) of one block; accepts {"h1": ".."} and {"type": "h1", "text": ".."}."""
  if isinstance(block, str):
    return "p", block, {}
  if not isinstance(block, dict):
    raise SpecError(f"blocks[{i}] must be an object such as {{\"p\": \"text\"}}")
  for key in _BLOCK_KEYS:
    if key in block:
      return key, block[key], block
  if "heading" in block:
    level = block.get("level", 1)
    return f"h{min(4, max(1, int(level) if isinstance(level, (int, float)) else 1))}", block["heading"], block
  if "type" in block:
    kind = str(block["type"]).lower().strip()
    kind = _TYPE_ALIASES.get(kind, kind)
    if kind in ("heading", "title", "h"):
      level = block.get("level", 1)
      kind = f"h{min(4, max(1, int(level) if isinstance(level, (int, float)) else 1))}"
    if kind in ("bullets", "numbered"):
      if block.get("ordered"):
        kind = "numbered"
      return kind, block.get("items") or block.get("text") or [], block
    if kind == "table":
      return kind, block.get("table") or block, block
    if kind == "page_break":
      return kind, True, block
    if kind in _BLOCK_KEYS:
      return kind, block.get("text", block.get("content", block.get("path", ""))), block
  raise SpecError(
      f"blocks[{i}] is not a known block (keys {list(block)[:4]}). Use one of: "
      + ", ".join(f'{{"{k}": ...}}' for k in _BLOCK_KEYS))


def _blocks_of(spec: Any, fmt: str) -> list:
  if isinstance(spec, list):
    return spec
  if not isinstance(spec, dict):
    raise SpecError(f'a .{fmt} spec is {{"title": "...", "blocks": [{{"h1": "..."}}, {{"p": "..."}}, ...]}}')
  blocks = spec.get("blocks")
  if blocks is None:
    blocks = []
  if not isinstance(blocks, list):
    raise SpecError('"blocks" must be a list of blocks')
  md = spec.get("markdown", spec.get("md"))
  if isinstance(md, str) and md.strip():
    blocks = [{"md": md}] + blocks
  return blocks


def _list_items(payload: Any, i: int, with_kind: bool = False) -> list:
  """Flattens a bullets/numbered payload to [(level, text)] with one nesting level.

  A sub-list is a list, or {"bullets": [...]} / {"numbered": [...]} to give it its own style;
  `with_kind` adds that style ("bullets", "numbered" or None = the parent's) as a third value.
  """
  if isinstance(payload, str):
    payload = [l.strip(" -*\t") for l in payload.splitlines() if l.strip()]
  if not isinstance(payload, list):
    raise SpecError(f"blocks[{i}]: a list block needs a list of item texts")
  out = []
  for item in payload:
    sub_kind = None
    if isinstance(item, dict) and len(item) == 1 and next(iter(item)) in ("bullets", "numbered"):
      sub_kind, item = next(iter(item.items()))
      item = item if isinstance(item, list) else [item]
    if isinstance(item, list):
      out += [(1, _cell_text(sub), sub_kind) for sub in item]
    else:
      out.append((0, _cell_text(item), None))
  return out if with_kind else [(lvl, text) for lvl, text, _ in out]


def _table_of(payload: Any, i: int) -> tuple[list, list, str]:
  if not isinstance(payload, dict):
    raise SpecError(f"blocks[{i}]: a table block is {{\"table\": {{\"columns\": [...], \"rows\": [[...]]}}}}")
  cols, rows = _table_rows(payload.get("columns"), payload.get("rows"), f"blocks[{i}] table")
  if not cols and not rows:
    raise SpecError(f"blocks[{i}]: the table has no columns and no rows")
  width = max([len(cols)] + [len(r) for r in rows])
  rows = [r + [None] * (width - len(r)) for r in rows]
  return cols, rows, str(payload.get("caption") or "")


def _local_file(work: Path, raw: Any, what: str = "from_local") -> Path:
  """Resolves a model-given path inside the harness work dir; raises SpecError outside it."""
  if not isinstance(raw, str) or not raw.strip():
    raise SpecError(f"{what} must be a path under the work dir, e.g. out/model.ifc")
  work_real = Path(work).resolve()
  p = Path(raw.strip())
  if not p.is_absolute():
    p = work_real / p
  try:
    real = p.resolve()
  except OSError as exc:
    raise SpecError(f"{what}: cannot resolve {raw}: {exc}") from None
  if real != work_real and work_real not in real.parents:
    raise SpecError(
        f"{what}: {raw} is outside the work dir. Only files your python_run scripts wrote under the work dir "
        f"({work_real}) can be published.")
  if not real.is_file():
    near = []
    try:
      ext = real.suffix.lower()
      for cand in sorted(work_real.rglob("*")):
        if cand.is_file() and (cand.name == real.name or (ext and cand.suffix.lower() == ext)):
          near.append(str(cand.relative_to(work_real)))
          if len(near) >= 8:
            break
    except OSError:
      pass
    hint = f" Files with that name or extension in the work dir: {near}." if near else ""
    raise SpecError(f"{what}: {raw} does not exist under the work dir.{hint}")
  return real


# ---- docx ----


def _docx_runs(paragraph, text: str, bold: bool | None = None, italic: bool | None = None, mono: bool = False):
  """Adds `text` as runs: **bold** spans become bold runs, newlines become line breaks."""
  pieces = _BOLD_RE.split(text)
  spans = []
  for idx, piece in enumerate(pieces):
    parts = [piece] if mono else _ITALIC_RE.split(piece)  # *italic* inside each bold/plain piece
    spans += [(part, idx % 2 == 1, k % 2 == 1) for k, part in enumerate(parts)]
  for piece, is_bold, is_italic in spans:
    if not piece:
      continue
    lines = piece.split("\n")
    for j, line in enumerate(lines):
      run = paragraph.add_run(_XL_ILLEGAL.sub("", line))
      if is_bold or bold:
        run.bold = True
      if italic or is_italic:
        run.italic = True
      if mono:
        run.font.name = "Courier New"
      if j < len(lines) - 1:
        run.add_break()


def _docx_restart_numbering(doc, paragraphs: list) -> bool:
  """Gives one numbered list its own numbering instance so it starts at 1."""
  try:
    style = doc.styles["List Number"]
    num_id = style.element.pPr.numPr.numId.val
    numbering = doc.part.numbering_part.numbering_definitions._numbering  # pylint: disable=protected-access
    abstract_id = numbering.num_having_numId(num_id).abstractNumId.val
    num = numbering.add_num(abstract_id)
    num.add_lvlOverride(ilvl=0).add_startOverride(1)
    for p in paragraphs:
      num_pr = p._p.get_or_add_pPr().get_or_add_numPr()  # pylint: disable=protected-access
      num_pr.get_or_add_ilvl().val = 0
      num_pr.get_or_add_numId().val = num.numId
    return True
  except Exception:  # pylint: disable=broad-exception-caught
    return False


def _docx_add_blocks(doc, blocks: list, notes: list, work: Path | None) -> list:
  """Appends blocks to the end of `doc`; returns the body elements created, in order."""
  from docx.enum.text import WD_ALIGN_PARAGRAPH  # pylint: disable=import-outside-toplevel
  from docx.oxml import OxmlElement  # pylint: disable=import-outside-toplevel
  from docx.oxml.ns import qn  # pylint: disable=import-outside-toplevel
  from docx.shared import Inches, Pt  # pylint: disable=import-outside-toplevel

  made: list = []
  align = {"center": WD_ALIGN_PARAGRAPH.CENTER, "right": WD_ALIGN_PARAGRAPH.RIGHT,
           "left": WD_ALIGN_PARAGRAPH.LEFT, "justify": WD_ALIGN_PARAGRAPH.JUSTIFY}

  def styled(style_name: str):
    """(paragraph, True when the named style exists in this document)."""
    try:
      return doc.add_paragraph(style=style_name), True
    except KeyError:
      if f"style '{style_name}' is missing from the template" not in notes:
        notes.append(f"style '{style_name}' is missing from the template")
      return doc.add_paragraph(), False

  for i, raw in enumerate(_expand_md(blocks), 1):
    kind, payload, opts = _norm_block(raw, i)
    if kind in ("h1", "h2", "h3", "h4"):
      text = _cell_text(payload).strip()
      if not text:
        raise SpecError(f"blocks[{i}]: empty heading")
      p, has_style = styled(f"Heading {kind[1]}")
      _docx_runs(p, text, bold=None if has_style else True)
      made.append(p._p)  # pylint: disable=protected-access
    elif kind == "p":
      text = _cell_text(payload)
      for chunk in re.split(r"\n\s*\n", text) if text.strip() else [""]:
        p = doc.add_paragraph()
        _docx_runs(p, chunk.strip("\n"), bold=bool(opts.get("bold")) or None, italic=bool(opts.get("italic")) or None)
        if str(opts.get("align", "")).lower() in align:
          p.alignment = align[str(opts["align"]).lower()]
        made.append(p._p)  # pylint: disable=protected-access
    elif kind in ("bullets", "numbered"):
      items = _list_items(payload, i, with_kind=True)
      top, counter, sub_counter, have_style = [], 0, 0, True
      for level, text, sub_kind in items:
        this = sub_kind or kind if level else kind
        base = "List Bullet" if this == "bullets" else "List Number"
        p, ok = styled(base if level == 0 else f"{base} 2")
        have_style = have_style and ok
        sub_counter = sub_counter + 1 if level else 0
        if not ok:
          counter += 1 if level == 0 else 0
          text = (f"{counter}. " if this == "numbered" and level == 0 else
                  f"{sub_counter}. " if this == "numbered" else "- ") + text
        _docx_runs(p, text)
        if level == 0:
          top.append(p)
        made.append(p._p)  # pylint: disable=protected-access
      if kind == "numbered" and have_style and top and not _docx_restart_numbering(doc, top):
        notes.append("a numbered list continues the numbering of the previous one")
    elif kind == "table":
      cols, rows, caption = _table_of(payload, i)
      if caption:
        p, ok = styled("Caption")
        _docx_runs(p, caption, italic=None if ok else True)
        made.append(p._p)  # pylint: disable=protected-access
      width = max(len(cols), len(rows[0]) if rows else 0)
      table = doc.add_table(rows=len(rows) + (1 if cols else 0), cols=width)
      try:
        table.style = "Table Grid"
      except KeyError:
        pass
      body_rows = list(table.rows)
      if cols:
        tr = body_rows[0]._tr  # pylint: disable=protected-access
        mark = OxmlElement("w:tblHeader")
        mark.set(qn("w:val"), "true")
        tr.get_or_add_trPr().append(mark)
        for cell, text in zip(body_rows[0].cells, cols):
          cell.text = ""
          _docx_runs(cell.paragraphs[0], text, bold=True)
        body_rows = body_rows[1:]
      for trow, values in zip(body_rows, rows):
        for cell, value in zip(trow.cells, values):
          text = _cell_text(value)
          if "**" in text or "\n" in text:
            cell.text = ""
            _docx_runs(cell.paragraphs[0], text)
          else:
            cell.text = _XL_ILLEGAL.sub("", text)
          if isinstance(value, (int, float)) and not isinstance(value, bool):
            cell.paragraphs[0].alignment = WD_ALIGN_PARAGRAPH.RIGHT
      made.append(table._tbl)  # pylint: disable=protected-access
      spacer = doc.add_paragraph()
      made.append(spacer._p)  # pylint: disable=protected-access
    elif kind == "code":
      for line in _cell_text(payload).split("\n"):
        p = doc.add_paragraph()
        p.paragraph_format.space_after = Pt(0)
        run = p.add_run(_XL_ILLEGAL.sub("", line))
        run.font.name = "Courier New"
        run.font.size = Pt(9)
        made.append(p._p)  # pylint: disable=protected-access
    elif kind == "image":
      if work is None:
        raise SpecError(f"blocks[{i}]: images are not available here")
      path = _local_file(work, payload, f"blocks[{i}] image")
      width = opts.get("width_in")
      try:
        doc.add_picture(str(path), width=Inches(float(width) if isinstance(width, (int, float)) else 6.0))
      except Exception as exc:  # pylint: disable=broad-exception-caught
        raise SpecError(f"blocks[{i}]: image {payload} cannot be embedded: {type(exc).__name__}: {_clip(exc, 100)}") from None
      made.append(doc.paragraphs[-1]._p)  # pylint: disable=protected-access
      if opts.get("caption"):
        p, ok = styled("Caption")
        _docx_runs(p, str(opts["caption"]), italic=None if ok else True)
        made.append(p._p)  # pylint: disable=protected-access
    elif kind == "page_break":
      if payload:
        doc.add_page_break()
        made.append(doc.paragraphs[-1]._p)  # pylint: disable=protected-access
  return made


def _docx_all_paragraphs(doc):
  """Every paragraph: body, tables (nested), headers and footers."""
  def from_tables(tables):
    for table in tables:
      for row in table.rows:
        seen = set()
        for cell in row.cells:
          if id(cell._tc) in seen:  # pylint: disable=protected-access
            continue
          seen.add(id(cell._tc))  # pylint: disable=protected-access
          yield from cell.paragraphs
          yield from from_tables(cell.tables)

  yield from doc.paragraphs
  yield from from_tables(doc.tables)
  for section in doc.sections:
    for part in (section.header, section.footer, section.first_page_header, section.first_page_footer):
      try:
        if part.is_linked_to_previous:
          continue
        yield from part.paragraphs
        yield from from_tables(part.tables)
      except Exception:  # pylint: disable=broad-exception-caught
        continue


def _docx_replace(paragraph, old: str, new: str) -> int:
  if old not in paragraph.text:
    return 0
  count = 0
  for run in paragraph.runs:
    if old in run.text:
      count += run.text.count(old)
      run.text = run.text.replace(old, new)
  if count or not paragraph.runs:
    return count
  full = "".join(r.text for r in paragraph.runs)
  if old not in full:
    return 0
  count = full.count(old)
  runs = paragraph.runs
  runs[0].text = full.replace(old, new)
  for run in runs[1:]:
    run.text = ""
  return count


def _heading_level(paragraph) -> int | None:
  try:
    name = paragraph.style.name or ""
  except Exception:  # pylint: disable=broad-exception-caught
    return None
  if name == "Title":
    return 0
  if name.startswith("Heading"):
    tail = name.split()[-1]
    return int(tail) if tail.isdigit() else 1
  return None


_HEADING_NUM = re.compile(r"^\s*(\d+(?:\.\d+)*)\.?\s+\S|^\s*([A-Z])[.)]\s+\S")


def _pseudo_heading(paragraph) -> tuple | None:
  """Signature of an unstyled heading (numbering depth, all bold, style) or None when it has no telling form."""
  text = paragraph.text.strip()
  if not text or len(text) > 150:
    return None
  m = _HEADING_NUM.match(text)
  depth = (m.group(1).count(".") + 1 if m.group(1) else 1) if m else None
  runs = [r for r in paragraph.runs if r.text.strip()]
  bold = bool(runs) and all(r.bold for r in runs)
  if depth is None and not bold:
    return None
  try:
    style = paragraph.style.name or ""
  except Exception:  # pylint: disable=broad-exception-caught
    style = ""
  return depth, bold, style


def _ends_pseudo_section(sig: tuple, paragraph) -> bool:
  """True when `paragraph` is a peer (or a parent) of the unstyled heading with signature `sig`."""
  other = _pseudo_heading(paragraph)
  if other is None:
    return False
  depth, bold, style = sig
  o_depth, o_bold, o_style = other
  if depth is not None:
    return o_depth is not None and o_depth <= depth and (o_bold or not bold)
  return o_bold and o_style == style and o_depth is None


def _heading_key(text: str) -> str:
  text = re.sub(r"^\s*(?:\d+(?:\.\d+)*\.?|[A-Za-z][.)])\s+", "", text or "")
  return _norm(text.rstrip(":"))


def _docx_fill_template(doc, spec: dict, notes: list, work: Path | None) -> None:
  from docx.text.paragraph import Paragraph  # pylint: disable=import-outside-toplevel

  replace = spec.get("replace") or {}
  if not isinstance(replace, dict):
    raise SpecError('"replace" must be an object of existing text -> new text')
  if replace:
    paragraphs = list(_docx_all_paragraphs(doc))
    for old, new in replace.items():
      if not str(old):
        continue
      n = sum(_docx_replace(p, str(old), _cell_text(new)) for p in paragraphs)
      if not n:
        notes.append(f"replace: '{_clip(old, 40)}' was NOT found in the template (0 replacements)")
      else:
        notes.append(f"replace: '{_clip(old, 40)}' x{n}")

  for t_i, tspec in enumerate(spec.get("tables") or [], 1):
    if not isinstance(tspec, dict):
      raise SpecError(f"tables[{t_i}] must be an object with \"index\" (or \"match\") and \"rows\" / \"cells\"")
    tables = doc.tables
    table = None
    if tspec.get("match"):
      want = _norm(tspec["match"])
      table = next((t for t in tables if t.rows and any(want in _norm(c.text) for c in t.rows[0].cells)), None)
      if table is None:
        raise SpecError(f"tables[{t_i}]: no table in the template has '{tspec['match']}' in its first row")
    else:
      idx = tspec.get("index", 0)
      if not isinstance(idx, int) or not 0 <= idx < len(tables):
        raise SpecError(f"tables[{t_i}]: index {idx!r} is out of range; the template has {len(tables)} table(s)")
      table = tables[idx]
    _, rows = _table_rows(None, tspec.get("rows"), f"tables[{t_i}]")
    free = [r for r in list(table.rows)[1:] if all(not c.text.strip() for c in r.cells)]
    for values in rows:
      row = free.pop(0) if free else table.add_row()
      cells = row.cells
      if len(values) > len(cells):
        raise SpecError(f"tables[{t_i}]: a row has {len(values)} values but the table has {len(cells)} columns")
      for cell, value in zip(cells, values):
        if value is not None:
          cell.text = _cell_text(value)
    for key, value in (tspec.get("cells") or {}).items():
      m = re.match(r"^[Rr](\d+)[Cc](\d+)$", str(key).strip())
      if not m:
        raise SpecError(f"tables[{t_i}]: cell key '{key}' must look like R2C3 (row 2, column 3, counted from 1)")
      r, c = int(m.group(1)), int(m.group(2))
      if not (1 <= r <= len(table.rows) and 1 <= c <= len(table.rows[r - 1].cells)):
        raise SpecError(f"tables[{t_i}]: {key} is outside the table ({len(table.rows)} rows)")
      table.rows[r - 1].cells[c - 1].text = _cell_text(value)
    notes.append(f"tables[{t_i}]: filled {len(rows)} row(s), {len(tspec.get('cells') or {})} cell(s)")

  sections = spec.get("sections") or {}
  if not isinstance(sections, dict):
    raise SpecError('"sections" must be an object of existing heading text -> blocks to put under it')
  body = doc.element.body
  for heading, blocks in sections.items():
    if not isinstance(blocks, list):
      blocks = [blocks]
    paragraphs = doc.paragraphs
    styled = [(p, _heading_level(p)) for p in paragraphs]
    want = _heading_key(str(heading))
    anchor = next((p for p, lvl in styled if lvl is not None and _heading_key(p.text) == want), None)
    if anchor is None:
      anchor = next((p for p, _ in styled if p.text.strip() and _heading_key(p.text) == want), None)
    if anchor is None:
      found = [_clip(p.text.strip(), 40) for p, lvl in styled if lvl is not None and p.text.strip()][:20]
      raise SpecError(
          f"sections: no heading '{heading}' in the template. Its headings are: {found or 'none (no heading styles)'}")
    level = _heading_level(anchor)
    sig = _pseudo_heading(anchor) if level is None else None
    if level is None and sig is None:
      # no heading style and no heading-like form: where the section ends cannot be told
      if spec.get("clear_sections"):
        raise SpecError(
            f"sections: '{heading}' is a plain paragraph (no heading style, numbering or bold), so where its "
            "section ends cannot be told; clear_sections was refused. Remove the old text with \"replace\" "
            "or edit the file with python_run.")
      notes.append(f"section '{_clip(heading, 30)}': plain-paragraph heading; the blocks were put right after it "
                   "and nothing was removed")
      last = anchor._p  # pylint: disable=protected-access
      for el in _docx_add_blocks(doc, blocks, notes, work):
        last.addnext(el)
        last = el
      continue
    span, node = [], anchor._p.getnext()  # pylint: disable=protected-access
    while node is not None and not node.tag.endswith("}sectPr"):
      if node.tag.endswith("}p"):
        para = Paragraph(node, doc)
        lvl = _heading_level(para)
        if lvl is not None and (level is None or lvl <= level):
          break
        if sig is not None and _ends_pseudo_section(sig, para):
          break
      span.append(node)
      node = node.getnext()
    last = anchor._p  # pylint: disable=protected-access
    if spec.get("clear_sections"):
      gone = [Paragraph(el, doc).text.strip() for el in span if el.tag.endswith("}p")]
      gone = [g for g in gone if g]
      gone_tables = sum(1 for el in span if el.tag.endswith("}tbl"))
      for el in span:
        body.remove(el)
      if gone or gone_tables:
        notes.append(
            f"section '{_clip(heading, 30)}': REMOVED {len(gone)} paragraph(s)"
            + (f" and {gone_tables} table(s)" if gone_tables else "")
            + (f" (first: '{_clip(gone[0], 50)}', last: '{_clip(gone[-1], 50)}')" if gone else ""))
    elif span:
      kept = [Paragraph(el, doc).text.strip() for el in span if el.tag.endswith("}p")]
      kept = [k for k in kept if k]
      tables_kept = sum(1 for el in span if el.tag.endswith("}tbl"))
      if kept or tables_kept:
        notes.append(
            f"section '{_clip(heading, 30)}': kept {len(kept)} existing paragraph(s)"
            + (f" and {tables_kept} table(s)" if tables_kept else "")
            + (f" (first: '{_clip(kept[0], 50)}')" if kept else "")
            + "; set \"clear_sections\": true to replace them")
      last = span[-1]
    for el in _docx_add_blocks(doc, blocks, notes, work):
      last.addnext(el)
      last = el


def _docx_page_field(paragraph, prefix: str) -> None:
  from docx.oxml import OxmlElement  # pylint: disable=import-outside-toplevel
  from docx.oxml.ns import qn  # pylint: disable=import-outside-toplevel
  paragraph.add_run(prefix)
  fld = OxmlElement("w:fldSimple")
  fld.set(qn("w:instr"), "PAGE")
  run = OxmlElement("w:r")
  text = OxmlElement("w:t")
  text.text = "1"
  run.append(text)
  fld.append(run)
  paragraph._p.append(fld)  # pylint: disable=protected-access


def _build_docx(spec: Any, template: bytes | None = None, work: Path | None = None) -> tuple[bytes, list]:
  import docx  # pylint: disable=import-outside-toplevel
  notes: list = []
  blocks = _blocks_of(spec, "docx")
  spec = spec if isinstance(spec, dict) else {}
  if template is not None:
    try:
      doc = docx.Document(io.BytesIO(template))
    except Exception as exc:  # pylint: disable=broad-exception-caught
      raise SpecError(f"the template is not a readable .docx: {type(exc).__name__}: {_clip(exc, 160)}") from None
    _docx_fill_template(doc, spec, notes, work)
  else:
    doc = docx.Document()
    if not blocks and not spec.get("title"):
      raise SpecError('the .docx spec has no "blocks"')
    for key in ("replace", "sections", "tables"):
      if spec.get(key):
        raise SpecError(f'"{key}" fills an existing document: pass "template" with it')
  title = str(spec.get("title") or "").strip()
  if title:
    doc.core_properties.title = title
    if template is None:
      try:
        doc.add_paragraph(style="Title").add_run(title)
      except KeyError:
        doc.add_paragraph().add_run(title).bold = True
  try:
    now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None, microsecond=0)
    if spec.get("author") or template is None:  # a template keeps its author unless one is given
      doc.core_properties.author = str(spec.get("author") or "")
    if template is None:
      doc.core_properties.last_modified_by = ""
    doc.core_properties.created = doc.core_properties.created if template is not None else now
    doc.core_properties.modified = now
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  _docx_add_blocks(doc, blocks, notes, work)
  section = doc.sections[0]
  if spec.get("header"):
    section.header.is_linked_to_previous = False
    paras = section.header.paragraphs
    (paras[0] if paras else section.header.add_paragraph()).text = str(spec["header"])
  page_numbers = spec.get("page_numbers", template is None)
  if spec.get("footer") or (page_numbers and template is None):
    section.footer.is_linked_to_previous = False
    paras = section.footer.paragraphs
    p = paras[0] if paras else section.footer.add_paragraph()
    p.text = str(spec.get("footer") or "")
    if page_numbers:
      _docx_page_field(p, "    Page " if spec.get("footer") else "Page ")
  buf = io.BytesIO()
  doc.save(buf)
  return buf.getvalue(), notes


# ---- pdf ----

_PDF_FONTS: dict = {}
_FONT_LOCK = threading.Lock()
_TRANSLIT = {
    "≤": "<=", "≥": ">=", "≠": "!=", "≈": "~", "→": "->", "←": "<-", "–": "-", "—": "-", "−": "-", "•": "-",
    "φ": "phi", "Φ": "Phi", "π": "pi", "Δ": "Delta", "δ": "delta", "Ω": "Ohm", "μ": "\xb5", "σ": "sigma",
    "τ": "tau", "γ": "gamma", "α": "alpha", "β": "beta", "θ": "theta", "λ": "lambda", "ρ": "rho",
    "ε": "epsilon", "η": "eta", "ω": "omega", "Σ": "Sum", "√": "sqrt", "∑": "sum", "′": "'", "″": '"',
    "‘": "'", "’": "'", "“": '"', "”": '"', "…": "...", "⁴": "^4", "⁻": "^-", "₀": "0", "₁": "1", "₂": "2",
    "₃": "3", "₄": "4", "∞": "inf", "∙": "\xb7", "⋅": "\xb7",
}


def _pdf_fonts() -> dict:
  """Registers a Unicode font family once (DejaVu, shipped with matplotlib); Helvetica otherwise."""
  with _FONT_LOCK:
    if _PDF_FONTS:
      return _PDF_FONTS
    fonts = {"body": "Helvetica", "bold": "Helvetica-Bold", "italic": "Helvetica-Oblique",
             "mono": "Courier", "unicode": False}
    try:
      import importlib.util  # pylint: disable=import-outside-toplevel
      from reportlab.pdfbase import pdfmetrics  # pylint: disable=import-outside-toplevel
      from reportlab.pdfbase.ttfonts import TTFont  # pylint: disable=import-outside-toplevel
      found = importlib.util.find_spec("matplotlib")
      base = Path(list(found.submodule_search_locations)[0]) / "mpl-data" / "fonts" / "ttf"
      names = {"body": "DejaVuSans", "bold": "DejaVuSans-Bold", "italic": "DejaVuSans-Oblique",
               "bi": "DejaVuSans-BoldOblique", "mono": "DejaVuSansMono"}
      if all((base / f"{n}.ttf").is_file() for n in names.values()):
        for n in names.values():
          pdfmetrics.registerFont(TTFont(n, str(base / f"{n}.ttf")))
        pdfmetrics.registerFontFamily(
            "DejaVuSans", normal=names["body"], bold=names["bold"], italic=names["italic"], boldItalic=names["bi"])
        fonts = {"body": names["body"], "bold": names["bold"], "italic": names["italic"],
                 "mono": names["mono"], "unicode": True}
    except Exception:  # pylint: disable=broad-exception-caught
      pass
    _PDF_FONTS.update(fonts)
    return _PDF_FONTS


def _pdf_text(text: str, fonts: dict) -> str:
  text = _XL_ILLEGAL.sub("", text).replace("\t", "    ")
  if fonts["unicode"]:
    return text
  text = "".join(_TRANSLIT.get(ch, ch) for ch in text)
  return text.encode("latin-1", "replace").decode("latin-1")


def _pdf_missing_glyphs(value: Any, fonts: dict) -> list:
  """Characters in the strings of `value` that the PDF body font cannot draw."""
  chars: set = set()

  def walk(v, depth=0):
    if isinstance(v, str):
      chars.update(c for c in v if ord(c) > 126 and not c.isspace())
    elif isinstance(v, dict) and depth < 12:
      for x in v.values():
        walk(x, depth + 1)
    elif isinstance(v, (list, tuple)) and depth < 12:
      for x in v:
        walk(x, depth + 1)

  walk(value)
  if not chars:
    return []
  if fonts.get("unicode"):
    try:
      from reportlab.pdfbase import pdfmetrics  # pylint: disable=import-outside-toplevel
      cmap = pdfmetrics.getFont(fonts["body"]).face.charToGlyph
    except Exception:  # pylint: disable=broad-exception-caught
      return []
    return sorted(c for c in chars if ord(c) not in cmap)
  out = []
  for c in chars:
    alt = _TRANSLIT.get(c, c)
    try:
      alt.encode("latin-1")
    except UnicodeEncodeError:
      out.append(c)
  return sorted(out)


def _pdf_markup(text: str, fonts: dict) -> str:
  from xml.sax.saxutils import escape  # pylint: disable=import-outside-toplevel
  out = escape(_pdf_text(text, fonts))
  out = _BOLD_RE.sub(r"<b>\1</b>", out)
  out = _ITALIC_RE.sub(r"<i>\1</i>", out)
  return out.replace("\n", "<br/>")


def _build_pdf(spec: Any, work: Path | None = None) -> tuple[bytes, list]:
  from reportlab.lib import colors, pagesizes  # pylint: disable=import-outside-toplevel
  from reportlab.lib.enums import TA_CENTER, TA_RIGHT  # pylint: disable=import-outside-toplevel
  from reportlab.lib.styles import ParagraphStyle  # pylint: disable=import-outside-toplevel
  from reportlab.platypus import (  # pylint: disable=import-outside-toplevel
      Image, PageBreak, Paragraph, Preformatted, SimpleDocTemplate, Spacer, Table, TableStyle)
  from reportlab.platypus.doctemplate import LayoutError  # pylint: disable=import-outside-toplevel

  notes: list = []
  blocks = _blocks_of(spec, "pdf")
  spec = spec if isinstance(spec, dict) else {}
  title = str(spec.get("title") or "").strip()
  if not blocks and not title:
    raise SpecError('the .pdf spec has no "blocks"')
  fonts = _pdf_fonts()
  if not fonts["unicode"]:
    notes.append("Unicode font not found: symbols outside Latin-1 were transliterated (e.g. <= for the sign)")
  missing = _pdf_missing_glyphs([spec, blocks], fonts)
  if missing:
    notes.append(f"WARNING: {len(missing)} character(s) have no glyph in the PDF font and show as boxes or '?': "
                 + " ".join(f"{c} (U+{ord(c):04X})" for c in missing[:12])
                 + ". Spell them out, or build the PDF with python_run and a font that has them.")
  sizes = {"letter": pagesizes.letter, "a4": pagesizes.A4, "a3": pagesizes.A3, "legal": pagesizes.legal,
           "tabloid": pagesizes.TABLOID}
  page = sizes.get(str(spec.get("page") or "letter").lower())
  if page is None:
    raise SpecError('"page" must be one of letter, a4, a3, legal, tabloid')
  if spec.get("landscape"):
    page = pagesizes.landscape(page)
  margin = 54.0
  avail = page[0] - 2 * margin

  body = ParagraphStyle("body", fontName=fonts["body"], fontSize=10, leading=13.5, spaceAfter=6)
  st = {
      "title": ParagraphStyle("title", parent=body, fontName=fonts["bold"], fontSize=18, leading=22, spaceAfter=12),
      "h1": ParagraphStyle("h1", parent=body, fontName=fonts["bold"], fontSize=14, leading=18, spaceBefore=10,
                           spaceAfter=6, keepWithNext=1),
      "h2": ParagraphStyle("h2", parent=body, fontName=fonts["bold"], fontSize=12, leading=15, spaceBefore=8,
                           spaceAfter=4, keepWithNext=1),
      "h3": ParagraphStyle("h3", parent=body, fontName=fonts["bold"], fontSize=10.5, leading=13.5, spaceBefore=6,
                           spaceAfter=3, keepWithNext=1),
      "bullet": ParagraphStyle("bullet", parent=body, leftIndent=16, bulletIndent=4, spaceAfter=2),
      "bullet2": ParagraphStyle("bullet2", parent=body, leftIndent=32, bulletIndent=20, spaceAfter=2),
      "caption": ParagraphStyle("caption", parent=body, fontName=fonts["italic"], fontSize=9, leading=12,
                                spaceBefore=4, spaceAfter=3, keepWithNext=1),
      "code": ParagraphStyle("code", parent=body, fontName=fonts["mono"], fontSize=8, leading=10, spaceAfter=6),
  }
  st["h4"] = st["h3"]
  align = {"center": TA_CENTER, "right": TA_RIGHT}

  def heading(kind: str, text: str):
    para = Paragraph(_pdf_markup(text, fonts), st[kind])
    para.ple_outline = (int(kind[1]) - 1, _pdf_text(text, fonts))
    return para

  def table_flowable(cols: list, rows: list):
    ncols = max(len(cols), len(rows[0]) if rows else 0)
    size = 9 if ncols <= 6 else 8 if ncols <= 9 else 7 if ncols <= 13 else 6
    cell = ParagraphStyle("cell", parent=body, fontSize=size, leading=size + 2.5, spaceAfter=0)
    num = ParagraphStyle("num", parent=cell, alignment=TA_RIGHT)
    head = ParagraphStyle("head", parent=cell, fontName=fonts["bold"])
    weights = []
    for j in range(ncols):
      longest = len(cols[j]) if j < len(cols) else 0
      for row in rows[:300]:
        longest = max(longest, min(60, len(_cell_text(row[j]))))
      weights.append(float(min(42, max(5, longest))))
    widths = [avail * w / sum(weights) for w in weights]
    data = []
    if cols:
      data.append([Paragraph(_pdf_markup(c, fonts), head) for c in cols] + [""] * (ncols - len(cols)))
    for row in rows:
      line = []
      for j, value in enumerate(row):
        text = _cell_text(value)
        is_num = isinstance(value, (int, float)) and not isinstance(value, bool)
        fits = len(text) * size * 0.55 < widths[j] - 8
        if fits and not is_num and "**" not in text and "\n" not in text:
          line.append(_pdf_text(text, fonts))
        else:
          line.append(Paragraph(_pdf_markup(text, fonts), num if is_num else cell))
      data.append(line)
    table = Table(data, colWidths=widths, repeatRows=1 if cols else 0, splitByRow=1, splitInRow=1, hAlign="LEFT")
    style = [
        ("GRID", (0, 0), (-1, -1), 0.4, colors.Color(0.55, 0.55, 0.55)),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("FONTNAME", (0, 0), (-1, -1), fonts["body"]),
        ("FONTSIZE", (0, 0), (-1, -1), size),
        ("LEFTPADDING", (0, 0), (-1, -1), 3), ("RIGHTPADDING", (0, 0), (-1, -1), 3),
        ("TOPPADDING", (0, 0), (-1, -1), 2), ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
    ]
    if cols:
      style.append(("BACKGROUND", (0, 0), (-1, 0), colors.Color(0.9, 0.9, 0.9)))
    table.setStyle(TableStyle(style))
    return table

  story: list = []
  if title:
    story.append(Paragraph(_pdf_markup(title, fonts), st["title"]))
  mono_chars = max(20, int(avail / (8 * 0.602)))
  for i, raw in enumerate(_expand_md(blocks), 1):
    kind, payload, opts = _norm_block(raw, i)
    if kind in ("h1", "h2", "h3", "h4"):
      text = _cell_text(payload).strip()
      if not text:
        raise SpecError(f"blocks[{i}]: empty heading")
      story.append(heading(kind, text))
    elif kind == "p":
      style = body
      if str(opts.get("align", "")).lower() in align or opts.get("bold") or opts.get("italic"):
        style = ParagraphStyle(
            "p", parent=body, alignment=align.get(str(opts.get("align", "")).lower(), body.alignment),
            fontName=fonts["bold"] if opts.get("bold") else fonts["italic"] if opts.get("italic") else fonts["body"])
      for chunk in re.split(r"\n\s*\n", _cell_text(payload)):
        if chunk.strip():
          story.append(Paragraph(_pdf_markup(chunk.strip("\n"), fonts), style))
    elif kind in ("bullets", "numbered"):
      counter, sub_counter = 0, 0
      for level, text, sub_kind in _list_items(payload, i, with_kind=True):
        sub_counter = sub_counter + 1 if level else 0
        if kind == "numbered" and level == 0:
          counter += 1
          mark = f"{counter}."
        elif level and (sub_kind or kind) == "numbered":
          mark = f"{sub_counter}."
        else:
          mark = "•" if fonts["unicode"] or level == 0 else "-"
        story.append(Paragraph(_pdf_markup(text, fonts), st["bullet2" if level else "bullet"], bulletText=mark))
      story.append(Spacer(1, 4))
    elif kind == "table":
      cols, rows, caption = _table_of(payload, i)
      if caption:
        story.append(Paragraph(_pdf_markup(caption, fonts), st["caption"]))
      story.append(table_flowable(cols, rows))
      story.append(Spacer(1, 8))
    elif kind == "code":
      lines = []
      for line in _pdf_text(_cell_text(payload), fonts).split("\n"):
        while len(line) > mono_chars:
          lines.append(line[:mono_chars])
          line = "  " + line[mono_chars:]
        lines.append(line)
      for start in range(0, len(lines), 60):
        story.append(Preformatted("\n".join(lines[start:start + 60]), st["code"]))
    elif kind == "image":
      if work is None:
        raise SpecError(f"blocks[{i}]: images are not available here")
      path = _local_file(work, payload, f"blocks[{i}] image")
      try:
        img = Image(str(path))
        width = opts.get("width_in")
        limit = min(avail, float(width) * 72.0) if isinstance(width, (int, float)) else avail
        img._restrictSize(limit, (page[1] - 2 * margin) * 0.8)  # pylint: disable=protected-access
      except Exception as exc:  # pylint: disable=broad-exception-caught
        raise SpecError(f"blocks[{i}]: image {payload} cannot be embedded: {type(exc).__name__}: {_clip(exc, 100)}") from None
      story.append(img)
      if opts.get("caption"):
        story.append(Paragraph(_pdf_markup(str(opts["caption"]), fonts), st["caption"]))
    elif kind == "page_break" and payload:
      story.append(PageBreak())
  if not story:
    raise SpecError("the .pdf spec produced no content")

  header = _pdf_text(str(spec.get("header") or ""), fonts)
  footer = _pdf_text(str(spec.get("footer") or ""), fonts)
  page_numbers = spec.get("page_numbers", True)

  def decorate(canvas, doc):
    canvas.saveState()
    canvas.setFont(fonts["body"], 8)
    canvas.setFillGray(0.3)
    if header:
      canvas.drawString(margin, page[1] - 34, header[:160])
    if footer:
      canvas.drawString(margin, 30, footer[:140])
    if page_numbers:
      canvas.drawRightString(page[0] - margin, 30, f"Page {doc.page}")
    canvas.restoreState()

  class _Doc(SimpleDocTemplate):
    _last_level = -1
    _seq = 0

    def afterFlowable(self, flowable):  # noqa: N802  (reportlab hook name)
      mark = getattr(flowable, "ple_outline", None)
      if mark is None:
        return
      level = max(0, min(mark[0], self._last_level + 1))
      self._last_level = level
      self._seq += 1
      key = f"h{self._seq}"
      self.canv.bookmarkPage(key)
      self.canv.addOutlineEntry(mark[1][:120], key, level=level, closed=False)

  buf = io.BytesIO()
  doc = _Doc(buf, pagesize=page, leftMargin=margin, rightMargin=margin, topMargin=margin, bottomMargin=margin,
             title=_pdf_text(title, fonts) or None, author=_pdf_text(str(spec.get("author") or ""), fonts) or None)
  try:
    doc.build(story, onFirstPage=decorate, onLaterPages=decorate)
  except LayoutError as exc:
    raise SpecError(
        "the PDF cannot be laid out: a block is too large for one page (usually a table cell with very long "
        f"text or an oversized image). Split it. Detail: {_clip(' '.join(str(exc).split()), 160)}") from None
  return buf.getvalue(), notes


# ---- pptx ----


def _build_pptx(spec: Any) -> tuple[bytes, list]:
  from pptx import Presentation  # pylint: disable=import-outside-toplevel
  from pptx.util import Inches, Pt  # pylint: disable=import-outside-toplevel
  if not isinstance(spec, dict) or not isinstance(spec.get("slides"), list) or not spec["slides"]:
    raise SpecError('a .pptx spec is {"slides": [{"title": "...", "bullets": [...], "table": {...}, "notes": "..."}]}')
  prs = Presentation()
  for i, sl in enumerate(spec["slides"], 1):
    if not isinstance(sl, dict):
      raise SpecError(f"slides[{i}] must be an object")
    bullets = _list_items(sl.get("bullets") or [], i) if sl.get("bullets") else []
    if sl.get("text"):
      bullets = [(0, line) for line in str(sl["text"]).split("\n") if line.strip()] + bullets
    table = sl.get("table")
    if table is not None:
      layout = prs.slide_layouts[5]
    elif bullets:
      layout = prs.slide_layouts[1]
    else:
      layout = prs.slide_layouts[0]
    slide = prs.slides.add_slide(layout)
    if slide.shapes.title is not None:
      slide.shapes.title.text = str(sl.get("title") or "")
    if table is None and not bullets and sl.get("subtitle") and len(slide.placeholders) > 1:
      slide.placeholders[1].text = str(sl["subtitle"])
    top = Inches(1.5)
    if bullets:
      if table is None:
        frame = slide.placeholders[1].text_frame
      else:
        frame = slide.shapes.add_textbox(Inches(0.5), top, Inches(9), Inches(1.5)).text_frame
        frame.word_wrap = True
        top = Inches(3.1)
      for k, (level, text) in enumerate(bullets):
        para = frame.paragraphs[0] if k == 0 else frame.add_paragraph()
        para.text = text
        para.level = level
    if table is not None:
      cols, rows, _ = _table_of(table, i)
      width = max(len(cols), len(rows[0]) if rows else 0)
      n_rows = len(rows) + (1 if cols else 0)
      shape = slide.shapes.add_table(n_rows, width, Inches(0.5), top, Inches(9), Inches(0.35) * n_rows)
      grid = shape.table
      offset = 0
      if cols:
        for j, text in enumerate(cols):
          grid.cell(0, j).text = text
        offset = 1
      for r, values in enumerate(rows):
        for j, value in enumerate(values):
          cell = grid.cell(r + offset, j)
          cell.text = _cell_text(value)
          for para in cell.text_frame.paragraphs:
            for run in para.runs:
              run.font.size = Pt(11)
    if sl.get("notes"):
      slide.notes_slide.notes_text_frame.text = str(sl["notes"])
  buf = io.BytesIO()
  prs.save(buf)
  return buf.getvalue(), []


# --------------------------------------------------------------------------
# zip building and layout comparison
# --------------------------------------------------------------------------


def _is_junk(name: str) -> bool:
  base = name.rstrip("/").rsplit("/", 1)[-1]
  return name.startswith("__MACOSX/") or "/__MACOSX/" in name or base.lower() in _OS_JUNK_NAMES or base.startswith("._")


def _zip_name(raw: Any, i: int) -> str:
  if not isinstance(raw, str) or not raw.strip():
    raise SpecError(f"members[{i}] needs a \"name\": its path inside the zip")
  name = raw.strip().replace("\\", "/")
  while name.startswith("./"):
    name = name[2:]
  if name.startswith("/") or re.match(r"^[A-Za-z]:", name):
    raise SpecError(f"members[{i}]: '{raw}' is an absolute name; give the path inside the zip (no leading /)")
  parts = name.split("/")
  if any(p in ("", ".", "..") for p in parts):
    raise SpecError(f"members[{i}]: '{raw}' has an empty, '.' or '..' segment")
  if any(ord(c) < 32 or ord(c) == 127 for c in name):
    raise SpecError(f"members[{i}]: control character in the name")
  return name


def build_zip_bytes(members: list, keep_order: bool = False, dir_entries: bool = False) -> bytes:
  """Deterministic zip of [(name, bytes)]: fixed timestamps and modes, DEFLATE, sorted names."""
  items = list(members) if keep_order else sorted(members, key=lambda m: m[0])
  buf = io.BytesIO()
  with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
    made = set()
    for name, data in items:
      if dir_entries:
        parts = name.split("/")[:-1]
        for k in range(1, len(parts) + 1):
          d = "/".join(parts[:k]) + "/"
          if d not in made:
            made.add(d)
            info = zipfile.ZipInfo(d, date_time=ZIP_EPOCH)
            info.create_system = 3
            info.external_attr = (0o40755 << 16) | 0x10
            zf.writestr(info, b"")
      info = zipfile.ZipInfo(name, date_time=ZIP_EPOCH)
      info.create_system = 3
      info.external_attr = 0o100644 << 16
      info.compress_type = zipfile.ZIP_DEFLATED
      zf.writestr(info, data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=6)
  return buf.getvalue()


def _template_stem(name: str) -> str:
  base = name.rsplit("/", 1)[-1]
  stem, _, ext = base.rpartition(".")
  if not stem:
    stem, ext = base, ""
  return _norm(re.sub(r"[\s_.-]+", " ", _TEMPLATE_TOKEN.sub(" ", stem))) + "." + ext.lower()


def compare_layout(ours: list, wanted: list, folder: bool = False) -> dict:
  """Compares zip member names with a reference layout.

  Returns {"matched": n, "missing": [name], "misplaced": [(wanted, ours, why)],
  "extra": [name], "renamed": [(wanted, ours)]}. Matching order: exact name,
  letter case, basename, template-stem ("x_template.xlsx" ~ "x.xlsx"),
  same name with another extension.
  """
  want = []
  for w in wanted:
    w = str(w).replace("\\", "/").lstrip("/")
    base = w.rsplit("/", 1)[-1]
    if not w or w.endswith("/") or _is_junk(w) or base in (".keep", ".gitkeep"):
      continue
    if folder and base.lower().startswith("readme"):
      continue
    want.append(w)
  left = list(dict.fromkeys(ours))
  out = {"matched": 0, "missing": [], "misplaced": [], "extra": [], "renamed": []}
  pending = []
  for w in want:
    if w in left:
      left.remove(w)
      out["matched"] += 1
    else:
      pending.append(w)

  def take(test, why, into):
    nonlocal pending
    rest = []
    for w in pending:
      hit = next((o for o in left if test(w, o)), None)
      if hit is None:
        rest.append(w)
      else:
        left.remove(hit)
        if into == "renamed":
          out["renamed"].append((w, hit))
          out["matched"] += 1
        else:
          out["misplaced"].append((w, hit, why))
    pending = rest

  base = lambda n: n.rsplit("/", 1)[-1]  # noqa: E731
  stem = lambda n: base(n).rpartition(".")[0] or base(n)  # noqa: E731
  take(lambda w, o: w.casefold() == o.casefold(), "letter case differs", "misplaced")
  take(lambda w, o: base(w) == base(o), "folder differs", "misplaced")
  take(lambda w, o: base(w).casefold() == base(o).casefold(), "folder and letter case differ", "misplaced")
  take(lambda w, o: "template" in base(w).lower() and _template_stem(w) == _template_stem(o)
       and posixpath.dirname(w) == posixpath.dirname(o), "", "renamed")
  take(lambda w, o: posixpath.dirname(w).casefold() == posixpath.dirname(o).casefold()
       and stem(w).casefold() == stem(o).casefold(), "extension differs", "misplaced")
  out["missing"] = pending
  out["extra"] = left
  return out


# --------------------------------------------------------------------------
# path discipline
# --------------------------------------------------------------------------


def _clean_path(ctx, raw: Any) -> str:
  """Absolute, normalised task-container path; raises SpecError for paths that zero a task."""
  if not isinstance(raw, str) or not raw:
    raise SpecError("path must be a non-empty string")
  if raw != raw.strip():
    raise SpecError(f"path {raw!r} has leading or trailing whitespace: give the exact path")
  if "\\" in raw:
    raise SpecError(f"path {raw!r} contains a backslash: use forward slashes")
  if any(ord(c) < 32 or ord(c) == 127 for c in raw):
    raise SpecError("path contains a control character")
  try:
    raw.encode("utf-8")
  except UnicodeEncodeError:
    raise SpecError("path is not valid UTF-8") from None
  if raw.startswith("~"):
    raise SpecError("path must be absolute or relative to the task working directory (no ~)")
  if raw.endswith("/"):
    raise SpecError(f"path {raw!r} names a directory: give the file path")
  full = raw if raw.startswith("/") else posixpath.join(str(ctx.workdir or "/"), raw)
  parts = full.split("/")
  if ".." in parts:
    raise SpecError(f"path {raw!r} contains '..': give the real path")
  parts = [p for p in parts if p not in ("", ".")]
  if not parts:
    raise SpecError("path names no file")
  for part in parts:
    if part != part.strip():
      raise SpecError(f"path segment {part!r} has leading or trailing spaces")
  full = "/" + "/".join(parts)
  if len(parts) > 60 or len(full.encode("utf-8")) > 1000 or len(parts[-1].encode("utf-8")) > 255:
    raise SpecError("path is too long or too deep for the artifact export (64 folders, 1,024 bytes, 255-byte name)")
  return full


def _contract_paths(ctx) -> list:
  """[(id, absolute path, is_dir)] of the contract's deliverables."""
  out = []
  try:
    deliverables = ctx.state.contract.get("deliverables") or []
  except Exception:  # pylint: disable=broad-exception-caught
    return out
  for d in deliverables:
    if not isinstance(d, dict) or not isinstance(d.get("path"), str) or not d["path"].strip():
      continue
    p = d["path"].strip()
    kind = str(d.get("kind") or "").lower()
    is_dir = kind == "dir" or p.endswith("/")
    if not p.startswith("/"):
      p = posixpath.join(str(ctx.workdir or "/"), p)
    p = posixpath.normpath(p)
    if not is_dir and kind not in ("file", "zip") and not fmt_of(p):
      is_dir = None  # no extension and not declared a file: may be a folder
    out.append((str(d.get("id") or ""), p, is_dir, d))
  return out


def _stem_ext(path: str) -> tuple[str, str]:
  base = posixpath.basename(path)
  if "." in base.lstrip("."):
    stem, ext = base.rsplit(".", 1)
    return posixpath.join(posixpath.dirname(path), stem), ext
  return path, ""


def _contract_relation(ctx, path: str) -> dict:
  """How `path` relates to the contract: exact | in_dir | is_dir | case | ext | near | none | empty."""
  items = _contract_paths(ctx)
  if not items:
    return {"kind": "empty"}
  for did, p, is_dir, d in items:
    if path == p:
      return {"kind": "is_dir" if is_dir else "exact", "path": p, "id": did, "deliverable": d}
  for did, p, is_dir, d in items:
    if is_dir is not False and path.startswith(p.rstrip("/") + "/"):
      return {"kind": "in_dir", "path": p, "id": did, "deliverable": d}
  fold = path.casefold()
  for did, p, is_dir, d in items:
    if not is_dir and fold == p.casefold():
      return {"kind": "case", "path": p, "id": did}
    if is_dir and fold.startswith(p.rstrip("/").casefold() + "/"):
      return {"kind": "case", "path": p.rstrip("/") + path[len(p.rstrip("/")):], "id": did}
  stem, ext = _stem_ext(path)
  for did, p, is_dir, d in items:
    if is_dir:
      continue
    c_stem, c_ext = _stem_ext(p)
    if stem.casefold() == c_stem.casefold() and ext.casefold() != c_ext.casefold():
      return {"kind": "ext", "path": p, "id": did}
  squash = re.sub(r"[^a-z0-9/]", "", fold)
  for did, p, is_dir, d in items:
    if not is_dir and squash == re.sub(r"[^a-z0-9/]", "", p.casefold()):
      return {"kind": "near", "path": p, "id": did}
  return {"kind": "none", "paths": [p for _, p, _, _ in items]}


def _in_harness_dir(ctx, path: str) -> str | None:
  for cand in (getattr(ctx.state, "task_workdir", ""), getattr(ctx.cfg, "task_workdir", "")):
    cand = str(cand or "").rstrip("/")
    if cand and (path == cand or path.startswith(cand + "/")):
      return cand
  return None


# extensions that name the same content in another spelling or a format this tool converts to
_EXT_FAMILIES = ({"yml", "yaml"}, {"jpg", "jpeg"}, {"htm", "html"}, {"tif", "tiff"},
                 {"md", "markdown", "txt", "docx", "pdf"}, {"csv", "tsv", "xlsx"})


def _convertible(a: str, b: str) -> bool:
  a, b = a.casefold(), b.casefold()
  return any(a in fam and b in fam for fam in _EXT_FAMILIES)


async def _resolve_target(ctx, raw: Any, tool: str, force: bool = False) -> tuple[str, dict, list]:
  """(absolute path, contract relation, notes); raises SpecError for refused paths."""
  path = _clean_path(ctx, raw)
  notes: list = []
  harness_dir = _in_harness_dir(ctx, path)
  if harness_dir:
    raise SpecError(
        f"{path} is inside {harness_dir}, the harness's own working folder: graders never read it. "
        "Write the deliverable to the exact path the brief names.")
  rel = _contract_relation(ctx, path)
  kind = rel["kind"]
  if kind == "is_dir":
    raise SpecError(f"{path} is a contracted deliverable FOLDER: write a file inside it, e.g. {path}/<name>")
  if kind == "case":
    raise SpecError(
        f"{path} differs only by letter case from the contracted deliverable path {rel['path']}. "
        f"Deliverable paths are immutable: write to {rel['path']} exactly.")
  if kind == "ext":
    refuse = False
    if not force and _convertible(_stem_ext(path)[1], _stem_ext(rel["path"])[1]):
      try:
        refuse = not await ctx.io.stat(rel["path"])
      except Exception as exc:  # pylint: disable=broad-exception-caught
        if _is_cancel(exc):
          raise
    if refuse:
      raise SpecError(
          f"{path} differs only by extension from the contracted deliverable path {rel['path']}, which does not "
          f"exist yet. Write {rel['path']} in that format first. If the brief really names both files, pass "
          "\"force\": true.")
    notes.append(
        f"WARNING: {path} differs only by extension from the contracted deliverable {rel['path']}. It was written "
        f"as asked (a sibling file); graders read {rel['path']}: make sure that file is right too.")
  if kind == "near":
    notes.append(
        f"WARNING: {path} is not the contracted path but looks like a misspelling of {rel['path']}. "
        "It was written as asked; graders read only the contracted path.")
  elif kind in ("none", "empty"):
    parts = path.split("/")[:-1]
    idx = max((i for i, p in enumerate(parts) if p.casefold() in _OUTPUT_LIKE), default=-1)
    output_like = idx > 0 and kind == "empty"
    if idx > 0 and kind == "none":
      try:
        st = await ctx.io.stat("/".join(parts[: idx + 1]))
        output_like = bool(st and st.get("is_dir"))
      except Exception as exc:  # pylint: disable=broad-exception-caught
        if _is_cancel(exc):
          raise
    if kind == "none" and not output_like:
      notes.append(
          f"WARNING: {path} is NOT a deliverable path of the contract ({', '.join(rel['paths'][:6])}"
          f"{', ...' if len(rel['paths']) > 6 else ''}) and is not inside a deliverable folder. It was written "
          "as asked, but graders read only the paths the brief names: do not leave helper files beside them.")
    elif kind == "none":
      notes.append("this path is not listed in the contract (it is inside an output folder)")
    elif not output_like:
      notes.append("no contract yet: make sure this is exactly the path the brief names")
  return path, rel, notes


async def _siblings(ctx, path: str) -> tuple[str | None, bool]:
  """(a sibling whose name differs from `path` only by letter case, `path` is a dangling link)."""
  parent, base = posixpath.dirname(path), posixpath.basename(path)
  try:
    entries = await ctx.io.find(parent, max_depth=1, limit=4000)
  except Exception as exc:  # pylint: disable=broad-exception-caught
    if _is_cancel(exc):
      raise
    return None, False
  clash, dangling = None, False
  for entry in entries or []:
    name = str(entry.get("path") or "").rstrip("/")
    if not name:
      continue
    if not name.startswith("/"):
      name = posixpath.join(parent, name)
    if posixpath.dirname(name) == parent:
      other = posixpath.basename(name)
      if other == base:
        dangling = entry.get("type") == "l"
      elif other.casefold() == base.casefold():
        clash = clash or name
  return clash, dangling


# --------------------------------------------------------------------------
# publish: backup, write, read back, record
# --------------------------------------------------------------------------


def _deliverable_id(rel: dict | None) -> str | None:
  return (rel or {}).get("id") or None


def _status_key(ctx, path: str) -> str:
  """Key of `path` in `state.deliverable_status`: the contract's own spelling when it is contracted."""
  for _, p, _, d in _contract_paths(ctx):
    if p == path:
      return d["path"]
  return path


def _record(ctx, path: str, result: dict) -> None:
  try:
    key = _status_key(ctx, path)
    entry = dict(ctx.state.deliverable_status.get(key) or {})
    entry.update({
        "exists": bool(result.get("exists")), "size": int(result.get("size") or 0),
        "sha256": result.get("sha256") or "",
        "parsed_ok": None if result.get("parsed_ok") is None else bool(result.get("parsed_ok")),
        "summary": _clip(result.get("summary") or "", 400), "format": result.get("format") or "",
        "problems": [_clip(p, 200) for p in (result.get("problems") or [])[:8]], "t": _elapsed(ctx),
    })
    if entry["exists"] and not result.get("is_dir"):
      entry.update({"is_file": True, "is_dir": False})
    ctx.state.deliverable_status[key] = entry
    ctx.state.save()
  except Exception as exc:  # pylint: disable=broad-exception-caught
    if _is_cancel(exc):
      raise


def _write_local(path: Path, data: bytes) -> None:
  path.parent.mkdir(parents=True, exist_ok=True)
  path.write_bytes(data)


async def _backup_existing(ctx, path: str, st: dict, notes: list) -> bytes | None:
  """Returns the bytes at `path` (to put back if the write fails); keeps a local copy of a file this run did
  not write, before it is replaced."""
  size = int(st.get("size") or 0)
  if size <= 0:
    return None
  ours = _cache(ctx)["written"].get(path) == size
  if size > (FULL_READBACK if ours else MAX_BACKUP):
    if not ours:
      notes.append(f"the existing file ({size:,} B) is too large to back up locally")
    return None
  try:
    old = await ctx.io.read_bytes(path)
  except Exception as exc:  # pylint: disable=broad-exception-caught
    if _is_cancel(exc):
      raise
    notes.append(f"the existing file could not be read for a backup ({type(exc).__name__})")
    return None
  if ours and _cache(ctx)["sha"].get(path) == _sha(old):
    return old  # the file this module wrote last time: no local copy needed
  backup_dir = Path(ctx.state.work) / "backup"
  try:
    used = sum(f.stat().st_size for f in backup_dir.glob("*") if f.is_file()) if backup_dir.is_dir() else 0
  except OSError:
    used = 0
  if used + size > BACKUP_BUDGET:
    notes.append("the existing file was not backed up (local backup budget used)")
    return old
  name = f"{_sha(old)[:10]}_{posixpath.basename(path)}"
  dest = backup_dir / name
  try:
    if not dest.exists():
      await asyncio.to_thread(_write_local, dest, old)
    _cache(ctx)["originals"].setdefault(path, dest)
    notes.append(f"the file that was there ({size:,} B) is kept as a local backup: {dest}")
  except OSError as exc:
    notes.append(f"the existing file could not be backed up locally ({exc.__class__.__name__})")
  return old


async def _publish(ctx, path: str, data: bytes, notes: list, *, tool: str, rel: dict | None = None,
                   force: bool = False, overwrite_ok: bool = False) -> ToolResult:
  """Format check, backup, write, read back, record. Returns the receipt or an error."""
  fmt = fmt_of(path)
  did = _deliverable_id(rel)
  if not data:
    return _err("nothing to write: the content is empty (0 bytes)")
  if len(data) > MAX_DELIVERABLE:
    ctx.state.failure("writing", "format_unwritable", deliverable=did, tool=tool, note="over 95 MiB")
    return _err(f"the file is {len(data):,} B: over the 95 MiB limit for one deliverable file. Nothing was written.")
  ok, summary, problems = await asyncio.to_thread(structural_digest, fmt, data)
  if not ok and not force:
    ctx.state.failure("writing", "deliverable_unparseable", deliverable=did, tool=tool,
                      note=f"pre-write check: {fmt}")
    ctx.state.event("write", path=_state_digest(path), bytes=len(data), fmt=fmt, ok=False, stage="precheck")
    return _err(
        f"NOT written: the bytes for {path} do not read as .{fmt or 'that format'}: "
        + _clip("; ".join(problems) or summary, 700)
        + ". The file that is at that path (if any) was left untouched. Fix the content, or pass "
        "\"force\": true only if you are sure the format is right.")
  sha = _sha(data)
  lock = _cache(ctx)["locks"].setdefault(path, asyncio.Lock())
  async with lock:
    try:
      st = await ctx.io.stat(path)
    except Exception as exc:  # pylint: disable=broad-exception-caught
      if _is_cancel(exc):
        raise
      st = None
    if st and st.get("is_dir") and not st.get("is_link"):
      return _err(f"{path} is an existing directory: give a file path inside it")
    clash, is_link = None, bool(st and st.get("is_link"))
    if st is None:
      clash, is_link = await _siblings(ctx, path)
    prev = None
    if (st and not is_link and st.get("is_file", True) and int(st.get("size") or 0) > 0 and not force
        and not overwrite_ok and path not in _cache(ctx)["written"]
        and (rel or {}).get("kind") not in ("exact", "in_dir")):
      ctx.state.failure("writing", "deliverable_path_wrong", deliverable=did, tool=tool, note="would overwrite")
      return _err(
          f"NOT written: {path} already exists ({int(st.get('size') or 0):,} B), this run did not write it and it "
          "is not a contracted deliverable: it may be a project or input file. Write to the deliverable path the "
          "brief names, or pass \"force\": true if replacing this file is really wanted (a local backup is kept).")
    if is_link:  # write_file follows links: the deliverable must be a regular file at this path
      try:
        await ctx.io.sh(f"rm -f -- {shlex.quote(path)}")
        notes.append("a symbolic link was at that path: it was replaced by a regular file")
      except Exception as exc:  # pylint: disable=broad-exception-caught
        if _is_cancel(exc):
          raise
    elif st and st.get("is_file", True):
      prev = await _backup_existing(ctx, path, st, notes)
    if st is None:
      if clash:
        if (rel or {}).get("kind") == "exact":
          notes.append(
              f"WARNING: {clash} exists and differs from this deliverable only by letter case: two such "
              "files make the task ungradable; remove the wrong one")
        else:
          ctx.state.failure("writing", "deliverable_path_wrong", deliverable=did, tool=tool, note="case clash")
          return _err(
              f"NOT written: {clash} already exists and differs from {path} only by letter case. Two files "
              f"that differ only by case make the task ungradable: write to {clash} or to another name.")
    back_sha, back, error = "", None, ""
    for attempt in (1, 2):
      try:
        await ctx.io.write_bytes(path, data, verify=False)
      except Exception as exc:  # pylint: disable=broad-exception-caught
        if _is_cancel(exc):
          raise
        error = f"write failed: {type(exc).__name__}: {_clip(exc, 200)}"
        continue
      try:
        if len(data) <= FULL_READBACK:
          back = await ctx.io.read_bytes(path)
          back_sha = _sha(back)
        else:
          back = None
          back_sha = (await ctx.io.sha256(path)) or ""
          if not back_sha:
            st2 = await ctx.io.stat(path)
            back_sha = sha if st2 and int(st2.get("size") or -1) == len(data) else ""
      except Exception as exc:  # pylint: disable=broad-exception-caught
        if _is_cancel(exc):
          raise
        error = f"read-back failed: {type(exc).__name__}: {_clip(exc, 200)}"
        back_sha = ""
        continue
      if back_sha == sha:
        error = ""
        break
      error = (f"the bytes read back from the task container differ from the bytes written "
               f"(wrote {len(data):,} B sha256 {sha[:12]}, read {len(back) if back is not None else '?'} B "
               f"sha256 {back_sha[:12] or '?'})")
    if error:
      ctx.state.failure("writing", "deliverable_unparseable" if back_sha else "tool_call_error",
                        deliverable=did, tool=tool, note=_clip(error.split(":")[0], 80), attempt=2)
      ctx.state.event("write", path=_state_digest(path), bytes=len(data), fmt=fmt, ok=False, stage="readback")
      restored = False
      if prev is not None:  # put the previous bytes back rather than leave a cut file
        try:
          await ctx.io.write_bytes(path, prev, verify=False)
          restored = _sha(await ctx.io.read_bytes(path)) == _sha(prev)
        except Exception as exc:  # pylint: disable=broad-exception-caught
          if _is_cancel(exc):
            raise
      if restored:
        p_ok, p_sum, p_prob = await asyncio.to_thread(structural_digest, fmt, prev)
        _record(ctx, path, {"exists": True, "size": len(prev), "sha256": _sha(prev), "parsed_ok": p_ok,
                            "summary": p_sum, "format": fmt,
                            "problems": ["the last write failed: this is the previous version, put back"] + p_prob})
      elif back_sha or st:
        _record(ctx, path, {"exists": True, "size": len(back) if back is not None else 0, "sha256": back_sha,
                            "parsed_ok": False, "summary": "unverified write: " + _clip(error, 200), "format": fmt,
                            "problems": ["unverified write: " + _clip(error, 200)]})
      return _err(f"{path}: {error} after 2 attempts. "
                  + ("The previous file was put back. " if restored else "")
                  + "The deliverable is NOT verified: check it and write it again.")
  result = {"path": path, "exists": True, "size": len(data), "sha256": sha, "format": fmt, "parsed_ok": ok,
            "summary": summary, "problems": problems}
  _cache(ctx)["written"][path] = len(data)
  _cache(ctx)["sha"][path] = sha
  _record(ctx, path, result)
  ctx.state.event("write", path=_state_digest(path), bytes=len(data), fmt=fmt, ok=ok)
  if not ok:
    ctx.state.failure("writing", "deliverable_unparseable", deliverable=did, tool=tool, note=f"forced: {fmt}")
  loud = [n for n in notes if n.startswith("WARNING")]
  quiet = [n for n in notes if not n.startswith("WARNING")]
  lines = list(loud)
  lines.append(f"wrote {path}  {len(data):,} B  sha256 {sha[:12]}  (read back and "
               + ("parsed" if ok else "NOT PARSEABLE") + ")")
  lines.append(_clip(summary, 1400))
  if not ok:
    lines.append("NOT VERIFIED (forced): " + _clip("; ".join(problems), 600))
  elif problems:
    lines.append("check: " + _clip("; ".join(_clip(p, 260) for p in problems[:6]), 1200))
  if quiet:
    lines.append("notes: " + _clip("; ".join(_clip(n, 260) for n in quiet[:8]), 1400))
  return ToolResult(text="\n".join(lines), ok=True)


# --------------------------------------------------------------------------
# verify_file (programmatic API) and check_deliverable
# --------------------------------------------------------------------------


def _tracked(ctx, path: str) -> bool:
  if path in ctx.state.deliverable_status or path in _cache(ctx)["written"]:
    return True
  return _contract_relation(ctx, path)["kind"] in ("exact", "in_dir")


async def verify_file(ctx, path: str) -> dict:
  """Reads `path` back from the task container and parses it with the right library.

  Returns {"path", "exists", "size", "sha256", "format", "parsed_ok", "summary",
  "problems"}; a directory adds "is_dir": True and "files": [{"path", "size"}].
  Never raises for a missing or unreadable path. Updates
  `state.deliverable_status` for contracted (or already tracked) paths.
  """
  path = str(path or "")
  if path and not path.startswith("/"):
    path = posixpath.normpath(posixpath.join(str(ctx.workdir or "/"), path))
  out = {"path": path, "exists": False, "size": 0, "sha256": "", "format": fmt_of(path), "parsed_ok": False,
         "summary": "", "problems": []}
  if not path or ctx.io is None:
    out["problems"].append("no path given" if not path else "task IO is not available")
    out["summary"] = out["problems"][0]
    return out
  try:
    st = await ctx.io.stat(path)
    if not st:
      out["summary"] = "missing"
      out["problems"].append("file does not exist")
    elif st.get("is_dir"):
      entries = await ctx.io.find(path, max_depth=FIND_DEPTH, limit=5000)
      files = []
      for e in entries or []:
        if e.get("type") in ("f", "l", None):
          p = str(e.get("path") or "")
          p = p if p.startswith("/") else posixpath.join(path, p)
          if p != path and not _is_junk(p):
            files.append({"path": p, "size": int(e.get("size") or 0), "type": e.get("type") or "f"})
      files.sort(key=lambda f: f["path"])
      real = [f for f in files if posixpath.basename(f["path"]) not in (".keep", ".gitkeep")]
      out.update(exists=True, is_dir=True, format="dir", files=files, size=sum(f["size"] for f in files),
                 parsed_ok=bool(real))
      shown = ", ".join(f"{posixpath.relpath(f['path'], path)} ({f['size']:,} B)" for f in real[:40])
      out["summary"] = f"dir: {len(real)} file(s), {out['size']:,} B" + (f": {shown}" if shown else "") + (
          f", +{len(real) - 40} more" if len(real) > 40 else "")
      if not real:
        out["problems"].append("directory holds no deliverable files")
      if getattr(entries, "truncated", False):
        out["problems"].append(f"the folder listing was cut at {len(entries):,} entries: files beyond it were not "
                               "checked")
      links = [f["path"] for f in files if f["type"] == "l"]
      if links:
        out["problems"].append(f"symbolic link(s) inside: {', '.join(links[:3])} (graders copy regular files only)")
      folded: dict = {}
      for f in real:
        key = f["path"].casefold()
        if key in folded:
          out["problems"].append(f"paths differ only by letter case: {folded[key]} / {f['path']}")
        folded[key] = f["path"]
      empty = [posixpath.basename(f["path"]) for f in real if f["size"] == 0]
      if empty:
        out["problems"].append("empty file(s): " + ", ".join(empty[:5]))
    else:
      size = int(st.get("size") or 0)
      out.update(exists=True, size=size)
      if st.get("is_link"):
        out["problems"].append("path is a symbolic link: graders copy regular files only")
      if size == 0:
        out["summary"] = "empty file (0 bytes)"
        out["problems"].append("file is empty (0 bytes)")
      elif size > MAX_PARSE:
        out["sha256"] = (await ctx.io.sha256(path)) or ""
        out["parsed_ok"] = True
        out["summary"] = f"{out['format'] or 'file'}: {size:,} B, too large to parse here"
        out["problems"].append("not parsed: larger than the verification limit")
      else:
        data = await ctx.io.read_bytes(path)
        out["size"] = len(data)
        out["sha256"] = _sha(data)
        ok, summary, problems = await asyncio.to_thread(structural_digest, out["format"], data)
        out.update(parsed_ok=ok, summary=summary)
        out["problems"] += problems
      if size > MAX_DELIVERABLE:
        out["problems"].append("over the 95 MiB limit for one deliverable file")
  except Exception as exc:  # pylint: disable=broad-exception-caught
    if _is_cancel(exc):
      raise
    # an I/O failure (timeout, bridge error) says nothing about the file's format: no parse verdict
    out["parsed_ok"] = None
    out["problems"].append(f"could not be read: {type(exc).__name__}: {_clip(exc, 200)}")
    out["summary"] = out["summary"] or "could not be read back (not checked)"
  try:
    if not out.get("is_dir") and _tracked(ctx, path):
      _record(ctx, path, out)
  except Exception as exc:  # pylint: disable=broad-exception-caught
    if _is_cancel(exc):
      raise
  return out


async def _check_deliverable(ctx, args: dict) -> ToolResult:
  raw = args.get("path")
  if not isinstance(raw, str) or not raw.strip():
    return _err("check_deliverable needs \"path\"")
  path = raw.strip()
  if not path.startswith("/"):
    path = posixpath.normpath(posixpath.join(str(ctx.workdir or "/"), path))
  res = await verify_file(ctx, path)
  rel = _contract_relation(ctx, path)
  kind = rel["kind"]
  if kind in ("exact", "in_dir", "is_dir"):
    where = f"contract: deliverable {rel.get('id') or ''}".rstrip()
  elif kind in ("case", "ext", "near"):
    where = f"contract: NOT a contracted path; the contracted path is {rel['path']}"
  elif kind == "none":
    where = "contract: not a contracted path"
  else:
    where = "contract: none yet"
  if not res["exists"]:
    return ToolResult(text=f"error: {path} does not exist ({where})", ok=False)
  lines = []
  if res.get("is_dir"):
    lines.append(f"{path}/  {res['summary']}  ({where})")
    for f in [f for f in res["files"] if posixpath.basename(f["path"]) not in (".keep", ".gitkeep")][:20]:
      sub = await verify_file(ctx, f["path"])
      mark = "not checked (could not be read)" if sub["parsed_ok"] is None else (
          "ok" if sub["parsed_ok"] else "NOT PARSEABLE")
      lines.append(f"- {posixpath.relpath(f['path'], path)}: {mark}; {_clip(sub['summary'], 300)}"
                   + (f"; check: {_clip('; '.join(sub['problems'][:3]), 300)}" if sub["problems"] else ""))
  else:
    mark = "NOT CHECKED (could not be read back)" if res["parsed_ok"] is None else (
        "parsed ok" if res["parsed_ok"] else "NOT PARSEABLE")
    lines.append(f"{path}  {res['size']:,} B  sha256 {res['sha256'][:12]}  {mark}  ({where})")
    lines.append(_clip(res["summary"], 1400))
  if res["problems"]:
    lines.append("check: " + _clip("; ".join(_clip(p, 260) for p in res["problems"][:8]), 1500))
  ok = bool(res["parsed_ok"])
  ctx.state.event("check", path=_state_digest(path), bytes=res["size"], fmt=res["format"], ok=ok)
  return ToolResult(text="\n".join(lines), ok=True)


# --------------------------------------------------------------------------
# tool handlers
# --------------------------------------------------------------------------


def _given(value: Any) -> bool:
  return value is not None and value != "" and value != {} and value != []


def _flag(value: Any) -> bool:
  if isinstance(value, str):
    return value.strip().lower() in ("1", "true", "yes", "on")
  return bool(value)


def _as_object(value: Any, what: str) -> Any:
  if isinstance(value, str):
    try:
      return json.loads(value)
    except ValueError:
      raise SpecError(f"{what} must be a JSON object, not a string that is not JSON") from None
  return value


async def _read_template(ctx, raw: Any, target: str, notes: list, from_original: bool = False) -> bytes:
  """The template's bytes. With template == target the file as it is now in the task container (earlier
  fills and edits are kept); `from_original` starts again from the local backup of the file as it was
  before this run first replaced it, and says loudly what that discards."""
  path = _clean_path(ctx, raw)
  fmt = fmt_of(path)
  if path == target and from_original:
    original = _cache(ctx)["originals"].get(path)
    if original is not None and Path(original).is_file():
      notes.append(
          f"WARNING: template = the file as it was before this run first replaced it (local backup {original}): "
          f"everything written to {target} since then is DISCARDED unless this spec writes it again")
      data = await asyncio.to_thread(Path(original).read_bytes)
      if fmt in ("xlsx", "xlsm") and len(data) > MAX_XLSX_TEMPLATE:
        raise SpecError(_big_template(path, len(data)))
      return data
    notes.append("from_original: no earlier version of this file was kept, so the current file is the template")
  try:
    st = await ctx.io.stat(path)
  except Exception as exc:  # pylint: disable=broad-exception-caught
    if _is_cancel(exc):
      raise
    st = None
  if fmt in ("xlsx", "xlsm") and st and int(st.get("size") or 0) > MAX_XLSX_TEMPLATE:
    raise SpecError(_big_template(path, int(st["size"])))
  try:
    data = await ctx.io.read_bytes(path)
  except Exception as exc:  # pylint: disable=broad-exception-caught
    if _is_cancel(exc):
      raise
    raise SpecError(f"template {path} cannot be read from the task container: {_clip(exc, 160)}") from None
  if not data:
    raise SpecError(f"template {path} is empty")
  if fmt in ("xlsx", "xlsm") and len(data) > MAX_XLSX_TEMPLATE:
    raise SpecError(_big_template(path, len(data)))
  if path == target and path in _cache(ctx)["written"]:
    if _cache(ctx)["sha"].get(path) == _sha(data):
      notes.append("template = the current file, with this run's earlier writes: rows are added to what is "
                   "there (pass \"from_original\": true to start again from the file as it was before)")
    else:
      notes.append("template = the current file, which was changed since this tool last wrote it: those "
                   "changes are kept")
  return data


def _big_template(path: str, size: int) -> str:
  return (f"template {path} is {size:,} B: over the {MAX_XLSX_TEMPLATE // MIB} MiB limit for filling an .xlsx "
          "here (it needs about 100x its size in memory). Fill it with python_run (openpyxl, or edit the "
          "sheet XML directly) and publish it with from_local.")


async def _write_deliverable(ctx, args: dict) -> ToolResult:
  tool = "write_deliverable"
  if ctx.io is None:
    return _err("the task container is not reachable (no task IO)")
  content, spec, from_local = args.get("content"), args.get("spec"), args.get("from_local")
  modes = [name for name, v in (("content", content), ("spec", spec), ("from_local", from_local)) if _given(v)]
  if len(modes) != 1:
    return _err("give exactly one of content (text), spec (structured build) or from_local (a file from the "
                f"work dir); got {modes or 'none'}")
  mode = modes[0]
  try:
    path, rel, notes = await _resolve_target(ctx, args.get("path"), tool, force=_flag(args.get("force")))
  except SpecError as exc:
    ctx.state.failure("writing", "deliverable_path_wrong", tool=tool, note="path refused")
    return _err(str(exc))
  fmt = fmt_of(path)
  template = args.get("template")
  try:
    if _given(template) and (mode == "from_local" or fmt not in ("xlsx", "xlsm", "docx") or (
        mode == "content" and fmt != "docx")):
      raise SpecError("template is used with spec for .xlsx and .docx only. For other formats read the template, "
                      "then write content, or edit it with python_run and publish with from_local.")
    if mode == "content" and fmt in ("docx", "pdf") and isinstance(content, str):
      mode, spec = "spec", {"blocks": [{"md": content}]}  # Markdown text -> real headings, lists, tables
      notes.append(f"the text was read as Markdown and built into a real .{fmt}")
    if mode == "content":
      data, more = await asyncio.to_thread(_build_text, fmt, content, _flag(args.get("allow_ragged")))
    elif mode == "from_local":
      local = _local_file(Path(ctx.state.work), from_local)
      size = local.stat().st_size
      if size > MAX_DELIVERABLE:
        raise SpecError(f"{from_local} is {size:,} B: over the 95 MiB limit for one deliverable file")
      data, more = await asyncio.to_thread(local.read_bytes), []
      if local.suffix.lower().lstrip(".") != fmt:
        more.append(f"the local file is {local.suffix or 'without extension'} but the deliverable is "
                    f".{fmt or '(none)'}")
    else:
      spec = _as_object(spec, "spec")
      tpl = await _read_template(ctx, template, path, notes, _flag(args.get("from_original"))) if _given(
          template) else None
      work = Path(ctx.state.work)
      if fmt in ("xlsx", "xlsm"):
        if fmt == "xlsm" and tpl is None:
          raise SpecError(".xlsm needs a macro-enabled template: pass template, or write .xlsx")
        data, more = await asyncio.to_thread(_build_xlsx, spec, tpl, fmt == "xlsm")
      elif fmt == "docx":
        data, more = await asyncio.to_thread(_build_docx, spec, tpl, work)
      elif fmt == "pdf":
        data, more = await asyncio.to_thread(_build_pdf, spec, work)
      elif fmt == "pptx":
        data, more = await asyncio.to_thread(_build_pptx, spec)
      elif fmt in ("csv", "tsv"):
        data, more = await asyncio.to_thread(_build_csv, fmt, spec)
      elif fmt in ("json", "geojson", "yaml", "yml"):
        data, more = await asyncio.to_thread(_build_text, fmt, spec, False)
      else:
        ctx.state.failure("writing", "format_unwritable", deliverable=_deliverable_id(rel), tool=tool,
                          note=f"no spec builder: {fmt}")
        raise SpecError(
            f"spec builds .xlsx, .docx, .pdf, .pptx, .csv, .json and .yaml. For .{fmt or '(no extension)'} pass "
            "content (text formats), or build the file with python_run and publish it with from_local.")
    notes += more
  except SpecError as exc:
    return _err(str(exc))
  except Exception as exc:  # pylint: disable=broad-exception-caught
    if _is_cancel(exc):
      raise
    ctx.state.failure("writing", "format_unwritable", deliverable=_deliverable_id(rel), tool=tool,
                      note=f"{fmt}: {type(exc).__name__}")
    return _err(f"could not build the .{fmt} file: {type(exc).__name__}: {_clip(exc, 300)}. Nothing was written.")
  overwrite_ok = _given(template) and _clean_path(ctx, template) == path
  return await _publish(ctx, path, data, notes, tool=tool, rel=rel, force=_flag(args.get("force")),
                        overwrite_ok=overwrite_ok)


async def _layout_names(ctx, raw: Any) -> tuple[list, bool, bool, str]:
  """(member names, is_folder, has_dir_entries, label) of a layout reference in the task container."""
  path = _clean_path(ctx, str(raw).rstrip("/") if isinstance(raw, str) and len(raw) > 1 else raw)
  try:
    st = await ctx.io.stat(path)
  except Exception as exc:  # pylint: disable=broad-exception-caught
    if _is_cancel(exc):
      raise
    st = None
  if not st:
    raise SpecError(f"layout_from {path} does not exist in the task container")
  if st.get("is_dir"):
    entries = await ctx.io.find(path, max_depth=FIND_DEPTH, limit=10000)
    if getattr(entries, "truncated", False):
      raise SpecError(f"layout_from {path}: the folder listing was cut at {len(entries):,} entries, so the layout "
                      "is not known in full. Give a smaller folder or an example zip.")
    names = []
    for e in entries or []:
      if e.get("type") in ("f", None):
        p = str(e.get("path") or "")
        p = p if p.startswith("/") else posixpath.join(path, p)
        if p.startswith(path + "/"):
          names.append(p[len(path) + 1:])
    return sorted(names), True, False, f"folder {path}"
  data = await ctx.io.read_bytes(path)
  try:
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
      infos = zf.infolist()
  except zipfile.BadZipFile:
    raise SpecError(f"layout_from {path} is neither a folder nor a zip archive") from None
  return ([i.filename for i in infos if not i.is_dir()], False, any(i.is_dir() for i in infos), f"zip {path}")


async def _make_zip(ctx, args: dict) -> ToolResult:
  tool = "make_zip"
  if ctx.io is None:
    return _err("the task container is not reachable (no task IO)")
  try:
    path, rel, notes = await _resolve_target(ctx, args.get("path"), tool, force=_flag(args.get("force")))
  except SpecError as exc:
    ctx.state.failure("writing", "deliverable_path_wrong", tool=tool, note="path refused")
    return _err(str(exc))
  try:
    members = _as_object(args.get("members"), "members")
    if not isinstance(members, list) or not members:
      raise SpecError('members must be a non-empty list of {"name": ..., "from_local" | "from_task" | "content": ...}')
    work = Path(ctx.state.work)
    items: list = []
    for i, m in enumerate(members, 1):
      if not isinstance(m, dict):
        raise SpecError(f"members[{i}] must be an object")
      sources = [k for k in ("from_local", "from_task", "content") if _given(m.get(k))]
      if len(sources) != 1:
        raise SpecError(f"members[{i}] needs exactly one of from_local, from_task, content")
      src = sources[0]
      if src == "content":
        name = _zip_name(m.get("name"), i)
        data, more = await asyncio.to_thread(_build_text, fmt_of(name), m["content"], _flag(m.get("allow_ragged")))
        notes += [f"{name}: {n}" for n in more]
        items.append((name, data))
      elif src == "from_local":
        local = Path(str(m["from_local"]).strip())
        local = local if local.is_absolute() else work / local
        if local.is_dir():
          base, work_real = local.resolve(), work.resolve()
          if base != work_real and work_real not in base.parents:
            raise SpecError(f"members[{i}]: folder {m['from_local']} is outside the work dir")
          found = sorted(p for p in base.rglob("*") if p.is_file())
          if not found:
            raise SpecError(f"members[{i}]: folder {m['from_local']} is empty")
          prefix = str(m.get("name") or "").strip().strip("/")
          for f in found:
            real = _local_file(work, str(f), f"members[{i}] from_local")
            inner = f.relative_to(base).as_posix()
            items.append((_zip_name(f"{prefix}/{inner}" if prefix else inner, i),
                          await asyncio.to_thread(real.read_bytes)))
        else:
          real = _local_file(work, m["from_local"], f"members[{i}] from_local")
          items.append((_zip_name(m.get("name") or real.name, i), await asyncio.to_thread(real.read_bytes)))
      else:
        src_path = _clean_path(ctx, str(m["from_task"]).rstrip("/") or "/")
        st = await ctx.io.stat(src_path)
        if not st:
          raise SpecError(f"members[{i}]: {src_path} does not exist in the task container")
        if st.get("is_dir"):
          prefix = str(m.get("name") or "").strip().strip("/")
          entries = await ctx.io.find(src_path, max_depth=FIND_DEPTH, limit=10000)
          if getattr(entries, "truncated", False) or getattr(entries, "error", ""):
            raise SpecError(
                f"members[{i}]: the listing of {src_path} was cut at {len(entries):,} entries"
                + (f" ({entries.error})" if getattr(entries, "error", "") else "")
                + ", so the zip would silently lack files. Zip it in parts (several from_task members for its "
                "subfolders), or build the zip with python_run and publish it with from_local.")
          for e in sorted(entries or [], key=lambda e: str(e.get("path"))):
            p = str(e.get("path") or "")
            p = p if p.startswith("/") else posixpath.join(src_path, p)
            if e.get("type") not in ("f", None) or not p.startswith(src_path + "/") or p == path:
              continue
            inner = p[len(src_path) + 1:]
            items.append((_zip_name(f"{prefix}/{inner}" if prefix else inner, i), await ctx.io.read_bytes(p)))
        else:
          items.append((_zip_name(m.get("name") or posixpath.basename(src_path), i),
                        await ctx.io.read_bytes(src_path)))
    dropped = [n for n, _ in items if _is_junk(n)]
    items = [(n, d) for n, d in items if not _is_junk(n)]
    if dropped:
      notes.append(f"dropped OS metadata member(s): {', '.join(dropped[:5])}")
    if not items:
      raise SpecError("the zip would have no members")
    seen: dict = {}
    for name, _ in items:
      key = name.casefold()
      if key in seen:
        raise SpecError(
            f"duplicate member name: '{name}'" if seen[key] == name else
            f"member names differ only by letter case: '{seen[key]}' and '{name}'")
      seen[key] = name
    total = sum(len(d) for _, d in items)
    if total > 4 * MAX_DELIVERABLE:
      raise SpecError(f"members total {total:,} B: too large for one zip deliverable")

    names = [n for n, _ in items]
    dir_entries, label, wanted, folder = False, "", None, False
    if _given(args.get("layout_from")):
      wanted, folder, dir_entries, label = await _layout_names(ctx, args.get("layout_from"))
    else:
      layout = ((rel or {}).get("deliverable") or {}).get("layout") or []
      contract_names = [str(x.get("member")) for x in layout if isinstance(x, dict) and x.get("member")]
      if contract_names:
        wanted, label = contract_names, "the contract's layout"
    if wanted is not None:
      cmp = compare_layout(names, wanted, folder=folder)
      faults = [f"'{w}' is missing" for w in cmp["missing"]]
      faults += [f"'{w}' expected but the zip has '{o}' ({why})" for w, o, why in cmp["misplaced"]]
      line = (f"layout vs {label}: {cmp['matched']} matched, {len(cmp['missing'])} missing, "
              f"{len(cmp['misplaced'])} misnamed, {len(cmp['extra'])} extra")
      if cmp["renamed"]:
        line += "; template names matched: " + ", ".join(f"{w} -> {o}" for w, o in cmp["renamed"][:5])
      if cmp["extra"]:
        line += "; extra: " + ", ".join(cmp["extra"][:8])
      if faults and not _flag(args.get("allow_missing")):
        ctx.state.failure("writing", "deliverable_path_wrong", deliverable=_deliverable_id(rel), tool=tool,
                          note="zip layout mismatch")
        return _err(
            f"NOT written: the zip does not match {label}: " + _clip("; ".join(faults), 900)
            + f". ({line}.) Name the members exactly as the layout does, or pass \"allow_missing\": true "
            "if the brief really wants a different set.")
      notes.append(line + (("; NOT matching: " + _clip("; ".join(faults), 400)) if faults else ""))
    data = await asyncio.to_thread(build_zip_bytes, items, _flag(args.get("keep_order")), dir_entries)
  except SpecError as exc:
    return _err(str(exc))
  except Exception as exc:  # pylint: disable=broad-exception-caught
    if _is_cancel(exc):
      raise
    ctx.state.failure("writing", "tool_call_error", deliverable=_deliverable_id(rel), tool=tool,
                      note=type(exc).__name__)
    return _err(f"could not build the zip: {type(exc).__name__}: {_clip(exc, 300)}. Nothing was written.")
  return await _publish(ctx, path, data, notes, tool=tool, rel=rel, force=_flag(args.get("force")))


def _guard(fn, tool: str):
  async def handler(ctx, args):
    _ENV_CTX["ctx"] = ctx  # child processes (the IFC probe) get TMPDIR/HOME in this run's work dir
    try:
      return await fn(ctx, args if isinstance(args, dict) else {})
    except asyncio.CancelledError:
      raise
    except Exception as exc:  # pylint: disable=broad-exception-caught
      if _is_cancel(exc):
        raise
      try:
        ctx.state.failure("writing", "tool_call_error", tool=tool, note=type(exc).__name__)
      except Exception:  # pylint: disable=broad-exception-caught
        pass
      return _err(f"{tool} failed: {type(exc).__name__}: {_clip(exc, 300)}")
  return handler


WRITE_DESCRIPTION = (
    "Create or replace a deliverable file in the task container, then read it back and parse it. "
    "Give the exact path the brief names and exactly one of: content = the file's text (md txt csv json yaml "
    "xml html py ...; validated before writing; for .docx and .pdf give Markdown and it becomes real headings, "
    "lists and tables); spec = a structured build chosen by the extension (.xlsx sheets, .docx/.pdf blocks, "
    ".pptx slides, .csv columns+rows, .json/.yaml document); from_local = a file a python_run script wrote "
    "under its work dir, e.g. out/model.ifc (use it for IFC, DXF, images and anything bespoke). template "
    "(.xlsx and .docx only) names an existing file in the task container to fill, so that its sheets, headers "
    "and styles survive. Returns a short receipt: size, sha256 and a structural digest (sheets and cell counts, "
    "headings and tables, pages, zip members ...). A reply that starts with error: means nothing usable was "
    "written.")

SPEC_DESCRIPTION = (
    'xlsx: {"sheets":[{"name":"Sheet name","columns":["A","B"],"rows":[[1,"x"]],"cells":{"H2":"=F2/G2"},'
    '"cached":{"H2":0.5},"number_formats":{"F":"0.00"},"widths":{"A":30},"freeze":"A2"}],'
    '"defined_names":{"Total":"\'Sheet name\'!$B$9"}}: JSON numbers become numeric cells, strings starting with = '
    "become formulas (give their computed values in cached so value readers see them). With template: sheets are "
    "matched by name, rows go under the template's header row (matched to its column names), cells fill A1 "
    'addresses. docx/pdf: {"title":"..","header":"..","footer":"..","blocks":[{"h1":".."},{"h2":".."},{"p":".."},'
    '{"bullets":[".."]},{"numbered":[".."]},{"table":{"columns":[".."],"rows":[[..]],"caption":".."}},'
    '{"code":".."},{"image":"out/fig.png"},{"page_break":true}]}; docx with template also takes '
    '"replace":{"old":"new"}, "sections":{"Existing heading":[blocks]}, "tables":[{"index":0,"rows":[[..]]}]. '
    'pptx: {"slides":[{"title":"..","bullets":[".."],"table":{..},"notes":".."}]}. csv: {"columns":[..],"rows":[[..]]}. '
    "json/yaml: the document itself.")

ZIP_DESCRIPTION = (
    "Build a zip deliverable deterministically (sorted members, fixed timestamps, no directory entries, no OS "
    "metadata), write it, read it back and check every member parses. members: list of "
    '{"name":"path/inside/zip","from_local":"out/x.xlsx"} | {"name":..,"from_task":"/abs/path/in/task/container"} '
    '| {"name":..,"content":"text"}; from_local/from_task may be a folder (name is then the prefix inside the '
    "zip). layout_from: a folder or an example zip in the task container whose member names the zip must match; "
    "missing or misnamed members are an error unless allow_missing is true.")


def specs(ctx) -> list:  # pylint: disable=unused-argument
  """The writing tools: write_deliverable and make_zip (WRITE), check_deliverable (READ)."""
  return [
      ToolSpec(
          name="write_deliverable",
          description=WRITE_DESCRIPTION,
          parameters=params(
              ["path"],
              path="string: the deliverable path exactly as the brief writes it (absolute, or relative to the "
                   "task working directory)",
              content="string: the whole text of the file (Markdown for .docx and .pdf)",
              spec={"type": "object", "description": SPEC_DESCRIPTION},
              from_local="string: path of a file under the python_run work dir, e.g. out/model.ifc",
              template="string: path of an existing .xlsx/.docx in the task container to fill",
              allow_ragged="boolean: csv only: write rows with different column counts as they are",
              from_original="boolean: with template = path: start again from the file as it was before "
                            "this run first replaced it (discards earlier writes)",
              force="boolean: publish even when the format check fails, or replace an existing file that is "
                    "not a deliverable (last resort)",
          ),
          handler=_guard(_write_deliverable, "write_deliverable"),
          access=WRITE,
      ),
      ToolSpec(
          name="make_zip",
          description=ZIP_DESCRIPTION,
          parameters=params(
              ["path", "members"],
              path="string: path of the zip deliverable exactly as the brief writes it",
              members={"type": "array", "items": {"type": "object", "properties": {
                  "name": {"type": "string", "description": "path inside the zip, forward slashes"},
                  "from_local": {"type": "string", "description": "file or folder under the python_run work dir"},
                  "from_task": {"type": "string", "description": "absolute path of a file or folder in the task container"},
                  "content": {"type": "string", "description": "text content of the member"},
              }}, "description": "the zip members; each has exactly one source"},
              layout_from="string: folder or example zip in the task container whose layout the zip must match",
              keep_order="boolean: keep the given member order instead of sorting by name",
              allow_missing="boolean: accept a zip that lacks members of the layout",
              force="boolean: publish even when a member fails its format check (last resort)",
          ),
          handler=_guard(_make_zip, "make_zip"),
          access=WRITE,
      ),
      ToolSpec(
          name="check_deliverable",
          description=(
              "Read a file (or every file of a folder) back from the task container and parse it with the "
              "library for its format. Reports size, sha256, whether it parses, a structural digest and "
              "anything a grader may trip on. Use it after editing a deliverable with bash or python_run."),
          parameters=params(["path"], path="string: file or folder in the task container"),
          handler=_guard(_check_deliverable, "check_deliverable"),
          access=READ,
      ),
  ]
