# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""Programmatic linters: the checks that gate `done`.

  run_linters(ctx, quick=False, budget_sec=120) -> list[issue]
  path_check(ctx, budget_sec=20) -> list[issue]       close-time subset, never raises
  render_issues(issues, max_chars=4000) -> str        "PASS" when empty
  specs(ctx) -> [lint]                                 the model-facing tool (READ)

An issue is `{id, severity: blocker|major|minor, deliverable, location, problem,
fix, source: "lint", category}` with `category` one of
`state.FAILURE_CATEGORIES`. Ids are L1, L2, ... ordered by severity.

Checks (each isolated: a crashing check becomes a `minor` note):
  a paths      existence, identity, symlinks, near-miss names
  b parse      every deliverable (and zip member) re-opens; zip layout
  c template   structure of the named template survives in the deliverable
  d unfinished placeholders, TODO, spreadsheet error values, NaN / None
  e cells      empty required cells, numbers stored as text, glued units
  f contents   `required_contents` names are present
  g ledger     red rows, unchecked hard constraints, unrecorded checks
  h totals     total / subtotal rows equal the sum of the rows above
  i numbers    ledger numbers that appear in no deliverable
  j objective  objective evaluated against the naive compliant baseline
  k hygiene    stray files, symlinks, case twins, huge files in deliverable folders
  l apps       app actions confirmed by a read-back
  m units      one quantity carried in two units; mixed unit systems

`quick=True` runs a, b and g only. Nothing here depends on which task is
running; every heuristic is generic and conservative.
"""

from __future__ import annotations

import asyncio
import bisect
import collections
import csv
import dataclasses
import hashlib
import io as io_mod
import json
import math
import posixpath
import re
import shutil
import threading
import time
import zipfile
from pathlib import Path

from harness import state as state_mod
from harness import tooling

SEVERITIES = ("blocker", "major", "minor")
MAX_PARSE_BYTES = 60 << 20
MAX_DXF_BYTES = 20 << 20  # ezdxf builds the whole drawing in memory: larger drawings get no content checks
MAX_FILE_BYTES = 95 << 20  # graders drop files over 95 MiB
MAX_FILES = 2000
MAX_ISSUES = 40
TEXT_CAP = 3_000_000
_SHEET_FORMATS = ("xlsx", "xlsm", "xltx", "xltm")
_TEXT_FORMATS = ("md", "markdown", "txt", "text", "rst", "log", "xml", "html", "htm", "yaml", "yml", "toml",
                 "ini", "cfg", "tex", "eml", "ifc", "svg", "inp", "idf", "geojson", "kml")
_CODE_FORMATS = ("py", "sh", "js", "ts", "c", "cc", "cpp", "h", "hh", "java", "m", "r", "ipynb")
_JUNK_NAME = re.compile(
    r"^(~\$.*|\.~lock\..*#|.*\.(tmp|temp|bak|swp|swo|pyc|pyo|orig|rej)|.*~|\.DS_Store|Thumbs\.db|"
    r"desktop\.ini|__pycache__|\.ipynb_checkpoints|nohup\.out|core)$", re.I)
_HARNESS_NAMES = ("contract.json", "plan.md", "ledger.json", "notebook.md", "state.json", "events.jsonl",
                  "usage.jsonl", "failures.jsonl", "trajectory.json")
# names of working copies a run leaves beside its deliverables (report_draft_v1.md, scratch.xlsx, debug.png)
_WORK_NAME = re.compile(r"(?:^|[_\-. ])(?:draft|scratch|debug|tmp|temp|test|old|copy|backup|wip|working|notes?|"
                        r"check|trial)(?:[_\-. \d(]|$)", re.I)
_SCRIPT_EXT = ("py", "sh", "ipynb", "bat", "ps1", "log", "lock")  # helpers: flagged softly, they can be legitimate


def _reraise_cancel(exc: BaseException) -> None:
  if isinstance(exc, asyncio.CancelledError):
    raise exc
  try:
    import taskbridge  # pylint: disable=import-outside-toplevel
    if isinstance(exc, taskbridge.Cancelled):
      raise exc
  except ImportError:
    if type(exc).__name__ == "Cancelled":
      raise exc


def _is_cancel(exc: BaseException) -> bool:
  try:
    _reraise_cancel(exc)
  except BaseException:  # pylint: disable=broad-exception-caught
    return True
  return False


def _issue(severity: str, problem: str, fix: str = "", deliverable: str = "", location: str = "",
           category: str = "requirement_omitted") -> dict:
  if category not in state_mod.FAILURE_CATEGORIES:
    category = "tool_call_error"
  return {
      "id": "", "severity": severity if severity in SEVERITIES else "minor", "deliverable": deliverable or "",
      "location": location or "", "problem": " ".join(str(problem).split())[:700],
      "fix": " ".join(str(fix).split())[:400], "source": "lint", "category": category,
  }


def _cut(text, n: int) -> str:
  text = " ".join(str(text if text is not None else "").split())
  return text if len(text) <= n else text[:max(1, n - 1)].rstrip() + "…"


def _more(items: list, n: int, sep: str = ", ") -> str:
  items = [str(i) for i in items]
  return sep.join(items[:n]) + (f" (+{len(items) - n} more)" if len(items) > n else "")


def _blank(v) -> bool:
  return v is None or (isinstance(v, str) and not v.strip())


_NUM_CLEAN = re.compile(r"^\(?[-+]?[$€£]?\s*[-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:[eE][-+]?\d+)?\s*%?\)?$")


def _num(v):
  """float for a number or a purely numeric string ("1,234.50", "$12", "(5)", "3%"); else None."""
  if isinstance(v, bool) or v is None:
    return None
  if isinstance(v, (int, float)):
    f = float(v)
    return f if math.isfinite(f) else None
  if not isinstance(v, str):
    return None
  t = v.strip().replace("−", "-")
  if not t or len(t) > 40 or not _NUM_CLEAN.match(t):
    return None
  neg = t.startswith("(") and t.endswith(")")
  t = re.sub(r"[()$€£,%\s]", "", t)
  try:
    f = float(t)
  except ValueError:
    return None
  if not math.isfinite(f):
    return None
  return -f if neg else f


_GLUED = re.compile(r"^\s*[-+]?\d[\d,]*(?:\.\d+)?\s*([A-Za-zµμΩ°%][\w/²³·.\-^°]*(?:\s?/\s?[A-Za-z][\w²³]*)?)\s*$")


def _glued(v) -> bool:
  """A number with a known unit token glued on ('12.5 kN', '30m'); '2x150' or '3/4' are not."""
  m = _GLUED.match(v) if isinstance(v, str) else None
  return bool(m) and _unit_key(m.group(1)) in _UNIT_DIM


def _col_letter(c: int) -> str:
  """0-based column index -> spreadsheet letters."""
  out = ""
  c += 1
  while c:
    c, rem = divmod(c - 1, 26)
    out = chr(65 + rem) + out
  return out


def _norm(text) -> str:
  return re.sub(r"[^a-z0-9]+", "", str(text).lower())


def _squash(text) -> str:
  return " ".join(str(text).split())


# --------------------------------------------------------------------------
# local document model
# --------------------------------------------------------------------------

@dataclasses.dataclass
class _Sheet:
  name: str
  rows: list
  kind: str = "sheet"  # sheet | csv | table
  uncached: list = dataclasses.field(default_factory=list)  # (r, c) formula cells without a cached value
  filled: set = dataclasses.field(default_factory=set)  # (r, c) cells filled from a merged range
  formulas: int = 0

  def addr(self, r: int, c: int) -> str:
    if self.kind == "table":
      return f"{self.name} row {r + 1} col {c + 1}"
    return f"{self.name}!{_col_letter(c)}{r + 1}"


@dataclasses.dataclass
class _Doc:
  label: str
  fmt: str
  text: str = ""
  sheets: list = dataclasses.field(default_factory=list)
  names: list = dataclasses.field(default_factory=list)  # sheet names, defined names, layers, keys, members
  headings: list = dataclasses.field(default_factory=list)
  defined: list = dataclasses.field(default_factory=list)
  obj: object = None  # parsed JSON
  error: str = ""
  handled: bool = False
  size: int = 0
  sha256: str = ""
  local: str = ""
  fetch_error: str = ""  # the file could not be fetched / read in time: its content is NOT checked
  note: str = ""  # content checks skipped on purpose (size cap)


def _parse_xlsx(local: Path, doc: _Doc) -> None:
  import openpyxl  # pylint: disable=import-outside-toplevel
  big = doc.size > (4 << 20)
  wb = openpyxl.load_workbook(str(local), data_only=False, read_only=big)
  grids: dict = {}
  try:
    for ws in wb.worksheets[:40]:
      rows = []
      for r, row in enumerate(ws.iter_rows(values_only=True)):
        if r >= 3000:
          break
        rows.append(list(row[:120]))
      sheet = _Sheet(name=ws.title, rows=rows)
      if not big:
        try:
          for rng in list(ws.merged_cells.ranges)[:500]:
            r0, c0 = rng.min_row - 1, rng.min_col - 1
            if r0 >= len(rows) or c0 >= len(rows[r0]):
              continue
            anchor = rows[r0][c0]
            if _blank(anchor):
              continue
            for r in range(r0, min(rng.max_row, len(rows))):
              for c in range(c0, min(rng.max_col, len(rows[r]))):
                if (r, c) != (r0, c0) and _blank(rows[r][c]):
                  rows[r][c] = anchor
                  sheet.filled.add((r, c))
        except Exception:  # pylint: disable=broad-exception-caught
          pass
      grids[ws.title] = sheet
      doc.sheets.append(sheet)
    try:
      doc.defined = [str(k) for k in wb.defined_names.keys()]  # openpyxl >= 3.1: dict-like
    except Exception:  # pylint: disable=broad-exception-caught
      try:
        doc.defined = [str(d.name) for d in wb.defined_names.definedName]
      except Exception:  # pylint: disable=broad-exception-caught
        doc.defined = []
  finally:
    wb.close()
  formula_cells = []
  for sheet in doc.sheets:
    for r, row in enumerate(sheet.rows):
      for c, v in enumerate(row):
        if isinstance(v, str) and v.startswith("=") and len(v) > 1 and (r, c) not in sheet.filled:
          formula_cells.append((sheet, r, c))
  if formula_cells:
    cached_wb = openpyxl.load_workbook(str(local), data_only=True, read_only=True)
    try:
      cached: dict = {}
      for ws in cached_wb.worksheets[:40]:
        rows = []
        for r, row in enumerate(ws.iter_rows(values_only=True)):
          if r >= 3000:
            break
          rows.append(list(row[:120]))
        cached[ws.title] = rows
    finally:
      cached_wb.close()
    for sheet, r, c in formula_cells:
      rows = cached.get(sheet.name) or []
      val = rows[r][c] if r < len(rows) and c < len(rows[r]) else None
      sheet.formulas += 1
      if val is None:
        sheet.uncached.append((r, c))
      sheet.rows[r][c] = val
  doc.names = [s.name for s in doc.sheets] + doc.defined
  parts = []
  budget = TEXT_CAP
  for sheet in doc.sheets:
    parts.append(f"## Sheet: {sheet.name}")
    for row in sheet.rows:
      cells = ["" if v is None else str(v) for v in row]
      while cells and not cells[-1]:
        cells.pop()
      if cells:
        line = " | ".join(cells)
        budget -= len(line)
        if budget < 0:
          break
        parts.append(line)
  doc.text = "\n".join(parts)
  doc.handled = True


def _parse_csv(local: Path, doc: _Doc) -> None:
  raw = local.read_bytes()[:TEXT_CAP * 2]
  text = raw.decode("utf-8-sig", "replace")
  delim = "\t" if doc.fmt == "tsv" else ","
  if doc.fmt != "tsv":
    head = text[:4000]
    counts = {d: head.count(d) for d in (",", ";", "\t", "|")}
    best = max(counts, key=counts.get)
    if counts[best] > 0 and counts[best] > counts[","] * 2:
      delim = best
  rows = []
  for i, row in enumerate(csv.reader(io_mod.StringIO(text), delimiter=delim)):
    if i >= 20000:
      break
    rows.append([c if c != "" else None for c in row[:200]])
  if not any(any(not _blank(c) for c in r) for r in rows):
    doc.error = "no rows"
  doc.sheets = [_Sheet(name=posixpath.basename(doc.label.split("!")[-1]) or "csv", rows=rows, kind="csv")]
  doc.text = text[:TEXT_CAP]
  doc.handled = True


def _md_tables(text: str) -> list:
  tables, cur = [], []
  for line in text.splitlines():
    s = line.strip()
    if s.startswith("|") and s.count("|") >= 2:
      cells = [c.strip() for c in s.strip("|").split("|")]
      if all(re.fullmatch(r":?-{2,}:?", c or "--") for c in cells):
        continue
      cur.append([c if c else None for c in cells])
    else:
      if len(cur) >= 2:
        tables.append(cur)
      cur = []
  if len(cur) >= 2:
    tables.append(cur)
  return [_Sheet(name=f"table {i + 1}", rows=rows, kind="table") for i, rows in enumerate(tables[:60])]


def _parse_text(local: Path, doc: _Doc) -> None:
  raw = local.read_bytes()[:TEXT_CAP * 2]
  if b"\x00" in raw[:4000]:
    doc.handled = False
    return
  text = raw.decode("utf-8-sig", "replace")[:TEXT_CAP]
  doc.text = text
  if doc.fmt in ("md", "markdown", "txt", "text", "rst", ""):
    doc.headings = [re.sub(r"^#{1,6}\s*", "", ln).strip().rstrip("#").strip()
                    for ln in text.splitlines() if re.match(r"^#{1,6}\s+\S", ln)][:400]
    doc.sheets = _md_tables(text)
  if doc.fmt == "py":
    try:
      compile(text, doc.label, "exec")
    except SyntaxError as exc:
      doc.error = f"Python syntax error at line {exc.lineno}: {exc.msg}"
    except ValueError as exc:
      doc.error = f"Python source error: {exc}"
  elif doc.fmt == "ifc" and "ISO-10303-21" not in text[:200]:
    doc.error = "not an IFC STEP file (no ISO-10303-21 header)"
  elif not text.strip():
    doc.error = "file holds only whitespace"
  doc.handled = True


def _json_keys(obj, prefix: str = "", depth: int = 0, out: list | None = None) -> list:
  out = [] if out is None else out
  if depth > 4 or len(out) > 3000:
    return out
  if isinstance(obj, dict):
    for k, v in obj.items():
      path = f"{prefix}.{k}" if prefix else str(k)
      out.append(path)
      _json_keys(v, path, depth + 1, out)
  elif isinstance(obj, list) and obj:
    _json_keys(obj[0], prefix + "[]", depth + 1, out)
  return out


def _parse_json(local: Path, doc: _Doc) -> None:
  text = local.read_bytes().decode("utf-8-sig", "replace")
  doc.text = text[:TEXT_CAP]
  doc.handled = True

  def bad_constant(name):
    raise ValueError(f"non-standard JSON constant {name}")

  try:
    doc.obj = json.loads(text, parse_constant=bad_constant)
  except ValueError as exc:
    doc.error = f"invalid JSON: {str(exc)[:160]}"
    return
  doc.names = _json_keys(doc.obj)


def _parse_docx(local: Path, doc: _Doc) -> None:
  import docx  # pylint: disable=import-outside-toplevel
  d = docx.Document(str(local))
  parts = []
  for p in d.paragraphs:
    t = p.text.strip()
    if not t:
      continue
    style = ""
    try:
      style = (p.style.name or "") if p.style is not None else ""
    except Exception:  # pylint: disable=broad-exception-caught
      style = ""
    if style.lower().startswith(("heading", "title")):
      doc.headings.append(t)
    parts.append(t)
  for i, table in enumerate(d.tables[:80]):
    rows = []
    for row in table.rows[:2000]:
      try:
        rows.append([(c.text.strip() or None) for c in row.cells[:60]])
      except Exception:  # pylint: disable=broad-exception-caught
        continue
    if rows:
      doc.sheets.append(_Sheet(name=f"table {i + 1}", rows=rows, kind="table"))
      parts += [" | ".join(c or "" for c in r) for r in rows]
  try:
    for section in d.sections:
      for part in (section.header, section.footer):
        for p in part.paragraphs:
          if p.text.strip():
            parts.append(p.text.strip())
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  doc.text = "\n".join(parts)[:TEXT_CAP]
  if not doc.text.strip():
    doc.error = "document has no text"
  doc.handled = True


def _parse_pdf(local: Path, doc: _Doc) -> None:
  with open(local, "rb") as f:
    if not f.read(1024).lstrip().startswith(b"%PDF"):
      doc.error = "not a PDF (no %PDF header)"
      doc.handled = True
      return
  try:
    import pymupdf as fitz  # pylint: disable=import-outside-toplevel
  except ImportError:
    try:
      import fitz  # pylint: disable=import-outside-toplevel
    except ImportError:
      return
  pdf = fitz.open(str(local))
  try:
    parts, budget = [], TEXT_CAP
    for i, page in enumerate(pdf):
      if i >= 300 or budget <= 0:
        break
      t = page.get_text() or ""
      budget -= len(t)
      parts.append(f"[page {i + 1}]\n{t}")
    if pdf.page_count == 0:
      doc.error = "PDF has no pages"
    doc.text = "\n".join(parts)
  finally:
    pdf.close()
  doc.handled = True


def _parse_dxf(local: Path, doc: _Doc) -> None:
  try:
    import ezdxf  # pylint: disable=import-outside-toplevel
  except ImportError:
    _parse_text(local, doc)
    return
  dwg = ezdxf.readfile(str(local))
  doc.names = [layer.dxf.name for layer in dwg.layers]
  texts = []
  count = 0
  for e in dwg.modelspace():
    count += 1
    if count > 200000:
      break
    kind = e.dxftype()
    try:
      if kind == "TEXT":
        texts.append(e.dxf.text)
      elif kind == "MTEXT":
        texts.append(e.plain_text() if hasattr(e, "plain_text") else e.text)
      elif kind == "INSERT":
        for a in getattr(e, "attribs", []) or []:
          texts.append(a.dxf.text)
    except Exception:  # pylint: disable=broad-exception-caught
      continue
  doc.text = ("LAYERS: " + ", ".join(doc.names) + "\n" + "\n".join(t for t in texts if t))[:TEXT_CAP]
  doc.handled = True


# Parsed documents of earlier runs, keyed on (sha256, format): lint runs again
# after every change and most deliverables did not change since the last run.
_PARSE_CACHE: "collections.OrderedDict" = collections.OrderedDict()
_PARSE_CACHE_BYTES = 96 << 20  # sum of the source file sizes kept
_PARSE_CACHE_LOCK = threading.Lock()


def _cache_get(key):
  with _PARSE_CACHE_LOCK:
    doc = _PARSE_CACHE.get(key)
    if doc is not None:
      _PARSE_CACHE.move_to_end(key)
    return doc


def _cache_put(key, doc: _Doc) -> None:
  if doc.size > _PARSE_CACHE_BYTES // 4:
    return
  with _PARSE_CACHE_LOCK:
    _PARSE_CACHE[key] = doc
    _PARSE_CACHE.move_to_end(key)
    while len(_PARSE_CACHE) > 1 and sum(d.size for d in _PARSE_CACHE.values()) > _PARSE_CACHE_BYTES:
      _PARSE_CACHE.popitem(last=False)


def _parse_local(local: Path, fmt: str, label: str) -> _Doc:
  """Parses a local file into the document model. Never raises. Results are
  cached across runs by content hash (the cached model is shared: read-only)."""
  doc = _Doc(label=label, fmt=(fmt or "").lower(), local=str(local))
  try:
    doc.size = local.stat().st_size
    if doc.size == 0:
      doc.error = "empty file"
      doc.handled = True
      return doc
    if doc.size > MAX_PARSE_BYTES:
      return doc
    if doc.size <= (32 << 20):
      h = hashlib.sha256()
      with open(local, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
          h.update(chunk)
      doc.sha256 = h.hexdigest()
      hit = _cache_get((doc.sha256, doc.fmt))
      if hit is not None:
        return dataclasses.replace(hit, label=label, local=str(local))
    f = doc.fmt
    if f == "dxf" and doc.size > MAX_DXF_BYTES:
      doc.handled = True
      doc.note = (f"{posixpath.basename(label)} is a drawing over {MAX_DXF_BYTES >> 20} MiB: its layers and texts "
                  "were not checked (open it with python_run to confirm)")
      with open(local, "rb") as fh:
        head = fh.read(4096)
      if b"SECTION" not in head.upper():
        doc.error = "not a DXF file (no SECTION header)"
      return doc
    if f in _SHEET_FORMATS:
      _parse_xlsx(local, doc)
    elif f in ("csv", "tsv"):
      _parse_csv(local, doc)
    elif f in ("docx", "dotx", "docm"):
      _parse_docx(local, doc)
    elif f == "json":
      _parse_json(local, doc)
    elif f == "pdf":
      _parse_pdf(local, doc)
    elif f == "dxf":
      _parse_dxf(local, doc)
    elif f == "zip":
      with zipfile.ZipFile(local) as zf:
        doc.names = zf.namelist()
        bad = zf.testzip() if doc.size <= (64 << 20) else None
        if bad:
          doc.error = f"corrupt zip member {bad}"
        elif not [n for n in doc.names if not n.endswith("/")]:
          doc.error = "zip has no members"
      doc.handled = True
    elif f in _TEXT_FORMATS or f in _CODE_FORMATS or f == "":
      _parse_text(local, doc)
  except Exception as exc:  # pylint: disable=broad-exception-caught
    doc.error = f"{type(exc).__name__}: {str(exc)[:160]}"
    doc.handled = True
  if doc.sha256 and doc.handled:
    _cache_put((doc.sha256, doc.fmt), doc)
  return doc


# --------------------------------------------------------------------------
# table heuristics
# --------------------------------------------------------------------------

def _header_like(row: list) -> bool:
  cells = [c for c in row if not _blank(c)]
  strs = [c for c in cells if isinstance(c, str) and _num(c) is None]
  return len(strs) >= 2 and len(strs) >= 0.7 * len(cells)


def _rows_under(sheet: _Sheet, h: int, limit: int = 400) -> int:
  """How many rows below row `h` sit in its columns, up to a two-row gap or a
  new header-like row after a blank row (the next block: title block, sign-off)."""
  cols = {c for c, v in enumerate(sheet.rows[h]) if not _blank(v)}
  n, gap = 0, 0
  for i in range(h + 1, min(len(sheet.rows), h + 1 + limit)):
    row = sheet.rows[i]
    filled = [c for c, v in enumerate(row) if not _blank(v)]
    if not filled:
      gap += 1
      if gap >= 2:
        break
      continue
    if gap and _header_like(row):
      break
    gap = 0
    if sum(1 for c in filled if c in cols) >= 0.6 * len(filled):
      n += 1
  return n


def _header_row(sheet: _Sheet, max_scan: int = 40):
  """Index of the header row: the header-like row (mostly text cells) with the
  most data rows under it; more text cells break a tie. None when none."""
  best, best_key = None, None
  for i, row in enumerate(sheet.rows[:max_scan]):
    if not _header_like(row):
      continue
    if sheet.kind in ("csv", "table"):
      return i  # the first qualifying row is the header of a flat table
    strs = sum(1 for c in row if isinstance(c, str) and c.strip() and _num(c) is None)
    key = (_rows_under(sheet, i), strs)
    if best_key is None or key > best_key:
      best, best_key = i, key
  return best


def _unit_cell(v) -> bool:
  t = str(v).strip().strip("()[]").strip()
  return bool(t) and len(t) <= 12 and (_unit_key(t) in _UNIT_DIM or t in ("-", "–", "%", "#", "no.", "No."))


def _is_unit_row(row: list) -> bool:
  """A row of units under the header ('', 'A', 'V', 'm', '%')."""
  cells = [c for c in row if not _blank(c)]
  return bool(cells) and all(isinstance(c, str) and _unit_cell(c) for c in cells) and \
      any(_unit_key(str(c).strip().strip("()[]")) in _UNIT_DIM for c in cells)


def _data_rows(sheet: _Sheet, hdr: int) -> list:
  """(index, row) of non-empty rows under the header, up to the first gap of two
  empty rows; a units row right under the header is not a data row."""
  out, gap = [], 0
  for i in range(hdr + 1, len(sheet.rows)):
    row = sheet.rows[i]
    if all(_blank(c) for c in row):
      gap += 1
      if gap >= 2:
        break
      continue
    gap = 0
    if not out and i <= hdr + 2 and _is_unit_row(row):
      continue
    out.append((i, row))
  return out


_TOTAL_LABEL = re.compile(r"^(grand\s+total|sub[-\s]?totals?|totals?|sum)\b\s*(?:[:.]|[-–—(].*)?$", re.I)
# a label that names a total without being one of the plain forms ('Total Cost', 'Project Total'):
# read as a total row only at the end of a block
_TOTAL_WORD = re.compile(r"\b(?:grand\s+total|sub[-\s]?totals?|totals?)\b", re.I)
_NOT_ITEM = re.compile(r"^(?:spare|space|reserved|not used|unused|future|vacant|omitted|deleted|n/?a|-+)$", re.I)
_NON_ADDITIVE = re.compile(
    r"unit\s*(price|cost|rate)|\brate\b|%|percent|ratio|factor|utili[sz]|efficien|average|\bavg\b|\bmean\b|"
    r"\bmax|\bmin\b|\bno\.?$|number|#|\bid\b|\bitem\b|\bref\b|year|date|voltage|\btemp|\bsize\b|\bdia|"
    r"\bpf\b|power factor|\beach\b|per\s", re.I)
_ID_COL = re.compile(r"\b(?:id|no|nr|num|number|#|ref|code|tag|item|seq|line|rev|revision|zip|post(?:al)?|phone|"
                     r"year|account|serial|sku|part)\b|#|\bno\.", re.I)
_OPTIONAL_COL = re.compile(r"remark|note|comment|description|reference|optional|if any|\bref\b", re.I)


def _row_label(row: list):
  for c in row[:6]:
    if isinstance(c, str) and c.strip():
      return c.strip()
    if not _blank(c):
      return None
  return None


def _is_total(row: list) -> bool:
  label = _row_label(row)
  return bool(label and len(label) <= 60 and _TOTAL_LABEL.match(label))


def _is_total_at(rows: list, i: int) -> bool:
  """Row i is a total row: a plain total label, or a label naming a total on the
  last row of its block (followed by a blank row, the end, or another total)."""
  row = rows[i]
  if _is_total(row):
    return True
  label = _row_label(row)
  if not label or len(label) > 40 or not _TOTAL_WORD.search(label):
    return False
  nxt = rows[i + 1] if i + 1 < len(rows) else []
  return all(_blank(c) for c in nxt) or bool(_TOTAL_WORD.search(_row_label(nxt) or ""))


_TOTAL_GENERIC = frozenset("total totals grand sub subtotal subtotals sum overall net gross project cost costs amount "
                           "amounts price value values qty quantity quantities all items of the usd eur gbp".split())


def _total_severity(label: str, column: str) -> str:
  """'major' when the row is surely a total of the column ('Total', 'Total Cost',
  'Total Amount (USD)'); 'minor' when its label names something else ('Total
  load' in a parameter / value list may be a stated input, not a sum)."""
  if _TOTAL_LABEL.match(label or ""):
    return "major"
  words = [w for w in re.findall(r"[a-z]+", (label or "").lower()) if w not in _TOTAL_GENERIC]
  col = (column or "").lower()
  return "major" if all(w in col for w in words) else "minor"


def _not_an_item(row: list) -> bool:
  """A spare / reserved / not-used row: its blanks are intended."""
  return any(isinstance(c, str) and _NOT_ITEM.match(c.strip()) for c in row[:8])


# --------------------------------------------------------------------------
# the run: cached access to the task container
# --------------------------------------------------------------------------

@dataclasses.dataclass
class _Unit:
  deliverable: dict
  label: str  # task path, or "zip!member", or a file inside a directory deliverable
  fmt: str
  template: str | None
  task_path: str | None  # path in the task container when the unit is a real file there
  local: Path | None = None  # extracted zip member


class _Run:
  """State of one linter run: caches, bounded IO, notes."""

  _serial = 0

  def __init__(self, ctx, budget_sec: float, quick: bool = True):
    self.ctx = ctx
    self.quick = quick
    self.io = getattr(ctx, "io", None)
    self.state = ctx.state
    contract = self.state.contract if isinstance(self.state.contract, dict) else {}
    self.contract = contract
    self.deliverables = [d for d in contract.get("deliverables") or [] if isinstance(d, dict)]
    self.files = [d for d in self.deliverables
                  if d.get("kind") != "app_record" and isinstance(d.get("path"), str) and d["path"].strip()]
    self.sem = asyncio.Semaphore(4)
    self.memo: dict = {}
    self.notes: list = []
    self.deadline = time.monotonic() + budget_sec
    try:
      self.started_wall = time.time() - (time.monotonic() - self.state.t0)
    except Exception:  # pylint: disable=broad-exception-caught
      self.started_wall = 0.0
    _Run._serial += 1
    self.tmp = Path(self.state.dir) / "lint" / f"r{_Run._serial}"

  def note(self, text: str) -> None:
    if text not in self.notes:
      self.notes.append(text)

  async def run_start(self) -> float:
    """Start of this run on the TASK container's clock (file mtimes are on
    that clock). The offset to the local clock is measured once per task."""
    async def get():
      meta = getattr(self.state, "meta", None)
      skew = meta.get("task_clock_skew") if isinstance(meta, dict) else None
      if not isinstance(skew, (int, float)):
        skew = 0.0
        if self.io is not None and hasattr(self.io, "sh") and self.started_wall:
          try:
            t0 = time.time()
            res = await self._io(self.io.sh("date +%s", 20), 30)
            mid = (t0 + time.time()) / 2
            m = re.search(r"(?<!\d)(\d{9,11})(?!\d)", str(getattr(res, "output", "") or ""))
            if m and getattr(res, "exit_code", 1) == 0:
              skew = float(m.group(1)) - mid
              skew = 0.0 if abs(skew) < 3 else skew
              if isinstance(meta, dict):
                meta["task_clock_skew"] = round(skew, 1)
          except asyncio.TimeoutError:
            pass
          except Exception as exc:  # pylint: disable=broad-exception-caught
            _reraise_cancel(exc)
      return (self.started_wall + skew) if self.started_wall else 0.0
    return await self.once(("run_start",), get)

  def cleanup(self) -> None:
    try:
      shutil.rmtree(self.tmp, ignore_errors=True)
    except Exception:  # pylint: disable=broad-exception-caught
      pass

  async def once(self, key, factory):
    task = self.memo.get(key)
    if task is None:
      task = asyncio.ensure_future(factory())
      self.memo[key] = task
    return await asyncio.shield(task)

  async def _io(self, coro, timeout: float = 45.0):
    async with self.sem:
      return await asyncio.wait_for(coro, timeout)

  async def stat(self, path: str):
    async def get():
      return await self._io(self.io.stat(path), 30)
    return await self.once(("stat", path), get)

  async def tree(self, root: str, depth: int = 1, limit: int = 2100) -> list:
    async def get():
      entries = await self._io(self.io.find(root, max_depth=depth, limit=limit), 60)
      rootn = root.rstrip("/")
      return [e for e in entries or [] if isinstance(e, dict) and str(e.get("path", "")).rstrip("/") != rootn]
    return await self.once(("tree", root, depth, limit), get)

  async def local(self, path: str):
    """Local copy of a task-container file, or None when it cannot be fetched."""
    async def get():
      st = await self.stat(path)
      if not st or not st.get("is_file", True) or st.get("is_dir"):
        return None
      if (st.get("size") or 0) > MAX_PARSE_BYTES:
        self.note(f"{posixpath.basename(path)} is over {MAX_PARSE_BYTES >> 20} MiB: content checks skipped")
        return None
      if hasattr(self.io, "local_copy"):
        return Path(await self._io(self.io.local_copy(path), 120))
      data = await self._io(self.io.read_bytes(path), 120)
      self.tmp.mkdir(parents=True, exist_ok=True)
      target = self.tmp / (state_mod.digest(path) + "_" + re.sub(r"[^A-Za-z0-9_.-]", "_", posixpath.basename(path))[-60:])
      target.write_bytes(data)
      return target
    return await self.once(("local", path), get)

  async def doc(self, path: str, fmt: str | None = None) -> _Doc:
    """Parsed model of a task-container file (memoised)."""
    fmt = (fmt if fmt not in (None, "", "dir") else _ext(path)).lower()

    async def get():
      try:
        local = await self.local(path)
      except Exception as exc:  # pylint: disable=broad-exception-caught
        _reraise_cancel(exc)
        # a fetch that timed out or failed says nothing about the file itself
        return _Doc(label=path, fmt=fmt, fetch_error=f"{type(exc).__name__}: {str(exc)[:120]}".rstrip(": "))
      if local is None:
        return _Doc(label=path, fmt=fmt)
      doc = await asyncio.to_thread(_parse_local, local, fmt, path)
      if doc.note:
        self.note(doc.note)
      if not doc.handled and not doc.text:
        text = await self.reader_text(path)
        if text:
          doc.text = text[:TEXT_CAP]
        elif _reader_has_text(path):
          # readers.extract_text answers "" when its parser failed: the file could not be
          # read for checking, which says nothing about whether it opens
          doc.fetch_error = "no text could be extracted from it"
      return doc
    return await self.once(("doc", path, fmt), get)

  async def local_doc(self, unit: _Unit) -> _Doc:
    if unit.local is None:
      return await self.doc(unit.task_path, unit.fmt)

    async def get():
      return await asyncio.to_thread(_parse_local, unit.local, unit.fmt, unit.label)
    return await self.once(("ldoc", unit.label), get)

  async def reader_text(self, path: str) -> str:
    """Text extract through the readers module, when it exists."""
    try:
      from harness.tools import readers  # pylint: disable=import-outside-toplevel
    except Exception:  # pylint: disable=broad-exception-caught
      return ""
    try:
      if hasattr(readers, "extract_text"):
        out = await asyncio.wait_for(readers.extract_text(self.ctx, path), 90)
      elif hasattr(readers, "extract"):
        out = await asyncio.wait_for(readers.extract(self.ctx, path), 90)
      else:
        return ""
      if isinstance(out, tooling.ToolResult):
        out = out.text if out.ok else ""
      return out if isinstance(out, str) else ""
    except asyncio.TimeoutError:
      return ""
    except Exception as exc:  # pylint: disable=broad-exception-caught
      _reraise_cancel(exc)
      return ""

  async def zip_members(self, d: dict) -> list:
    """[(member name, local extracted path | None)] of a zip deliverable."""
    path = d["path"]

    async def get():
      local = await self.local(path)
      if local is None:
        return []

      def extract():
        out, total = [], 0
        target = self.tmp / ("zip_" + state_mod.digest(path))
        with zipfile.ZipFile(local) as zf:
          for k, info in enumerate(zf.infolist()):
            if info.is_dir():
              continue
            name = info.filename
            safe = None
            if k < 300 and info.file_size <= MAX_PARSE_BYTES and total + info.file_size <= (200 << 20):
              rel = Path(*[re.sub(r"[^A-Za-z0-9_. ()\-]", "_", part)[:80] or "_" for part in name.split("/")
                           if part not in ("", ".", "..")])
              safe = target / f"{k:03d}" / rel.name if rel.parts else None
              if safe is not None:
                safe.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as src, open(safe, "wb") as dst:
                  shutil.copyfileobj(src, dst)
                total += info.file_size
            out.append((name, safe))
        return out
      return await asyncio.to_thread(extract)
    try:
      return await self.once(("zip", path), get)
    except zipfile.BadZipFile:
      return []

  async def units(self) -> list:
    """Every parseable piece of every deliverable."""
    async def get():
      out = []
      for d in self.files:
        path, kind = d["path"], d.get("kind") or "file"
        fmt = _fmt_of(d)
        try:
          st = await self.stat(path)
        except Exception as exc:  # pylint: disable=broad-exception-caught
          _reraise_cancel(exc)
          st = None
        if not st:
          continue
        if st.get("is_dir"):
          entries = await self.tree(path, 6, 2100)
          files = [e for e in entries if e.get("type") == "f" and not _JUNK_NAME.match(posixpath.basename(e["path"]))
                   and posixpath.basename(e["path"]) != ".keep"]
          for e in files[:40]:
            out.append(_Unit(d, e["path"], _ext(e["path"]), None, e["path"]))
          if len(files) > 40:
            self.note(f"{path}: {len(files)} files, content checks cover the first 40")
          continue
        if kind == "zip" or fmt == "zip":
          layout = {m.get("member"): m for m in d.get("layout") or [] if isinstance(m, dict)}
          for name, local in await self.zip_members(d):
            if local is None or _JUNK_NAME.match(posixpath.basename(name)) or name.startswith("__MACOSX/"):
              continue
            spec = layout.get(name) or {}
            out.append(_Unit(d, f"{path}!{name}", (spec.get("format") or _ext(name)).lower(),
                             spec.get("template"), None, local))
          continue
        out.append(_Unit(d, path, fmt, d.get("template"), path))
      return out
    return await self.once(("units",), get)

  async def unit_docs(self) -> list:
    """[(unit, doc)] for every unit, parsed with bounded concurrency."""
    async def get():
      units = await self.units()
      docs = await asyncio.gather(*(self.local_doc(u) for u in units))
      return list(zip(units, docs))
    return await self.once(("unit_docs",), get)

  async def corpus(self, d: dict) -> str:
    """Everything searchable in one deliverable: text, structural names, member names."""
    parts = []
    for unit, doc in await self.unit_docs():
      if unit.deliverable is not d:
        continue
      if unit.label != d.get("path"):
        parts.append(unit.label.split("!")[-1])
      parts += [str(n) for n in doc.names[:3000]]
      parts += doc.headings
      parts.append(doc.text)
    return "\n".join(p for p in parts if p)


def _ext(path: str) -> str:
  base = posixpath.basename(str(path).rstrip("/"))
  return base.rsplit(".", 1)[1].lower() if "." in base.strip(".") else ""


def _fmt_of(d: dict) -> str:
  """Format of a deliverable: its extension, else what the contract says."""
  ext = _ext(d.get("path") or "")
  if ext:
    return ext
  fmt = str(d.get("format") or "").lower().lstrip(".")
  return "" if fmt in ("dir", "record", "file") else fmt


# --------------------------------------------------------------------------
# a. paths
# --------------------------------------------------------------------------

async def _near_misses(run: _Run, path: str) -> list:
  """Human-readable near-miss descriptions for a missing deliverable path."""
  base = posixpath.basename(path.rstrip("/"))
  parent = posixpath.dirname(path.rstrip("/")) or "/"
  stem = base.rsplit(".", 1)[0] if "." in base.strip(".") else base
  found, seen = [], {path}
  try:
    siblings = await run.tree(parent, 1, 2100)
  except Exception as exc:  # pylint: disable=broad-exception-caught
    _reraise_cancel(exc)
    siblings = None
  if siblings is not None:
    for e in siblings:
      p = str(e.get("path", ""))
      name = posixpath.basename(p.rstrip("/"))
      if p in seen or not name:
        continue
      nstem = name.rsplit(".", 1)[0] if "." in name.strip(".") else name
      why = ""
      if name.lower() == base.lower():
        why = "same name, different letter case"
      elif nstem == stem:
        why = "same name, different extension"
      elif _norm(name) == _norm(base):
        why = "same name apart from spacing / punctuation"
      elif nstem.lower() == stem.lower():
        why = "same name, different case and extension"
      if why:
        seen.add(p)
        found.append(f"{p} ({why})")
  if not siblings:
    try:
      if await run.stat(parent) is None:
        found.append(f"the folder {parent} does not exist yet")
    except Exception as exc:  # pylint: disable=broad-exception-caught
      _reraise_cancel(exc)
  root = getattr(run.ctx, "workdir", None) or parent
  try:
    entries = await run.tree(root, 6, 5000)
  except Exception as exc:  # pylint: disable=broad-exception-caught
    _reraise_cancel(exc)
    entries = []
  recent, old = [], []
  started = await run.run_start()
  for e in entries:
    p = str(e.get("path", ""))
    if p in seen or e.get("type") == "d":
      continue
    if posixpath.basename(p).lower() != base.lower():
      continue
    seen.add(p)
    mtime = e.get("mtime")
    (recent if isinstance(mtime, (int, float)) and started and mtime >= started - 5 else old).append(p)
  found += [f"{p} (same file name in another folder, written during this run)" for p in recent[:3]]
  if not found:
    found += [f"{p} (same file name in another folder, older than this run: an input or template?)" for p in old[:2]]
  return found


async def _check_one_path(run: _Run, d: dict, readable: bool) -> list:
  path, kind = d["path"], d.get("kind") or "file"
  out = []
  status = run.state.deliverable_status.setdefault(path, {}) if isinstance(run.state.deliverable_status, dict) else {}
  st = await run.stat(path)
  status.update({"exists": bool(st), "t": round(time.time(), 1)})
  if st is None:
    near = await _near_misses(run, path)
    if near:
      out.append(_issue(
          "blocker", f"deliverable is missing at its exact path {path}; near miss: " + "; ".join(near[:4]),
          f"put the file at exactly {path} (same folder, same case, same extension), then remove the stray copy",
          path, category="deliverable_path_wrong"))
    else:
      out.append(_issue("blocker", f"deliverable is missing: nothing exists at {path}",
                        f"write it at exactly {path}", path, category="requirement_omitted"))
    return out
  size = st.get("size") or 0
  status["size"] = size
  if st.get("is_link"):
    out.append(_issue(
        "blocker", f"{path} is a symlink; graders collect regular files only",
        "replace the link with a regular file holding the content (write the bytes to this path)", path,
        category="deliverable_path_wrong"))
    return out
  is_dir = bool(st.get("is_dir"))
  if kind == "dir" or (is_dir and not _ext(path)):
    if not is_dir:
      out.append(_issue("blocker", f"{path} should be a folder but is a file",
                        "create the folder and put the required files inside it", path,
                        category="deliverable_path_wrong"))
      return out
    entries = await run.tree(path, 6, 2100)
    files = [e for e in entries if e.get("type") == "f" and posixpath.basename(e["path"]) != ".keep"
             and (e.get("size") or 0) > 0]
    if not files:
      out.append(_issue("blocker", f"deliverable folder {path} holds no non-empty file",
                        "write the required files into it", path, category="requirement_omitted"))
    return out
  if is_dir:
    out.append(_issue("blocker", f"{path} is a folder but the contract expects a file",
                      "write the file at this exact path (remove the folder if it was created by mistake)", path,
                      category="deliverable_path_wrong"))
    return out
  if st.get("is_file") is False:
    out.append(_issue("blocker", f"{path} is not a regular file", "write a regular file at this path", path,
                      category="deliverable_path_wrong"))
    return out
  if size == 0:
    out.append(_issue("blocker", f"{path} is empty (0 bytes)", "write the deliverable's content", path,
                      category="deliverable_unparseable"))
    return out
  if size > MAX_FILE_BYTES:
    out.append(_issue("blocker", f"{path} is {size / (1 << 20):.0f} MiB; files over 95 MiB are not collected",
                      "reduce the file below 95 MiB", path, category="deliverable_unparseable"))
  mtime = st.get("mtime")
  started = await run.run_start()
  if isinstance(mtime, (int, float)) and started and 0 < mtime < started - 120:
    out.append(_issue(
        "major", f"{path} has not been modified during this run (it is older than the task start): it may still "
        "be the stub or template that was already there", "write the finished deliverable to this path", path,
        category="requirement_omitted"))
  if readable:
    digest = None
    if hasattr(run.io, "sha256"):
      digest = await run._io(run.io.sha256(path), 30)  # pylint: disable=protected-access
    else:
      data = await run._io(run.io.read_bytes(path), 30)  # pylint: disable=protected-access
      digest = hashlib.sha256(data).hexdigest()
    if not digest:
      out.append(_issue("blocker", f"{path} exists but cannot be read back",
                        "rewrite the file and check its permissions", path, category="deliverable_unparseable"))
    else:
      status["sha256"] = digest
  return out


async def _check_paths(run: _Run, readable: bool = False) -> list:
  if not run.files:
    if not run.deliverables and not run.contract.get("app_actions"):
      return [_issue("major", "the contract lists no deliverables, so nothing can be checked",
                     "submit the contract with every deliverable path the brief names", category="requirement_omitted")]
    return []
  if run.io is None:
    run.note("no task io: file checks skipped")
    return []

  async def one(d):
    try:
      return await _check_one_path(run, d, readable)
    except asyncio.TimeoutError:
      return [_issue("minor", f"could not check {d['path']} in time (the task container did not answer)",
                     "re-run the check", d["path"], category="time_exhausted")]
    except Exception as exc:  # pylint: disable=broad-exception-caught
      _reraise_cancel(exc)
      return [_issue("minor", f"could not check {d['path']}: {type(exc).__name__}", "re-run the check", d["path"],
                     category="tool_call_error")]
  results = await asyncio.gather(*(one(d) for d in run.files))
  return [i for r in results for i in r]


# --------------------------------------------------------------------------
# b. parseability and zip layout
# --------------------------------------------------------------------------

# readers.kind_of families whose text readers.extract_text normally gets out
_READER_TEXT_KINDS = frozenset(("pdf", "sheet", "docx", "pptx", "odt", "dxf", "ifc", "csv", "xml", "html", "data",
                                "email", "svg", "text"))


def _reader_has_text(path: str) -> bool:
  try:
    from harness.tools import readers  # pylint: disable=import-outside-toplevel
    return str(readers.kind_of(path)) in _READER_TEXT_KINDS
  except Exception:  # pylint: disable=broad-exception-caught
    return False


async def _verify_with_writers(run: _Run, path: str):
  try:
    from harness.tools import writers  # pylint: disable=import-outside-toplevel
  except Exception:  # pylint: disable=broad-exception-caught
    return None
  if not hasattr(writers, "verify_file"):
    return None
  try:
    res = await asyncio.wait_for(writers.verify_file(run.ctx, path), 90)
  except asyncio.TimeoutError:
    return None
  except Exception as exc:  # pylint: disable=broad-exception-caught
    _reraise_cancel(exc)
    return None
  return res if isinstance(res, dict) else None


_COVERED_NOTE = re.compile(r"number as text|formula cell|error value|symbolic link|95 MiB", re.I)
_ZIP_NOTE = re.compile(r"OS metadata member|absolute member name|member name with '\.\.'", re.I)


def _layout_issues(d: dict, names: list) -> list:
  out = []
  path = d["path"]
  files = [n for n in names if not n.endswith("/")]
  nameset = set(files)
  for m in d.get("layout") or []:
    member = (m or {}).get("member")
    if not member or member in nameset:
      continue
    if member.endswith("/") and any(n.startswith(member) for n in files):
      continue
    base = posixpath.basename(member)
    near = [n for n in files if n.lower() == member.lower()] \
        or [n for n in files if posixpath.basename(n) == base] \
        or [n for n in files if posixpath.basename(n).lower() == base.lower()] \
        or [n for n in files if _norm(posixpath.basename(n).rsplit(".", 1)[0]) == _norm(base.rsplit(".", 1)[0])]
    if near:
      out.append(_issue(
          "blocker", f"zip member '{member}' is missing; the archive holds '{near[0]}' instead (wrong folder, "
          "case or extension inside the zip)", f"rebuild the zip with the member stored as exactly '{member}'",
          path, f"{member}", "deliverable_path_wrong"))
    else:
      out.append(_issue("blocker", f"zip member '{member}' is missing from the archive",
                        f"add '{member}' and rebuild the zip", path, f"{member}", "requirement_omitted"))
  junk = [n for n in files if n.startswith("__MACOSX/") or _JUNK_NAME.match(posixpath.basename(n))]
  if junk:
    out.append(_issue("minor", "zip holds stray files: " + _more(junk, 4),
                      "rebuild the zip with only the required members", path, category="deliverable_path_wrong"))
  unsafe = [n for n in names if n.startswith("/") or ".." in n.split("/")]
  if unsafe:
    out.append(_issue("major", "zip member names are absolute or contain '..': " + _more(unsafe, 3),
                      "store members with clean relative paths", path, category="deliverable_path_wrong"))
  return out


async def _check_parse(run: _Run) -> list:
  if run.io is None or not run.files:
    return []
  out = []

  async def one(d):
    path, kind = d["path"], d.get("kind") or "file"
    issues = []
    st = await run.stat(path)
    if not st or st.get("is_dir") or st.get("is_link") or not (st.get("size") or 0):
      return issues  # the path check reports these
    fmt = _fmt_of(d)
    res = await _verify_with_writers(run, path)
    status = run.state.deliverable_status.setdefault(path, {}) if isinstance(run.state.deliverable_status, dict) else {}
    doc = await run.doc(path, fmt)
    parsed_ok = None
    problems = []
    unread = ""
    if res is not None and res.get("exists", True) and res.get("parsed_ok") is None:
      # writers.verify_file could not read the file back (I/O error, timeout): not a parse verdict
      unread = _cut("; ".join(str(p) for p in res.get("problems") or []) or "it could not be read back", 120)
      res = None
    if res is not None and res.get("exists", True):
      parsed_ok = bool(res.get("parsed_ok"))
      problems = [str(p) for p in res.get("problems") or []]
      if res.get("sha256"):
        status["sha256"] = res["sha256"]
    elif doc.handled:
      parsed_ok = not doc.error
      problems = [doc.error] if doc.error else []
    if parsed_ok is not None:
      status["parsed_ok"] = parsed_ok
    if (doc.fetch_error or (unread and parsed_ok is None)) and parsed_ok is not False:
      issues.append(_issue(
          "minor", f"{path} could not be read for checking in the time available ({doc.fetch_error or unread}): "
          "its content was not checked", "lint again later, or re-open the file with read_any / python_run to confirm it",
          path, category="time_exhausted"))
    is_zip = kind == "zip" or fmt == "zip"
    names = []
    if is_zip:
      names = doc.names if doc.fmt == "zip" else []
      if not names:
        try:
          names = [n for n, _ in await run.zip_members(d)]
        except Exception as exc:  # pylint: disable=broad-exception-caught
          _reraise_cancel(exc)
          names = []
      problems = [p for p in problems if not _ZIP_NOTE.search(p)]
    if parsed_ok is False:
      issues.append(_issue(
          "blocker", f"{path} does not open as {fmt or 'the expected format'}: " + _more(problems, 3, "; "),
          "rewrite the file with the proper writer for its format and re-open it to confirm", path,
          category="deliverable_unparseable"))
      if not names:
        return issues
    elif parsed_ok and problems:
      if not run.quick:  # the full run reports these with cell addresses (checks d and e)
        problems = [p for p in problems if not _COVERED_NOTE.search(p)]
      if problems:
        issues.append(_issue("minor", f"{path} opens, but the format check notes: " + _more(problems, 4, "; "),
                             "fix these if a program will read the file", path,
                             category="deliverable_unparseable"))
    if is_zip:
      issues += _layout_issues(d, names)
      if parsed_ok is not False:  # otherwise the unparseable members are already named above
        for unit, mdoc in await run.unit_docs():
          if unit.deliverable is d and mdoc.handled and mdoc.error:
            issues.append(_issue(
                "blocker", f"zip member '{unit.label.split('!')[-1]}' does not open as {unit.fmt or 'its format'}: "
                f"{mdoc.error}", "regenerate the member and rebuild the zip", path, unit.label.split("!")[-1],
                "deliverable_unparseable"))
    return issues

  async def guarded(d):
    try:
      return await one(d)
    except asyncio.TimeoutError:
      return [_issue("minor", f"parse check of {d['path']} timed out", "re-run the check", d["path"],
                     category="time_exhausted")]
    except Exception as exc:  # pylint: disable=broad-exception-caught
      _reraise_cancel(exc)
      return [_issue("minor", f"parse check of {d['path']} failed: {type(exc).__name__}", "re-run the check",
                     d["path"], category="tool_call_error")]
  for r in await asyncio.gather(*(guarded(d) for d in run.files)):
    out += r
  # directory deliverables: files inside that do not open
  for unit, doc in await run.unit_docs():
    d = unit.deliverable
    if unit.task_path and unit.task_path != d["path"] and doc.handled and doc.error:
      out.append(_issue("major", f"{unit.label} does not open as {unit.fmt or 'its format'}: {doc.error}",
                        "rewrite the file with the proper writer", d["path"], unit.label,
                        "deliverable_unparseable"))
  return out


# --------------------------------------------------------------------------
# c. template conformance
# --------------------------------------------------------------------------

_TPL_PLACEHOLDER = re.compile(
    r"\{\{[^{}\n]{1,60}\}\}|<<[^<>\n]{1,60}>>|<[A-Za-z][^<>\n/=]{1,40}>|"
    r"\[(?:insert|enter|your|tbd|to be|xx|name|date|project|client|describe|add|fill|type|select|specify)"
    r"[^\[\]\n]{0,50}\]", re.I)


_HTML_TAGS = frozenset(
    "a abbr address area article aside b base bdi bdo blockquote body br button caption cite code col colgroup "
    "data dd del details dfn div dl dt em embed figcaption figure font footer form h1 h2 h3 h4 h5 h6 head header "
    "hr html i iframe img input ins kbd label legend li link main mark meta nav ol option p param picture pre q s "
    "samp section small source span strike strong style sub summary sup table tbody td template textarea tfoot th "
    "thead time title tr u ul var video wbr center math svg".split())


def _placeholders(text: str):
  """Template placeholder tokens in `text`. An <angle> token counts only when it
  is not an HTML tag and reads as a slot name: words joined by a space or an
  underscore (<item name>, <project_no>), or one upper-case word (<VALUE>)."""
  for m in _TPL_PLACEHOLDER.finditer(text):
    tok = m.group(0)
    if tok.startswith("<") and not tok.startswith("<<"):
      inner = tok[1:-1].strip()
      first = re.split(r"[\s_]", inner, 1)[0].lower()
      if first in _HTML_TAGS or not re.match(r"^[A-Za-z][\w ]*$", inner):
        continue
      if not (re.search(r"[ _]", inner) or (inner.isupper() and len(inner) >= 2)):
        continue
    yield tok


def _closest(name: str, pool: list):
  low = [p for p in pool if str(p).lower() == name.lower()]
  if low:
    return low[0]
  nrm = [p for p in pool if _norm(p) == _norm(name) and _norm(name)]
  return nrm[0] if nrm else None


def _header_texts(sheet: _Sheet):
  hdr = _header_row(sheet)
  if hdr is None:
    return None, []
  return hdr, [(c, str(v).strip()) for c, v in enumerate(sheet.rows[hdr])
               if isinstance(v, str) and v.strip() and _num(v) is None]


def _template_sheet_issues(unit: _Unit, tdoc: _Doc, doc: _Doc, path: str) -> list:
  out = []
  have = {s.name: s for s in doc.sheets}
  missing = []
  for ts in tdoc.sheets:
    if ts.name in have:
      continue
    alt = _closest(ts.name, list(have))
    missing.append(f"'{ts.name}'" + (f" (found '{alt}': rename it back)" if alt else ""))
  if missing and doc.fmt in _SHEET_FORMATS:
    out.append(_issue("major", "template sheets missing or renamed: " + _more(missing, 6, "; "),
                      "keep every template sheet with its exact name (fill the template in place)", path,
                      unit.label.split("!")[-1] if "!" in unit.label else "", "requirement_omitted"))
  for ts in tdoc.sheets:
    ds = have.get(ts.name) if doc.fmt in _SHEET_FORMATS else (doc.sheets[0] if doc.sheets else None)
    if ds is None:
      continue
    thdr, texts = _header_texts(ts)
    if thdr is None or not texts:
      continue
    wanted = [t for _, t in texts]
    best_row, best_hits = None, -1
    for i, row in enumerate(ds.rows[:80]):
      cells = {str(v).strip() for v in row if isinstance(v, str)}
      hits = sum(1 for t in wanted if t in cells)
      if hits > best_hits:
        best_row, best_hits = i, hits
    present = {str(v).strip() for v in (ds.rows[best_row] if best_row is not None else []) if isinstance(v, str)}
    absent = [t for t in wanted if t not in present]
    where = f"{ds.name}" if doc.fmt in _SHEET_FORMATS else unit.label.split("!")[-1]
    if absent:
      detail = []
      for t in absent[:8]:
        alt = _closest(t, list(present))
        detail.append(f"'{_cut(t, 50)}'" + (f" (found '{_cut(alt, 50)}')" if alt else ""))
      out.append(_issue(
          "major", f"template header columns missing or renamed in {where}: " + "; ".join(detail)
          + (f" (+{len(absent) - 8} more)" if len(absent) > 8 else ""),
          "restore the template's header texts exactly (same spelling, case and punctuation)", path,
          f"{ds.addr(best_row if best_row is not None else 0, 0)}", "requirement_omitted"))
    elif best_row is not None:
      moved = best_row != thdr and doc.fmt in _SHEET_FORMATS
      cols = {str(v).strip(): c for c, v in enumerate(ds.rows[best_row]) if isinstance(v, str)}
      shifted = [t for c, t in texts if cols.get(t) != c]
      if moved or shifted:
        what = []
        if moved:
          what.append(f"header row is at row {best_row + 1} (template: row {thdr + 1})")
        if shifted:
          what.append("columns moved: " + _more([f"'{_cut(t, 30)}'" for t in shifted], 4))
        out.append(_issue("minor", f"template layout changed in {where}: " + "; ".join(what),
                          "keep the header in the template's row and column order unless the brief says otherwise",
                          path, where, "requirement_omitted"))
  if tdoc.defined:
    gone = [n for n in tdoc.defined if n not in set(doc.defined)]
    if gone:
      out.append(_issue("major", "template defined names missing: " + _more(gone, 6),
                        "keep the template's defined names (edit the template in place instead of rebuilding it)",
                        path, category="requirement_omitted"))
  return out


def _schema_like(obj) -> bool:
  return isinstance(obj, dict) and ("$schema" in obj or ("properties" in obj and "type" in obj))


def _template_json_issues(tdoc: _Doc, doc: _Doc, path: str, where: str) -> list:
  if doc.obj is None or tdoc.obj is None:
    return []
  if _schema_like(tdoc.obj):
    try:
      import jsonschema  # pylint: disable=import-outside-toplevel
      cls = jsonschema.validators.validator_for(tdoc.obj)
      errors = []
      for err in cls(tdoc.obj).iter_errors(doc.obj):
        loc = "/".join(str(p) for p in err.absolute_path) or "(root)"
        errors.append(f"{loc}: {_cut(err.message, 120)}")
        if len(errors) >= 40:
          break
    except Exception as exc:  # pylint: disable=broad-exception-caught
      return [_issue("minor", f"could not validate against the JSON schema: {type(exc).__name__}", "", path, where,
                     "tool_call_error")]
    if errors:
      return [_issue("major", f"JSON does not satisfy its schema ({len(errors)} errors): " + _more(errors, 5, "; "),
                     "fix the listed fields so the document validates against the schema", path, where,
                     "deliverable_unparseable")]
    return []
  if type(tdoc.obj) is not type(doc.obj):
    return [_issue("major", f"JSON top level is a {type(doc.obj).__name__} but the template's is a "
                   f"{type(tdoc.obj).__name__}", "keep the template's structure", path, where,
                   "deliverable_unparseable")]
  have = set(doc.names)
  gone = [k for k in tdoc.names if k not in have]
  if gone:
    return [_issue("major", "template JSON keys missing: " + _more(gone, 8),
                   "keep every key of the template (same spelling and nesting) and fill its value", path, where,
                   "requirement_omitted")]
  return []


async def _check_template(run: _Run) -> list:
  if run.io is None:
    return []
  out = []
  for unit, doc in await run.unit_docs():
    tpl = unit.template
    if not tpl:
      continue
    d = unit.deliverable
    path = d["path"]
    where = unit.label.split("!")[-1] if "!" in unit.label else ""
    try:
      tst = await run.stat(tpl)
    except Exception as exc:  # pylint: disable=broad-exception-caught
      _reraise_cancel(exc)
      tst = None
    if not tst:
      out.append(_issue("minor", f"template {tpl} named in the contract does not exist, so structure was not "
                        "compared", "correct the template path in the contract", path, where, "missing_input"))
      continue
    tdoc = await run.doc(tpl, _ext(tpl) or unit.fmt)
    if tdoc.error or not tdoc.handled:
      continue
    if doc.error or not doc.handled:
      continue  # check b reports it
    if tdoc.sha256 and tdoc.sha256 == doc.sha256:
      out.append(_issue("blocker", f"{unit.label} is byte-identical to its template {tpl}: nothing was filled in",
                        "fill the template with the results and write it to the deliverable path", path, where,
                        "requirement_omitted"))
      continue
    if tdoc.fmt in _SHEET_FORMATS or tdoc.fmt in ("csv", "tsv"):
      if tdoc.fmt in ("csv", "tsv") and tdoc.sheets and doc.sheets:
        want = [str(c).strip() for c in (tdoc.sheets[0].rows[0] if tdoc.sheets[0].rows else []) if not _blank(c)]
        got = [str(c).strip() for c in (doc.sheets[0].rows[0] if doc.sheets[0].rows else []) if not _blank(c)]
        gone = [w for w in want if w not in got]
        if gone:
          detail = [f"'{_cut(w, 40)}'" + (f" (found '{_cut(_closest(w, got), 40)}')" if _closest(w, got) else "")
                    for w in gone[:8]]
          out.append(_issue("major", "CSV header columns missing or renamed versus the template: "
                            + "; ".join(detail), "use the template's header line exactly", path,
                            where or "line 1", "requirement_omitted"))
        elif [g for g in got if g in want] != want:
          out.append(_issue("minor", "CSV columns are in a different order than the template's header",
                            "write the columns in the template's order", path, where or "line 1",
                            "requirement_omitted"))
      else:
        out += _template_sheet_issues(unit, tdoc, doc, path)
    elif tdoc.fmt in ("docx", "dotx", "docm", "md", "markdown", "txt"):
      body = _squash(doc.text)
      gone, cased = [], []
      for h in tdoc.headings:
        hs = _squash(h)
        if not hs or next(_placeholders(hs), None):
          continue
        if hs in body or h in doc.headings:
          continue
        (cased if hs.lower() in body.lower() else gone).append(hs)
      if gone:
        out.append(_issue("major", "template headings missing: " + _more([f"'{_cut(h, 60)}'" for h in gone], 8, "; "),
                          "keep every template heading with its exact wording and fill the section", path, where,
                          "requirement_omitted"))
      if cased:
        out.append(_issue("minor", "template headings present with different letter case: "
                          + _more([f"'{_cut(h, 60)}'" for h in cased], 6, "; "),
                          "match the template's capitalisation", path, where, "requirement_omitted"))
      missing_cols = []
      doc_heads = [{str(c).strip() for c in s.rows[0] if not _blank(c)} for s in doc.sheets if s.rows]
      for ts in tdoc.sheets:
        want = [str(c).strip() for c in (ts.rows[0] if ts.rows else []) if not _blank(c) and _num(c) is None]
        if len(want) < 2:
          continue
        best = max(doc_heads, key=lambda h, w=want: sum(1 for x in w if x in h), default=set())
        lost = [w for w in want if w not in best and w not in body]
        if lost:
          missing_cols.append(f"{ts.name}: " + _more([f"'{_cut(w, 40)}'" for w in lost], 5))
      if missing_cols:
        out.append(_issue("major", "template table columns missing: " + _more(missing_cols, 4, "; "),
                          "keep the template's tables with their header texts", path, where, "requirement_omitted"))
    elif tdoc.fmt == "json":
      out += _template_json_issues(tdoc, doc, path, where)
    elif tdoc.fmt == "dxf" and tdoc.names:
      gone = [n for n in tdoc.names if n not in set(doc.names)]
      if gone:
        out.append(_issue("major", "template drawing layers missing: " + _more(gone, 8),
                          "keep the template's layers (edit the template drawing instead of starting a new one)",
                          path, where, "requirement_omitted"))
    # template placeholders left unfilled
    tokens = []
    for tok in _placeholders(tdoc.text[:400000]):
      if tok not in tokens:
        tokens.append(tok)
      if len(tokens) >= 200:
        break
    left = [t for t in tokens if t in doc.text]
    if left:
      out.append(_issue("major", f"{len(left)} template placeholders are still unfilled: "
                        + _more([f"'{_cut(t, 40)}'" for t in left], 6),
                        "replace every placeholder with the real content (confirm each is a slot, not text the "
                        "template keeps)", path, where, "requirement_omitted"))
  # a zip whose template is an example zip: member lists must agree
  for d in run.files:
    tpl = d.get("template")
    if not tpl or _ext(tpl) != "zip" or (d.get("kind") != "zip" and _ext(d["path"]) != "zip"):
      continue
    tdoc, doc = await run.doc(tpl, "zip"), await run.doc(d["path"], "zip")
    if tdoc.error or doc.error or not tdoc.names or not doc.names:
      continue
    have = set(doc.names)
    gone = [n for n in tdoc.names if not n.endswith("/") and n not in have
            and not _JUNK_NAME.match(posixpath.basename(n))]
    if gone:
      out.append(_issue("major", "members of the example zip are missing from the deliverable zip: " + _more(gone, 6),
                        "match the example archive's layout exactly (same folders and file names)", d["path"],
                        category="deliverable_path_wrong"))
  return out


# --------------------------------------------------------------------------
# d. placeholders and unfinished work
# --------------------------------------------------------------------------

_PATTERNS = [
    ("an unfinished-work marker (TODO / FIXME)", re.compile(r"\bTODO\b|\bFIXME\b"), "major", "requirement_omitted", True),
    ("a 'TBD' marker", re.compile(r"\bTB[DCA]\b"), "minor", "requirement_omitted", True),
    ("filler text (XXX)", re.compile(r"(?<![A-Za-z0-9])X{3,}(?![A-Za-z0-9])"), "major", "requirement_omitted", True),
    ("lorem ipsum filler", re.compile(r"lorem ipsum", re.I), "major", "requirement_omitted", False),
    ("a placeholder", re.compile(r"[<\[(]\s*placeholder[^>\])\n]{0,40}[>\])]|\bplaceholder (?:text|value)\b|\bPLACEHOLDER\b", re.I),
     "major", "requirement_omitted", False),
    ("an unfilled {{...}} field", re.compile(r"\{\{[^{}\n]{0,80}\}\}"), "major", "requirement_omitted", False),
    # prose such as "the system is to be filled with water" is not a prompt: only a whole line / cell counts
    ("an 'insert here' prompt",
     re.compile(r"(?im:(?:^|\|)[ \t]*[\[(<]?[ \t]*insert\b[^.\n|]{0,30}\bhere[ \t]*[\])>]?[ \t]*[.:]?[ \t]*(?=\||$))|"
                r"\[\s*insert\b[^\]\n]{0,60}\]", re.I),
     "minor", "requirement_omitted", False),
    ("a 'to be completed' note",
     re.compile(r"(?im:(?:^|\|)[ \t]*[\[(<]?[ \t]*to be (?:completed|filled(?: in)?|inserted|added(?: later)?|"
                r"provided|confirmed|determined)[ \t]*[\])>]?[ \t]*[.:]?[ \t]*(?=\||$))", re.I),
     "minor", "requirement_omitted", False),
    ("a spreadsheet error value", re.compile(r"#REF!|#DIV/0!|#VALUE!|#NAME\?|#NUM!|#NULL!|#N/A(?![A-Za-z])"),
     "major", "arithmetic_error", False),
    ("NaN printed as a value", re.compile(r"(?<![\w.])(?:NaN|nan|NaT|<NA>)(?![\w.])"), "major", "arithmetic_error", True),
    ("None / null printed as a value",
     re.compile(r"=\s*(?:None|null)\b|\b(?:None|null)\s*(?:kN|kPa|MPa|mm|kg|kW|kVA|USD)\b"), "minor",
     "arithmetic_error", True),
]
_ANY_PATTERN = re.compile("|".join(f"(?:{rx.pattern})" for _, rx, _, _, _ in _PATTERNS), re.I)
# weak signals: the text may be intended, so the fix asks to confirm instead of to replace
_CONFIRM = ("a 'TBD' marker", "an 'insert here' prompt", "a 'to be completed' note", "None / null printed as a value",
            "'None' written into a cell", "an empty / null JSON value")
_NULL_CELLS = {"nan": "major", "NaN": "major", "NaT": "major", "<NA>": "major", "inf": "major", "-inf": "major",
               "null": "major", "NULL": "major", "None": "minor", "undefined": "major"}


def _scan_unfinished(doc: _Doc) -> dict:
  """label -> {"sev", "cat", "locs": [..], "count"} for one document."""
  found: dict = {}
  code = doc.fmt in _CODE_FORMATS
  data = doc.fmt == "json"

  def hit(label, sev, cat, loc):
    rec = found.setdefault(label, {"sev": sev, "cat": cat, "locs": [], "count": 0})
    rec["count"] += 1
    if len(rec["locs"]) < 5 and loc not in rec["locs"]:
      rec["locs"].append(loc)

  def scan(text, loc_fn):
    for label, rx, sev, cat, prose_only in _PATTERNS:
      if prose_only and (code or data):
        continue
      if code and "error value" not in label and "{{" not in label and "lorem" not in label:
        continue
      for m in rx.finditer(text):
        hit(label, sev, cat, loc_fn(m))
        if found[label]["count"] >= 200:
          break

  cell_based = bool(doc.sheets) and (doc.fmt in _SHEET_FORMATS or doc.fmt in ("csv", "tsv"))
  for sheet in doc.sheets:
    for r, row in enumerate(sheet.rows):
      for c, v in enumerate(row):
        if not isinstance(v, str) or (r, c) in sheet.filled:
          continue
        t = v.strip()
        if t in _NULL_CELLS:
          hit(f"'{t}' written into a cell", _NULL_CELLS[t], "arithmetic_error", sheet.addr(r, c))
        elif cell_based and len(t) >= 3 and _ANY_PATTERN.search(t):
          scan(t, lambda m, a=sheet.addr(r, c): f"{a} '{_cut(m.group(0), 30)}'")
  if not cell_based and doc.text:
    starts = [0]
    for m in re.finditer(r"\n", doc.text):
      starts.append(m.end())

    by_line = doc.fmt not in ("docx", "dotx", "docm", "pdf")

    def loc(m):
      a, b = max(0, m.start() - 25), min(len(doc.text), m.end() + 25)
      ctx = f"'…{_cut(doc.text[a:b], 70)}…'"
      if by_line:
        return f"line {bisect.bisect_right(starts, m.start())}: {ctx}"
      page = doc.text.rfind("[page ", 0, m.start()) if doc.fmt == "pdf" else -1
      if page >= 0:
        return f"{doc.text[page + 1:doc.text.find(']', page)]}: {ctx}"
      return ctx
    if _ANY_PATTERN.search(doc.text):
      scan(doc.text, loc)
  if data and isinstance(doc.obj, (dict, list)):
    nulls = []

    def walk(o, p, depth=0):
      if len(nulls) >= 50 or depth > 8:
        return
      if isinstance(o, dict):
        for k, v in o.items():
          walk(v, f"{p}.{k}" if p else str(k), depth + 1)
      elif isinstance(o, list):
        for i, v in enumerate(o[:500]):
          walk(v, f"{p}[{i}]", depth + 1)
      elif o is None or (isinstance(o, str) and o.strip() in ("", "TBD", "TODO", "nan", "NaN", "None", "null")):
        nulls.append(p)
    walk(doc.obj, "")
    for p in nulls:
      hit("an empty / null JSON value", "minor", "requirement_omitted", p)
  return found


async def _check_unfinished(run: _Run) -> list:
  out = []
  for unit, doc in await run.unit_docs():
    if doc.error or not (doc.text or doc.sheets):
      continue
    found = await asyncio.to_thread(_scan_unfinished, doc)
    d = unit.deliverable
    for label, rec in found.items():
      fix = ("confirm it is intended text; if it marks unfinished work, replace it with the real content"
             if label in _CONFIRM else "replace it with the real content or value (or remove it if it does not apply)")
      out.append(_issue(
          rec["sev"], f"{unit.label} contains {label}" + (f" ({rec['count']} places)" if rec["count"] > 1 else "")
          + ": " + "; ".join(rec["locs"]), fix, d["path"], rec["locs"][0] if rec["locs"] else "", rec["cat"]))
  return out


# --------------------------------------------------------------------------
# e. empty cells, text numbers, glued units
# --------------------------------------------------------------------------

def _cells_issues(unit: _Unit, doc: _Doc) -> list:
  out = []
  path = unit.deliverable["path"]
  tabular = [s for s in doc.sheets if s.kind in ("sheet", "csv")]
  uncached = [(s, rc) for s in tabular for rc in s.uncached]
  if uncached:
    locs = [s.addr(r, c) for s, (r, c) in uncached[:5]]
    out.append(_issue(
        "major", f"{unit.label}: {len(uncached)} formula cells have no stored result (the file was written by a "
        "library and never recalculated), so a program reading values sees empty cells: " + ", ".join(locs),
        "write the computed numbers into these cells (keep formulas only where the brief asks for live formulas)",
        path, locs[0], "deliverable_unparseable"))
  for sheet in tabular:
    hdr = _header_row(sheet)
    if hdr is None:
      continue
    cols = [(c, str(v).strip()) for c, v in enumerate(sheet.rows[hdr]) if not _blank(v)]
    data = _data_rows(sheet, hdr)
    if not data:
      sev = "major" if (unit.template or len(tabular) == 1) else "minor"
      out.append(_issue(sev, f"{unit.label}: '{sheet.name}' has a header row and no data rows under it",
                        "fill one row per required item", path, sheet.addr(hdr, 0), "requirement_omitted"))
      continue
    if len(cols) < 2:
      continue
    regular = []
    for i, row in data:
      filled = sum(1 for c, _ in cols if c < len(row) and not _blank(row[c]))
      if filled <= max(1, len(cols) // 4) or _is_total_at(sheet.rows, i) or _not_an_item(row):
        continue  # section header, note, total or spare row
      regular.append((i, row))
    if not regular:
      continue
    n = len(regular)
    empty_cols, blanks = [], {}
    text_nums, glued, all_glued = [], [], []
    for c, name in cols:
      vals = [(i, row[c] if c < len(row) else None) for i, row in regular]
      filled = [(i, v) for i, v in vals if not _blank(v)]
      if not filled:
        empty_cols.append((c, name))
        continue
      if n >= 5 and 0.8 <= len(filled) / n < 1.0:
        for i, v in vals:
          if _blank(v):
            blanks.setdefault(i, []).append(name)
      real = [(i, v) for i, v in filled if (i, c) not in sheet.filled]
      if sheet.kind == "sheet":
        nums = [v for _, v in real if isinstance(v, (int, float)) and not isinstance(v, bool)]
        strs = [(i, v) for i, v in real if isinstance(v, str)]
        tnum = [(i, v) for i, v in strs if _num(v) is not None]
        gl = [(i, v) for i, v in strs if _num(v) is None and _glued(v)]
        if real and len(nums) / len(real) >= 0.6:
          text_nums += [(sheet.addr(i, c), v) for i, v in tnum]
          glued += [(sheet.addr(i, c), v) for i, v in gl]
        elif len(real) >= 3 and len(tnum) == len(real) and (
            any(re.search(r"[.,%$€£]", v) for _, v in tnum)
            or (not _ID_COL.search(name) and not any(re.match(r"\s*0\d", v) for _, v in tnum))):
          # a whole column of numbers typed as text (integers only when the column is not an id / code column
          # and no value has a leading zero)
          text_nums += [(sheet.addr(i, c), v) for i, v in tnum[:3]]
        elif len(real) >= 3 and len(gl) / len(real) >= 0.8:
          all_glued.append((name, gl[0][1]))
      else:
        nums = [v for _, v in real if _num(v) is not None]
        gl = [(i, v) for i, v in real if isinstance(v, str) and _num(v) is None and _glued(v)]
        if real and len(nums) / len(real) >= 0.6:
          glued += [(sheet.addr(i, c), v) for i, v in gl]
        elif len(real) >= 3 and len(gl) / len(real) >= 0.8:
          all_glued.append((name, gl[0][1]))
    where = sheet.name
    required = [x for x in empty_cols if not _OPTIONAL_COL.search(x[1])]
    optional = [x for x in empty_cols if _OPTIONAL_COL.search(x[1])]
    if required:
      out.append(_issue(
          "major" if unit.template else "minor",
          f"{unit.label}: columns with a header and no values in '{where}' (header read at row {hdr + 1}): "
          + _more([f"'{_cut(nm, 40)}' ({_col_letter(c)})" for c, nm in required], 8),
          "confirm these columns are required; if so, fill every item row (if the header row was misread, "
          "ignore this)", path, sheet.addr(hdr, required[0][0]), "requirement_omitted"))
    if optional:
      out.append(_issue("minor", f"{unit.label}: empty columns in '{where}': "
                        + _more([f"'{_cut(nm, 40)}'" for _, nm in optional], 6),
                        "fill them where something applies", path, sheet.addr(hdr, optional[0][0]),
                        "requirement_omitted"))
    if blanks:
      rows = sorted(blanks)
      detail = [f"row {i + 1} ({_more([_cut(x, 25) for x in blanks[i]], 3)})" for i in rows[:6]]
      out.append(_issue(
          "minor", f"{unit.label}: {len(rows)} rows of '{where}' are blank in columns the other rows fill: "
          + "; ".join(detail) + (f" (+{len(rows) - 6} more rows)" if len(rows) > 6 else ""),
          "confirm each blank is intended (a spare, a note or a total row); fill the ones that belong to an item",
          path, f"{where} row {rows[0] + 1}", "requirement_omitted"))
    if text_nums:
      out.append(_issue(
          "major", f"{unit.label}: numbers stored as text in '{where}': "
          + _more([f"{a} '{_cut(v, 16)}'" for a, v in text_nums], 6),
          "write these cells as numbers (int / float), not strings", path, text_nums[0][0],
          "deliverable_unparseable"))
    if glued:
      out.append(_issue(
          "minor", f"{unit.label}: values with a unit glued on inside numeric columns of '{where}': "
          + _more([f"{a} '{_cut(v, 16)}'" for a, v in glued], 6),
          "confirm: if a program reads this column as numbers, store the bare number and keep the unit in the "
          "header", path, glued[0][0], "unit_error"))
    if all_glued:
      out.append(_issue(
          "minor", f"{unit.label}: columns of '{where}' hold number-plus-unit text in every row: "
          + _more([f"'{_cut(nm, 30)}' (e.g. '{_cut(v, 16)}')" for nm, v in all_glued], 5),
          "if a program will read these as numbers, store bare numbers and move the unit to the header", path,
          where, "unit_error"))
  return out


async def _check_cells(run: _Run) -> list:
  out = []
  for unit, doc in await run.unit_docs():
    if doc.error or not doc.sheets:
      continue
    out += await asyncio.to_thread(_cells_issues, unit, doc)
  return out


# --------------------------------------------------------------------------
# f. required contents
# --------------------------------------------------------------------------

_STOP = frozenset("the a an of for and or to in on at by with from per each all any is are be as that this "
                  "its it into must shall should will".split())


def _words(text: str) -> list:
  return [w for w in re.findall(r"[a-z0-9]+", str(text).lower()) if w not in _STOP and len(w) > 1]


async def _check_required(run: _Run) -> list:
  out = []
  for d in run.files:
    names = [n for n in d.get("required_contents") or [] if isinstance(n, str) and n.strip()]
    if not names:
      continue
    try:
      st = await run.stat(d["path"])
    except Exception as exc:  # pylint: disable=broad-exception-caught
      _reraise_cancel(exc)
      st = None
    if not st:
      continue
    corpus = await run.corpus(d)
    if not corpus.strip():
      run.note(f"{posixpath.basename(d['path'])}: no text could be extracted, required contents not checked")
      continue

    def classify(corpus=corpus, names=names):
      squashed = _squash(corpus)
      lower = squashed.lower()
      normed = _norm(squashed)
      words = set(_words(squashed))
      absent, loose, unsure = [], [], []
      for name in names:
        want = _squash(name)
        if want in squashed:
          continue
        if want.lower() in lower:
          loose.append((want, "letter case differs"))
          continue
        if len(_norm(want)) >= 4 and _norm(want) in normed:
          loose.append((want, "spacing / punctuation differs"))
          continue
        toks = _words(want)
        cover = (sum(1 for t in toks if t in words) / len(toks)) if toks else 0.0
        descriptive = len(toks) >= 5 or len(want) > 60
        if descriptive and cover >= 0.7:
          continue
        if descriptive:
          unsure.append(want)
        else:
          absent.append(want)
      return absent, loose, unsure
    absent, loose, unsure = await asyncio.to_thread(classify)
    path = d["path"]
    if absent:
      out.append(_issue(
          "major", f"required contents not found in {path}: " + _more([f"'{_cut(a, 60)}'" for a in absent], 10, "; "),
          "add each named section / tab / column / field with exactly the brief's wording", path,
          category="requirement_omitted"))
    if loose:
      out.append(_issue(
          "minor", f"required names present in {path} but not spelled as the brief spells them: "
          + _more([f"'{_cut(a, 50)}' ({why})" for a, why in loose], 8, "; "),
          "match the brief's spelling, capitalisation and punctuation exactly", path,
          category="requirement_omitted"))
    if unsure:
      out.append(_issue(
          "minor", f"could not confirm these required contents in {path}: "
          + _more([f"'{_cut(a, 70)}'" for a in unsure], 6, "; "),
          "check that the deliverable covers each of them explicitly", path, category="requirement_omitted"))
  return out


# --------------------------------------------------------------------------
# g. ledger gate
# --------------------------------------------------------------------------

def _val(v) -> str:
  if v in (None, ""):
    return "?"
  if isinstance(v, (int, float)) and not isinstance(v, bool):
    return f"{float(v):.6g}"
  return _cut(v, 16)


def _row_desc(r: dict) -> str:
  text = f"{r.get('id')}"
  if r.get("item") and str(r["item"]) not in text:
    text += f" [{_cut(r['item'], 24)}]"
  text += f" {_cut(r.get('statement', ''), 70)}"
  comp, lim = r.get("computed"), r.get("limit")
  if comp not in (None, "") or lim not in (None, ""):
    op = ">=" if r.get("sense") == "min" else "<="
    text += f" ({_val(comp)} {op} {_val(lim)} {r.get('unit') or ''})".replace(" )", ")")
  return text


def _group_rows(rows: list, severity: str, lead: str, fix: str, category: str, limit: int = 8) -> list:
  out = []
  for r in rows[:limit]:
    out.append(_issue(severity, f"{lead}: {_row_desc(r)}", fix, "", f"ledger {r.get('id')}", category))
  if len(rows) > limit:
    rest = rows[limit:]
    out.append(_issue(severity, f"{lead}: {len(rest)} more ledger rows: " + _more([r.get("id") for r in rest], 25),
                      fix, "", "ledger", category))
  return out


async def _check_ledger(run: _Run) -> list:
  out = []
  ledger = run.state.ledger if isinstance(run.state.ledger, dict) else {}
  cons = [r for r in ledger.get("constraints") or [] if isinstance(r, dict)]
  nums = [r for r in ledger.get("numbers") or [] if isinstance(r, dict)]
  hard_fail = [r for r in cons if r.get("hard", True) and r.get("status") == "fail"]
  hard_unknown = [r for r in cons if r.get("hard", True) and r.get("status") not in ("pass", "fail", "assumed")]
  soft_fail = [r for r in cons if not r.get("hard", True) and r.get("status") == "fail"]
  warned = [r for r in cons if r.get("warning") and r.get("status") == "pass"]
  assumed = [r for r in cons if r.get("hard", True) and r.get("status") == "assumed"]
  out += _group_rows(
      hard_fail, "blocker", "hard constraint FAILS",
      "change the design until it passes, recompute, update the deliverable and the ledger row; only if it "
      "cannot pass, set the row to 'assumed' with a note and declare it in the closing summary",
      "hard_constraint_breach")
  out += _group_rows(
      warned, "major", "ledger row says 'pass' but its numbers breach the limit",
      "recheck the row: fix the design or the status (or the sense of the limit)", "hard_constraint_breach", 5)
  out += _group_rows(
      hard_unknown, "major", "hard constraint not checked",
      "run its check for every item it governs and record the result with ledger_constraint", "constraint_missed")
  out += _group_rows(
      soft_fail, "major", "soft constraint fails",
      "fix it if it is cheap (every constraint counts toward the score), then update the row", "constraint_missed", 5)
  if assumed:
    out.append(_issue(
        "minor", f"{len(assumed)} hard constraints are recorded as assumptions: " + _more([r.get("id") for r in assumed], 12),
        "state each assumption explicitly in the deliverable and in the closing summary", "", "ledger",
        "constraint_missed"))
  covered = {str(r.get("id")) for r in cons} | {str(r.get("ref")) for r in cons if r.get("ref")}
  covered |= {str(r.get("id")).split("/", 1)[0] for r in cons}
  missing = [h for h in run.contract.get("hard_constraints") or []
             if isinstance(h, dict) and h.get("id") and str(h["id"]) not in covered]
  if missing:
    out.append(_issue(
        "major", "hard constraints of the contract with no ledger row: "
        + _more([f"{h['id']} {_cut(h.get('statement', ''), 50)}" for h in missing], 8, "; "),
        "check each one for every item and record it with ledger_constraint(id=<contract id>, ...)", "", "ledger",
        "constraint_missed"))
  # requirements whose check was never recorded
  recorded = {str(r.get("id")) for r in cons if r.get("status") in ("pass", "fail", "assumed")}
  recorded |= {str(r.get("ref")) for r in cons if r.get("ref") and r.get("status") in ("pass", "fail", "assumed")}
  recorded |= {str(r.get("id")) for r in nums}
  blob = " ".join(
      " ".join(str(r.get(k) or "") for k in ("id", "name", "note", "source", "statement", "formula", "requirement"))
      for r in cons + nums)
  open_reqs = []
  for q in run.contract.get("requirements") or []:
    if not isinstance(q, dict) or not q.get("id") or not q.get("check"):
      continue
    qid = str(q["id"])
    if qid in recorded or re.search(rf"(?<![A-Za-z0-9]){re.escape(qid)}(?![A-Za-z0-9])", blob):
      continue
    open_reqs.append(q)
  if open_reqs:
    hard = [q for q in open_reqs if q.get("hard")]
    sev = "major" if hard else "minor"
    ordered = hard + [q for q in open_reqs if not q.get("hard")]
    out.append(_issue(
        sev, f"{len(open_reqs)} contract requirements have no recorded check"
        + (f" ({len(hard)} of them hard)" if hard else "") + ": " + _more([q["id"] for q in ordered], 25),
        "run each requirement's check and record it: ledger_constraint(id=<requirement id>, status=..., note=...)",
        "", "ledger", "requirement_omitted"))
  return out


# --------------------------------------------------------------------------
# h. totals
# --------------------------------------------------------------------------

def _decimals(v) -> int:
  if isinstance(v, str):
    m = re.search(r"\.(\d+)", v)
    return min(4, len(m.group(1))) if m else 0
  if isinstance(v, float) and not v.is_integer():
    return 2
  return 0


def _totals_issues(unit: _Unit, doc: _Doc) -> list:
  out = []
  path = unit.deliverable["path"]
  for sheet in doc.sheets:
    hdr = _header_row(sheet)
    start = (hdr + 1) if hdr is not None else 0
    header = sheet.rows[hdr] if hdr is not None else []
    bad = []
    rows = sheet.rows
    for i in range(start + 2, min(len(rows), 3000)):
      row = rows[i]
      if not _is_total_at(rows, i):
        continue
      label = _row_label(row) or ""
      is_sub = bool(re.match(r"sub", label, re.I))
      above = []  # (index, row, kind) from the header down to this row
      for k in range(start, i):
        r = rows[k]
        if all(_blank(c) for c in r):
          continue
        kind = "total" if _is_total_at(rows, k) else "data"
        if kind == "total" and re.match(r"sub", _row_label(r) or "", re.I):
          kind = "sub"
        above.append((k, r, kind))
      if len([1 for _, _, kind in above if kind == "data"]) < 2:
        continue
      last_break = max([n for n, (_, _, kind) in enumerate(above) if kind in ("total", "sub")], default=-1)
      last_total = max([n for n, (_, _, kind) in enumerate(above) if kind == "total"], default=-1)
      for c, v in enumerate(row):
        x = _num(v)
        if x is None or (i, c) in sheet.filled:
          continue
        name = str(header[c]) if c < len(header) and not _blank(header[c]) else ""
        if name and _NON_ADDITIVE.search(name):
          continue

        def col(items, c=c):
          vals = []
          for k, r, _ in items:
            if c < len(r) and (k, c) not in sheet.filled:
              y = _num(r[c])
              if y is not None:
                vals.append((k, y, r[c]))
          return vals
        block = col([a for a in above[last_break + 1:] if a[2] == "data"])
        whole = col([a for a in above[last_total + 1:] if a[2] == "data"])
        subs = col([a for a in above[last_total + 1:] if a[2] == "sub"])
        every = col([a for a in above if a[2] == "data"])
        candidates = []
        for vals in (block, whole, every):
          if len(vals) >= 2:
            candidates.append((sum(y for _, y, _ in vals), vals))
        if not is_sub and len(subs) >= 1:
          candidates.append((sum(y for _, y, _ in subs), subs))
          if block:
            candidates.append((sum(y for _, y, _ in subs) + sum(y for _, y, _ in block), subs + block))
        if not candidates:
          continue
        data_rows = [a for a in above[last_break + 1:] if a[2] == "data"]
        if block and len(block) < 0.6 * len(data_rows):
          continue  # the column is mostly empty above: not a summed column
        ok = False
        closest = None
        for total, vals in candidates:
          step = 10.0 ** -max([_decimals(raw) for _, _, raw in vals] + [_decimals(v)])
          tol = max(0.005 * abs(total), 0.5 * step * (len(vals) + 1))
          if abs(x - total) <= tol:
            ok = True
            break
          if closest is None or abs(x - total) < abs(x - closest[0]):
            closest = (total, vals)
        if ok or closest is None:
          continue
        ys = [y for _, y, _ in (block or closest[1])]
        alt = [max(ys), min(ys), sum(ys) / len(ys), float(len(ys))]
        if any(abs(x - a) <= max(0.005 * abs(a), 1e-9) for a in alt):
          continue  # an average, extreme or count, not a sum
        total, vals = closest
        if abs(x - total) <= max(0.01 * abs(total), 0.011):
          continue  # within one percent: not a clear mismatch
        first, last = vals[0][0], vals[-1][0]
        bad.append((sheet.addr(i, c), label, x, total, sheet.addr(first, c), sheet.addr(last, c),
                    _total_severity(label, name)))
    for addr, label, x, total, a0, a1, sev in bad[:4]:
      out.append(_issue(
          sev, f"{unit.label}: the row labelled '{_cut(label, 30)}' holds {x:,.6g} at {addr} but the rows above "
          f"({a0} to {a1.split('!')[-1]}) sum to {total:,.6g} (difference {x - total:,.6g})",
          ("recompute the total from the rows it sums (or fix the rows) and write the corrected value" if sev == "major"
           else "confirm whether this row is the sum of the rows above; if it is, recompute it"), path, addr,
          "arithmetic_error"))
    if len(bad) > 4:
      out.append(_issue("major", f"{unit.label}: {len(bad) - 4} more total cells of '{sheet.name}' do not match "
                        "their rows: " + _more([b[0] for b in bad[4:]], 8),
                        "recompute every total of this table", path, sheet.name, "arithmetic_error"))
  return out


async def _check_totals(run: _Run) -> list:
  out = []
  for unit, doc in await run.unit_docs():
    if doc.error or not doc.sheets:
      continue
    out += await asyncio.to_thread(_totals_issues, unit, doc)
  return out


# --------------------------------------------------------------------------
# i. numbers ledger cross-check
# --------------------------------------------------------------------------

_TEXT_NUMBER = re.compile(r"(?<![\w.])[-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:[eE][-+]?\d+)?")


def _doc_numbers(doc: _Doc) -> list:
  vals = set()
  for sheet in doc.sheets:
    for row in sheet.rows:
      for v in row:
        x = _num(v)
        if x is not None:
          vals.add(x)
  for m in _TEXT_NUMBER.finditer(doc.text[:1_500_000]):
    try:
      vals.add(float(m.group(0).replace(",", "")))
    except ValueError:
      continue
  return list(vals)


def _sig(x: float, s: int) -> float:
  if x == 0:
    return 0.0
  return round(x, s - 1 - int(math.floor(math.log10(abs(x)))))


def _appears(v: float, pool: list) -> bool:
  """Whether `v` appears in the sorted `pool` in a plausible rounding or unit scale."""
  if not pool:
    return False
  for scale in (1.0, 100.0, 0.01, 1000.0, 0.001, 1e6, 1e-6):
    t = v * scale
    forms = {t} | {round(t, d) for d in range(0, 7)} | {_sig(t, s) for s in range(2, 9)}
    for f in forms:
      tol = max(1e-9, 1e-6 * abs(f))
      k = bisect.bisect_left(pool, f - tol)
      if k < len(pool) and pool[k] <= f + tol:
        return True
    # a full-precision value in the file that rounds to the ledger's figure
    tol = 5e-4 * abs(t)
    k = bisect.bisect_left(pool, t - tol)
    if k < len(pool) and pool[k] <= t + tol:
      return True
  return False


async def _check_numbers(run: _Run) -> list:
  ledger = run.state.ledger if isinstance(run.state.ledger, dict) else {}
  rows = []
  for r in ledger.get("numbers") or []:
    if not isinstance(r, dict) or not r.get("name") or not isinstance(r.get("value"), (int, float)):
      continue
    if str(r.get("deliverable") or "").strip().lower() in ("none", "no", "-", "n/a", "intermediate", "false"):
      continue
    rows.append(r)
  if not rows or not run.files:
    return []
  pairs = await run.unit_docs()
  docs = [doc for _, doc in pairs if not doc.error and (doc.text or doc.sheets)]
  if not docs:
    return []

  def work():
    pool_by_path: dict = {}
    for unit, doc in pairs:
      if doc.error:
        continue
      pool_by_path.setdefault(unit.deliverable["path"], set()).update(_doc_numbers(doc))
    everything = sorted(set().union(*pool_by_path.values())) if pool_by_path else []
    sorted_by_path = {p: sorted(v) for p, v in pool_by_path.items()}
    missing = []
    for r in rows:
      v = float(r["value"])
      target = str(r.get("deliverable") or "").strip()
      pool = sorted_by_path.get(target) or everything
      if not _appears(v, pool) and not _appears(v, everything):
        missing.append(r)
    return missing
  missing = await asyncio.to_thread(work)
  if not missing:
    return []
  if len(missing) == len(rows) and len(rows) >= 3:
    lead = f"none of the {len(rows)} ledger numbers appears in any deliverable"
  else:
    lead = f"{len(missing)} of {len(rows)} ledger numbers appear in no deliverable (computed but never written?)"
  detail = [f"{_cut(r.get('name'), 40)} = {r.get('text') or r.get('value')} {r.get('unit') or ''}".strip()
            for r in missing[:8]]
  return [_issue(
      "minor", lead + ": " + "; ".join(detail) + (f" (+{len(missing) - 8} more)" if len(missing) > 8 else ""),
      "write each result into its deliverable, or mark the row as intermediate (deliverable='none'); if the "
      "deliverable shows a different value, find out which one is right", "", "ledger numbers",
      "requirement_omitted")]


# --------------------------------------------------------------------------
# j. objective
# --------------------------------------------------------------------------

_BASELINE = re.compile(r"baseline|naive|na[iï]ve|unoptimi[sz]ed|un-optimi[sz]ed|reference design|as-is|do-nothing", re.I)


async def _check_objective(run: _Run) -> list:
  obj = run.contract.get("objective") or {}
  if not isinstance(obj, dict) or obj.get("direction") not in ("min", "max"):
    return []
  ledger = run.state.ledger if isinstance(run.state.ledger, dict) else {}
  nums = [r for r in ledger.get("numbers") or [] if isinstance(r, dict)]
  metric_words = set(_words(f"{obj.get('metric', '')}")) or set(_words(obj.get("statement", "")))
  metric_words -= {"total", "minimum", "maximum", "minimise", "minimize", "maximise", "maximize", "min", "max",
                   "lowest", "highest", "design", "compliant"}

  def text_of(r):
    return " ".join(str(r.get(k) or "") for k in ("id", "name", "formula", "source", "inputs", "script"))
  has_metric = any(metric_words & set(_words(f"{r.get('id', '')} {r.get('name', '')}")) for r in nums) \
      or any(re.search(r"objective", text_of(r), re.I) for r in nums)
  has_baseline = any(_BASELINE.search(text_of(r)) for r in nums)
  notebook = str(getattr(run.state, "notebook", "") or "")
  if not has_baseline and re.search(r"(baseline|naive|unoptimi[sz]ed)[^\n]{0,80}\d", notebook, re.I):
    has_baseline = True
  if has_metric and has_baseline:
    return []
  metric = _cut(obj.get("metric") or obj.get("statement") or "the objective", 80)
  fix = (f"compute {metric} for the delivered design and for the unoptimised compliant baseline, record both with "
         "ledger_number (name the baseline row 'baseline ...'), try the cheapest changes that keep every hard "
         "constraint passing, and report the difference")
  if not has_metric and not has_baseline:
    return [_issue("major", f"objective not evaluated against the naive compliant baseline: the ledger holds no "
                   f"value of {metric} and no baseline ({obj.get('direction')}imise)", fix, "", "ledger numbers",
                   "objective_suboptimal")]
  what = "no baseline value to compare it with" if has_metric else f"no value that looks like {metric}"
  return [_issue("minor", f"objective comparison incomplete: the ledger holds {what}", fix, "", "ledger numbers",
                 "objective_suboptimal")]


# --------------------------------------------------------------------------
# k. deliverable-folder hygiene
# --------------------------------------------------------------------------

async def _check_hygiene(run: _Run) -> list:
  if run.io is None or not run.files:
    return []
  out = []
  contracted = {d["path"].rstrip("/") for d in run.files}
  folders: dict = {}  # folder -> is a directory deliverable
  for d in run.files:
    try:
      st = await run.stat(d["path"])
    except Exception as exc:  # pylint: disable=broad-exception-caught
      _reraise_cancel(exc)
      st = None
    if st and st.get("is_dir"):
      folders[d["path"].rstrip("/")] = True
    else:
      folders.setdefault(posixpath.dirname(d["path"].rstrip("/")) or "/", False)
  task_wd = (getattr(run.state, "task_workdir", "") or "").rstrip("/")
  started = await run.run_start()
  for folder, whole in list(folders.items())[:12]:
    try:
      entries = await run.tree(folder, 6 if whole else 1, 2100 if whole else 1200)
    except asyncio.TimeoutError:
      run.note(f"hygiene check of {folder} timed out")
      continue
    except Exception as exc:  # pylint: disable=broad-exception-caught
      _reraise_cancel(exc)
      continue
    if not entries:
      continue

    def ours(e):
      """Written or changed during this run (older files belong to the project)."""
      m = e.get("mtime")
      return isinstance(m, (int, float)) and bool(started) and m >= started - 5
    stray, links, zero, big, scripts, working = [], [], [], [], [], []
    for e in entries:
      p = str(e.get("path", "")).rstrip("/")
      name = posixpath.basename(p)
      if p in contracted or not name:
        continue
      kind = e.get("type")
      if kind == "l":
        if whole or ours(e):
          links.append(p)
        continue
      if task_wd and (p == task_wd or p.startswith(task_wd + "/")):
        stray.append(p)
        continue
      if not ours(e):
        continue
      if kind == "d":
        if _JUNK_NAME.match(name):
          stray.append(p + "/")
        continue
      size = e.get("size") or 0
      if _JUNK_NAME.match(name) or name in _HARNESS_NAMES:
        stray.append(p)
      elif not whole and _WORK_NAME.search(posixpath.splitext(name)[0]):
        working.append(p)
      elif _ext(name) in _SCRIPT_EXT:
        scripts.append(p)
      elif size == 0 and name != ".keep":
        zero.append(p)
      if size > MAX_FILE_BYTES:
        big.append(p)
    label = "deliverable folder" if whole else "folder"
    if links:
      out.append(_issue("blocker" if whole else "major", f"symlinks in the {label} {folder}: " + _more(links, 4),
                        "replace each link with a regular file or remove it", folder if whole else "", folder,
                        "deliverable_path_wrong"))
    if stray:
      out.append(_issue("major" if whole else "minor",
                        f"stray working files in the {label} {folder}: " + _more(stray, 6),
                        "delete them (keep working files in the harness working folder, never beside deliverables)",
                        folder if whole else "", folder, "deliverable_path_wrong"))
    if working:
      out.append(_issue("minor", f"files written during this run beside the deliverables in {folder} that look like "
                        "working copies and are not in the contract: " + _more(working, 6),
                        "confirm each is not wanted, then delete it (a grader may read every file in the folder)",
                        "", folder, "deliverable_path_wrong"))
    if scripts:
      out.append(_issue("minor", f"helper scripts or logs written into the {label} {folder} that the contract "
                        "does not list: " + _more(scripts, 5),
                        "remove them unless the brief asks for them as deliverables (then add them to the "
                        "contract)", folder if whole else "", folder, "deliverable_path_wrong"))
    if zero:
      out.append(_issue("major" if whole else "minor", f"zero-byte files in the {label} {folder}: " + _more(zero, 5),
                        "write their content or delete them", folder if whole else "", folder,
                        "deliverable_unparseable"))
    if big:
      out.append(_issue("blocker" if whole else "major", f"files over 95 MiB in {folder}: " + _more(big, 3),
                        "shrink or remove them (files over 95 MiB are not collected)", folder if whole else "", folder,
                        "deliverable_unparseable"))
    by_lower: dict = {}
    for e in entries:
      p = str(e.get("path", "")).rstrip("/")
      by_lower.setdefault(p.lower(), set()).add(p)
    twins = [sorted(v) for v in by_lower.values() if len(v) > 1]
    twins = [t for t in twins if whole or any(x in contracted for x in t)
             or any(ours(e) for e in entries if str(e.get("path", "")).rstrip("/") in t)]
    if twins:
      out.append(_issue("major", f"names that differ only by letter case in {folder}: "
                        + _more([" vs ".join(t) for t in twins], 3, "; "),
                        "keep only the file with the exact name the brief uses", folder if whole else "", folder,
                        "deliverable_path_wrong"))
    if whole:
      n_files = sum(1 for e in entries if e.get("type") != "d")
      if n_files > MAX_FILES or len(entries) >= 2100:
        out.append(_issue("major", f"deliverable folder {folder} holds more than {MAX_FILES} files",
                          "remove everything the brief does not ask for", folder, folder, "deliverable_path_wrong"))
  return out


# --------------------------------------------------------------------------
# l. app actions
# --------------------------------------------------------------------------

_EVIDENCE = re.compile(r"\b(?:verified|confirmed|read[- ]?back|readback|sent|done|completed?|updated|created|"
                       r"closed|submitted|ok)\b|✓|✔", re.I)
_NOT_DONE = re.compile(r"\b(?:not|no|never|pending|todo|to do|to-do|yet|incomplete|unverified|failed|fails|"
                       r"outstanding|open|still|missing|unable|could not|cannot|can't|didn't|did not)\b|✗|✘|❌", re.I)


async def _check_apps(run: _Run) -> list:
  actions = [a for a in run.contract.get("app_actions") or [] if isinstance(a, dict) and a.get("id")]
  records = [d for d in run.deliverables if d.get("kind") == "app_record" and d.get("id")]
  if not actions and not records:
    return []
  ledger = run.state.ledger if isinstance(run.state.ledger, dict) else {}
  cons = [r for r in ledger.get("constraints") or [] if isinstance(r, dict)]
  notebook = str(getattr(run.state, "notebook", "") or "")
  out = []
  open_items = []
  for a in actions + records:
    aid = str(a["id"])
    rx = re.compile(rf"(?<![A-Za-z0-9]){re.escape(aid)}(?![A-Za-z0-9])")
    done = any((str(r.get("id")) == aid or str(r.get("ref")) == aid or str(r.get("id")).startswith(aid + "/"))
               and r.get("status") in ("pass", "assumed") for r in cons)
    if not done:
      done = any(rx.search(line) and _EVIDENCE.search(line) and not _NOT_DONE.search(line)
                 for line in notebook.splitlines())
    if not done:
      done = any(rx.search(str(r.get("note") or "")) and r.get("status") == "pass" for r in cons)
    if not done:
      open_items.append(a)
  for a in open_items[:8]:
    what = _cut(f"{a.get('app', '')}: {a.get('action') or a.get('note') or a.get('path') or ''}".strip(": "), 110)
    out.append(_issue(
        "major", f"app action {a['id']} is unverified ({what})",
        f"read the record back through the app's tools to confirm it, then record it: "
        f"ledger_constraint(id='{a['id']}', status='pass', hard=false, note=<what the read-back showed>)",
        "", f"app action {a['id']}", "requirement_omitted"))
  if len(open_items) > 8:
    out.append(_issue("major", f"{len(open_items) - 8} more app actions are unverified: "
                      + _more([a["id"] for a in open_items[8:]], 20), "confirm each by a read-back and record it",
                      "", "app actions", "requirement_omitted"))
  return out


# --------------------------------------------------------------------------
# m. unit sanity
# --------------------------------------------------------------------------

_HEADER_UNIT = re.compile(r"^(.*?)[\s,]*[\(\[]\s*([^\)\]\s][^\)\]]{0,14})\s*[\)\]]\s*$")
_SI = frozenset("mm cm m km kn n mn pa kpa mpa gpa kg t °c k l/s m3/s m3/h m² m2 m³ m3 mm² mm2 kn/m kn/m2 "
                "kn/m² kpa·m w/m2 w/m² lux kj kg/m3 kn·m knm n·m nm l m/s".split())
_US = frozenset("in ft yd mi lb lbs lbf kip kips psi ksi psf pcf plf klf °f gpm cfm btu btu/h btuh mbh ton tons "
                "hp ft2 ft² sf sq.ft sqft in2 in² cy fpm ft-lb kip-ft k-ft lb-ft fc gal".split())


def _unit_key(u: str) -> str:
  return re.sub(r"\s+", "", str(u or "")).strip(".").lower().replace("μ", "µ")


# unit token -> physical dimension (lower-cased keys; kW and kVA are different quantities)
_UNIT_DIM = {}
for _dim, _units in (
    ("length", "mm cm m km in ft yd mi µm"),
    ("area", "mm2 mm² cm2 cm² m2 m² km2 ha in2 in² ft2 ft² sf sqft sq.ft ac acre acres"),
    ("volume", "m3 m³ l ml gal cy ft3 ft³ cf yd3"),
    ("force", "n kn mn lbf kip kips"),
    ("stress", "pa kpa mpa gpa psi ksi psf bar mbar kn/m2 kn/m² n/mm2 n/mm²"),
    ("mass", "g kg t tonne tonnes lb lbs ton tons"),
    ("power", "w kw mw gw hp btu/h btuh mbh"),
    ("apparent", "va kva mva"),
    ("reactive", "var kvar mvar"),
    ("energy", "j kj mj wh kwh mwh gwh btu"),
    ("current", "a ka ma"),
    ("voltage", "v kv mv"),
    ("resistance", "ω ohm ohms mω kω"),
    ("flow", "l/s m3/s m3/h m³/s m³/h gpm cfm l/min"),
    ("speed", "m/s km/h mph fpm ft/s"),
    ("temperature", "°c °f k degc degf"),
    ("moment", "kn·m knm kn-m n·m nm n-m kip-ft k-ft lb-ft ft-lb kip-in"),
    ("line load", "kn/m n/m plf klf"),
    ("time", "s sec min h hr hrs hours days yr years"),
    ("frequency", "hz khz"),
    ("ratio", "%"),
    ("illuminance", "lux lx fc"),
    ("cost", "usd eur gbp $ €"),
):
  for _u in _units.split():
    _UNIT_DIM[_u] = _dim


async def _check_units(run: _Run) -> list:
  ledger = run.state.ledger if isinstance(run.state.ledger, dict) else {}
  facts: dict = {}  # normalised quantity name -> {unit key: {"unit", "values", "where"}}

  def add(name, unit, value, where):
    nk, uk = _norm(name), _unit_key(unit)
    if len(nk) < 3 or uk not in _UNIT_DIM:
      return  # only real unit tokens: '(Phase A)' or '(typ.)' is not a unit
    rec = facts.setdefault(nk, {}).setdefault(uk, {"unit": str(unit).strip(), "values": [], "where": where,
                                                  "name": _cut(name, 40)})
    if value is not None and len(rec["values"]) < 400:
      rec["values"].append(value)
  for r in ledger.get("numbers") or []:
    if isinstance(r, dict) and r.get("name") and r.get("unit"):
      add(r["name"], r["unit"], r.get("value") if isinstance(r.get("value"), (int, float)) else None, "ledger")
  pairs = await run.unit_docs() if run.io is not None else []
  seen_units = set()
  for unit, doc in pairs:
    if doc.error:
      continue
    for sheet in doc.sheets:
      hdr = _header_row(sheet)
      if hdr is None:
        continue
      for c, v in enumerate(sheet.rows[hdr]):
        if not isinstance(v, str):
          continue
        m = _HEADER_UNIT.match(v.strip())
        if not m or not m.group(1).strip():
          continue
        seen_units.add(_unit_key(m.group(2)))
        vals = [_num(row[c]) for _, row in _data_rows(sheet, hdr)[:300] if c < len(row)]
        vals = [x for x in vals if x is not None]
        where = f"{unit.label} {sheet.addr(hdr, c)}"
        add(m.group(1), m.group(2), None, where)
        for x in vals[:300]:
          add(m.group(1), m.group(2), x, where)
  for r in ledger.get("numbers") or []:
    if isinstance(r, dict) and r.get("unit"):
      seen_units.add(_unit_key(r["unit"]))
  out = []
  clear, soft = [], []
  for by_unit in facts.values():
    if len(by_unit) < 2:
      continue
    keys = list(by_unit)
    pairs = [(a, b) for a in range(len(keys)) for b in range(a + 1, len(keys))
             if _UNIT_DIM.get(keys[a]) == _UNIT_DIM.get(keys[b])]
    if not pairs:
      continue  # different quantities (kW and kVA, A and V): no clash
    same = None
    for a, b in pairs:
      va = {round(x, 9) for x in by_unit[keys[a]]["values"] if abs(x) > 1.5 or (x != 0 and not float(x).is_integer())}
      vb = {round(x, 9) for x in by_unit[keys[b]]["values"] if abs(x) > 1.5 or (x != 0 and not float(x).is_integer())}
      common = va & vb
      if common:
        same = (by_unit[keys[a]], by_unit[keys[b]], sorted(common)[0])
        break
    recs = [by_unit[keys[pairs[0][0]]], by_unit[keys[pairs[0][1]]]]
    if same:
      clear.append(f"'{same[0]['name']}' = {same[2]:g} is given in {same[0]['unit']} ({same[0]['where']}) and in "
                   f"{same[1]['unit']} ({same[1]['where']})")
    else:
      soft.append(f"'{recs[0]['name']}' in " + " and ".join(f"{r['unit']} ({_cut(r['where'], 50)})" for r in recs[:3]))
  if clear:
    out.append(_issue("minor", "the same number is given in two units of one quantity: " + _more(clear, 4, "; "),
                      "confirm whether a conversion was missed; if so, convert and make value and unit agree",
                      "", "units", "unit_error"))
  if soft:
    out.append(_issue("minor", "one quantity is carried in two units: " + _more(soft, 5, "; "),
                      "confirm each conversion was made explicitly", "", "units", "unit_error"))
  si = sorted(u for u in seen_units if u in _SI)
  us = sorted(u for u in seen_units if u in _US)
  if len(si) >= 2 and len(us) >= 2:
    out.append(_issue("minor", f"mixed unit systems: SI ({_more(si, 5)}) and US customary ({_more(us, 5)}) units "
                      "appear together", "use the unit system of the brief throughout, or state every conversion",
                      "", "units", "unit_error"))
  return out


# --------------------------------------------------------------------------
# orchestration
# --------------------------------------------------------------------------

_CHECKS = (
    ("paths", _check_paths, True),
    ("parse", _check_parse, True),
    ("ledger", _check_ledger, True),
    ("template", _check_template, False),
    ("unfinished", _check_unfinished, False),
    ("cells", _check_cells, False),
    ("contents", _check_required, False),
    ("totals", _check_totals, False),
    ("numbers", _check_numbers, False),
    ("objective", _check_objective, False),
    ("hygiene", _check_hygiene, False),
    ("apps", _check_apps, False),
    ("units", _check_units, False),
)


async def _guard(run: _Run, name: str, fn) -> list:
  try:
    result = await fn(run)
    return [i for i in result or [] if isinstance(i, dict)]
  except asyncio.CancelledError:
    raise
  except Exception as exc:  # pylint: disable=broad-exception-caught
    _reraise_cancel(exc)
    try:
      run.state.event("lint_check_failed", check=name, error=type(exc).__name__)
    except Exception:  # pylint: disable=broad-exception-caught
      pass
    return [_issue("minor", f"linter check '{name}' could not run ({type(exc).__name__}): its findings are missing",
                   "verify this aspect by hand", "", f"lint:{name}", "tool_call_error")]


def _finish(issues: list) -> list:
  """De-duplicates, orders by severity, caps the list and assigns ids L1.."""
  seen, uniq = set(), []
  for i in issues:
    key = (i.get("severity"), i.get("deliverable"), i.get("problem"))
    if key in seen:
      continue
    seen.add(key)
    uniq.append(i)
  uniq.sort(key=lambda i: SEVERITIES.index(i["severity"]) if i.get("severity") in SEVERITIES else 2)
  if len(uniq) > MAX_ISSUES:
    rest = uniq[MAX_ISSUES - 1:]
    counts = {s: sum(1 for i in rest if i["severity"] == s) for s in SEVERITIES}
    uniq = uniq[:MAX_ISSUES - 1] + [_issue(
        "minor", f"{len(rest)} further findings were dropped from this list ("
        + ", ".join(f"{n} {s}" for s, n in counts.items() if n) + "): fix the listed ones and lint again",
        "", "", "lint", "tool_call_error")]
  for n, i in enumerate(uniq, 1):
    i["id"] = f"L{n}"
  return uniq


async def _run_checks(ctx, checks: list, budget_sec: float, readable: bool = False, quick: bool = True) -> list:
  run = _Run(ctx, budget_sec, quick)
  tasks: dict = {}
  issues: list = []
  try:
    for name, fn in checks:
      if fn is _check_paths:
        async def paths(r, readable=readable):
          return await _check_paths(r, readable)
        tasks[asyncio.ensure_future(_guard(run, name, paths))] = name
      else:
        tasks[asyncio.ensure_future(_guard(run, name, fn))] = name
    try:
      done, pending = await asyncio.wait(list(tasks), timeout=max(0.5, budget_sec))
    except asyncio.CancelledError:
      for t in tasks:
        t.cancel()
      raise
    for t in pending:
      t.cancel()
    cancel_exc = None
    for t in tasks:  # creation order keeps the gap list stable between runs
      if t not in done or t.cancelled():
        continue
      exc = t.exception()
      if exc is not None:
        if _is_cancel(exc):
          cancel_exc = exc
        else:
          issues.append(_issue("minor", f"linter check '{tasks[t]}' could not run ({type(exc).__name__})",
                               "verify this aspect by hand", "", f"lint:{tasks[t]}", "tool_call_error"))
        continue
      issues += t.result()
    if pending:
      await asyncio.gather(*pending, return_exceptions=True)
    for task in run.memo.values():
      if not task.done():
        task.cancel()
      elif not task.cancelled() and task.exception() is not None and _is_cancel(task.exception()):
        cancel_exc = cancel_exc or task.exception()
    if cancel_exc is not None:
      raise cancel_exc
    if pending:
      names = sorted(tasks[t] for t in pending)
      issues.append(_issue(
          "minor", f"lint time budget ({budget_sec:.0f} s) reached: checks not finished: " + ", ".join(names),
          "run lint again later or verify these aspects by hand", "", "lint", "time_exhausted"))
    for text in run.notes[:6]:
      issues.append(_issue("minor", text, "", "", "lint", "tool_call_error"))
  finally:
    for task in run.memo.values():
      if not task.done():
        task.cancel()
      elif not task.cancelled():
        task.exception()  # mark retrieved
    run.cleanup()
  return _finish(issues)


async def run_linters(ctx, quick: bool = False, budget_sec: float = 120.0) -> list:
  """Runs the programmatic checks and returns the numbered gap list.

  quick=True runs only path existence, parseability and the ledger gate. The
  run is time-boxed: checks still running at `budget_sec` are dropped and a
  `minor` note names them. Only cancellation propagates.
  """
  checks = [(name, fn) for name, fn, in_quick in _CHECKS if in_quick or not quick]
  t0 = time.monotonic()
  issues = await _run_checks(ctx, checks, float(budget_sec), quick=bool(quick))
  try:
    counts = {s: sum(1 for i in issues if i["severity"] == s) for s in SEVERITIES}
    ctx.state.event("lint", quick=bool(quick), seconds=round(time.monotonic() - t0, 1), **counts)
    try:
      ctx.state.save()
    except Exception:  # pylint: disable=broad-exception-caught
      pass
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  return issues


async def path_check(ctx, budget_sec: float = 20.0) -> list:
  """Close-time check: every contracted path exists, is a regular non-empty
  file (or non-empty folder) and reads back. Finishes in seconds and never
  raises for an ordinary failure (only cancellation propagates)."""
  try:
    return await _run_checks(ctx, [("paths", _check_paths)], float(budget_sec), readable=True)
  except asyncio.CancelledError:
    raise
  except Exception as exc:  # pylint: disable=broad-exception-caught
    _reraise_cancel(exc)
    return _finish([_issue("minor", f"path check could not run ({type(exc).__name__})",
                           "confirm by hand that every deliverable exists at its exact path", "", "lint:paths",
                           "tool_call_error")])


def render_issues(issues: list, max_chars: int = 4000) -> str:
  """The numbered gap list as text, or "PASS" when there is none."""
  rows = [i for i in issues or [] if isinstance(i, dict)]
  if not rows:
    return "PASS"
  rows = sorted(rows, key=lambda i: SEVERITIES.index(i.get("severity")) if i.get("severity") in SEVERITIES else 2)
  counts = {s: sum(1 for i in rows if i.get("severity") == s) for s in SEVERITIES}
  head = f"{len(rows)} gaps (" + ", ".join(f"{n} {s}" for s, n in counts.items() if n) + "), by score impact:"

  def line(i, w):
    text = f"{i.get('id') or '-'} [{i.get('severity', 'minor')}]"
    problem = str(i.get("problem") or "")
    deliv = str(i.get("deliverable") or "")
    if deliv and deliv not in problem:
      text += f" {deliv}"
    loc = str(i.get("location") or "")
    if loc and loc not in problem:
      text += f" @ {_cut(loc, 60)}"
    text += f": {_cut(problem, w)}"
    if i.get("fix"):
      text += f" FIX: {_cut(i['fix'], max(60, w // 2))}"
    return text
  for w in (700, 400, 260, 180, 120):
    lines = [line(i, w) for i in rows]
    text = head + "\n" + "\n".join(lines)
    if len(text) <= max_chars:
      return text
  kept, used = [], len(head) + 1
  for n, i in enumerate(rows):
    ln = line(i, 120)
    if used + len(ln) + 1 > max_chars - 60:
      kept.append(f"(+{len(rows) - n} more gaps not shown)")
      break
    kept.append(ln)
    used += len(ln) + 1
  return head + "\n" + "\n".join(kept)


async def _lint_tool(ctx, args: dict) -> str:
  quick = args.get("quick")
  quick = quick if isinstance(quick, bool) else str(quick).strip().lower() in ("true", "1", "yes")
  budget = 120.0
  try:
    left = ctx.clock.left()
    if left is not None:
      budget = max(10.0, min(budget, left - float(getattr(ctx.clock, "hard_stop_sec", 0.0)) - 30.0))
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  issues = await run_linters(ctx, quick=quick, budget_sec=budget)
  limit = int(getattr(ctx.cfg, "tool_result_chars", 6000) or 6000)
  return render_issues(issues, max(1500, limit - 200))


def specs(ctx) -> list:  # pylint: disable=unused-argument
  return [tooling.ToolSpec(
      name="lint",
      description=(
          "Check the contracted deliverables and the ledgers; returns the numbered gap list by score impact, "
          "or PASS. Covers paths, re-opening, templates, placeholders, cells, required contents, red ledger "
          "rows, totals, stray files, app actions, units. Minor 'confirm' findings may be intended: check "
          "before changing a correct file. Read-only; run after each deliverable change and before finishing."),
      parameters=tooling.params([], quick="boolean: true = paths, parse and ledger only."),
      handler=_lint_tool, access=tooling.READ, clip=False)]
