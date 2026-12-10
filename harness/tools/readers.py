# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""The reading layer: one door for every file format in a project workspace.

Tools (all READ): ``read_any``, ``find_in_docs``, ``view_image``.
Programmatic API: ``extract(ctx, path, **opts)``, ``extract_text(ctx, path)``,
``kind_of(path, head_bytes=None)``, ``DOC_EXTENSIONS``.

How it works. A file is fetched from the task container once through
``ctx.io.local_copy`` (mirror cache) and parsed in the serve container. Every
format has a *full text extract* written to ``state.extracts/<abs path>.txt``
(keyed by the size and mtime of the mirror copy) and a compact, precisely
addressed *view* returned to the model: ``[p.N]`` page markers for PDFs, A1
addresses for spreadsheets, ``[slide N]``, layer names and coordinates for
DXF, GlobalIds for IFC, line numbers for text. Every view ends with what was
shown and how to get the rest.

Parsing runs off the event loop: in a small private thread pool, or in a
child process for formats whose native parser could crash or stall (IFC,
very large files, DXF rendering), always behind a timeout. Every reader has a
fallback to a strings-level view with a one-line reason; nothing here raises
for an ordinary failure.
"""

from __future__ import annotations

import asyncio
import base64
import collections
import concurrent.futures
import csv
import dataclasses
import datetime
import difflib
import fnmatch
import io
import json
import math
import os
import pickle
import re
import shutil
import struct
import sys
import threading
import time
import zipfile
from pathlib import Path
from typing import Any

if __name__ == "__main__":  # child-process mode: make `harness` importable
  sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from harness import tooling  # noqa: E402  pylint: disable=wrong-import-position

VERSION = 3  # bump to invalidate cached extracts when the extract format changes

# ---- limits (per call; the model pays for every character returned) ----
DEFAULT_VIEW_CHARS = 12000
MAX_VIEW_CHARS = 80000
MIN_VIEW_CHARS = 1500
LINE_CLIP = 1600  # one line of a view never exceeds this
CELL_CLIP = 400  # one spreadsheet cell in a view
JOB_BUDGET_SEC = 40.0  # cooperative deadline inside a parser
JOB_GRACE_SEC = 20.0  # extra wall time before the caller stops waiting
CHILD_SIZE = 12 << 20  # files at least this large are parsed in a child process
PDF_PAGES_PER_CALL = 40  # pages rendered for one view, whatever max_chars says
PDF_TABLE_BUDGET_SEC = 6.0  # table detection time spent on one full-extract pass
PDF_EXTRACT_BUDGET_SEC = 12.0  # full-extract time spent on a plain view call
SHEET_CELL_CAP = 400_000  # cells rendered from one workbook
SHEET_STREAM_SIZE = 300 << 10  # xlsx files above this are read in openpyxl's read-only (streaming) mode
SHEET_CHILD_SIZE = 300 << 10  # workbooks above this are parsed in a child process
SHEET_RANGE_CELLS = 60_000  # cells read directly for a range beyond the cell cap
RAW_EXTRACT_CAP = 4 << 20  # text-like files above this keep no extract copy
EXTRACT_CHAR_CAP = 12_000_000  # no extract file grows past this
FIND_FILE_CAP = 60 << 20  # find_in_docs skips larger files
FIND_MAX_FILES = 600
FIND_BUDGET_SEC = 150.0
MEMBER_CAP = 80 << 20  # an archive member / attachment larger than this is not unpacked
MEMBERS_TOTAL_CAP = 400 << 20  # unpacked members on disk at one time
IMAGE_LONG_EDGE = 1600
IMAGE_MAX_BYTES = 1_500_000

_KIND_BY_EXT = {
    "pdf": (".pdf",),
    "sheet": (".xlsx", ".xlsm", ".xltx", ".xltm", ".xls", ".ods"),
    "docx": (".docx", ".docm", ".dotx", ".dotm"),
    "pptx": (".pptx", ".ppsx", ".potx", ".pptm"),
    "odt": (".odt",),
    "dxf": (".dxf",),
    "dwg": (".dwg",),
    "ifc": (".ifc",),
    "csv": (".csv", ".tsv", ".tab"),
    "xml": (".xml", ".sec", ".xsd", ".xsl", ".kml", ".gml", ".ifcxml", ".rels", ".xaml", ".plist"),
    "html": (".html", ".htm", ".xhtml"),
    "data": (".json", ".geojson", ".yaml", ".yml", ".toml"),
    "email": (".eml", ".msg", ".mbox"),
    "archive": (".zip", ".tar", ".tgz", ".gz", ".bz2", ".xz", ".tbz2", ".txz", ".ifczip", ".kmz", ".7z", ".rar"),
    "fcstd": (".fcstd",),
    "cloud": (".ply", ".pcd", ".xyz", ".pts", ".las", ".laz", ".stl", ".obj"),
    "image": (".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".gif", ".webp"),
    "svg": (".svg",),
    "text": (
        ".txt", ".md", ".markdown", ".rst", ".log", ".out", ".err", ".inp", ".fds", ".dat", ".ies",
        ".idf", ".epw", ".cc", ".hh", ".c", ".h", ".cpp", ".hpp", ".py", ".m", ".r", ".jl", ".f",
        ".f90", ".for", ".js", ".ts", ".sh", ".bat", ".ps1", ".sql", ".ini", ".cfg", ".conf",
        ".properties", ".env", ".ics", ".vcf", ".tex", ".bib", ".jsonl", ".ndjson", ".geo", ".msh",
        ".gcode", ".nc", ".scad", ".step", ".stp", ".iges", ".igs", ".rtf", ".srt", ".lsp", ".scr",
        ".mod", ".lp", ".dss", ".raw", ".res", ".sta", ".rpt", ".lis", ".prn", ".lst", ".template",
        ".j2", ".foam", ".cir", ".net", ".sp", ".bas", ".vb", ".cs", ".java", ".go", ".rs",
    ),
}
_EXT_KIND = {ext: kind for kind, exts in _KIND_BY_EXT.items() for ext in exts}

# Extensions find_in_docs treats as searchable documents by default.
DOC_EXTENSIONS = frozenset(
    ext for ext, kind in _EXT_KIND.items()
    if kind in ("pdf", "sheet", "docx", "pptx", "odt", "dxf", "ifc", "csv", "xml", "html",
                "data", "email", "fcstd", "svg", "text")
    and ext not in (".step", ".stp", ".iges", ".igs", ".raw", ".gcode", ".nc", ".msh"))

_MAGIC = (
    (b"%PDF", "pdf"), (b"\x89PNG\r\n", "image"), (b"\xff\xd8\xff", "image"), (b"GIF8", "image"),
    (b"II*\x00", "image"), (b"MM\x00*", "image"), (b"BM", "image"), (b"RIFF", "image"),
    (b"PK\x03\x04", "archive"), (b"PK\x05\x06", "archive"), (b"\x1f\x8b", "archive"),
    (b"BZh", "archive"), (b"\xfd7zXZ\x00", "archive"), (b"7z\xbc\xaf\x27\x1c", "archive"),
    (b"Rar!", "archive"), (b"ISO-10303-21", "ifc"), (b"AC10", "dwg"), (b"ply\n", "cloud"),
    (b"ply\r\n", "cloud"), (b"LASF", "cloud"), (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", "binary"),
)
_MAGIC_NAMES = (
    (b"%PDF", "PDF document"), (b"\x89PNG", "PNG image"), (b"\xff\xd8\xff", "JPEG image"),
    (b"GIF8", "GIF image"), (b"II*\x00", "TIFF image (little-endian)"), (b"MM\x00*", "TIFF image (big-endian)"),
    (b"BM", "BMP image"), (b"PK\x03\x04", "ZIP container (zip/xlsx/docx/pptx/FCStd/...)"),
    (b"\x1f\x8b", "gzip stream"), (b"BZh", "bzip2 stream"), (b"\xfd7zXZ\x00", "xz stream"),
    (b"7z\xbc\xaf", "7-zip archive"), (b"Rar!", "RAR archive"), (b"ISO-10303-21", "STEP physical file (IFC/STEP)"),
    (b"AC10", "AutoCAD DWG drawing"), (b"ply", "PLY point cloud / mesh"), (b"LASF", "LAS point cloud"),
    (b"\xd0\xcf\x11\xe0", "OLE2 compound file (legacy .doc/.xls/.ppt/.msg)"), (b"SQLite format 3", "SQLite database"),
    (b"\x7fELF", "ELF executable"), (b"MZ", "Windows executable"), (b"\x93NUMPY", "NumPy array file"),
    (b"\x89HDF", "HDF5 file"), (b"PAR1", "Parquet file"), (b"{\\rtf", "RTF document"),
    (b"<?xml", "XML document"), (b"RIFF", "RIFF container (webp/wav/avi)"), (b"OggS", "Ogg media"),
    (b"\x00\x00\x00\x18ftyp", "MP4 media"), (b"\x00\x00\x00 ftyp", "MP4 media"), (b"glTF", "binary glTF model"),
)


def _ext(path: str) -> str:
  """Lower-cased extension, split on the last dot of the file name only."""
  name = str(path).replace("\\", "/").rsplit("/", 1)[-1]
  if name.lower().endswith((".tar.gz", ".tar.bz2", ".tar.xz")):
    return ".tgz"
  dot = name.rfind(".")
  return name[dot:].lower() if dot > 0 else ""


def _looks_text(head: bytes) -> bool:
  if not head:
    return True
  if head[:2] in (b"\xff\xfe", b"\xfe\xff") or head[:3] == b"\xef\xbb\xbf":
    return True
  sample = head[:4096]
  nul = sample.count(b"\x00")
  if nul:
    # utf-16 without a BOM: NULs sit on every other byte
    halves = (sample[0::2], sample[1::2])
    even, odd = halves[0].count(b"\x00"), halves[1].count(b"\x00")
    other = halves[1] if even >= odd else halves[0]
    printable = sum(1 for b in other if 32 <= b < 127 or b in (9, 10, 13))
    return (len(sample) >= 8 and max(even, odd) >= 0.6 * (len(sample) / 2) and min(even, odd) < 0.05 * len(sample)
            and printable >= 0.85 * max(1, len(other)))
  ctrl = sum(1 for b in sample if b < 32 and b not in (9, 10, 12, 13, 27))
  return ctrl <= 0.02 * len(sample)


def kind_of(path: str, head_bytes: bytes | None = None) -> str:
  """Format family of a file, by extension first and magic bytes second.

  Returns one of: pdf sheet docx pptx odt dxf dwg ifc csv xml html data email
  archive fcstd cloud image svg text binary.
  """
  ext = _ext(path)
  kind = _EXT_KIND.get(ext)
  head = bytes(head_bytes or b"")
  if kind:
    if kind == "text" and head and not _looks_text(head):
      for magic, mkind in _MAGIC:
        if head.startswith(magic):
          return mkind
      return "binary"
    return kind
  if not head:
    return "text" if not ext else "binary"
  for magic, mkind in _MAGIC:
    if head.startswith(magic):
      return mkind
  if len(head) > 262 and head[257:262] == b"ustar":
    return "archive"
  if _looks_text(head):
    probe = head[:600].lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    if probe.startswith((b"<?xml", b"<svg")):
      return "svg" if b"<svg" in probe else "xml"
    if probe.startswith((b"<!doctype html", b"<html")):
      return "html"
    if re.match(rb"(from|received|return-path|delivered-to|message-id|mime-version|subject|date): ", probe):
      return "email"
    if probe.startswith(b"from ") and b"\nfrom: " in head.lower():
      return "email"
    return "text"
  return "binary"


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------

def _is_cancel(exc: BaseException) -> bool:
  return isinstance(exc, asyncio.CancelledError) or type(exc).__name__ == "Cancelled"


def _size(n: int | float | None) -> str:
  if n is None:
    return "?"
  n = float(n)
  for unit in ("B", "KB", "MB", "GB"):
    if n < 1024 or unit == "GB":
      return f"{int(n)} B" if unit == "B" else f"{n:.1f} {unit}"
    n /= 1024
  return f"{n:.1f} GB"


def _num(v: Any, nd: int = 4) -> str:
  """Compact number for coordinates and statistics."""
  try:
    f = float(v)
  except (TypeError, ValueError):
    return str(v)
  if f != f or f in (float("inf"), float("-inf")):
    return str(f)
  if abs(f) >= 1e15:
    return f"{f:.6g}"
  if f != 0 and abs(f) < 1:  # small magnitudes keep their significant digits (6: float32 noise stays out)
    return f"{f:.6g}"
  r = round(f, nd)
  if r == int(r):
    return str(int(r))
  return f"{r:.{nd}f}".rstrip("0").rstrip(".")


def _pt(p: Any, nd: int = 3) -> str:
  try:
    vals = [float(c) for c in p]
  except (TypeError, ValueError):
    return str(p)
  if len(vals) > 2 and abs(vals[2]) < 1e-9:
    vals = vals[:2]
  return "(" + ", ".join(_num(c, nd) for c in vals[:3]) + ")"


def _one_line(text: Any, limit: int = 0) -> str:
  s = re.sub(r"\s*[\r\n]+\s*", " / ", str(text if text is not None else "").strip())
  s = re.sub(r"[ \t\f\v]+", " ", s)
  if limit and len(s) > limit:
    s = s[:limit] + f"...(+{len(s) - limit} chars)"
  return s


def _decode(data: bytes) -> tuple:
  """(text, encoding): BOMs, strict utf-8, utf-16 without BOM, cp1252/latin-1."""
  if data[:3] == b"\xef\xbb\xbf":
    return data[3:].decode("utf-8", "replace"), "utf-8-sig"
  if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
    return data.decode("utf-16", "replace"), "utf-16"
  try:
    return data.decode("utf-8"), "utf-8"
  except UnicodeDecodeError as exc:
    lo = data.rfind(b"\n", 0, max(0, exc.start - 2048)) + 1  # judge the bytes around the first bad one
  sample = data[lo:lo + 16384]
  if data[:8192].count(b"\x00") > len(data[:8192]) // 8:
    sample = data[:8192]
    enc = "utf-16-le" if sample[1::2].count(b"\x00") >= sample[0::2].count(b"\x00") else "utf-16-be"
    return data.decode(enc, "replace"), enc
  # Mostly valid UTF-8 with a few stray bytes stays UTF-8; otherwise it is a single-byte code page.
  decoded = sample.decode("utf-8", "replace")
  bad = decoded.count("\ufffd")
  good = sum(1 for ch in decoded if ord(ch) >= 0x80) - bad
  if good >= 10 * bad:
    return data.decode("utf-8", "replace"), "utf-8 (invalid bytes replaced)"
  try:
    return data.decode("cp1252"), "cp1252"
  except UnicodeDecodeError:
    return data.decode("latin-1"), "latin-1"


def _strings(data: bytes, min_len: int = 5, limit: int = 400) -> list:
  """Printable runs of a binary blob (ASCII and UTF-16LE)."""
  out = []
  for m in re.finditer(rb"[\x20-\x7e\t]{%d,}" % min_len, data):
    out.append(m.group().decode("ascii", "replace").strip())
    if len(out) >= limit:
      return out
  for m in re.finditer(rb"(?:[\x20-\x7e]\x00){%d,}" % min_len, data):
    out.append(m.group().decode("utf-16-le", "replace").strip())
    if len(out) >= limit:
      break
  return [s for s in out if s]


def _parse_ranges(spec: Any, total: int) -> list:
  """'3', '1-5', '2,7,10-12', '5-' -> sorted unique 1-based numbers within 1..total."""
  out = []
  for part in re.split(r"[,;\s]+", str(spec or "").strip()):
    if not part:
      continue
    m = re.fullmatch(r"(\d*)\s*(?:-|:|\.\.|to)\s*(\d*)", part)
    if m:
      a = int(m.group(1)) if m.group(1) else 1
      b = int(m.group(2)) if m.group(2) else total
    elif part.isdigit():
      a = b = int(part)
    elif part.lower() in ("all", "*"):
      a, b = 1, total
    elif part.lower() == "last":
      a = b = total
    else:
      continue
    a, b = max(1, a), min(total, b)
    out.extend(range(a, b + 1))
  return sorted(set(out))


def _ranges_text(nums: list) -> str:
  """[1,2,3,7] -> '1-3,7'."""
  if not nums:
    return "none"
  parts, a, prev = [], nums[0], nums[0]
  for n in nums[1:] + [None]:
    if n is not None and n == prev + 1:
      prev = n
      continue
    parts.append(str(a) if a == prev else f"{a}-{prev}")
    if n is not None:
      a = prev = n
  return ",".join(parts)


def _query_pattern(query: str, regex: bool = False):
  """Case-insensitive matcher. Plain queries match flexibly across whitespace."""
  q = str(query or "").strip()
  if not q:
    return None
  if regex:
    try:
      return re.compile(q, re.I)
    except re.error:
      pass
  parts = [re.escape(p) for p in q.split()]
  return re.compile(r"\s*".join(parts) if len(parts) > 1 else parts[0], re.I)


def _clip_around(line: str, a: int, b: int, width: int = 260) -> str:
  if len(line) <= width:
    return line
  lo = max(0, a - width // 3)
  hi = min(len(line), lo + width)
  lo = max(0, hi - width)
  return ("..." if lo else "") + line[lo:hi] + ("..." if hi < len(line) else "")


def _pipe_row(cells: list) -> str:
  return "| " + " | ".join(_one_line(c).replace("|", "\\|") for c in cells) + " |"


def _pipe_table(rows: list, header: bool = True) -> list:
  """Rows of cell texts -> pipe-table lines; all-empty columns and rows dropped."""
  rows = [[("" if c is None else str(c)) for c in r] for r in rows if r is not None]
  if not rows:
    return []
  width = max(len(r) for r in rows)
  rows = [r + [""] * (width - len(r)) for r in rows]
  keep = [c for c in range(width) if any(r[c].strip() for r in rows)]
  rows = [[r[c] for c in keep] for r in rows if any(x.strip() for x in r)]
  if not rows or not keep:
    return []
  out = [_pipe_row(rows[0])]
  if header and len(rows) > 1:
    out.append("|" + "---|" * len(keep))
  out.extend(_pipe_row(r) for r in rows[1:])
  return out


def _col_letter(idx: int) -> str:
  """1 -> A, 27 -> AA."""
  s = ""
  while idx > 0:
    idx, rem = divmod(idx - 1, 26)
    s = chr(65 + rem) + s
  return s or "A"


def _col_index(letters: str) -> int:
  n = 0
  for ch in letters.upper():
    n = n * 26 + (ord(ch) - 64)
  return n


def _parse_cells(spec: str) -> tuple | None:
  """'B2:F40', 'B:F', '2:40', 'C7' -> (min_col, min_row, max_col, max_row); None when unparseable."""
  s = str(spec or "").replace("$", "").strip().upper()
  if "!" in s:
    s = s.rsplit("!", 1)[1]
  m = re.fullmatch(r"([A-Z]{0,3})(\d*)(?::([A-Z]{0,3})(\d*))?", s)
  if not m or not s:
    return None
  c1, r1, c2, r2 = m.groups()
  if m.group(3) is None and m.group(4) is None:
    c2, r2 = c1, r1
  big = 1 << 30
  return (_col_index(c1) if c1 else 1, int(r1) if r1 else 1,
          _col_index(c2) if c2 else big, int(r2) if r2 else big)


_MARK = re.compile(r"^\[(p\.\d+|slide \d+|sheet: [^\]]*)\]")
_CELL_AT = re.compile(r"(?:^| \| )([A-Z]{1,3}\d+): ")


def _locate(marker: str, line: str, lineno: int, pos: int) -> str:
  """Address of a hit: p.N, slide N, Sheet!A1 or L<line of the extract>."""
  if marker.startswith("sheet: "):
    cell = ""
    for m in _CELL_AT.finditer(line):
      if m.start() > pos:
        break
      cell = m.group(1)
    return f"{marker[7:]}!{cell}" if cell else f"{marker[7:]} L{lineno}"
  if marker:
    return marker
  return f"L{lineno}"


def _search_lines(lines, pat, max_hits: int = 0) -> tuple:
  """All hits of `pat` in an iterable of lines: ([(lineno, marker, start, end)], total)."""
  hits, total, marker = [], 0, ""
  for i, line in enumerate(lines, 1):
    if line.startswith("["):
      mm = _MARK.match(line)
      if mm:
        marker = mm.group(1)
    m = pat.search(line)
    if m:
      total += 1
      if not max_hits or len(hits) < max_hits:
        hits.append((i, marker, m.start(), m.end()))
  return hits, total


class _AllWords:
  """Fallback matcher: a line that contains every word of the query."""

  def __init__(self, words: list):
    self.pats = [re.compile(re.escape(w), re.I) for w in words]

  def search(self, line: str):
    first = None
    for p in self.pats:
      m = p.search(line)
      if not m:
        return None
      first = first or m
    return first


def _words_pattern(query: str):
  words = [w for w in re.findall(r"[\w.%/+-]+", str(query or "")) if len(w) > 1]
  if len(words) < 2:
    return None
  return _AllWords(words[:8])


# ---------------------------------------------------------------------------
# request / result / extract cache
# ---------------------------------------------------------------------------

class _ReadError(Exception):
  """A reader's reasoned failure; the message becomes the one-line reason."""


class _UsageError(_ReadError):
  """The file parsed but the request addresses something it does not have (no such sheet, layer, page)."""


@dataclasses.dataclass
class _Req:
  local: str  # path of the mirror copy in the serve container
  name: str  # the path as the model addresses it
  kind: str
  size: int = 0
  pages: str = ""
  sheet: str = ""
  cells: str = ""
  layer: str = ""
  query: str = ""
  regex: bool = False
  start: int = 0
  max_chars: int = DEFAULT_VIEW_CHARS
  extract_path: str = ""
  full_only: bool = False  # build the extract, return no view
  budget: float = JOB_BUDGET_SEC
  rkey: str = ""  # "size:mtime" of the file in the task container, when known
  geom: bool = True  # IFC: try the geometry kernel for bounding boxes
  reason: str = ""  # set when a safer reader replaces one that crashed or timed out
  was: str = ""  # the kind the file was first read as, when the strings reader replaces its parser
  t_end: float = 0.0

  def left(self) -> float:
    return self.t_end - time.monotonic()

  def expired(self) -> bool:
    return time.monotonic() >= self.t_end


@dataclasses.dataclass
class _Out:
  head: str = ""  # identity line + summary; the top of the extract file
  lines: list | None = None  # body of the full extract; None: the reader wrote / kept it
  view: str | None = None  # a format-specific view; None: a window over the extract
  foot: str = ""  # the paging hint of a format-specific view
  complete: bool = True
  note: str = ""
  numbered: bool = False  # line-numbered views (text kinds)
  raw: bool = False  # the extract is the decoded file itself (no head inside)
  extra: dict = dataclasses.field(default_factory=dict)


def _title(req: _Req, what: str, *facts: Any) -> str:
  parts = [req.name, what, _size(req.size)] + [str(f) for f in facts if f not in (None, "")]
  return " | ".join(parts)


def _tmp_name(path: str) -> str:
  """A temp name beside `path` that no other writer (thread or process) uses."""
  return f"{path}.{os.getpid()}-{threading.get_ident()}-{time.monotonic_ns()}.tmp"


def _unlink(path: str) -> None:
  try:
    os.unlink(path)
  except OSError:
    pass


def _load_meta(req: _Req) -> dict:
  """The cached extract's meta when it still matches the mirror copy, else {}."""
  if not req.extract_path:
    return {}
  try:
    meta = json.loads(Path(req.extract_path + ".meta.json").read_text(encoding="utf-8"))
    st = os.stat(req.local)
    if (meta.get("v") == VERSION and meta.get("lsize") == st.st_size
        and meta.get("lmtime") == st.st_mtime_ns and meta.get("kind") == req.kind
        and os.path.isfile(req.extract_path)):
      return meta
  except (OSError, ValueError):
    pass
  return {}


def _good_extract(req: _Req) -> bool:
  """True when a complete extract made by a real parser (any kind) exists for this exact local copy."""
  try:
    meta = json.loads(Path(req.extract_path + ".meta.json").read_text(encoding="utf-8"))
    st = os.stat(req.local)
    return bool(meta.get("v") == VERSION and meta.get("lsize") == st.st_size and meta.get("lmtime") == st.st_mtime_ns
                and meta.get("complete") and not (meta.get("extra") or {}).get("fallback")
                and os.path.isfile(req.extract_path))
  except (OSError, ValueError):
    return False


def _save_meta(req: _Req, complete: bool, chars: int, extra: dict | None = None, note: str = "") -> dict:
  meta = {"v": VERSION, "kind": req.kind, "complete": bool(complete), "chars": int(chars),
          "rkeys": [req.rkey] if req.rkey else [], "note": note[:800], "extra": extra or {}}
  try:
    st = os.stat(req.local)
    meta["lsize"], meta["lmtime"] = st.st_size, st.st_mtime_ns
    tmp = _tmp_name(req.extract_path + ".meta.json")
    Path(tmp).write_text(json.dumps(meta), encoding="utf-8")
    os.replace(tmp, req.extract_path + ".meta.json")
  except OSError:
    pass
  return meta


def _add_rkey(req: _Req, meta: dict) -> None:
  """Remembers one more task-container (size, mtime) key for a still-valid extract."""
  try:
    meta = dict(meta)
    meta["rkeys"] = ([req.rkey] + list(meta.get("rkeys") or []))[:4]
    tmp = _tmp_name(req.extract_path + ".meta.json")
    Path(tmp).write_text(json.dumps(meta), encoding="utf-8")
    os.replace(tmp, req.extract_path + ".meta.json")
  except OSError:
    pass


def _write_extract(req: _Req, text: str, complete: bool = True, extra: dict | None = None, note: str = "") -> None:
  if not req.extract_path:
    return
  if len(text) > EXTRACT_CHAR_CAP:
    text = text[:EXTRACT_CHAR_CAP] + "\n[extract cut at the size cap]\n"
    note = (note + "; " if note else "") + "extract cut at the size cap"
  tmp = _tmp_name(req.extract_path)
  try:
    os.makedirs(os.path.dirname(req.extract_path), exist_ok=True)
    with open(tmp, "w", encoding="utf-8", errors="replace") as f:
      f.write(text)
    os.replace(tmp, req.extract_path)
    _save_meta(req, complete, len(text), extra, note)
  except OSError:
    _unlink(tmp)


def _read_extract_lines(req: _Req) -> list:
  try:
    with open(req.extract_path, "r", encoding="utf-8", errors="replace") as f:
      return f.read().split("\n")
  except OSError:
    return []


def _clip_line(line: str, limit: int = LINE_CLIP) -> str:
  if len(line) <= limit:
    return line
  return line[:limit] + f" ...(+{len(line) - limit} chars on this line)"


def _window_view(req: _Req, lines: list, numbered: bool = False, unit: str = "lines") -> tuple:
  """A window over `lines` from req.start within req.max_chars -> (text, footer)."""
  total = len(lines)
  while total and not lines[total - 1].strip():
    total -= 1
  if total == 0:
    return "(empty)", "-- nothing to show"
  start = max(1, int(req.start or 1))
  if start > total:
    return "", f"-- start={start} is past the end: {total} {unit} in all"
  budget = max(MIN_VIEW_CHARS, req.max_chars)
  tail_lines: list = []
  whole = sum(len(l) + 1 + (len(str(total)) + 2 if numbered else 0) for l in lines[start - 1:total])
  if numbered and start == 1 and whole > budget and total > 40:
    # logs and long text: the end matters too
    tb, i = int(budget * 0.15), total
    while i > start and tb > 0 and len(tail_lines) < 12:
      text = f"{i}: {_clip_line(lines[i - 1], 400)}"
      tb -= len(text) + 1
      tail_lines.append(text)
      i -= 1
    tail_lines.reverse()
    budget -= int(budget * 0.15)
  out, used, i = [], 0, start
  tail_first = total - len(tail_lines) + 1
  line_cap = max(LINE_CLIP, budget // 4)  # a larger max_chars shows longer lines whole
  clipped = []
  while i <= total and (not tail_lines or i < tail_first):
    text = _clip_line(lines[i - 1], line_cap)
    if len(lines[i - 1]) > line_cap:
      clipped.append(i)
    if numbered:
      text = f"{i}: {text}"
    if used + len(text) + 1 > budget and out:
      break
    out.append(text)
    used += len(text) + 1
    i += 1
  last = i - 1
  cut_note = ""
  if clipped or any(len(t) > 400 for t in tail_lines):
    some = clipped or [total]
    cut_note = (f"; {max(1, len(clipped))} long line(s) cut (first: {some[0]}), marked '...(+N chars on this line)'"
                + (f": pass max_chars={MAX_VIEW_CHARS} to see lines up to {MAX_VIEW_CHARS // 4} chars" if line_cap < MAX_VIEW_CHARS // 4 else "")
                + "; query='...' shows the text around a match; python_run reads the whole line")
  if last >= total or (tail_lines and last >= tail_first - 1):
    foot = f"-- {unit} {start}-{total} of {total} shown (end)" if start > 1 else f"-- all {total} {unit} shown"
    return "\n".join(out + tail_lines), foot + cut_note
  if tail_lines:
    out.append(f"[... {unit} {last + 1}-{tail_first - 1} not shown ...]")
    out.extend(tail_lines)
    foot = (f"-- {unit} {start}-{last} and {tail_first}-{total} of {total} shown; "
            f"next: start={last + 1}; or search with query='...'")
  else:
    foot = f"-- {unit} {start}-{last} of {total} shown; next: start={last + 1}; or search with query='...'"
  return "\n".join(out), foot + cut_note


def _query_view(req: _Req, lines: list, numbered: bool = False, context: int = 2) -> tuple:
  """Matching lines with their address and +-context lines -> (text, footer)."""
  pat = _query_pattern(req.query, req.regex)
  if pat is None:
    return "", "-- empty query"
  hits, total = _search_lines(lines, pat)
  mode = ""
  if not hits:
    alt = None if req.regex else _words_pattern(req.query)
    if alt is not None:
      hits, total = _search_lines(lines, alt)
      mode = " (no exact phrase; lines containing every word)"
  if not hits:
    return "", f"-- query {req.query!r}: no hits in {len(lines)} lines of the extract"
  first = max(1, int(req.start or 1))
  if first > total:
    return "", f"-- query {req.query!r}: only {total} hits; start={first} is past the end"
  budget = max(MIN_VIEW_CHARS, req.max_chars)
  # section (page / slide / sheet) index of every line, so context never crosses a boundary
  section, cur = [0] * (len(lines) + 2), 0
  for i, line in enumerate(lines, 1):
    if line.startswith("[") and _MARK.match(line):
      cur += 1
    section[i] = cur
  out, used, shown, last_end, last_head = [], 0, 0, 0, None
  hit_lines = {h[0] for h in hits}
  for n, (lineno, marker, a, b) in enumerate(hits[first - 1:], first):
    lo, hi = max(1, lineno - context, last_end + 1), min(len(lines), lineno + context)
    block = []
    head_key = marker or None
    if lo > last_end + 1 or not out or (head_key is not None and head_key != last_head):
      block.append(f"@ {_locate(marker, lines[lineno - 1], lineno, a)}")
    for i in range(lo, hi + 1):
      line = lines[i - 1]
      if i in hit_lines:
        m = pat.search(line) if not mode else None
        text = _clip_around(line, m.start(), m.end(), 600) if m else _clip_line(line, 600)
        block.append(("> " + (f"{i}: " if numbered else "")) + text)
      elif line.strip() and not _MARK.match(line) and section[i] == section[lineno]:
        block.append(("  " + (f"{i}: " if numbered else "")) + _clip_line(line, 300))
    size = sum(len(x) + 1 for x in block)
    if used + size > budget and shown:
      break
    out.extend(block)
    used += size
    shown = n
    last_end = max(last_end, hi)
    last_head = head_key
  foot = f"-- query {req.query!r}{mode}: {total} matching lines; hits {first}-{shown} shown"
  if shown < total:
    foot += f"; next: same query with start={shown + 1}"
  return "\n".join(out), foot


# ---------------------------------------------------------------------------
# PDF
# ---------------------------------------------------------------------------

def _pdf_open(path: str):
  import pymupdf  # pylint: disable=import-outside-toplevel
  try:
    pymupdf.TOOLS.mupdf_display_errors(False)
    pymupdf.TOOLS.mupdf_display_warnings(False)
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  doc = pymupdf.open(path)
  if doc.needs_pass and not doc.authenticate(""):
    raise _ReadError("the PDF is password-protected")
  if not doc.is_pdf and doc.page_count == 0:
    raise _ReadError("no pages")
  return doc


def _pdf_rows(words: list) -> list:
  """Words -> [(y, x0, x1, text)] reading rows, columns separated by three spaces."""
  segs, cur, key = [], None, None
  for w in words:
    k = (w[5], w[6])
    if k != key or cur is None:
      cur = [w[0], w[1], w[2], w[3], [w[4]]]
      segs.append(cur)
      key = k
    else:
      cur[0], cur[1] = min(cur[0], w[0]), min(cur[1], w[1])
      cur[2], cur[3] = max(cur[2], w[2]), max(cur[3], w[3])
      cur[4].append(w[4])
  segs.sort(key=lambda s: ((s[1] + s[3]) / 2, s[0]))
  rows, row, row_y, row_h = [], [], 0.0, 0.0
  for s in segs:
    h = max(1.0, s[3] - s[1])
    yc = (s[1] + s[3]) / 2
    vertical = h > 3 * max(1.0, s[2] - s[0]) and len(s[4]) > 1
    if row and not vertical and abs(yc - row_y) <= max(2.0, 0.4 * min(h, row_h)):
      row.append(s)
    else:
      if row:
        rows.append(row)
      row, row_y, row_h = [s], yc, h
      if vertical:
        rows.append(row)
        row = []
  if row:
    rows.append(row)
  out = []
  for r in rows:
    r.sort(key=lambda s: s[0])
    text, prev = "", None
    for s in r:
      piece = " ".join(s[4])
      if prev is None:
        text = piece
      else:
        gap = s[0] - prev[2]
        text += ("   " if gap > max(6.0, 0.9 * (s[3] - s[1])) else " ") + piece
      prev = s
    out.append(((r[0][1] + r[0][3]) / 2, min(s[0] for s in r), max(s[2] for s in r), text, r))
  return out


def _pdf_orientation(words: list) -> str:
  """'' for upright text; 'up' / 'down' / 'flip' when most text runs another way.

  Word boxes come in unrotated page space, so a sheet stored with /Rotate (or
  drawn sideways) is detected from the words themselves.
  """
  tall = wide = up = down = left = right = 0
  prev = None
  for w in words[:4000]:
    if len(w[4]) >= 5:
      if (w[3] - w[1]) > 1.3 * (w[2] - w[0]):
        tall += 1
      else:
        wide += 1
    if prev is not None and prev[5] == w[5] and prev[6] == w[6]:
      dx, dy = w[0] - prev[0], w[1] - prev[1]
      if abs(dx) >= abs(dy):
        right += dx > 0
        left += dx < 0
      else:
        down += dy > 0
        up += dy < 0
    prev = w
  vert, horiz = up + down, left + right
  if (vert > 2 * horiz and vert >= 3) or (vert + horiz < 3 and tall > 2 * wide and tall >= 3):
    return "up" if up >= down else "down"
  if left > 3 * max(1, right) and left >= 4:
    return "flip"
  return ""


def _pdf_turn(w: tuple, turn: str) -> tuple:
  x0, y0, x1, y1 = w[:4]
  if turn == "up":  # reads bottom-to-top
    box = (-y1, x0, -y0, x1)
  elif turn == "down":  # reads top-to-bottom
    box = (y0, -x1, y1, -x0)
  else:  # upside down
    box = (-x1, -y1, -x0, -y0)
  return box + tuple(w[4:])


def _find_tables(page) -> list:
  """Ruled tables of a page with the classic line-based finder.

  The layout-model path (ONNX) is switched off: it costs several hundred
  milliseconds and a lot of memory per page in a 2-CPU container.
  """
  try:
    return list(page.find_tables(use_layout=False).tables)
  except TypeError:  # an older PyMuPDF without the keyword
    return list(page.find_tables().tables)


def _pdf_page_lines(doc, pno: int, want_tables: bool, stats: dict) -> list:
  """Text of one page (0-based pno) as lines, the first being its [p.N] marker."""
  page = doc[pno]
  marker = f"[p.{pno + 1}]"
  try:
    label = page.get_label()
    if label and label != str(pno + 1):
      marker += f" (printed page label {label!r})"
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  try:
    words = page.get_text("words")
    turn = _pdf_orientation(words)
    if turn:
      words = [_pdf_turn(w, turn) for w in words]
      want_tables = False
  except Exception as exc:  # pylint: disable=broad-exception-caught
    return [marker, f"(text extraction failed on this page: {type(exc).__name__}; use view_image(path, page={pno + 1}))"]
  n_chars = sum(len(w[4]) for w in words)
  images = 0
  try:
    area = abs(page.rect.width * page.rect.height) or 1.0
    for info in page.get_image_info():
      bb = info.get("bbox") or (0, 0, 0, 0)
      if abs((bb[2] - bb[0]) * (bb[3] - bb[1])) > 0.25 * area:
        images += 1
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  lines = [marker]
  if n_chars < 16:
    stats.setdefault("scan_pages", []).append(pno + 1)
    why = "image-only (scanned or drawn page, no text layer)" if images else "no text layer (blank, or vector graphics only)"
    lines.append(f"{why}: use view_image(path, page={pno + 1})")
    if not words:
      return lines
  elif images and n_chars < 200:
    lines.append(f"(mostly an image; little text: view_image(path, page={pno + 1}) shows the rest)")
  rows = _pdf_rows(words)
  tables = []
  if want_tables and n_chars >= 16:
    t0 = time.monotonic()
    try:
      contents = page.read_contents() or b""
      ruled = (contents.count(b" re\n") + contents.count(b" l\n") + contents.count(b" re ")
               + contents.count(b" l ") + contents.count(b" re\r") + contents.count(b" l\r"))
      if len(contents) > 600_000:
        stats["heavy_pages"] = stats.get("heavy_pages", 0) + 1
      elif ruled >= 6 or b" Do" in contents:
        for tb in _find_tables(page):
          if tb.row_count < 2 or tb.col_count < 2:
            continue
          cells = tb.extract()
          filled = sum(1 for r in cells if sum(1 for c in r if c and str(c).strip()) >= 2)
          if filled < max(2, 0.5 * len(cells)):
            continue
          rendered = _pipe_table(cells)
          if len(rendered) >= 3:
            tables.append((tuple(tb.bbox), rendered))
    except Exception:  # pylint: disable=broad-exception-caught
      tables = []
    stats["table_sec"] = stats.get("table_sec", 0.0) + time.monotonic() - t0
    stats["last_table_sec"] = time.monotonic() - t0
  placed = set()
  for y, _x0, _x1, text, segs in rows:
    hit = None
    for ti, (bb, _) in enumerate(tables):
      if bb[1] - 2 <= y <= bb[3] + 2:
        hit = ti
        break
    if hit is None:
      lines.append(text)
      continue
    bb, rendered = tables[hit]
    if hit not in placed:
      placed.add(hit)
      lines.append(f"[table: {len(rendered) - 1} rows]")
      lines.extend(rendered)
    outside = [s for s in segs if s[2] < bb[0] - 2 or s[0] > bb[2] + 2]
    if outside:
      lines.append("   ".join(" ".join(s[4]) for s in outside))
  for ti, (_, rendered) in enumerate(tables):
    if ti not in placed:
      lines.append(f"[table: {len(rendered) - 1} rows]")
      lines.extend(rendered)
  try:
    for annot in page.annots() or []:
      info = annot.info or {}
      content = _one_line(info.get("content") or "", 500)
      if content or annot.type[1] not in ("Link", "Widget"):
        who = info.get("title") or ""
        lines.append(f"[annotation {annot.type[1]}{' by ' + who if who else ''}] {content}".rstrip())
    for widget in page.widgets() or []:
      if widget.field_name:
        lines.append(f"[form field {widget.field_name}] {_one_line(widget.field_value, 300)}")
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  return lines


def _pdf_head(req: _Req, doc) -> str:
  n = doc.page_count
  facts = [f"{n} pages"]
  try:
    r = doc[0].rect
    facts.append(f"page 1: {_num(r.width, 0)}x{_num(r.height, 0)} pt ({_num(r.width / 72, 1)}x{_num(r.height / 72, 1)} in)")
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  lines = [_title(req, "PDF", *facts)]
  md = doc.metadata or {}
  meta = [f"{k}={_one_line(md.get(k), 120)}" for k in
          ("title", "author", "subject", "keywords", "creator", "producer", "creationDate", "modDate") if md.get(k)]
  if meta:
    lines.append("meta: " + "; ".join(meta))
  try:
    toc = doc.get_toc(simple=True)
  except Exception:  # pylint: disable=broad-exception-caught
    toc = []
  if toc:
    shown = toc[:60]
    lines.append(f"outline ({len(toc)} entries): " + "; ".join(
        f"{'  ' * 0}{'>' * (lvl - 1)}{_one_line(title, 80)} p.{page}" for lvl, title, page in shown)
        + ("; ..." if len(toc) > len(shown) else ""))
  try:
    if doc.embfile_count():
      lines.append("embedded files: " + ", ".join(doc.embfile_names()[:20]))
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  return "\n".join(lines)


def _pdf_extend_extract(req: _Req, doc, head: str, meta: dict, rendered: dict, stats: dict, budget: float) -> dict:
  """Continues the page-by-page full extract for at most `budget` seconds."""
  n = doc.page_count
  extra = dict(meta.get("extra") or {}) if meta else {}
  done = int(extra.get("pages_done") or 0) if meta else 0
  if meta and (meta.get("complete") or done >= n):
    return meta
  t_stop = time.monotonic() + max(0.5, budget)
  chars = int(meta.get("chars") or 0) if meta else 0
  scans = list(extra.get("scan_pages") or [])
  table_sec = float(extra.get("table_sec") or 0.0)
  # The pages go to a private temp copy that replaces the extract in one step,
  # so a concurrent or abandoned pass never interleaves its pages with ours.
  tmp = _tmp_name(req.extract_path)
  try:
    os.makedirs(os.path.dirname(req.extract_path), exist_ok=True)
    if done:
      shutil.copyfile(req.extract_path, tmp)
    f = open(tmp, "a" if done else "w", encoding="utf-8", errors="replace")
  except OSError:
    _unlink(tmp)
    return meta or {}
  capped = False
  with f:
    if not done:
      f.write(head + "\n")
      chars = len(head) + 1
    while done < n:
      if time.monotonic() >= t_stop:
        break
      if chars > EXTRACT_CHAR_CAP:
        capped = True
        break
      st: dict = {}
      cached = rendered.get(done)
      if cached is not None:
        lines = cached
        if len(lines) > 1 and ("no text layer" in lines[1]):
          st["scan_pages"] = [done + 1]
      else:
        lines = _pdf_page_lines(doc, done, table_sec < PDF_TABLE_BUDGET_SEC, st)
      table_sec += st.get("table_sec", 0.0)
      scans.extend(st.get("scan_pages", []))
      text = "\n".join(lines) + "\n"
      f.write(text)
      chars += len(text)
      done += 1
  try:
    os.replace(tmp, req.extract_path)
  except OSError:
    _unlink(tmp)
    return meta or {}
  extra.update({"pages": n, "pages_done": done, "scan_pages": sorted(set(scans))[:2000], "table_sec": round(table_sec, 2)})
  complete = done >= n or capped
  note = "extract cut at the size cap" if capped else ""
  stats["pages_done"] = done
  return _save_meta(req, complete, chars, extra, note)


def _read_pdf(req: _Req) -> _Out:
  doc = _pdf_open(req.local)
  try:
    n = doc.page_count
    head = _pdf_head(req, doc)
    meta = _load_meta(req)
    stats: dict = {}
    rendered: dict = {}
    if req.full_only or req.query:
      meta = _pdf_extend_extract(req, doc, head, meta, rendered, stats, req.left() - 4)
      out = _Out(head=head, complete=bool(meta.get("complete")), extra=meta.get("extra") or {})
      done = int((meta.get("extra") or {}).get("pages_done") or 0)
      if not out.complete:
        out.note = (f"the text extract covers pages 1-{done} of {n} so far; "
                    "repeat the call to continue it")
      return out
    # ---- the page view ----
    wanted = _parse_ranges(req.pages, n) if req.pages else list(range(1, n + 1))
    if req.pages and not wanted:
      raise _UsageError(f"pages={req.pages!r} selects nothing: the document has pages 1-{n}")
    budget = max(MIN_VIEW_CHARS, req.max_chars) - len(head)
    body, shown, cut_note, used, tables_on = [], [], "", 0, True
    skip = max(0, int(req.start or 1) - 1)
    for pno in wanted[:PDF_PAGES_PER_CALL]:
      if req.left() < 6:
        break
      st: dict = {}
      lines = _pdf_page_lines(doc, pno - 1, tables_on, st)
      if st.get("last_table_sec", 0.0) > 4.0:
        tables_on = False
      if tables_on or not st.get("table_sec"):
        rendered[pno - 1] = lines
      part = lines
      if skip and not shown:
        part = [lines[0] + f" (continued from line {skip + 1})"] + lines[1:][skip - 1 if skip > 0 else 0:]
        if skip >= len(lines):
          part = [lines[0] + f" (start={skip + 1} is past the {len(lines)} lines of this page)"]
      size = sum(len(l) + 1 for l in part)
      if used + size > budget:
        if shown:
          break
        keep, acc = [], 0
        for l in part:
          l = _clip_line(l)
          if acc + len(l) + 1 > budget and keep:
            break
          keep.append(l)
          acc += len(l) + 1
        if len(keep) < len(part):
          at = (skip if skip else 0) + len(keep)
          cut_note = f"p.{pno} cut after line {at} of {len(lines)}: pass pages='{pno}', start={at + 1}"
        part, size = keep, acc
      body.extend(part)
      used += size
      shown.append(pno)
      if cut_note:
        break
    if not shown:
      raise _ReadError("ran out of time before any page was rendered")
    rest = [p for p in wanted if p > shown[-1]] if not cut_note else [p for p in wanted if p > shown[-1]]
    foot = f"-- pages {_ranges_text(shown)} of {n} shown"
    if cut_note:
      foot += f"; {cut_note}"
    if rest:
      nxt = rest[:10]
      foot += f"; next: pages='{_ranges_text(nxt)}'" + (f" ({len(rest)} more pages in the selection)" if len(rest) > 10 else "")
    elif not cut_note:
      foot += " (end of the selection)" if req.pages and len(wanted) < n else " (end of the document)"
    foot += "; search every page: query='...'"
    # ---- continue the full extract with the time that is left ----
    meta = _pdf_extend_extract(req, doc, head, meta, rendered, stats, min(PDF_EXTRACT_BUDGET_SEC, req.left() - 3))
    extra = meta.get("extra") or {}
    scans = extra.get("scan_pages") or []
    out = _Out(head=head, view="\n".join(body), foot=foot, complete=bool(meta.get("complete")), extra=extra)
    if scans:
      out.head += f"\npages without a text layer: {_ranges_text(scans)} (use view_image)"
    if not out.complete:
      out.note = (f"the text extract covers pages 1-{extra.get('pages_done', 0)} of {n} so far; "
                  "a query call continues it")
    return out
  finally:
    try:
      doc.close()
    except Exception:  # pylint: disable=broad-exception-caught
      pass


# ---------------------------------------------------------------------------
# spreadsheets (xlsx / xlsm / xls / ods)
# ---------------------------------------------------------------------------

@dataclasses.dataclass
class _Sheet:
  name: str
  facts: list = dataclasses.field(default_factory=list)
  rows: list = dataclasses.field(default_factory=list)  # [(row number, [(col index, text)])]
  dims: str = ""
  n_cells: int = 0
  n_formulas: int = 0
  last_row: int = 0
  last_col: int = 0
  truncated: bool = False


def _cell_text(v: Any) -> str:
  if v is None:
    return ""
  if isinstance(v, bool):
    return "TRUE" if v else "FALSE"
  if isinstance(v, int):
    return str(v)
  if isinstance(v, float):
    if v != v:
      return ""
    if v in (float("inf"), float("-inf")):
      return str(v)
    if v == int(v) and abs(v) < 1e15:
      return str(int(v))
    return f"{v:.15g}"
  if isinstance(v, datetime.datetime):
    if (v.hour, v.minute, v.second, v.microsecond) == (0, 0, 0, 0):
      return v.date().isoformat()
    return v.isoformat(sep=" ", timespec="seconds")
  if isinstance(v, (datetime.date, datetime.time)):
    return v.isoformat()
  text = getattr(v, "text", None)  # openpyxl ArrayFormula / DataTableFormula
  if text is not None and not isinstance(v, str):
    return str(text)
  s = str(v)
  if len(s) > 4000:
    s = s[:4000] + f"...(+{len(s) - 4000} chars)"
  return _one_line(s)


def _xlsx_sheets(req: _Req) -> tuple:
  import openpyxl  # pylint: disable=import-outside-toplevel
  streaming = req.size > SHEET_STREAM_SIZE
  try:
    wb_f = openpyxl.load_workbook(req.local, data_only=False, read_only=streaming)
    wb_v = openpyxl.load_workbook(req.local, data_only=True, read_only=streaming)
  except Exception as exc:  # pylint: disable=broad-exception-caught
    raise _ReadError(f"openpyxl cannot open it ({type(exc).__name__}: {_one_line(exc, 160)})") from exc
  notes, head, sheets, budget = [], [], [], SHEET_CELL_CAP
  if streaming:
    notes.append("large workbook read in streaming mode: merged ranges, validations and comments are not listed")
  try:
    names = []
    for name, dn in list(wb_f.defined_names.items())[:60]:
      names.append(f"{name}={getattr(dn, 'attr_text', None) or getattr(dn, 'value', '')}")
    if names:
      head.append(f"defined names ({len(wb_f.defined_names)}): " + "; ".join(names))
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  try:
    if wb_f.chartsheets:
      head.append("chart sheets: " + ", ".join(cs.title for cs in wb_f.chartsheets))
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  for ws in wb_f.worksheets:
    sh = _Sheet(name=ws.title)
    sheets.append(sh)
    try:
      wv = wb_v[ws.title]
    except KeyError:
      wv = None
    state = getattr(ws, "sheet_state", "visible")
    if state != "visible":
      sh.facts.append(state.upper() + " sheet")
    if budget <= 0 or req.expired():
      sh.truncated = True
      continue
    rows: dict = {}
    formats: dict = {}
    comments = 0
    if streaming:
      it_v = wv.iter_rows() if wv is not None else None
      for row in ws.iter_rows():
        vrow = next(it_v, ()) if it_v is not None else ()
        for i, cell in enumerate(row):
          val = cell.value
          if val is None:
            continue
          r, c = getattr(cell, "row", None), getattr(cell, "column", None)
          if not r or not c:
            continue
          text = _cell_text(val)
          if isinstance(val, str) and val.startswith("=") or getattr(cell, "data_type", "") == "f":
            cached = _cell_text(vrow[i].value) if i < len(vrow) else ""
            text = f"{text} -> {cached if cached != '' else '(no cached value)'}"
            sh.n_formulas += 1
          rows.setdefault(r, []).append((c, text))
          sh.n_cells += 1
          budget -= 1
        if budget <= 0 or (sh.n_cells % 20000 < 50 and req.expired()):
          sh.truncated = True
          break
    else:
      cells_f = getattr(ws, "_cells", None)
      cells_v = getattr(wv, "_cells", {}) if wv is not None else {}
      if cells_f is None:
        cells_f = {(c.row, c.column): c for row in ws.iter_rows() for c in row}
      for (r, c) in sorted(cells_f):
        cell = cells_f[(r, c)]
        val = cell.value
        note = None
        try:
          note = cell.comment.text if cell.comment is not None else None
        except Exception:  # pylint: disable=broad-exception-caught
          note = None
        if val is None and not note:
          continue
        text = _cell_text(val)
        if getattr(cell, "data_type", "") == "f" or (isinstance(val, str) and val.startswith("=")):
          vc = cells_v.get((r, c))
          cached = _cell_text(vc.value) if vc is not None else ""
          text = f"{text} -> {cached if cached != '' else '(no cached value)'}"
          sh.n_formulas += 1
        elif isinstance(val, (int, float)) and not isinstance(val, bool):
          fmt = getattr(cell, "number_format", "General")
          if fmt and fmt != "General":
            formats.setdefault(c, collections.Counter())[fmt] += 1
        if note:
          comments += 1
          text += f" <<note: {_one_line(note, 300)}>>"
        rows.setdefault(r, []).append((c, text))
        sh.n_cells += 1
        budget -= 1
        if budget <= 0 or (sh.n_cells % 20000 == 0 and req.expired()):
          sh.truncated = True
          break
    sh.rows = sorted(rows.items())
    sh.last_row = sh.rows[-1][0] if sh.rows else 0
    sh.last_col = max((c for _, cs in sh.rows for c, _ in cs), default=0)
    try:
      sh.dims = ws.calculate_dimension()
    except Exception:  # pylint: disable=broad-exception-caught
      sh.dims = ""
    if (not sh.dims or sh.dims == "A1:A1") and sh.rows:
      sh.dims = f"A1:{_col_letter(max(1, sh.last_col))}{sh.last_row}" + ("+" if sh.truncated else "")
    if not streaming:
      try:
        merged = [str(m) for m in ws.merged_cells.ranges]
        if merged:
          sh.facts.append(f"merged ({len(merged)}): " + ", ".join(merged[:24]) + (" ..." if len(merged) > 24 else ""))
        if ws.freeze_panes:
          sh.facts.append(f"freeze panes at {ws.freeze_panes}")
        if ws.tables:
          sh.facts.append("tables: " + ", ".join(f"{t.name}={t.ref}" for t in list(ws.tables.values())[:12]))
        dvs = list(ws.data_validations.dataValidation) if ws.data_validations is not None else []
        if dvs:
          parts = []
          for dv in dvs[:12]:
            rule = " ".join(str(x) for x in (dv.type, dv.operator if dv.type not in (None, "list") else None,
                                              dv.formula1, dv.formula2) if x not in (None, ""))
            parts.append(f"{dv.sqref} {rule}")
          sh.facts.append(f"data validations ({len(dvs)}): " + "; ".join(parts))
        n_cf = len(ws.conditional_formatting)
        if n_cf:
          sh.facts.append(f"{n_cf} conditional-format ranges")
        hidden_cols = [k for k, d in ws.column_dimensions.items() if d.hidden]
        hidden_rows = [k for k, d in ws.row_dimensions.items() if d.hidden]
        if hidden_cols:
          sh.facts.append("hidden columns: " + ",".join(map(str, hidden_cols[:20])))
        if hidden_rows:
          sh.facts.append("hidden rows: " + _ranges_text(sorted(hidden_rows)[:400]))
        if ws.protection is not None and ws.protection.sheet:
          sh.facts.append("sheet protected")
        if comments:
          sh.facts.append(f"{comments} cell notes")
        n_img = len(getattr(ws, "_images", []) or []) + len(getattr(ws, "_charts", []) or [])
        if n_img:
          sh.facts.append(f"{n_img} charts/images")
      except Exception:  # pylint: disable=broad-exception-caught
        pass
    if formats:
      parts = []
      for c in sorted(formats)[:40]:
        parts.append(f"{_col_letter(c)}=" + " / ".join(f for f, _ in formats[c].most_common(2)))
      sh.facts.append("number formats: " + "; ".join(parts))
  for wb in (wb_f, wb_v):
    try:
      wb.close()
    except Exception:  # pylint: disable=broad-exception-caught
      pass
  return "XLSX workbook" if _ext(req.name) != ".xlsm" else "XLSM workbook (macros not read)", head, sheets, notes


def _xls_sheets(req: _Req) -> tuple:
  import xlrd  # pylint: disable=import-outside-toplevel
  try:
    try:
      book = xlrd.open_workbook(req.local, formatting_info=True)
    except Exception:  # pylint: disable=broad-exception-caught
      book = xlrd.open_workbook(req.local)
  except Exception as exc:  # pylint: disable=broad-exception-caught
    raise _ReadError(f"xlrd cannot open it ({type(exc).__name__}: {_one_line(exc, 160)})") from exc
  sheets, budget = [], SHEET_CELL_CAP
  for sh_x in book.sheets():
    sh = _Sheet(name=sh_x.name)
    sheets.append(sh)
    if getattr(sh_x, "visibility", 0):
      sh.facts.append("HIDDEN sheet")
    for r in range(sh_x.nrows):
      cells = []
      for c in range(sh_x.ncols):
        cell = sh_x.cell(r, c)
        if cell.ctype in (0, 6) or cell.value == "":
          continue
        val = cell.value
        if cell.ctype == 3:
          try:
            val = xlrd.xldate_as_datetime(val, book.datemode)
          except Exception:  # pylint: disable=broad-exception-caught
            pass
        elif cell.ctype == 4:
          val = bool(val)
        elif cell.ctype == 5:
          val = xlrd.error_text_from_code.get(val, f"#ERR{val}")
        cells.append((c + 1, _cell_text(val)))
      if cells:
        sh.rows.append((r + 1, cells))
        sh.n_cells += len(cells)
        budget -= len(cells)
      if budget <= 0 or (r % 2000 == 1999 and req.expired()):
        sh.truncated = True
        break
    sh.last_row = sh.rows[-1][0] if sh.rows else 0
    sh.last_col = max((c for _, cs in sh.rows for c, _ in cs), default=0)
    sh.dims = f"A1:{_col_letter(max(1, sh_x.ncols))}{max(1, sh_x.nrows)}"
    try:
      merged = [f"{_col_letter(cl + 1)}{rl + 1}:{_col_letter(ch)}{rh}" for rl, rh, cl, ch in sh_x.merged_cells]
      if merged:
        sh.facts.append(f"merged ({len(merged)}): " + ", ".join(merged[:24]) + (" ..." if len(merged) > 24 else ""))
    except Exception:  # pylint: disable=broad-exception-caught
      pass
  head = []
  try:
    names = [n.name for n in book.name_obj_list if not n.name.startswith("_")][:40]
    if names:
      head.append("defined names: " + ", ".join(names))
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  return "XLS workbook (legacy)", head, sheets, ["legacy .xls: cached values only, formulas are not exposed"]


def _ods_sheets(req: _Req) -> tuple:
  import pandas as pd  # pylint: disable=import-outside-toplevel
  try:
    frames = pd.read_excel(req.local, engine="odf", sheet_name=None, header=None, dtype=object)
  except Exception as exc:  # pylint: disable=broad-exception-caught
    raise _ReadError(f"cannot open the ODS workbook ({type(exc).__name__}: {_one_line(exc, 160)})") from exc
  sheets = []
  for name, df in frames.items():
    sh = _Sheet(name=str(name))
    sheets.append(sh)
    for r, row in enumerate(df.itertuples(index=False), 1):
      cells = []
      for c, val in enumerate(row, 1):
        if val is None or (isinstance(val, float) and val != val):
          continue
        if hasattr(val, "to_pydatetime"):
          val = val.to_pydatetime()
        text = _cell_text(val)
        if text != "":
          cells.append((c, text))
      if cells:
        sh.rows.append((r, cells))
        sh.n_cells += len(cells)
    sh.last_row = sh.rows[-1][0] if sh.rows else 0
    sh.last_col = max((c for _, cs in sh.rows for c, _ in cs), default=0)
    sh.dims = f"A1:{_col_letter(max(1, df.shape[1]))}{max(1, df.shape[0])}"
  return "ODS workbook", [], sheets, ["ODS: values only, formulas are not exposed"]


def _row_line(r: int, cells: list, cell_clip: int = 0, max_chars: int = 0, bounds: tuple | None = None) -> str:
  parts, used = [], 0
  for n, (c, text) in enumerate(cells):
    if bounds and not bounds[0] <= c <= bounds[2]:
      continue
    if cell_clip and len(text) > cell_clip:
      text = text[:cell_clip] + f"...(+{len(text) - cell_clip} chars)"
    piece = f"{_col_letter(c)}{r}: {text}"
    if max_chars and used + len(piece) > max_chars and parts:
      rest = [x for x in cells[n:] if not bounds or bounds[0] <= x[0] <= bounds[2]]
      first, last = _col_letter(rest[0][0]), _col_letter(rest[-1][0])
      parts.append(f"...(+{len(rest)} more cells in this row: pass cells='{first}{r}:{last}{r}')")
      break
    parts.append(piece)
    used += len(piece) + 3
  return " | ".join(parts)


def _sheet_marker(sh: _Sheet) -> str:
  facts = [sh.dims or "empty", f"{sh.n_cells} filled cells", f"{sh.n_formulas} formulas"] + sh.facts
  if sh.truncated:
    facts.append("NOT ALL CELLS READ (cell or time cap)")
  return f"[sheet: {sh.name}] " + " | ".join(facts)


def _pick_sheet(sheets: list, want: str) -> _Sheet:
  w = str(want).strip()
  for sh in sheets:
    if sh.name == w:
      return sh
  for sh in sheets:
    if sh.name.strip().lower() == w.lower():
      return sh
  if w.isdigit() and 1 <= int(w) <= len(sheets):
    return sheets[int(w) - 1]
  close = [sh for sh in sheets if w.lower() in sh.name.lower()]
  if len(close) == 1:
    return close[0]
  raise _UsageError(f"no sheet {want!r}; sheets are: " + ", ".join(repr(sh.name) for sh in sheets))


def _sheets_cache_key(req: _Req) -> list:
  try:
    st = os.stat(req.local)
    return [VERSION, st.st_size, st.st_mtime_ns, req.local]
  except OSError:
    return []


def _load_sheets_cache(req: _Req) -> tuple | None:
  """The parsed workbook of an earlier call on this exact local copy, or None."""
  if not req.extract_path:
    return None
  key = _sheets_cache_key(req)
  try:
    with open(req.extract_path + ".sheets.pickle", "rb") as f:
      got = pickle.load(f)
    if not key or got.get("key") != key:
      return None
    sheets = [_Sheet(**d) for d in got["sheets"]]
    return got["what"], got["head"], sheets, got["notes"]
  except Exception:  # pylint: disable=broad-exception-caught
    return None


def _save_sheets_cache(req: _Req, parsed: tuple) -> None:
  if not req.extract_path:
    return
  what, head_lines, sheets, notes = parsed
  data = {"key": _sheets_cache_key(req), "what": what, "head": list(head_lines), "notes": list(notes),
          "sheets": [dataclasses.asdict(sh) for sh in sheets]}
  tmp = _tmp_name(req.extract_path + ".sheets.pickle")
  try:
    os.makedirs(os.path.dirname(req.extract_path), exist_ok=True)
    with open(tmp, "wb") as f:
      pickle.dump(data, f, protocol=pickle.HIGHEST_PROTOCOL)
    os.replace(tmp, req.extract_path + ".sheets.pickle")
  except Exception:  # pylint: disable=broad-exception-caught
    _unlink(tmp)


def _xlsx_range(req: _Req, sh: _Sheet, bounds: tuple) -> list:
  """Rows of `bounds` (col0, row0, col1, row1) read straight from an xlsx -> [(row, [(col, text)])]."""
  import openpyxl  # pylint: disable=import-outside-toplevel
  dims = _parse_cells(sh.dims) if sh.dims else None
  max_col = min(bounds[2], dims[2] if dims and dims[2] < (1 << 30) else max(sh.last_col, 1) + 26, 16384)
  max_row = bounds[3] if bounds[3] < (1 << 30) else (dims[3] if dims and dims[3] < (1 << 30) else bounds[1] + 20000)
  if max_col < bounds[0] or max_row < bounds[1]:
    return []
  wb_f = openpyxl.load_workbook(req.local, data_only=False, read_only=True)
  wb_v = openpyxl.load_workbook(req.local, data_only=True, read_only=True)
  rows, budget = [], SHEET_RANGE_CELLS
  try:
    ws, wv = wb_f[sh.name], wb_v[sh.name]
    kw = {"min_row": bounds[1], "max_row": max_row, "min_col": bounds[0], "max_col": max_col}
    for row, vrow in zip(ws.iter_rows(**kw), wv.iter_rows(**kw)):
      cells = []
      for cell, vcell in zip(row, vrow):
        val = cell.value
        if val is None:
          continue
        text = _cell_text(val)
        if getattr(cell, "data_type", "") == "f" or (isinstance(val, str) and val.startswith("=")):
          cached = _cell_text(vcell.value)
          text = f"{text} -> {cached if cached != '' else '(no cached value)'}"
        cells.append((cell.column, text))
        budget -= 1
      if cells:
        rows.append((row[0].row if row else 0, cells))
      if budget <= 0 or req.left() < 3:
        break
  finally:
    for wb in (wb_f, wb_v):
      try:
        wb.close()
      except Exception:  # pylint: disable=broad-exception-caught
        pass
  return rows


def _read_sheet(req: _Req) -> _Out:
  ext = _ext(req.name)
  head4 = b""
  try:
    with open(req.local, "rb") as f:
      head4 = f.read(8)
  except OSError:
    pass
  legacy = head4.startswith(b"\xd0\xcf\x11\xe0") or (ext == ".xls" and not head4.startswith(b"PK"))
  is_xlsx = not legacy and ext != ".ods"
  parsed = _load_sheets_cache(req)  # views of one workbook parse it once
  if parsed is None:
    parsed = _xls_sheets(req) if legacy else _ods_sheets(req) if ext == ".ods" else _xlsx_sheets(req)
    _save_sheets_cache(req, parsed)
  what, head_lines, sheets, notes = parsed
  n_formulas = sum(sh.n_formulas for sh in sheets)
  title = _title(req, what, f"{len(sheets)} sheets",
                 f"{n_formulas} formula cells (shown as '=formula -> cached value')" if n_formulas else "no formulas")
  listing = "; ".join(
      f"{i} {sh.name!r} {sh.dims or 'empty'}" + ("".join(f" [{f}]" for f in sh.facts if f.endswith("sheet")))
      for i, sh in enumerate(sheets, 1))
  head = "\n".join([title, "sheets: " + listing] + head_lines + [f"note: {n}" for n in notes])
  lines = []
  for sh in sheets:
    lines.append(_sheet_marker(sh))
    lines.extend(_row_line(r, cells) for r, cells in sh.rows)
  out = _Out(head=head, lines=lines, complete=not any(sh.truncated for sh in sheets))
  cut = [sh for sh in sheets if sh.truncated]
  if cut:
    out.note = ("cell cap reached: " + "; ".join(
        f"sheet {sh.name!r} was read only up to row {sh.last_row}" if sh.rows else f"sheet {sh.name!r} was not read"
        for sh in cut[:6]) + ". Rows beyond were NOT read: a query or the extract does not cover them; "
        "pass cells='A<row>:<col><row>' for a range, or use python_run for the whole sheet")
  if req.full_only or req.query:
    return out
  # ---- the view ----
  bounds = None
  want_sheet = req.sheet
  if req.cells:
    if "!" in req.cells and not want_sheet:
      want_sheet = req.cells.rsplit("!", 1)[0].strip("'\"")
    bounds = _parse_cells(req.cells)
    if bounds is None:
      raise _UsageError(f"cells={req.cells!r} is not a range like 'B2:F40', 'A:C' or '5:20'")
  budget = max(MIN_VIEW_CHARS, req.max_chars) - len(head)
  row_cap = max(2000, budget // 2)
  body, used = [], 0
  if want_sheet or bounds or req.start:
    sh = _pick_sheet(sheets, want_sheet) if want_sheet else (sheets[0] if sheets else None)
    if sh is None:
      raise _ReadError("the workbook has no worksheets")
    first = max(int(req.start or 1), bounds[1] if bounds else 1)
    last_wanted = min(bounds[3], sh.last_row) if bounds else sh.last_row
    view_rows, direct = sh.rows, ""
    if sh.truncated and (first > sh.last_row or (bounds and bounds[3] > sh.last_row)):
      # the cell cap stopped the parse before these rows: read the range itself
      want = (bounds[0], first, bounds[2], bounds[3]) if bounds else (1, first, 1 << 30, first + 5000)
      got = _xlsx_range(req, sh, want) if is_xlsx and req.left() > 6 else None
      if got is not None:
        view_rows = got
        last_wanted = got[-1][0] if got else first
        direct = f" (read directly: rows beyond {sh.last_row} are past the cell cap of the full read)"
      else:
        direct = (f" (rows beyond {sh.last_row} were NOT read: cell cap; use python_run for them)")
    body.append(_sheet_marker(sh))
    shown_first = shown_last = 0
    stopped = False
    for r, cells in view_rows:
      if r < first:
        continue
      if r > last_wanted:
        break
      line = _row_line(r, cells, CELL_CLIP, row_cap, bounds)
      if not line:
        continue
      if used + len(line) + 1 > budget and shown_first:
        stopped = True
        break
      body.append(line)
      used += len(line) + 1
      shown_first = shown_first or r
      shown_last = r
    rng = f" within {req.cells}" if bounds else ""
    if not shown_first:
      foot = f"-- no filled cells in rows {first}-{max(first, last_wanted)} of sheet {sh.name!r}{rng} ({'last row read' if sh.truncated else 'last filled row'} is {sh.last_row})"
    elif stopped:
      foot = (f"-- sheet {sh.name!r}{rng}: rows {shown_first}-{shown_last} shown, more up to row {last_wanted}; "
              f"next: sheet={sh.name!r}, start={shown_last + 1}" + (f", cells={req.cells!r}" if bounds else ""))
    else:
      foot = f"-- sheet {sh.name!r}{rng}: rows {shown_first}-{shown_last} shown (end of the {'range' if bounds else 'sheet'}; {'last row read' if sh.truncated else 'last filled row'} {sh.last_row}, last column {_col_letter(max(1, sh.last_col))})"
    foot += direct
    others = [s.name for s in sheets if s is not sh]
    if others:
      foot += "; other sheets: " + ", ".join(repr(o) for o in others[:20])
  else:
    stop = None
    for sh in sheets:
      marker = _sheet_marker(sh)
      if used + len(marker) > budget and body:
        stop = (sh, 0)
        break
      body.append(marker)
      used += len(marker) + 1
      last = 0
      for r, cells in sh.rows:
        line = _row_line(r, cells, CELL_CLIP, row_cap)
        if used + len(line) + 1 > budget and (last or len(body) > 1):
          stop = (sh, last)
          break
        body.append(line)
        used += len(line) + 1
        last = r
      if stop:
        break
    if stop is None and cut:
      foot = (f"-- every row that was read is shown; NOT read (cell cap): sheet {cut[0].name!r} beyond row "
              f"{cut[0].last_row}" + (f" and {len(cut) - 1} more sheets" if len(cut) > 1 else ""))
    elif stop is None:
      foot = f"-- all {len(sheets)} sheets shown in full (empty cells omitted)"
    else:
      sh, last = stop
      idx = sheets.index(sh)
      foot = (f"-- shown up to sheet {sh.name!r} row {last} (of {sh.last_row}); "
              f"next: sheet={sh.name!r}, start={last + 1}")
      later = [s.name for s in sheets[idx + 1:]]
      if later:
        foot += "; sheets not shown yet: " + ", ".join(repr(o) for o in later[:20])
    foot += "; a range: cells='B2:F40'; search: query='...'"
  out.view = "\n".join(body)
  out.foot = foot
  return out


# ---------------------------------------------------------------------------
# DOCX / PPTX / ODT
# ---------------------------------------------------------------------------

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_MC_FALLBACK = "{http://schemas.openxmlformats.org/markup-compatibility/2006}Fallback"


_M = "{http://schemas.openxmlformats.org/officeDocument/2006/math}"
# Symbol-font code points (w:sym w:char="F0xx" or "xx") of the signs engineering documents use.
_SYMBOL_FONT = {
    0x2D: "\u2212", 0x44: "\u0394", 0x46: "\u03a6", 0x57: "\u03a9", 0x61: "\u03b1", 0x62: "\u03b2",
    0x63: "\u03c7", 0x64: "\u03b4", 0x65: "\u03b5", 0x66: "\u03c6", 0x67: "\u03b3", 0x68: "\u03b7",
    0x6C: "\u03bb", 0x6D: "\u03bc", 0x70: "\u03c0", 0x72: "\u03c1", 0x73: "\u03c3", 0x74: "\u03c4",
    0x77: "\u03c9", 0x71: "\u03b8", 0x53: "\u03a3", 0xA3: "\u2264", 0xA5: "\u221e", 0xB0: "\u00b0",
    0xB1: "\u00b1", 0xB3: "\u2265", 0xB4: "\u00d7", 0xB8: "\u00f7", 0xB9: "\u2260", 0xBB: "\u2248",
    0xD6: "\u221a", 0xAE: "\u2192", 0xAC: "\u2190", 0xDE: "\u21d2", 0xB6: "\u2202", 0xF2: "\u222b",
}
_DOCX_WRAPPERS = (_W + "sdt", _W + "sdtContent", _W + "customXml", _W + "smartTag")


def _docx_sym(el) -> str:
  """The character a w:sym stands for ('[symbol]' when it cannot be mapped)."""
  code = (el.get(_W + "char") or "").strip()
  font = (el.get(_W + "font") or "").lower()
  try:
    n = int(code, 16)
  except ValueError:
    return "[symbol]"
  if n >= 0xF000:
    n -= 0xF000
  if "symbol" in font:
    return _SYMBOL_FONT.get(n, "[symbol]")
  if "wingdings" in font or "webdings" in font:
    return "[symbol]"
  try:
    return chr(n) if n >= 0x20 else "[symbol]"
  except ValueError:
    return "[symbol]"


def _docx_kids(el, tag: str):
  """Children of `el` with `tag`, looking through content-control / custom-XML wrappers."""
  for ch in el.iterchildren():
    if ch.tag == tag:
      yield ch
    elif ch.tag in _DOCX_WRAPPERS:
      yield from _docx_kids(ch, tag)


def _docx_para_text(p, track: dict | None = None) -> str:
  """Text of a w:p: runs, tabs, breaks; tracked insertions/deletions marked."""
  parts = []

  def walk(el, ins: bool, dele: bool):
    for ch in el:
      tag = ch.tag
      if tag == _MC_FALLBACK or not isinstance(tag, str):
        continue
      if tag == _W + "t":
        parts.append(("{+" + (ch.text or "") + "+}") if ins else (ch.text or ""))
      elif tag == _W + "delText":
        parts.append("{-" + (ch.text or "") + "-}")
      elif tag == _M + "t":
        parts.append(("{+" + (ch.text or "") + "+}") if ins else (ch.text or ""))
      elif tag == _W + "sym":
        parts.append(_docx_sym(ch))
      elif tag == _W + "tab":
        parts.append("\t")
      elif tag in (_W + "br", _W + "cr"):
        parts.append(" / ")
      elif tag == _W + "noBreakHyphen":
        parts.append("-")
      elif tag == _W + "ins":
        if track is not None:
          track["ins"] = track.get("ins", 0) + 1
        walk(ch, True, dele)
      elif tag == _W + "del":
        if track is not None:
          track["del"] = track.get("del", 0) + 1
        walk(ch, ins, True)
      elif tag in (_W + "pPr", _W + "rPr", _W + "instrText", _W + "tbl"):
        continue
      else:
        walk(ch, ins, dele)

  walk(p, False, False)
  text = "".join(parts).replace("+}{+", "").replace("-}{-", "")
  return re.sub(r"[ \t]{2,}", "  ", text.replace("\t", "  ")).strip()


def _docx_table_lines(tbl, track: dict | None = None) -> list:
  rows = []
  for tr in _docx_kids(tbl, _W + "tr"):
    row = []
    for tc in _docx_kids(tr, _W + "tc"):
      texts = [t for t in (_docx_para_text(p, track) for p in tc.iter(_W + "p")) if t]
      span, vmerge = 1, False
      pr = tc.find(_W + "tcPr")
      if pr is not None:
        gs = pr.find(_W + "gridSpan")
        if gs is not None:
          try:
            span = max(1, int(gs.get(_W + "val") or 1))
          except ValueError:
            span = 1
        vm = pr.find(_W + "vMerge")
        vmerge = vm is not None and (vm.get(_W + "val") or "continue") != "restart"
      row.append("^" if vmerge and not texts else " / ".join(texts))
      row.extend([""] * (span - 1))
    rows.append(row)
  return rows


def _docx_body_lines(body, style_names: dict, track: dict, counters: dict) -> list:
  lines = []
  for child in body.iterchildren():
    tag = child.tag
    if tag == _W + "p":
      text = _docx_para_text(child, track)
      ppr = child.find(_W + "pPr")
      style, numbered, level = "", False, None
      if ppr is not None:
        ps = ppr.find(_W + "pStyle")
        if ps is not None:
          sid = ps.get(_W + "val") or ""
          style = style_names.get(sid, sid)
        numbered = ppr.find(_W + "numPr") is not None
        ol = ppr.find(_W + "outlineLvl")
        if ol is not None:
          try:
            level = int(ol.get(_W + "val")) + 1
          except (TypeError, ValueError):
            level = None
        if ppr.find(_W + "sectPr") is not None:
          counters["sections"] = counters.get("sections", 1) + 1
      if not text:
        continue
      m = re.match(r"(?i)heading\s*(\d)", style)
      if m:
        level = int(m.group(1))
      if level and level <= 9:
        lines.append(f"[H{level}] {text}")
        counters["headings"] = counters.get("headings", 0) + 1
      elif style and style.lower() not in ("normal", "body text", "default", "bodytext", "header", "footer",
                                           "default paragraph font"):
        lines.append(f"[{style}] {text}")
      elif numbered:
        lines.append(f"- {text}")
      else:
        lines.append(text)
      counters["paragraphs"] = counters.get("paragraphs", 0) + 1
    elif tag == _W + "tbl":
      counters["tables"] = counters.get("tables", 0) + 1
      rows = _docx_table_lines(child, track)
      rendered = _pipe_table(rows)
      lines.append(f"[table {counters['tables']}: {len(rows)} rows x {max((len(r) for r in rows), default=0)} cols]")
      lines.extend(rendered)
    elif tag == _W + "sdt":
      content = child.find(_W + "sdtContent")
      if content is not None:
        lines.extend(_docx_body_lines(content, style_names, track, counters))
    elif tag == _W + "customXml":
      lines.extend(_docx_body_lines(child, style_names, track, counters))
  return lines


def _read_docx(req: _Req) -> _Out:
  import docx  # pylint: disable=import-outside-toplevel
  try:
    doc = docx.Document(req.local)
  except Exception as exc:  # pylint: disable=broad-exception-caught
    raise _ReadError(f"python-docx cannot open it ({type(exc).__name__}: {_one_line(exc, 160)})") from exc
  style_names = {}
  try:
    for st in doc.styles:
      style_names[st.style_id] = st.name
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  track: dict = {}
  counters: dict = {}
  lines = []
  seen = set()
  try:
    for si, section in enumerate(doc.sections, 1):
      for label, part in (("header", section.header), ("first-page header", section.first_page_header),
                          ("footer", section.footer), ("first-page footer", section.first_page_footer)):
        try:
          if part is None or part.is_linked_to_previous:
            continue
          sub = _docx_body_lines(part._element, style_names, {}, {})  # pylint: disable=protected-access
        except Exception:  # pylint: disable=broad-exception-caught
          continue
        text = " / ".join(s for s in sub if s.strip())
        if text and (label, text) not in seen:
          seen.add((label, text))
          lines.append(f"[{label}{'' if si == 1 else f', section {si}'}] {text}")
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  lines.extend(_docx_body_lines(doc.element.body, style_names, track, counters))
  comments, notes = [], []
  try:
    from lxml import etree  # pylint: disable=import-outside-toplevel
    for part in doc.part.package.iter_parts():
      pname = str(part.partname)
      if pname.endswith(("/comments.xml", "/footnotes.xml", "/endnotes.xml")):
        root = etree.fromstring(part.blob)
        kind = pname.rsplit("/", 1)[1][:-5]
        for el in root:
          text = " / ".join(t for t in (_docx_para_text(p) for p in el.iter(_W + "p")) if t)
          if not text:
            continue
          if kind == "comments":
            who = el.get(_W + "author") or ""
            when = (el.get(_W + "date") or "")[:10]
            comments.append(f"[comment by {who} {when}] {text}".replace("  ", " "))
          else:
            notes.append(f"[{kind[:-1]} {el.get(_W + 'id')}] {text}")
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  if notes:
    lines.append("[notes]")
    lines.extend(notes)
  if comments:
    lines.append(f"[review comments: {len(comments)}]")
    lines.extend(comments)
  facts = [f"{counters.get('paragraphs', 0)} paragraphs", f"{counters.get('headings', 0)} headings",
           f"{counters.get('tables', 0)} tables"]
  head = [_title(req, "DOCX", *facts)]
  try:
    cp = doc.core_properties
    props = [f"{k}={_one_line(v, 100)}" for k, v in (
        ("title", cp.title), ("subject", cp.subject), ("author", cp.author),
        ("last_modified_by", cp.last_modified_by), ("revision", cp.revision),
        ("created", cp.created), ("modified", cp.modified)) if v]
    if props:
      head.append("properties: " + "; ".join(props))
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  review = []
  if track:
    review.append(f"TRACKED CHANGES present ({track.get('ins', 0)} insertions shown as {{+text+}}, "
                  f"{track.get('del', 0)} deletions shown as {{-text-}})")
  if comments:
    review.append(f"{len(comments)} review comments (listed at the end)")
  head.append("review marks: " + ("; ".join(review) if review else "no tracked changes, no comments"))
  head.append("legend: [H1]..[H9] headings, [Style] other paragraph styles, '- ' list items, pipe tables")
  return _Out(head="\n".join(head), lines=lines)


def _pptx_shape_lines(shape, lines: list, depth: int = 0) -> None:
  try:
    if shape.shape_type == 6 and hasattr(shape, "shapes"):  # group
      for sub in shape.shapes:
        _pptx_shape_lines(sub, lines, depth + 1)
      return
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  if getattr(shape, "has_table", False):
    rows = [[cell.text for cell in row.cells] for row in shape.table.rows]
    lines.append(f"[table: {len(rows)} rows]")
    lines.extend(_pipe_table(rows))
    return
  if getattr(shape, "has_text_frame", False):
    for para in shape.text_frame.paragraphs:
      text = _one_line("".join(run.text for run in para.runs) or para.text)
      if text:
        lines.append(("  " * min(4, para.level or 0)) + ("- " if para.level else "") + text)
  if getattr(shape, "has_chart", False):
    try:
      chart = shape.chart
      title = chart.chart_title.text_frame.text if chart.has_title else ""
      lines.append(f"[chart {chart.chart_type}] {title}".rstrip())
      for plot in chart.plots:
        cats = [str(c) for c in plot.categories]
        for series in plot.series:
          vals = ", ".join(f"{c}={_cell_text(v)}" for c, v in zip(cats, series.values))
          lines.append(f"  series {series.name}: {_clip_line(vals, 600)}")
    except Exception:  # pylint: disable=broad-exception-caught
      pass
  elif shape.shape_type == 13:
    lines.append(f"[picture {shape.name}]")


def _read_pptx(req: _Req) -> _Out:
  import pptx  # pylint: disable=import-outside-toplevel
  try:
    prs = pptx.Presentation(req.local)
  except Exception as exc:  # pylint: disable=broad-exception-caught
    raise _ReadError(f"python-pptx cannot open it ({type(exc).__name__}: {_one_line(exc, 160)})") from exc
  lines = []
  n = 0
  for n, slide in enumerate(prs.slides, 1):
    title = ""
    try:
      if slide.shapes.title is not None:
        title = _one_line(slide.shapes.title.text)
    except Exception:  # pylint: disable=broad-exception-caught
      pass
    lines.append(f"[slide {n}] {title}".rstrip())
    for shape in slide.shapes:
      try:
        if title and shape == slide.shapes.title:
          continue
        _pptx_shape_lines(shape, lines)
      except Exception:  # pylint: disable=broad-exception-caught
        continue
    try:
      if slide.has_notes_slide:
        notes = _one_line(slide.notes_slide.notes_text_frame.text)
        if notes:
          lines.append(f"[notes] {notes}")
    except Exception:  # pylint: disable=broad-exception-caught
      pass
  return _Out(head=_title(req, "PPTX", f"{n} slides"), lines=lines)


def _read_odt(req: _Req) -> _Out:
  from odf import teletype  # pylint: disable=import-outside-toplevel
  from odf.opendocument import load  # pylint: disable=import-outside-toplevel
  try:
    doc = load(req.local)
  except Exception as exc:  # pylint: disable=broad-exception-caught
    raise _ReadError(f"odfpy cannot open it ({type(exc).__name__}: {_one_line(exc, 160)})") from exc
  lines = []

  def walk(node):
    for ch in getattr(node, "childNodes", []):
      name = getattr(ch, "qname", ("", ""))[1]
      if name == "h":
        level = ch.getAttribute("outlinelevel") or "1"
        text = _one_line(teletype.extractText(ch))
        if text:
          lines.append(f"[H{level}] {text}")
      elif name == "p":
        text = _one_line(teletype.extractText(ch))
        if text:
          lines.append(text)
      elif name == "table":
        rows = []
        for row in ch.getElementsByType(__import__("odf.table", fromlist=["TableRow"]).TableRow):
          cells = []
          for cell in row.childNodes:
            if getattr(cell, "qname", ("", ""))[1] in ("table-cell", "covered-table-cell"):
              cells.append(_one_line(teletype.extractText(cell)))
          rows.append(cells)
        lines.append(f"[table: {len(rows)} rows]")
        lines.extend(_pipe_table(rows))
      else:
        walk(ch)

  walk(doc.text)
  return _Out(head=_title(req, "ODT", f"{len(lines)} text blocks"), lines=lines)


# ---------------------------------------------------------------------------
# DXF / DWG
# ---------------------------------------------------------------------------

_INSUNITS = {
    0: "unitless", 1: "inches", 2: "feet", 3: "miles", 4: "millimeters", 5: "centimeters", 6: "meters",
    7: "kilometers", 8: "microinches", 9: "mils", 10: "yards", 11: "angstroms", 12: "nanometers",
    13: "microns", 14: "decimeters", 15: "decameters", 16: "hectometers", 17: "gigameters",
    18: "astronomical units", 19: "light years", 20: "parsecs", 21: "US survey feet",
    22: "US survey inches", 23: "US survey yards", 24: "US survey miles",
}
_ACAD = {"AC1009": "R12", "AC1012": "R13", "AC1014": "R14", "AC1015": "R2000", "AC1018": "R2004",
         "AC1021": "R2007", "AC1024": "R2010", "AC1027": "R2013", "AC1032": "R2018"}
_DIMTYPES = {0: "linear", 1: "aligned", 2: "angular", 3: "diameter", 4: "radius", 5: "angular3p", 6: "ordinate"}
_DXF_TEXT_TYPES = ("TEXT", "MTEXT", "ATTDEF", "ATTRIB", "MULTILEADER", "MLEADER")
DXF_LAYER_LINE_CAP = 6000
DXF_TOTAL_LINE_CAP = 80000


def _dxf_load(path: str) -> tuple:
  import ezdxf  # pylint: disable=import-outside-toplevel
  try:
    return ezdxf.readfile(path), ""
  except Exception as first:  # pylint: disable=broad-exception-caught
    try:
      from ezdxf import recover  # pylint: disable=import-outside-toplevel
      doc, auditor = recover.readfile(path)
      return doc, f"the file has structural errors; read in recovery mode ({len(auditor.errors)} errors, {len(auditor.fixes)} fixes)"
    except Exception as exc:  # pylint: disable=broad-exception-caught
      raise _ReadError(f"ezdxf cannot read it ({type(first).__name__}: {_one_line(first, 140)})") from exc


def _dxf_text_of(e) -> str:
  t = e.dxftype()
  try:
    if t == "MTEXT":
      return _one_line(e.plain_text())
    if t in ("MULTILEADER", "MLEADER"):
      mt = getattr(getattr(e, "context", None), "mtext", None)
      raw = getattr(mt, "default_content", "") if mt is not None else ""
      try:
        from ezdxf.tools.text import plain_mtext  # pylint: disable=import-outside-toplevel
        return _one_line(plain_mtext(raw))
      except Exception:  # pylint: disable=broad-exception-caught
        return _one_line(raw)
    return _one_line(e.dxf.get("text", ""))
  except Exception:  # pylint: disable=broad-exception-caught
    return ""


class _Box:
  """Running bounding box."""

  def __init__(self):
    self.lo = [math.inf, math.inf]
    self.hi = [-math.inf, -math.inf]

  def add(self, p) -> None:
    try:
      x, y = float(p[0]), float(p[1])
    except (TypeError, ValueError, IndexError):
      return
    if abs(x) > 1e18 or abs(y) > 1e18 or x != x or y != y:
      return
    self.lo[0], self.lo[1] = min(self.lo[0], x), min(self.lo[1], y)
    self.hi[0], self.hi[1] = max(self.hi[0], x), max(self.hi[1], y)

  def text(self) -> str:
    if self.lo[0] > self.hi[0]:
      return ""
    return (f"{_pt(self.lo)} to {_pt(self.hi)} "
            f"(width {_num(self.hi[0] - self.lo[0], 3)}, height {_num(self.hi[1] - self.lo[1], 3)})")


class _Dxf:
  """`entity.dxf` with a getter that never raises for attributes a type lacks."""

  def __init__(self, e):
    self._d = e.dxf

  def get(self, name: str, default: Any = None) -> Any:
    try:
      v = self._d.get(name, default)
    except Exception:  # pylint: disable=broad-exception-caught
      return default
    return default if v is None else v

  def __getattr__(self, name: str) -> Any:
    return getattr(self._d, name)


def _dxf_entity(e, box: _Box | None) -> tuple:
  """(type label, detail text) of one entity; adds its points to the box."""
  t = e.dxftype()
  d = _Dxf(e)

  def seen(*pts):
    if box is not None:
      for p in pts:
        box.add(p)

  try:
    if t == "LINE":
      a, b = d.start, d.end
      seen(a, b)
      return t, f"{_pt(a)} -> {_pt(b)} len={_num(math.dist(a, b), 3)}"
    if t == "LWPOLYLINE":
      pts = list(e.get_points("xyb"))
      seen(*pts)
      closed = bool(e.closed)
      length = sum(math.dist(pts[i][:2], pts[i + 1][:2]) for i in range(len(pts) - 1))
      if closed and len(pts) > 1:
        length += math.dist(pts[-1][:2], pts[0][:2])
      detail = f"{'closed' if closed else 'open'} n={len(pts)} len={_num(length, 3)}"
      if closed and len(pts) > 2:
        area = 0.5 * abs(sum(pts[i][0] * pts[(i + 1) % len(pts)][1] - pts[(i + 1) % len(pts)][0] * pts[i][1]
                             for i in range(len(pts))))
        detail += f" area={_num(area, 3)}"
      if any(abs(p[2]) > 1e-12 for p in pts):
        detail += " (has arc segments: len/area are chord values)"
      if d.get("elevation"):
        detail += f" elev={_num(d.elevation, 3)}"
      if d.get("const_width"):
        detail += f" width={_num(d.const_width, 3)}"
      shown = "; ".join(_pt(p[:2]) for p in pts[:16]) + (f"; ...(+{len(pts) - 16} vertices)" if len(pts) > 16 else "")
      return t, f"{detail} | {shown}"
    if t == "POLYLINE":
      pts = [tuple(p) for p in e.points()]
      seen(*pts)
      shown = "; ".join(_pt(p) for p in pts[:16]) + (f"; ...(+{len(pts) - 16} vertices)" if len(pts) > 16 else "")
      return t, f"{'closed' if e.is_closed else 'open'} n={len(pts)} | {shown}"
    if t == "CIRCLE":
      c, r = d.center, d.radius
      seen((c[0] - r, c[1] - r), (c[0] + r, c[1] + r))
      return t, f"c={_pt(c)} r={_num(r, 3)}"
    if t == "ARC":
      c, r = d.center, d.radius
      seen((c[0] - r, c[1] - r), (c[0] + r, c[1] + r))
      return t, f"c={_pt(c)} r={_num(r, 3)} a0={_num(d.start_angle, 2)} a1={_num(d.end_angle, 2)}"
    if t == "ELLIPSE":
      seen(d.center)
      return t, f"c={_pt(d.center)} major={_pt(d.major_axis)} ratio={_num(d.ratio, 4)}"
    if t == "POINT":
      seen(d.location)
      return t, _pt(d.location)
    if t == "SPLINE":
      pts = [tuple(p) for p in (e.control_points or e.fit_points or [])]
      seen(*pts)
      ends = f"{_pt(pts[0])} .. {_pt(pts[-1])}" if pts else ""
      return t, f"{len(pts)} control points {ends}"
    if t == "INSERT":
      seen(d.insert)
      attrs = "; ".join(f"{a.dxf.tag}={_one_line(a.dxf.text, 120)}" for a in e.attribs)
      scale = ""
      if abs(d.get("xscale", 1) - 1) > 1e-9 or abs(d.get("yscale", 1) - 1) > 1e-9:
        scale = f" scale=({_num(d.get('xscale', 1), 4)}, {_num(d.get('yscale', 1), 4)})"
      rot = f" rot={_num(d.rotation, 2)}" if d.get("rotation") else ""
      return f"INSERT {d.name}", f"at {_pt(d.insert)}{scale}{rot}" + (f" | {attrs}" if attrs else "")
    if t in _DXF_TEXT_TYPES:
      at = d.get("insert") or d.get("align_point") or (0, 0)
      if t in ("MULTILEADER", "MLEADER"):
        at = getattr(getattr(getattr(e, "context", None), "mtext", None), "insert", None) or (0, 0)
      seen(at)
      h = d.get("height") or d.get("char_height")
      rot = d.get("rotation")
      extra = (f" h={_num(h, 3)}" if h else "") + (f" rot={_num(rot, 1)}" if rot else "")
      tag = f" tag={d.tag}" if t in ("ATTDEF", "ATTRIB") and d.get("tag") else ""
      return t, f"at {_pt(at)}{extra}{tag} | {json.dumps(_dxf_text_of(e), ensure_ascii=False)}"
    if t == "DIMENSION":
      kind = _DIMTYPES.get(e.dimtype, str(e.dimtype))
      try:
        meas = e.get_measurement()
        meas = _num(meas, 4) if isinstance(meas, (int, float)) else _pt(meas)
      except Exception:  # pylint: disable=broad-exception-caught
        meas = _num(d.get("actual_measurement"), 4) if d.get("actual_measurement") is not None else "?"
      override = d.get("text", "")
      pts = [d.get(k) for k in ("defpoint2", "defpoint3", "defpoint")]
      seen(*[p for p in pts if p is not None])
      text = "" if override in ("", "<>") else f" text_override={json.dumps(_one_line(override), ensure_ascii=False)}"
      shown = ""
      try:  # the dimension style scales (DIMLFAC) and decorates (DIMPOST) the displayed value
        ov = e.override()
        lfac, post = ov.get("dimlfac", 1.0) or 1.0, ov.get("dimpost", "") or ""
        raw = e.get_measurement()
        if isinstance(raw, (int, float)) and (abs(float(lfac) - 1.0) > 1e-12 or post):
          val = _num(float(raw) * float(lfac), 4)
          shown = f" displayed={json.dumps(post.replace('<>', val) if '<>' in post else val + post, ensure_ascii=False)}"
          shown += f" (DIMLFAC={_num(lfac, 6)}" + (f", DIMPOST={json.dumps(post)}" if post else "") + ")"
      except Exception:  # pylint: disable=broad-exception-caught
        shown = ""
      where = " ".join(f"{k}={_pt(p)}" for k, p in zip(("p1", "p2", "dimline"), pts) if p is not None)
      return f"DIMENSION {kind}", f"measurement={meas}{shown}{text} | {where}"
    if t == "LEADER":
      pts = [tuple(v) for v in e.vertices]
      seen(*pts)
      return t, " -> ".join(_pt(p) for p in pts[:8])
    if t in ("SOLID", "TRACE", "3DFACE"):
      pts = [d.get(k) for k in ("vtx0", "vtx1", "vtx2", "vtx3") if d.get(k) is not None]
      seen(*pts)
      return t, "; ".join(_pt(p) for p in pts)
    if t == "HATCH":
      return t, f"pattern={d.get('pattern_name', '')} solid={bool(d.get('solid_fill', 0))} paths={len(e.paths)}"
    if t == "VIEWPORT":
      return t, f"center={_pt(d.center)} w={_num(d.width, 2)} h={_num(d.height, 2)} view_height={_num(d.get('view_height', 0), 2)}"
    if t == "IMAGE":
      return t, f"at {_pt(d.insert)}"
  except Exception:  # pylint: disable=broad-exception-caught
    return t, "(unreadable geometry)"
  return t, ""


def _read_dxf(req: _Req) -> _Out:
  doc, recover_note = _dxf_load(req.local)
  hdr = doc.header
  ver = doc.dxfversion
  ins = hdr.get("$INSUNITS", None)
  meas = hdr.get("$MEASUREMENT", None)
  units = (f"units: {_INSUNITS.get(ins, 'unknown')} ($INSUNITS={ins})" if ins is not None else "units: $INSUNITS not set")
  if meas is not None:
    units += f", $MEASUREMENT={meas} ({'metric' if meas == 1 else 'imperial'})"
  lunits = hdr.get("$LUNITS", None)
  if lunits is not None:
    units += f", $LUNITS={lunits}"
  dimscale = hdr.get("$DIMSCALE", None)
  ltscale = hdr.get("$LTSCALE", None)

  layer_counts: dict = {}
  layer_lines: dict = {}  # geometry rows per layer
  layer_index: dict = {}  # text / dimension / insert rows per layer
  texts, dims, inserts = [], [], []
  insert_counts: collections.Counter = collections.Counter()
  layout_counts: dict = {}
  boxes: dict = {}
  total_lines = 0
  truncated = False

  def take(e, where: str, box: _Box | None):
    nonlocal total_lines, truncated
    t = e.dxftype()
    layer = e.dxf.get("layer", "0")
    layer_counts.setdefault(layer, collections.Counter())[t] += 1
    label, detail = _dxf_entity(e, box)
    line = f"{where} | {label} | {detail}".rstrip(" |")
    indexed = f"{where} | {layer} | {label} | {detail}".rstrip(" |")
    if t in _DXF_TEXT_TYPES:
      texts.append(indexed)
    elif t == "DIMENSION":
      dims.append(indexed)
    elif t == "INSERT":
      insert_counts[e.dxf.name] += 1
      inserts.append(indexed)
    if t in _DXF_TEXT_TYPES or t in ("DIMENSION", "INSERT"):
      layer_index.setdefault(layer, []).append(line)
      return
    bucket = layer_lines.setdefault(layer, [])
    if len(bucket) < DXF_LAYER_LINE_CAP and total_lines < DXF_TOTAL_LINE_CAP:
      bucket.append(line)
      total_lines += 1
    else:
      truncated = True

  layouts = []
  try:
    layouts = [doc.modelspace()] + [lay for lay in doc.layouts if lay.name != "Model"]
  except Exception:  # pylint: disable=broad-exception-caught
    layouts = [doc.modelspace()]
  for lay in layouts:
    name = getattr(lay, "name", "Model") or "Model"
    box = boxes.setdefault(name, _Box())
    n = 0
    for e in lay:
      n += 1
      take(e, name, box)
      if n % 5000 == 0 and req.expired():
        truncated = True
        break
    layout_counts[name] = n

  # block definitions that are actually inserted: their texts are drawing content too
  block_lines = []
  for blk in doc.blocks:
    bname = blk.name
    if bname.startswith("*") and not bname.upper().startswith("*U"):
      continue
    if bname not in insert_counts:
      continue
    ents = list(blk)
    attdefs = [e.dxf.get("tag", "") for e in ents if e.dxftype() == "ATTDEF"]
    kinds = collections.Counter(e.dxftype() for e in ents)
    block_lines.append(
        f"{bname}: {insert_counts[bname]} inserts; {len(ents)} entities ("
        + ", ".join(f"{k} {v}" for k, v in kinds.most_common(6)) + ")"
        + (f"; attribute tags: {', '.join(attdefs)}" if attdefs else ""))
    for e in ents:
      if e.dxftype() in ("TEXT", "MTEXT"):
        label, detail = _dxf_entity(e, None)
        texts.append(f"block {bname} | {e.dxf.get('layer', '0')} | {label} | {detail}")
  unused = sum(1 for b in doc.blocks if not b.name.startswith("*") and b.name not in insert_counts)

  facts = [f"{ver} ({_ACAD.get(ver, '?')})", units]
  head = [_title(req, "DXF drawing", *facts)]
  if recover_note:
    head.append("note: " + recover_note)
  scales = [f"$DIMSCALE={_num(dimscale)}" if dimscale not in (None, 1, 1.0) else "",
            f"$LTSCALE={_num(ltscale)}" if ltscale not in (None, 1, 1.0) else ""]
  ext_min, ext_max = hdr.get("$EXTMIN", None), hdr.get("$EXTMAX", None)
  ext = []
  try:
    if ext_min is not None and abs(ext_min[0]) < 1e19 and ext_min[0] <= ext_max[0]:
      ext.append(f"header $EXTMIN/$EXTMAX {_pt(ext_min)} to {_pt(ext_max)}")
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  for name, box in boxes.items():
    if box.text():
      ext.append(f"{name} entities {box.text()}")
  head.append("extents: " + ("; ".join(ext) if ext else "none (no entities)") + "".join(f"; {s}" for s in scales if s))
  head.append("layouts: " + "; ".join(f"{k} ({v} entities)" for k, v in layout_counts.items()))
  layer_table = []
  try:
    for lay in doc.layers:
      layer_table.append((lay.dxf.name, lay))
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  known = {n for n, _ in layer_table}
  for name in layer_counts:
    if name not in known:
      layer_table.append((name, None))
  layer_table.sort(key=lambda x: (-sum(layer_counts.get(x[0], {}).values()), x[0]))
  head.append(f"layers ({len(layer_table)}): name: entity counts [color, linetype, state]")
  for name, lay in layer_table[:120]:
    cnt = layer_counts.get(name)
    counts = ", ".join(f"{k} {v}" for k, v in cnt.most_common(8)) if cnt else "empty"
    props = ""
    if lay is not None:
      try:
        state = [s for s, on in (("off", lay.is_off()), ("frozen", lay.is_frozen()), ("locked", lay.is_locked())) if on]
        props = f" [color {lay.dxf.get('color', 7)}, {lay.dxf.get('linetype', 'Continuous')}" + ("".join(", " + s for s in state)) + "]"
      except Exception:  # pylint: disable=broad-exception-caught
        props = ""
    head.append(f"  {name}: {counts}{props}")
  if len(layer_table) > 120:
    head.append(f"  ... {len(layer_table) - 120} more layers (all are in the extract sections)")
  if block_lines:
    head.append(f"blocks inserted ({len(block_lines)}; {unused} more defined but unused):")
    head.extend("  " + b for b in block_lines[:60])
  title_like = [i for i in inserts if i.count("=") >= 3 or re.search(r"(?i)\| INSERT [^|]*(title|tblk|border|frame|sheet)", i)]
  if title_like:
    head.append("title-block candidates (inserts with attributes):")
    head.extend("  " + _clip_line(t, 700) for t in title_like[:4])
  head.append("legend: rows are 'layout | layer | TYPE | geometry' (the layer column is dropped inside [layer: ...] "
              "sections); coordinates in drawing units; layer='NAME' lists one layer; query='...' searches texts")
  lines = [f"[texts] {len(texts)} TEXT/MTEXT/ATTDEF/MLEADER items"] + texts
  lines += [f"[dimensions] {len(dims)}"] + dims
  lines += [f"[inserts] {len(inserts)} block references (with attribute values)"] + inserts
  for name, _ in layer_table:
    if name in layer_lines:
      lines.append(f"[layer: {name}] {len(layer_lines[name])} geometry entities"
                   + (f" (+{len(layer_index[name])} texts/dimensions/inserts listed above)" if name in layer_index else ""))
      lines.extend(layer_lines[name])
  out = _Out(head="\n".join(head), lines=lines, complete=not truncated)
  if truncated:
    out.note = "very large drawing: the entity listing is capped (counts are exact)"
  if req.layer and not req.full_only and not req.query:
    want = req.layer.strip()
    names = [n for n, _ in layer_table]
    match = [n for n in names if n == want] or [n for n in names if n.lower() == want.lower()]
    if not match:
      close = [n for n in names if want.lower() in n.lower()]
      if len(close) == 1:
        match = close
    if not match:
      raise _UsageError(f"no layer {req.layer!r}; layers are: " + ", ".join(names[:80]))
    sub = layer_index.get(match[0], []) + layer_lines.get(match[0], [])
    body, foot = _window_view(req, sub, unit="entities") if sub else ("(no entities on this layer)", "-- nothing to show")
    out.view = f"[layer: {match[0]}] {sum(layer_counts.get(match[0], {}).values())} entities: " + \
        ", ".join(f"{k} {v}" for k, v in layer_counts.get(match[0], collections.Counter()).most_common()) + "\n" + body
    out.foot = foot.replace("; or search with query='...'", f" (keep layer={match[0]!r})")
    out.extra["short_head"] = True
  return out


def _read_dwg(req: _Req) -> _Out:
  with open(req.local, "rb") as f:
    head = f.read(64)
  ver = head[:6].decode("ascii", "replace")
  title = _title(req, "DWG drawing", f"{ver} ({_ACAD.get(ver, 'unknown release')})")
  body = ("DWG is AutoCAD's binary format and cannot be parsed here (no converter is installed). "
          "Look for a DXF or PDF of the same drawing next to it (same stem or sheet number), "
          "or for an export in the same folder.")
  return _Out(head=title, lines=[body])


# ---------------------------------------------------------------------------
# IFC
# ---------------------------------------------------------------------------

IFC_PSET_PRODUCTS = 4000  # full extract carries property sets up to this many products
IFC_PRODUCT_LINES = 60000
IFC_GEOM_SEC = 15.0


def _ifc_val(v: Any) -> str:
  if isinstance(v, float):
    return _num(v, 4)
  if isinstance(v, (list, tuple)):
    return "(" + ", ".join(_ifc_val(x) for x in v[:8]) + (", ..." if len(v) > 8 else "") + ")"
  if hasattr(v, "is_a"):
    return f"#{v.id()} {v.is_a()}"
  return _one_line(v, 160)


def _ifc_psets(e, limit: int = 0) -> str:
  import ifcopenshell.util.element as ue  # pylint: disable=import-outside-toplevel
  try:
    psets = ue.get_psets(e)
  except Exception:  # pylint: disable=broad-exception-caught
    return ""
  parts = []
  for name, props in psets.items():
    kv = "; ".join(f"{k}={_ifc_val(v)}" for k, v in props.items() if k != "id" and v is not None)
    if kv:
      parts.append(f"{name}{{{kv}}}")
  text = " ".join(parts)
  if limit and len(text) > limit:
    text = text[:limit] + f"...(+{len(text) - limit} chars; query the GlobalId for all of it)"
  return text


def _ifc_origin(e) -> str:
  import ifcopenshell.util.placement as up  # pylint: disable=import-outside-toplevel
  try:
    pl = getattr(e, "ObjectPlacement", None)
    if pl is None:
      return ""
    m = up.get_local_placement(pl)
    return "(" + ", ".join(_num(float(m[i][3]), 3) for i in range(3)) + ")"
  except Exception:  # pylint: disable=broad-exception-caught
    return ""


def _ifc_container(e) -> str:
  import ifcopenshell.util.element as ue  # pylint: disable=import-outside-toplevel
  try:
    c = ue.get_container(e)
  except Exception:  # pylint: disable=broad-exception-caught
    c = None
  if c is None:
    return ""
  name = c.Name or c.is_a()
  return name if c.is_a("IfcBuildingStorey") else f"{name} ({c.is_a()})"


def _ifc_type_name(e) -> str:
  import ifcopenshell.util.element as ue  # pylint: disable=import-outside-toplevel
  try:
    t = ue.get_type(e)
    if t is not None and t != e:
      return t.Name or t.is_a()
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  return getattr(e, "ObjectType", None) or ""


def _ifc_bbox(f, elements: list, scale: float, budget: float) -> dict:
  """World bounding boxes in model length units for the elements, within a time budget."""
  out: dict = {}
  try:
    import ifcopenshell.geom as geom  # pylint: disable=import-outside-toplevel
    import numpy as np  # pylint: disable=import-outside-toplevel
    settings = geom.settings()
    try:
      settings.set("use-world-coords", True)
    except Exception:  # pylint: disable=broad-exception-caught
      settings.set(settings.USE_WORLD_COORDS, True)
  except Exception:  # pylint: disable=broad-exception-caught
    return out
  t_stop = time.monotonic() + budget
  for e in elements:
    if time.monotonic() >= t_stop:
      break
    if getattr(e, "Representation", None) is None:
      continue
    try:
      shape = geom.create_shape(settings, e)
      v = np.asarray(shape.geometry.verts, dtype=float).reshape(-1, 3)
      if not len(v):
        continue
      lo, hi = v.min(axis=0) / scale, v.max(axis=0) / scale
      out[e.id()] = ("(" + ", ".join(_num(x, 3) for x in lo) + ")..(" + ", ".join(_num(x, 3) for x in hi) + ")")
    except Exception:  # pylint: disable=broad-exception-caught
      continue
  return out


def _ifc_scan(req: _Req, reason: str) -> _Out:
  """No-library fallback: class histogram and spatial lines straight from the STEP text."""
  counts: collections.Counter = collections.Counter()
  schema, spatial = "", []
  pat = re.compile(rb"^\s*#\d+\s*=\s*(IFC[A-Z0-9_]+)\s*\(", re.I)
  with open(req.local, "rb") as f:
    for n, raw in enumerate(f):
      if n < 60 and b"FILE_SCHEMA" in raw.upper():
        schema = _one_line(raw.decode("latin-1"), 120)
      m = pat.match(raw)
      if m:
        cls = m.group(1).decode("ascii").upper()
        counts[cls] += 1
        if cls in ("IFCPROJECT", "IFCSITE", "IFCBUILDING", "IFCBUILDINGSTOREY") and len(spatial) < 200:
          spatial.append(_one_line(raw.decode("utf-8", "replace"), 400))
      if n % 200000 == 0 and req.expired():
        break
  if not counts:
    raise _ReadError(f"{reason}; and no IFC entity lines were found")
  head = [_title(req, "IFC model (text scan only)", schema or "schema unknown", f"{sum(counts.values())} entities"),
          f"note: parsed without ifcopenshell ({reason}): class counts and raw spatial lines only"]
  lines = ["[spatial entities, raw STEP lines]"] + spatial + ["[entity counts]"]
  lines += [f"{k} {v}" for k, v in counts.most_common()]
  return _Out(head="\n".join(head), lines=lines, note=f"ifcopenshell unavailable for this file: {reason}")


def _read_ifc(req: _Req) -> _Out:
  if req.reason:
    return _ifc_scan(req, req.reason)
  import ifcopenshell  # pylint: disable=import-outside-toplevel
  import ifcopenshell.util.unit as uu  # pylint: disable=import-outside-toplevel
  try:
    f = ifcopenshell.open(req.local)
  except Exception as exc:  # pylint: disable=broad-exception-caught
    return _ifc_scan(req, f"ifcopenshell cannot open it ({type(exc).__name__}: {_one_line(exc, 120)})")
  schema = getattr(f, "schema_identifier", None) or f.schema
  try:
    scale = float(uu.calculate_unit_scale(f)) or 1.0
  except Exception:  # pylint: disable=broad-exception-caught
    scale = 1.0
  units = []
  projects = f.by_type("IfcProject")
  try:
    for u in projects[0].UnitsInContext.Units:
      if u.is_a("IfcSIUnit"):
        units.append(f"{u.UnitType.replace('UNIT', '')}={(u.Prefix or '')}{u.Name}")
      elif u.is_a("IfcConversionBasedUnit"):
        units.append(f"{u.UnitType.replace('UNIT', '')}={u.Name}")
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  products = f.by_type("IfcProduct")
  counts = collections.Counter(e.is_a() for e in products)
  head = [_title(req, "IFC model", schema, f"{len(products)} products")]
  try:
    hn = f.header.file_name
    desc = "; ".join(str(x) for x in (f.header.file_description.description or ()))
    head.append(f"header: name={hn.name!r}; originating_system={hn.originating_system!r}; time={hn.time_stamp}; "
                f"description={_one_line(desc, 160)!r}")
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  head.append("units: " + (", ".join(units[:14]) if units else "not declared")
              + f"; 1 model length unit = {_num(scale, 6)} m; placements and boxes below are in model length units")

  tree = []

  def walk(obj, depth: int):
    if len(tree) > 400:
      return
    extra = ""
    if obj.is_a("IfcBuildingStorey") and obj.Elevation is not None:
      extra = f" elevation={_num(obj.Elevation, 3)}"
    elif obj.is_a("IfcSite"):
      bits = []
      if obj.RefElevation is not None:
        bits.append(f"ref_elevation={_num(obj.RefElevation, 3)}")
      if obj.RefLatitude:
        bits.append(f"lat={tuple(obj.RefLatitude)} lon={tuple(obj.RefLongitude or ())}")
      extra = " " + " ".join(bits) if bits else ""
    elif obj.is_a("IfcBuilding") and getattr(obj, "ElevationOfRefHeight", None) is not None:
      extra = f" ref_height={_num(obj.ElevationOfRefHeight, 3)}"
    contained = sum(len(rel.RelatedElements) for rel in getattr(obj, "ContainsElements", []) or [])
    origin = _ifc_origin(obj)
    tree.append("  " * depth + f"{obj.is_a()} {obj.Name or ''!r} #{obj.id()} {getattr(obj, 'GlobalId', '')}{extra}"
                + (f" origin={origin}" if origin and origin != "(0, 0, 0)" else "")
                + (f" contains {contained} elements" if contained else ""))
    kids = [o for rel in getattr(obj, "IsDecomposedBy", []) or [] for o in rel.RelatedObjects]
    spaces = [k for k in kids if k.is_a("IfcSpace")]
    kids = [k for k in kids if not k.is_a("IfcSpace")]
    kids.sort(key=lambda k: (getattr(k, "Elevation", None) is None, getattr(k, "Elevation", 0) or 0))
    if spaces:
      names = ", ".join(str(s.Name or s.LongName or s.id()) for s in spaces[:30])
      tree.append("  " * (depth + 1) + f"{len(spaces)} IfcSpace: {names}" + (" ..." if len(spaces) > 30 else ""))
    for k in kids:
      if k.is_a("IfcSpatialStructureElement") or k.is_a("IfcSpatialElement") if hasattr(k, "is_a") else False:
        walk(k, depth + 1)

  for proj in projects:
    try:
      walk(proj, 0)
    except Exception:  # pylint: disable=broad-exception-caught
      tree.append("(spatial tree could not be walked)")
  head.append("spatial tree:")
  head.extend("  " + t for t in tree[:80])
  if len(tree) > 80:
    head.append(f"  ... {len(tree) - 80} more spatial lines in the extract")
  head.append("products by class: " + "; ".join(f"{k} {v}" for k, v in counts.most_common(60))
              + (" ..." if len(counts) > 60 else ""))
  try:
    other = collections.Counter()
    for t in f.types():
      if t not in counts and not t.startswith(("IfcCartesianPoint", "IfcDirection", "IfcAxis2", "IfcPolyLoop", "IfcFace")):
        other[t] = len(f.by_type(t, include_subtypes=False))
    keep = [(k, v) for k, v in other.most_common() if re.match(r"Ifc(Rel|.*Type$|PropertySet|ElementQuantity|Material|System|Zone|Group|Distribution)", k)]
    if keep:
      head.append("other classes: " + "; ".join(f"{k} {v}" for k, v in keep[:40]))
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  head.append("legend: query='IfcClassName' lists that class (GlobalId, name, container, origin, bounding box, "
              "property sets); query='<GlobalId>' or '#id' shows one element in full; other queries search the extract")

  q = (req.query or "").strip()
  view = foot = None
  if q and not req.full_only and not req.regex:
    single = None
    if re.fullmatch(r"#?\d+", q):
      try:
        single = f.by_id(int(q.lstrip("#")))
      except Exception:  # pylint: disable=broad-exception-caught
        single = None
    elif len(q) == 22 and " " not in q:
      try:
        single = f.by_guid(q)
      except Exception:  # pylint: disable=broad-exception-caught
        single = None
    if single is not None:
      rows = [f"#{single.id()} {single.is_a()}"]
      try:
        for k, v in single.get_info(recursive=False).items():
          if k not in ("id", "type") and v is not None:
            rows.append(f"  {k}: {_ifc_val(v)}")
      except Exception:  # pylint: disable=broad-exception-caught
        pass
      if single.is_a("IfcProduct"):
        rows.append(f"  container: {_ifc_container(single)}")
        rows.append(f"  type: {_ifc_type_name(single)}")
        rows.append(f"  origin: {_ifc_origin(single)}")
        if req.geom:
          bb = _ifc_bbox(f, [single], scale, min(IFC_GEOM_SEC, max(1.0, req.left() - 5)))
          rows.append(f"  bounding box: {bb.get(single.id(), 'not available')}")
        try:
          import ifcopenshell.util.element as ue  # pylint: disable=import-outside-toplevel
          mat = ue.get_material(single)
          if mat is not None:
            rows.append(f"  material: {getattr(mat, 'Name', None) or mat.is_a()}")
        except Exception:  # pylint: disable=broad-exception-caught
          pass
      if single.is_a("IfcObject") or single.is_a("IfcTypeObject"):
        for part in _ifc_psets(single).split("} "):
          if part:
            rows.append("  " + part + ("" if part.endswith("}") else "}"))
      view, foot = "\n".join(_clip_line(r) for r in rows), f"-- element {q} shown in full"
    elif re.fullmatch(r"(?i)ifc[a-z0-9_]+", q):
      elems = None
      try:
        elems = list(f.by_type(q))
      except Exception:  # pylint: disable=broad-exception-caught
        wanted = [k for k in counts if k.lower() == q.lower()]
        elems = [e for e in products if e.is_a() == wanted[0]] if wanted else None
      if elems is not None:
        total = len(elems)
        first = max(1, int(req.start or 1))
        budget = max(MIN_VIEW_CHARS, req.max_chars)
        page = elems[first - 1:first - 1 + 80]
        is_product = bool(page) and page[0].is_a("IfcProduct")
        boxes = _ifc_bbox(f, page, scale, min(IFC_GEOM_SEC, max(1.0, req.left() - 8))) if (req.geom and is_product) else {}
        rows, used, shown = [], 0, first - 1
        sub = collections.Counter(e.is_a() for e in elems)
        intro = f"{q}: {total} instances" + (" (" + ", ".join(f"{k} {v}" for k, v in sub.most_common(8)) + ")" if len(sub) > 1 else "")
        if is_product:
          intro += "\ncolumns: #id | class | GlobalId | Name | container | type | origin | bbox min..max | property sets"
        for e in page:
          if is_product:
            cols = [f"#{e.id()}", e.is_a(), e.GlobalId, _one_line(e.Name or "", 80), _ifc_container(e), _one_line(_ifc_type_name(e), 60),
                    _ifc_origin(e), boxes.get(e.id(), "-"), _ifc_psets(e, 700)]
            row = " | ".join(str(c) for c in cols)
          else:
            info = {}
            try:
              info = e.get_info(recursive=False)
            except Exception:  # pylint: disable=broad-exception-caught
              pass
            row = f"#{e.id()} {e.is_a()} | " + "; ".join(f"{k}={_ifc_val(v)}" for k, v in info.items() if k not in ("id", "type") and v is not None)
            if e.is_a("IfcTypeObject"):
              row += " | " + _ifc_psets(e, 700)
          row = _clip_line(row)
          if used + len(row) + 1 > budget and rows:
            break
          rows.append(row)
          used += len(row) + 1
          shown += 1
          if req.left() < 4:
            break
        view = intro + "\n" + "\n".join(rows)
        if total == 0:
          foot = f"-- no {q} instances in the model"
        elif shown < total:
          foot = f"-- {q} {first}-{shown} of {total} shown; next: query={q!r}, start={shown + 1}"
        else:
          foot = f"-- {q} {first}-{shown} of {total} shown (end)"
        if is_product and req.geom and not boxes and page:
          foot += "; bounding boxes not available (no geometry kernel result)"
  # ---- the full extract ----
  lines = None
  if req.full_only or view is None or not _load_meta(req).get("complete"):
    lines = (["[spatial tree, complete]"] + tree) if len(tree) > 80 else []
    with_psets = len(products) <= IFC_PSET_PRODUCTS
    lines.append("[products] #id | class | GlobalId | Name | container | type | origin | property sets" if with_psets else
                 f"[products] #id | class | GlobalId | Name | container | type | origin   ({len(products)} products: property "
                 "sets are left out here; query='IfcClassName' lists a class with them)")
    complete = True
    for n, e in enumerate(products):
      if n >= IFC_PRODUCT_LINES or (n % 500 == 499 and req.left() < 3):
        complete = False
        break
      if e.is_a("IfcSpatialStructureElement") and not e.is_a("IfcSpace"):
        continue
      cols = [f"#{e.id()}", e.is_a(), e.GlobalId, _one_line(e.Name or "", 100), _ifc_container(e),
              _one_line(_ifc_type_name(e), 60), _ifc_origin(e)]
      if with_psets:
        cols.append(_ifc_psets(e, 1500))
      lines.append(" | ".join(str(c) for c in cols))
    try:
      types = f.by_type("IfcTypeObject")
      if types:
        lines.append(f"[types] {len(types)}")
        for t in types[:3000]:
          lines.append(f"#{t.id()} | {t.is_a()} | {t.GlobalId} | {_one_line(t.Name or '', 100)} | {_ifc_psets(t, 800)}")
    except Exception:  # pylint: disable=broad-exception-caught
      pass
    out = _Out(head="\n".join(head), lines=lines, complete=complete)
    notes = []
    if not complete:
      notes.append("large model: the product listing in the extract is partial (class queries are complete)")
    if not with_psets:
      notes.append(f"the {len(products)} products' property sets are NOT in the text extract (over "
                   f"{IFC_PSET_PRODUCTS} products), so a text query or find_in_docs does not find property values; "
                   "query='IfcClassName' lists a class with its property sets, or use python_run (ifcopenshell)")
    out.note = "; ".join(notes)
  else:
    out = _Out(head="\n".join(head))
  if view is not None:
    out.view, out.foot = view, foot
    out.extra["short_head"] = True
  return out


# ---------------------------------------------------------------------------
# text, CSV, XML / HTML, JSON / YAML / TOML
# ---------------------------------------------------------------------------

TEXT_READ_CAP = 12 << 20  # bytes of a text-like file that are decoded


DATA_PARSE_CAP = 64 << 20  # JSON / YAML / TOML files up to this are parsed whole


def _read_text_file(req: _Req, cap: int | None = None) -> tuple:
  """(text, encoding, cut) of a text-like file, at most `cap` (default TEXT_READ_CAP) bytes."""
  cap = TEXT_READ_CAP if cap is None else cap
  with open(req.local, "rb") as f:
    data = f.read(cap + 1)
  cut = len(data) > cap
  if cut:
    data = data[:cap]
    nl = data.rfind(b"\n")
    if nl > 0:
      data = data[:nl]
  text, enc = _decode(data)
  return text.replace("\r\n", "\n").replace("\r", "\n"), enc, cut


def _cut_note(req: _Req, cut: bool) -> str:
  if not cut:
    return ""
  return (f"the file is {_size(req.size)}: only its first {_size(TEXT_READ_CAP)} are read here; "
          f"process the whole file with python_run (local copy: {req.local})")


def _read_text(req: _Req) -> _Out:
  text, enc, cut = _read_text_file(req)
  sample = text[:20000]
  ctrl = sum(1 for ch in sample if ord(ch) < 32 and ch not in "\t\n\f\x1b")
  if sample and ctrl > 0.05 * len(sample):
    raise _ReadError("the content is not text")
  lines = text.split("\n")
  if lines and lines[-1] == "":
    lines.pop()
  longest = max((len(l) for l in lines), default=0)
  facts = [f"{len(lines)} lines"]
  if longest > LINE_CLIP:
    facts.append(f"longest line {longest} chars")
  return _Out(head=_title(req, f"text ({enc})", *facts), lines=lines, numbered=True, raw=True,
              note=_cut_note(req, cut), complete=not cut)


def _sniff_delimiter(sample: str, ext: str) -> str:
  rows = [l for l in sample.split("\n")[:60] if l.strip()]
  best, best_score = ("\t" if ext in (".tsv", ".tab") else ","), -1.0
  for d in (",", "\t", ";", "|"):
    counts = [l.count(d) for l in rows]
    if not counts or max(counts) == 0:
      continue
    common = collections.Counter(counts).most_common(1)[0]
    score = common[0] * (common[1] / len(counts))
    if d == "," and _decimal_comma(sample) and any(l.count(";") for l in rows):
      score *= 0.1  # '1,5;2,25' is semicolon-delimited with decimal commas
    if common[0] > 0 and score > best_score:
      best, best_score = d, score
  return best


def _decimal_comma(sample: str) -> bool:
  """True when the commas of the sample are mostly between digits (European decimals: '12,5')."""
  commas = sample.count(",")
  if not commas:
    return False
  return len(re.findall(r"(?<![\d,])\d+,\d+(?![\d,])", sample)) >= 0.8 * commas


def _read_csv(req: _Req) -> _Out:
  text, enc, cut = _read_text_file(req)
  lines = text.split("\n")
  if lines and lines[-1] == "":
    lines.pop()
  delim = _sniff_delimiter(text[:200000], _ext(req.name))
  dname = {",": "comma", "\t": "tab", ";": "semicolon", "|": "pipe"}[delim]
  # header line: the first line whose field count equals the usual field count
  counts = []
  try:
    for row in csv.reader(io.StringIO("\n".join(lines[:400])), delimiter=delim):
      counts.append(len(row))
  except csv.Error:
    counts = [l.count(delim) + 1 for l in lines[:400]]
  usual = collections.Counter(c for c in counts if c > 1).most_common(1)
  usual_n = usual[0][0] if usual else 1
  skip = next((i for i, c in enumerate(counts[:40]) if c == usual_n), 0)
  head = []
  facts = [f"{len(lines)} lines"]
  desc: list = []
  try:
    import pandas as pd  # pylint: disable=import-outside-toplevel
    first = next(csv.reader(io.StringIO(lines[skip] if lines else ""), delimiter=delim), [])

    def numeric(s: str) -> bool:
      try:
        float(s)
        return True
      except ValueError:
        return s.strip() == ""

    has_header = not (first and all(numeric(x) for x in first))
    decimal = "," if delim in (";", "\t", "|") and _decimal_comma(text[:200000]) else "."
    df = pd.read_csv(io.StringIO(text), sep=delim, skiprows=skip, header=0 if has_header else None,
                     low_memory=False, on_bad_lines="skip", skip_blank_lines=True, decimal=decimal)
    facts = [f"{df.shape[0]} data rows x {df.shape[1]} columns",
             f"header on line {skip + 1}" if has_header else "no header row"]
    if decimal == ",":
      facts.append("decimal comma (12,5 = 12.5)")
    for i, col in enumerate(df.columns[:80], 1):
      s = df[col]
      nn = int(s.notna().sum())
      if pd.api.types.is_numeric_dtype(s) and nn:
        d = f"{s.dtype}, min {_num(s.min())}, max {_num(s.max())}, mean {_num(s.mean())}"
      else:
        vals = s.dropna().astype(str)
        top = vals.value_counts().head(3)
        d = f"text, {vals.nunique()} distinct" + (
            ", e.g. " + ", ".join(repr(_one_line(v, 40)) for v in top.index) if len(top) else "")
      name = _one_line(col, 60) if has_header else f"col{i}"
      desc.append(f"  {_col_letter(i)} {name}: {d}" + (f", {len(s) - nn} empty" if nn < len(s) else ""))
    if df.shape[1] > 80:
      desc.append(f"  ... {df.shape[1] - 80} more columns")
  except Exception as exc:  # pylint: disable=broad-exception-caught
    desc = [f"  (column statistics unavailable: {type(exc).__name__})"]
  head.append(_title(req, f"CSV ({dname}-delimited, {enc})", *facts))
  if skip:
    head.append(f"preamble: lines 1-{skip} precede the header: " + " / ".join(_one_line(l, 120) for l in lines[:min(skip, 6)]))
  head.append("columns:")
  head.extend(desc)
  head.append("rows below are the file's own lines, numbered; long lines are clipped (a larger max_chars shows more of a line)")
  return _Out(head="\n".join(head), lines=lines, numbered=True, raw=True, note=_cut_note(req, cut), complete=not cut)


def _xml_tag(el) -> str:
  tag = el.tag
  if not isinstance(tag, str):
    return ""
  return tag.rsplit("}", 1)[-1]


def _xml_attrs(el, limit: int = 200) -> str:
  parts = [f'{k.rsplit("}", 1)[-1]}="{_one_line(v, 80)}"' for k, v in el.attrib.items()]
  text = " ".join(parts)
  return text if len(text) <= limit else text[:limit] + "..."


def _xml_outline(root, max_lines: int = 60) -> list:
  out = []

  def walk(el, depth: int):
    kids = [c for c in el if isinstance(c.tag, str)]
    groups: dict = {}
    for c in kids:
      groups.setdefault(_xml_tag(c), []).append(c)
    for tag, group in groups.items():
      if len(out) >= max_lines:
        return
      attrs = sorted({k.rsplit("}", 1)[-1] for c in group[:50] for k in c.attrib})
      out.append("  " * depth + f"{tag}" + (f" x{len(group)}" if len(group) > 1 else "")
                 + (f" @{','.join(attrs[:8])}" if attrs else ""))
      if depth < 5:
        walk(max(group[:20], key=len), depth + 1)

  out.append(_xml_tag(root) + (f" @{','.join(k.rsplit('}', 1)[-1] for k in list(root.attrib)[:8])}" if root.attrib else ""))
  walk(root, 1)
  return out


def _xml_entities(root) -> dict:
  """Internal (non-SYSTEM) entities declared in the document's own DTD -> {name: replacement text}."""
  try:
    dtd = root.getroottree().docinfo.internalDTD
    if dtd is None:
      return {}
    return {e.name: e.content for e in dtd.iterentities()
            if e.content is not None and not e.system_url and len(e.content) <= 2000}
  except Exception:  # pylint: disable=broad-exception-caught
    return {}


def _xml_escape_undeclared(data: bytes) -> bytes:
  """`&name;` references with no declaration become literal text (libxml2's recovery drops '&amp;' after one)."""
  declared = set(re.findall(rb"<!ENTITY\s+(?:%\s+)?([A-Za-z_][\w.:-]*)", data[:1 << 20]))
  declared |= {b"amp", b"lt", b"gt", b"quot", b"apos"}
  return re.sub(rb"&([A-Za-z_][\w.:-]*);",
                lambda m: m.group(0) if m.group(1) in declared else b"&amp;" + m.group(1) + b";", data)


def _xml_text(el, depth: int = 0, ents: dict | None = None) -> str:
  """An element's text in order: entity references kept, child elements set off by spaces."""
  parts = [el.text or ""]
  for c in el:
    if isinstance(c.tag, str):
      parts.append(" " + (_xml_text(c, depth + 1, ents) if depth < 200 else "".join(c.itertext())) + " ")
    elif "Entity" in type(c).__name__:
      name = (c.text or "").strip("&;")
      parts.append((ents or {}).get(name, c.text or ""))
    parts.append(c.tail or "")
  return "".join(parts)


def _xml_tidy(text: str) -> str:
  text = re.sub(r"[ \t]+", " ", text)
  return re.sub(r" ([.,;:!?)\]])", r"\1", re.sub(r"([(\[]) ", r"\1", text)).strip()


def _xml_lines(root, req: _Req) -> list:
  ents = _xml_entities(root)
  lines = []
  stack = [(root, 0)]
  n = 0
  while stack:
    el, depth = stack.pop()
    tag = _xml_tag(el)
    if not tag:
      continue
    n += 1
    if n % 20000 == 0 and req.expired():
      lines.append("[cut: time limit reached while rendering the XML]")
      break
    pad = " " * min(depth, 8)
    attrs = _xml_attrs(el)
    kids = [c for c in el if isinstance(c.tag, str)]
    own = (el.text or "").strip()
    loose = any((c.tail or "").strip() or not isinstance(c.tag, str) for c in el)
    if not kids:
      own = _xml_tidy(_xml_text(el, 0, ents)) if loose else own
      if own or attrs:
        lines.append(f"{pad}{tag}{' [' + attrs + ']' if attrs else ''}" + (f": {_one_line(own)}" if own else ""))
    elif own or loose or depth > 150:
      text = _one_line(_xml_tidy(_xml_text(el, 0, ents)))
      lines.append(f"{pad}{tag}{' [' + attrs + ']' if attrs else ''}: {text}")
    else:
      lines.append(f"{pad}<{tag}{' ' + attrs if attrs else ''}>")
      for c in reversed(kids):
        stack.append((c, depth + 1))
  return lines


def _strip_tags(text: str) -> list:
  text = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", text)
  text = re.sub(r"(?i)</?(p|div|br|tr|li|h\d|table|section|title|sec|prt|spt|txt|ttl|lst|itm|nte|hdr)\b[^>]*>", "\n", text)
  text = re.sub(r"<[^>]{0,2000}>", " ", text)
  import html as html_mod  # pylint: disable=import-outside-toplevel
  text = html_mod.unescape(text)
  return [l for l in (re.sub(r"[ \t]+", " ", x).strip() for x in text.split("\n")) if l]


def _read_xml(req: _Req) -> _Out:
  from lxml import etree  # pylint: disable=import-outside-toplevel
  raw_text, enc, cut = _read_text_file(req)
  note = _cut_note(req, cut)
  root = None
  try:
    parser = etree.XMLParser(recover=True, huge_tree=True, resolve_entities=False, no_network=True,
                             remove_comments=True, remove_pis=True)
    with open(req.local, "rb") as f:
      data = f.read(TEXT_READ_CAP)
    root = etree.fromstring(_xml_escape_undeclared(data), parser)
  except Exception:  # pylint: disable=broad-exception-caught
    root = None
  stripped = _strip_tags(raw_text)
  lines = _xml_lines(root, req) if root is not None else []
  plain_chars = sum(len(l) for l in stripped)
  got = sum(len(l) for l in lines)
  if root is None or (plain_chars > 400 and got < 0.5 * plain_chars):
    head = _title(req, f"markup text ({enc})", f"{len(stripped)} text lines",
                  "not well-formed XML: tags stripped, text kept in order")
    return _Out(head=head, lines=stripped, note=note, complete=not cut)
  n_el = sum(1 for _ in root.iter())
  head = [_title(req, f"XML ({enc})", f"root <{_xml_tag(root)}>", f"{n_el} elements")]
  head.append("structure (tag xcount @attributes):")
  head.extend("  " + o for o in _xml_outline(root))
  head.append("legend: '<tag attrs>' opens a container; 'tag [attrs]: text' is an element with its text")
  return _Out(head="\n".join(head), lines=lines, note=note, complete=not cut)


def _read_html(req: _Req) -> _Out:
  import lxml.html  # pylint: disable=import-outside-toplevel
  raw_text, enc, cut = _read_text_file(req)
  try:
    root = lxml.html.fromstring(raw_text.encode("utf-8", "replace"), parser=lxml.html.HTMLParser(encoding="utf-8"))
  except Exception as exc:  # pylint: disable=broad-exception-caught
    lines = _strip_tags(raw_text)
    return _Out(head=_title(req, "HTML (tags stripped)", f"{len(lines)} text lines"), lines=lines,
                note=f"HTML parser failed ({type(exc).__name__})")
  for bad in root.xpath("//script|//style|//noscript|//template"):
    bad.drop_tree()
  title = _one_line((root.findtext(".//title") or ""), 200)
  block = {"p", "div", "li", "tr", "section", "article", "header", "footer", "blockquote", "pre", "ul", "ol",
           "table", "thead", "tbody", "dl", "dt", "dd", "form", "fieldset", "figure", "figcaption", "main",
           "nav", "aside", "address", "body", "html", "br", "hr", "h1", "h2", "h3", "h4", "h5", "h6", "caption"}
  chunks: list = []

  def walk(el):
    tag = el.tag if isinstance(el.tag, str) else ""
    if tag in ("head",):
      return
    if tag == "tr":
      cells = [_one_line(c.text_content()) for c in el if isinstance(c.tag, str) and c.tag in ("td", "th")]
      chunks.append("\n" + _pipe_row(cells) + "\n")
      if el.tail:
        chunks.append(el.tail)
      return
    if tag in block:
      chunks.append("\n")
    if re.fullmatch(r"h[1-6]", tag):
      chunks.append(f"[H{tag[1]}] ")
    elif tag == "li":
      chunks.append("- ")
    if el.text and tag:
      chunks.append(el.text)
    for c in el:
      walk(c)
    if tag in block:
      chunks.append("\n")
    if el.tail:
      chunks.append(el.tail)

  try:
    walk(root)
    lines = [l for l in (re.sub(r"\s+", " ", x).strip() for x in "".join(chunks).split("\n")) if l]
  except RecursionError:
    lines = _strip_tags(raw_text)
  n_tables = len(root.xpath("//table"))
  return _Out(head=_title(req, f"HTML ({enc})", f"title {title!r}" if title else "", f"{len(lines)} text lines", f"{n_tables} tables"),
              lines=lines, note=_cut_note(req, cut), complete=not cut)


def _data_outline(obj: Any, path: str, out: list, depth: int = 0, max_lines: int = 400) -> None:
  if len(out) >= max_lines:
    return
  if isinstance(obj, dict):
    out.append(f"{path}: object, {len(obj)} keys" + ("" if depth else ": " + ", ".join(map(str, list(obj)[:30]))))
    if depth >= 7:
      return
    for i, (k, v) in enumerate(obj.items()):
      if i >= 80:
        out.append(f"{path}: ... {len(obj) - 80} more keys")
        break
      key = str(k)
      sub = f"{path}.{key}" if re.fullmatch(r"[A-Za-z_][\w-]*", key) else f"{path}[{json.dumps(key)}]"
      _data_outline(v, sub, out, depth + 1, max_lines)
  elif isinstance(obj, list):
    kinds = collections.Counter(type(x).__name__ for x in obj[:2000])
    out.append(f"{path}: array[{len(obj)}] of " + (", ".join(f"{k} x{v}" for k, v in kinds.most_common(3)) or "nothing"))
    if not obj or depth >= 7:
      return
    if all(not isinstance(x, (dict, list)) for x in obj[:50]):
      out.append(f"{path}[0..]: " + ", ".join(json.dumps(x, default=str)[:40] for x in obj[:8]) + (" ..." if len(obj) > 8 else ""))
    else:
      _data_outline(obj[0], f"{path}[0]", out, depth + 1, max_lines)
      if len(obj) > 1:
        out.append(f"{path}[1..{len(obj) - 1}]: same shape assumed (not expanded)")
  else:
    out.append(f"{path}: {_one_line(json.dumps(obj, default=str, ensure_ascii=False), 160)}")


def _data_path(obj: Any, path: str) -> Any:
  cur = obj
  for m in re.finditer(r"\.([A-Za-z_][\w-]*)|\[(\d+)\]|\[\"((?:[^\"\\]|\\.)*)\"\]|\['([^']*)'\]", path[1:] if path.startswith("$") else "." + path):
    name, idx, q1, q2 = m.groups()
    if idx is not None:
      cur = cur[int(idx)]
    else:
      key = name if name is not None else (json.loads(f'"{q1}"') if q1 is not None else q2)
      cur = cur[key]
  return cur


def _read_data(req: _Req) -> _Out:
  text, enc, cut = _read_text_file(req, DATA_PARSE_CAP)
  ext = _ext(req.name)
  kind = {".yaml": "YAML", ".yml": "YAML", ".toml": "TOML"}.get(ext, "JSON")
  if cut:
    del text
    out = _read_text(req)
    out.note = (f"the file is {_size(req.size)}: too large to parse as {kind} here (limit {_size(DATA_PARSE_CAP)}); "
                f"its first {_size(TEXT_READ_CAP)} are shown as plain text; parse it with python_run "
                f"(local copy: {req.local})")
    return out
  try:
    if kind == "YAML":
      import yaml  # pylint: disable=import-outside-toplevel
      docs = list(yaml.safe_load_all(text))
      obj = docs[0] if len(docs) == 1 else docs
    elif kind == "TOML":
      import tomllib  # pylint: disable=import-outside-toplevel
      obj = tomllib.loads(text)
    else:
      obj = json.loads(text)
  except Exception as exc:  # pylint: disable=broad-exception-caught
    out = _read_text(req)
    out.note = f"not valid {kind} ({type(exc).__name__}: {_one_line(exc, 120)}); shown as plain text"
    return out
  outline: list = []
  _data_outline(obj, "$", outline)
  pretty = json.dumps(obj, indent=1, ensure_ascii=False, default=str) if kind == "JSON" else text.rstrip("\n")
  content = pretty.split("\n")
  head = _title(req, f"{kind} ({enc})", f"top level {type(obj).__name__}", f"{len(content)} lines when pretty-printed")
  head += "\nlegend: [outline] lists key paths with sizes and samples; [content] is the document itself; query='$.path.to[0].key' shows one subtree"
  lines = ["[outline]"] + outline + ["[content]"] + content
  out = _Out(head=head, lines=lines, note=_cut_note(req, cut), complete=not cut)
  q = (req.query or "").strip()
  if req.full_only:
    return out
  if q.startswith("$") and not req.regex:
    try:
      sub = _data_path(obj, q)
    except Exception:  # pylint: disable=broad-exception-caught
      out.view, out.foot = "", f"-- path {q!r} not found; see the [outline] (read without query)"
      out.extra["short_head"] = True
      return out
    sub_lines = json.dumps(sub, indent=1, ensure_ascii=False, default=str).split("\n")
    out.view, out.foot = _window_view(req, sub_lines, unit="lines of " + q)
    out.extra["short_head"] = True
  elif not q and not req.start and sum(len(l) + 1 for l in content) + len(head) <= max(MIN_VIEW_CHARS, req.max_chars):
    out.view = "\n".join(content)
    out.foot = f"-- the whole document shown ({len(content)} lines)"
  return out


# ---------------------------------------------------------------------------
# email, archives, FreeCAD documents
# ---------------------------------------------------------------------------

def _html_to_text(html_text: str) -> str:
  return "\n".join(_strip_tags(html_text))


def _email_message(path: str):
  import email  # pylint: disable=import-outside-toplevel
  import email.policy  # pylint: disable=import-outside-toplevel
  with open(path, "rb") as f:
    return email.message_from_binary_file(f, policy=email.policy.default)


def _email_attachments(msg) -> list:
  out = []
  try:
    parts = list(msg.iter_attachments())
  except Exception:  # pylint: disable=broad-exception-caught
    parts = []
  for part in parts:
    try:
      payload = part.get_payload(decode=True)
      if payload is None and part.get_content_type() == "message/rfc822":
        payload = part.get_payload(0).as_bytes()
      name = part.get_filename() or f"attachment-{len(out) + 1}"
      taken = {a[0].lower() for a in out}
      if name.lower() in taken:  # same-named attachments stay separately addressable
        stem, dot, ext = name.rpartition(".")
        stem, ext = (stem, dot + ext) if stem else (name, "")
        k = 2
        while f"{stem} ({k}){ext}".lower() in taken:
          k += 1
        name = f"{stem} ({k}){ext}"
      out.append((name, part.get_content_type(), payload or b""))
    except Exception:  # pylint: disable=broad-exception-caught
      continue
  return out


def _email_lines(msg) -> tuple:
  lines = []
  for h in ("From", "To", "Cc", "Bcc", "Reply-To", "Date", "Subject", "Message-ID", "In-Reply-To", "References"):
    try:
      v = msg.get(h)
    except Exception:  # pylint: disable=broad-exception-caught
      v = None
    if v:
      lines.append(f"{h}: {_one_line(v, 600)}")
  body = ""
  try:
    part = msg.get_body(preferencelist=("plain", "html"))
    if part is not None:
      body = part.get_content()
      if part.get_content_type() == "text/html":
        body = _html_to_text(body)
  except Exception:  # pylint: disable=broad-exception-caught
    try:
      payload = msg.get_payload(decode=True)
      body = _decode(payload)[0] if payload else ""
    except Exception:  # pylint: disable=broad-exception-caught
      body = ""
  lines.append("[body]")
  lines.extend(l.rstrip() for l in str(body).replace("\r\n", "\n").split("\n"))
  while lines and not lines[-1].strip():
    lines.pop()
  atts = _email_attachments(msg)
  lines.append(f"[attachments] {len(atts)}")
  for i, (name, ctype, payload) in enumerate(atts, 1):
    lines.append(f"{i}. {name} ({ctype}, {_size(len(payload))}) -> read_any(path, member={name!r})")
  return lines, len(atts)


_EMAIL_HEADERS = frozenset(("from", "to", "subject", "date", "message-id", "received", "mime-version",
                            "content-type", "return-path", "cc", "sender"))


def _read_email(req: _Req) -> _Out:
  ext = _ext(req.name)
  with open(req.local, "rb") as f:
    head8 = f.read(8)
  if head8.startswith(b"\xd0\xcf\x11\xe0"):
    raise _ReadError("Outlook .msg is an OLE2 container that cannot be parsed here")
  if ext == ".mbox" or head8.startswith(b"From "):
    import mailbox  # pylint: disable=import-outside-toplevel
    box = mailbox.mbox(req.local, create=False)
    lines = []
    n = 0
    for n, msg in enumerate(box, 1):
      lines.append(f"[message {n}] {_one_line(msg.get('Date', ''), 40)} | {_one_line(msg.get('From', ''), 80)} | "
                   f"{_one_line(msg.get('Subject', ''), 160)}")
      if n >= 5000:
        break
    if n > 1 or ext == ".mbox":
      head = _title(req, "mbox mailbox", f"{n} messages") + "\nread one message: member='<number>'"
      return _Out(head=head, lines=lines)
  msg = _email_message(req.local)
  try:
    keys = {str(k).lower() for k in msg.keys()}
  except Exception:  # pylint: disable=broad-exception-caught
    keys = set()
  if not keys & _EMAIL_HEADERS:
    raise _ReadError("no email headers found" + (" (Outlook .msg files are OLE2 containers)" if ext == ".msg" else ""))
  lines, n_att = _email_lines(msg)
  return _Out(head=_title(req, "email (RFC 822)", f"{n_att} attachments"), lines=lines)


def _archive_members(path: str) -> tuple:
  """(format, [(name, size, is_dir)]) for zip / tar(.gz|.bz2|.xz) / single-file gz|bz2|xz."""
  import tarfile  # pylint: disable=import-outside-toplevel
  if zipfile.is_zipfile(path):
    with zipfile.ZipFile(path) as z:
      return "zip", [(i.filename, i.file_size, i.is_dir()) for i in z.infolist()]
  try:
    if tarfile.is_tarfile(path):
      with tarfile.open(path, "r:*") as t:
        return "tar", [(m.name, m.size, m.isdir()) for m in t.getmembers()[:20000]]
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  with open(path, "rb") as f:
    magic = f.read(6)
  for sig, fmt in ((b"\x1f\x8b", "gzip"), (b"BZh", "bzip2"), (b"\xfd7zXZ\x00", "xz")):
    if magic.startswith(sig):
      inner = re.sub(r"(?i)\.(gz|bz2|xz)$", "", os.path.basename(path)) or "content"
      return fmt, [(inner, -1, False)]
  if magic.startswith(b"7z\xbc\xaf") or magic.startswith(b"Rar!"):
    raise _ReadError("7z / RAR archives cannot be unpacked here")
  raise _ReadError("not a zip, tar, gzip, bzip2 or xz archive")


def _zip_flavour(path: str) -> str:
  """'docx' / 'sheet' / 'pptx' / 'fcstd' / 'odt' when a zip is really one of those, else ''."""
  try:
    with zipfile.ZipFile(path) as z:
      names = set(z.namelist()[:400])
      if "word/document.xml" in names:
        return "docx"
      if "xl/workbook.xml" in names:
        return "sheet"
      if "ppt/presentation.xml" in names:
        return "pptx"
      if "Document.xml" in names and any(n.endswith((".brp", ".BRep")) or n == "GuiDocument.xml" for n in names):
        return "fcstd"
      if "mimetype" in names:
        mt = z.read("mimetype")[:80]
        if b"opendocument.text" in mt:
          return "odt"
        if b"opendocument.spreadsheet" in mt:
          return "sheet"
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  return ""


def _read_archive(req: _Req) -> _Out:
  fmt, members = _archive_members(req.local)
  files = [m for m in members if not m[2]]
  total = sum(max(0, m[1]) for m in files)
  lines = [f"{name} | {_size(size) if size >= 0 else 'size unknown'}" for name, size, is_dir in members if not is_dir]
  head = _title(req, f"{fmt} archive", f"{len(files)} files", f"{_size(total)} unpacked")
  head += "\nread one member through the same door: read_any(path, member='<name>')"
  return _Out(head=head, lines=lines)


def _unpack_member(local: str, kind: str, member: str, dest_dir: str) -> tuple:
  """Writes one archive member / email attachment to dest_dir -> (path, inner name)."""
  import tarfile  # pylint: disable=import-outside-toplevel
  want = str(member).strip()
  os.makedirs(dest_dir, exist_ok=True)

  def pick(names: list) -> str:
    if want in names:
      return want
    low = [n for n in names if n.lower() == want.lower()]
    if low:
      return low[0]
    tail = [n for n in names if n.replace("\\", "/").rsplit("/", 1)[-1].lower() == want.lower()]
    if len(tail) == 1:
      return tail[0]
    if want.isdigit() and 1 <= int(want) <= len(names):
      return names[int(want) - 1]
    part = [n for n in names if want.lower() in n.lower()]
    if len(part) == 1:
      return part[0]
    close = difflib.get_close_matches(want, names, n=5, cutoff=0.5)
    raise _ReadError(f"no member {member!r}" + (f"; close names: {', '.join(close)}" if close else f"; {len(names)} members: " + ", ".join(names[:15])))

  def save(name: str, data: bytes) -> tuple:
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", name.replace("\\", "/").rsplit("/", 1)[-1])[-120:] or "member"
    out = os.path.join(dest_dir, safe)
    with open(out, "wb") as f:
      f.write(data)
    return out, name

  if kind == "email":
    with open(local, "rb") as f:
      is_mbox = f.read(5) == b"From " or local.lower().endswith(".mbox")
    if is_mbox and want.isdigit():
      import mailbox  # pylint: disable=import-outside-toplevel
      box = mailbox.mbox(local, create=False)
      for n, msg in enumerate(box, 1):
        if n == int(want):
          return save(f"message-{n}.eml", msg.as_bytes())
      raise _ReadError(f"the mailbox has fewer than {want} messages")
    atts = _email_attachments(_email_message(local))
    name = pick([a[0] for a in atts])
    data = next(a[2] for a in atts if a[0] == name)
    return save(name, data)
  fmt, members = _archive_members(local)
  names = [m[0] for m in members if not m[2]]
  if fmt in ("gzip", "bzip2", "xz"):
    import bz2  # pylint: disable=import-outside-toplevel
    import gzip  # pylint: disable=import-outside-toplevel
    import lzma  # pylint: disable=import-outside-toplevel
    opener = {"gzip": gzip.open, "bzip2": bz2.open, "xz": lzma.open}[fmt]
    with opener(local, "rb") as f:
      data = f.read(MEMBER_CAP + 1)
    if len(data) > MEMBER_CAP:
      raise _ReadError(f"the decompressed content is over {_size(MEMBER_CAP)}")
    return save(names[0], data)
  name = pick(names)
  size = next(m[1] for m in members if m[0] == name)
  if size > MEMBER_CAP:
    raise _ReadError(f"member {name!r} is {_size(size)}, over the {_size(MEMBER_CAP)} unpack limit")
  if fmt == "zip":
    with zipfile.ZipFile(local) as z:
      return save(name, z.read(name))
  with tarfile.open(local, "r:*") as t:
    fobj = t.extractfile(name)
    if fobj is None:
      raise _ReadError(f"member {name!r} is not a regular file")
    return save(name, fobj.read())


def _read_fcstd(req: _Req) -> _Out:
  from lxml import etree  # pylint: disable=import-outside-toplevel
  try:
    with zipfile.ZipFile(req.local) as z:
      members = [(i.filename, i.file_size) for i in z.infolist()]
      doc_xml = z.read("Document.xml")
  except KeyError as exc:
    raise _ReadError("no Document.xml inside the FreeCAD container") from exc
  except zipfile.BadZipFile as exc:
    raise _ReadError("not a zip container") from exc
  root = etree.fromstring(doc_xml, etree.XMLParser(recover=True, huge_tree=True, resolve_entities=False))
  lines = []

  def prop_value(prop) -> str:
    kids = [c for c in prop if isinstance(c.tag, str)]
    if not kids:
      return ""
    first = kids[0]
    if first.attrib:
      vals = [f"{k}={_one_line(v, 200)}" for k, v in first.attrib.items()]
      text = vals[0].split("=", 1)[1] if len(vals) == 1 else ", ".join(vals)
    else:
      inner = [" ".join(f"{k}={_one_line(v, 80)}" for k, v in c.attrib.items()) or _one_line(c.text or "", 80)
               for c in first.iter() if c is not first and isinstance(c.tag, str)]
      text = "; ".join(x for x in inner[:12] if x) + (" ..." if len(inner) > 12 else "")
    return text

  types = {}
  for obj in root.findall("./Objects/Object"):
    types[obj.get("name")] = obj.get("type")
  doc_props = root.find("./Properties")
  if doc_props is not None:
    for prop in doc_props.findall("Property"):
      val = prop_value(prop)
      if val and prop.get("name") in ("Label", "Comment", "Company", "CreatedBy", "CreationDate", "LastModifiedDate", "UnitSystem"):
        lines.append(f"document {prop.get('name')}: {val}")
  n_obj = 0
  for obj in root.findall("./ObjectData/Object"):
    n_obj += 1
    name = obj.get("name")
    lines.append(f"[object {name}] type={types.get(name, '?')}")
    for prop in obj.findall("./Properties/Property"):
      val = prop_value(prop)
      pname = prop.get("name")
      if val == "" or pname in ("Visibility", "ExpressionEngine", "Label2", "Proxy"):
        continue
      ptype = (prop.get("type") or "").replace("App::Property", "").replace("Part::Property", "")
      lines.append(f"  {pname} ({ptype}) = {_clip_line(val, 400)}")
  lines.append(f"[container members] {len(members)}")
  lines.extend(f"{n} | {_size(s)}" for n, s in members)
  head = _title(req, "FreeCAD document (FCStd)", f"program {root.get('ProgramVersion', '?')}", f"{n_obj} objects")
  head += "\nobjects: " + ", ".join(f"{n} ({t})" for n, t in list(types.items())[:60])
  head += "\nlegend: '[object Name] type' then its stored properties; shapes (.brp) are not evaluated here"
  return _Out(head=head, lines=lines)


# ---------------------------------------------------------------------------
# point clouds and meshes, images, SVG, unknown binary
# ---------------------------------------------------------------------------

CLOUD_POINT_CAP = 6_000_000
_PLY_TYPES = {"char": "i1", "int8": "i1", "uchar": "u1", "uint8": "u1", "short": "i2", "int16": "i2",
              "ushort": "u2", "uint16": "u2", "int": "i4", "int32": "i4", "uint": "u4", "uint32": "u4",
              "float": "f4", "float32": "f4", "double": "f8", "float64": "f8"}


def _cloud_stats(cols: dict, n: int) -> list:
  """Per-column statistics lines for {name: numpy array}."""
  import numpy as np  # pylint: disable=import-outside-toplevel
  lines = []
  xyz = [k for k in ("x", "y", "z") if k in cols]
  if len(xyz) >= 2:
    lo = [float(np.nanmin(cols[k])) for k in xyz]
    hi = [float(np.nanmax(cols[k])) for k in xyz]
    lines.append("bounding box: min (" + ", ".join(_num(v, 4) for v in lo) + ") max (" + ", ".join(_num(v, 4) for v in hi)
                 + ") size (" + ", ".join(_num(h - l, 4) for l, h in zip(lo, hi)) + ")")
    lines.append("centroid: (" + ", ".join(_num(float(np.nanmean(cols[k])), 4) for k in xyz) + ")")
  lines.append("per-property statistics (min | p1 | median | p99 | max | mean | std):")
  for name, arr in list(cols.items())[:24]:
    try:
      a = np.asarray(arr, dtype=float)
      if a.size == 0:
        continue
      p1, p50, p99 = np.nanpercentile(a, [1, 50, 99])
      lines.append(f"  {name}: {_num(np.nanmin(a), 4)} | {_num(p1, 4)} | {_num(p50, 4)} | {_num(p99, 4)} | "
                   f"{_num(np.nanmax(a), 4)} | {_num(np.nanmean(a), 4)} | {_num(np.nanstd(a), 4)}")
    except Exception:  # pylint: disable=broad-exception-caught
      continue
  k = min(5, n)
  if k and cols:
    names = list(cols)[:10]
    lines.append(f"first {k} points ({', '.join(names)}):")
    for i in range(k):
      lines.append("  " + ", ".join(_num(float(cols[c][i]), 5) for c in names))
  return lines


def _ply(req: _Req) -> tuple:
  import numpy as np  # pylint: disable=import-outside-toplevel
  with open(req.local, "rb") as f:
    header = b""
    while not header.rstrip().endswith(b"end_header"):
      line = f.readline()
      if not line or len(header) > 200000:
        raise _ReadError("PLY header has no end_header line")
      header += line
    offset = f.tell()
    fmt, elements = "", []
    for line in header.decode("latin-1").splitlines():
      tok = line.split()
      if not tok:
        continue
      if tok[0] == "format":
        fmt = tok[1]
      elif tok[0] == "element" and len(tok) >= 3:
        elements.append({"name": tok[1], "count": int(tok[2]), "props": []})
      elif tok[0] == "property" and elements:
        elements[-1]["props"].append((tok[-1], "list" if tok[1] == "list" else tok[1]))
    if not elements:
      raise _ReadError("PLY header declares no elements")
    facts = [f"format {fmt}"] + [f"{e['count']} {e['name']}" for e in elements]
    lines = [f"element {e['name']}: {e['count']} x ({', '.join(f'{n}:{t}' for n, t in e['props'])})" for e in elements]
    lines.append(f"header: {len(header.splitlines())} lines, {offset} bytes")
    vert = elements[0]
    n = min(vert["count"], CLOUD_POINT_CAP)
    names = [p[0] for p in vert["props"]]
    cols: dict = {}
    if any(t == "list" for _, t in vert["props"]) or n == 0:
      lines.append("(the first element has list properties or is empty: no statistics)")
    elif fmt == "ascii":
      import pandas as pd  # pylint: disable=import-outside-toplevel
      df = pd.read_csv(f, sep=r"\s+", header=None, nrows=n, engine="c", on_bad_lines="skip")
      for i, name in enumerate(names[:df.shape[1]]):
        cols[name] = df.iloc[:, i].to_numpy()
      lines.append(f"load: numpy.loadtxt({req.local!r}, skiprows={len(header.splitlines())}, max_rows={vert['count']})")
    elif fmt.startswith("binary"):
      end = "<" if "little" in fmt else ">"
      try:
        dtype = np.dtype([(name, end + _PLY_TYPES[t]) for name, t in vert["props"]])
      except KeyError as exc:
        raise _ReadError(f"unknown PLY property type {exc}") from exc
      arr = np.fromfile(f, dtype=dtype, count=n)
      for name in names:
        cols[name] = arr[name]
      lines.append(f"load: numpy.fromfile({req.local!r}, dtype={[(a, end + _PLY_TYPES[t]) for a, t in vert['props']]!r}, "
                   f"count={vert['count']}, offset={offset})")
    else:
      raise _ReadError(f"unknown PLY format {fmt!r}")
    if cols:
      got = len(next(iter(cols.values())))
      if got < vert["count"]:
        lines.append(f"(statistics over the first {got} of {vert['count']} {vert['name']} rows)")
      lines.extend(_cloud_stats(cols, got))
  return "PLY point cloud / mesh", facts, lines


def _pcd(req: _Req) -> tuple:
  import numpy as np  # pylint: disable=import-outside-toplevel
  meta: dict = {}
  with open(req.local, "rb") as f:
    n_header = 0
    while True:
      line = f.readline()
      n_header += 1
      if not line or n_header > 60:
        raise _ReadError("PCD header has no DATA line")
      text = line.decode("latin-1").strip()
      if text.startswith("#") or not text:
        continue
      key, _, val = text.partition(" ")
      meta[key.upper()] = val.split()
      if key.upper() == "DATA":
        break
    offset = f.tell()
    fields = meta.get("FIELDS", [])
    n = int((meta.get("POINTS") or [0])[0] or 0) or int((meta.get("WIDTH") or [0])[0]) * int((meta.get("HEIGHT") or [1])[0])
    mode = (meta.get("DATA") or ["?"])[0]
    facts = [f"DATA {mode}", f"{n} points", "fields " + ",".join(fields)]
    lines = [f"{k} {' '.join(v)}" for k, v in meta.items()]
    cols: dict = {}
    take = min(n, CLOUD_POINT_CAP)
    counts = [int(c) for c in meta.get("COUNT", ["1"] * len(fields))]
    if mode == "ascii" and take:
      import pandas as pd  # pylint: disable=import-outside-toplevel
      df = pd.read_csv(f, sep=r"\s+", header=None, nrows=take, engine="c", on_bad_lines="skip")
      i = 0
      for name, c in zip(fields, counts):
        if c == 1 and i < df.shape[1]:
          cols[name] = pd.to_numeric(df.iloc[:, i], errors="coerce").to_numpy()
        i += c
    elif mode == "binary" and take:
      tmap = {("F", "4"): "<f4", ("F", "8"): "<f8", ("U", "1"): "u1", ("U", "2"): "<u2", ("U", "4"): "<u4",
              ("I", "1"): "i1", ("I", "2"): "<i2", ("I", "4"): "<i4"}
      dt = []
      for name, size, typ, c in zip(fields, meta.get("SIZE", []), meta.get("TYPE", []), counts):
        base = tmap.get((typ, size))
        if base is None:
          raise _ReadError(f"unknown PCD field type {typ}{size}")
        dt.append((name, base) if c == 1 else (name, base, (c,)))
      arr = np.fromfile(f, dtype=np.dtype(dt), count=take)
      for name, c in zip(fields, counts):
        if c == 1 and name != "rgb" and name != "_":
          cols[name] = arr[name]
      lines.append(f"load: numpy.fromfile({req.local!r}, dtype={dt!r}, count={n}, offset={offset})")
    else:
      lines.append("(compressed or empty data: header only)")
    if cols:
      lines.extend(_cloud_stats(cols, len(next(iter(cols.values())))))
  return "PCD point cloud", facts, lines


def _xyz(req: _Req) -> tuple:
  import pandas as pd  # pylint: disable=import-outside-toplevel
  with open(req.local, "rb") as f:
    sample = _decode(f.read(20000))[0]
  rows = [l for l in sample.splitlines() if l.strip() and not l.lstrip().startswith(("#", "//"))]
  if not rows:
    raise _ReadError("no data rows")
  sep = "," if rows[min(2, len(rows) - 1)].count(",") >= 2 else (";" if rows[min(2, len(rows) - 1)].count(";") >= 2 else r"\s+")

  def numeric_row(l: str) -> bool:
    toks = [t for t in re.split(r"[\s,;]+", l.strip()) if t]
    try:
      [float(t) for t in toks]
      return len(toks) >= 1
    except ValueError:
      return False

  skip, header = 0, None
  all_lines = sample.splitlines()
  first_idx = next((i for i, l in enumerate(all_lines) if l.strip() and not l.lstrip().startswith(("#", "//"))), 0)
  first = all_lines[first_idx]
  if not numeric_row(first):
    header = [t for t in re.split(r"[\s,;]+", first.strip()) if t]
    skip = first_idx + 1
  elif len(re.split(r"[\s,;]+", first.strip())) == 1 and len(rows) > 1:
    skip = first_idx + 1  # a leading point count (PTS)
  else:
    skip = first_idx
  df = pd.read_csv(req.local, sep=sep, header=None, skiprows=skip, comment="#", nrows=CLOUD_POINT_CAP,
                   engine="c", on_bad_lines="skip", encoding_errors="replace")
  df = df.apply(pd.to_numeric, errors="coerce").dropna(axis=1, how="all")
  ncol = df.shape[1]
  names = None
  if header and len(header) >= ncol:
    names = [h.lower() if h.lower() in ("x", "y", "z") else h for h in header[:ncol]]
    if not {"x", "y", "z"} <= set(names):
      names = ["x", "y", "z"][:ncol] + names[3:]
  if names is None:
    names = (["x", "y", "z"] + [f"c{i}" for i in range(4, ncol + 1)])[:ncol]
  cols = {str(names[i]): df.iloc[:, i].to_numpy() for i in range(min(ncol, 12))}
  lines = [f"columns: {df.shape[1]}" + (f" (header: {', '.join(header)})" if header else " (no header; first three taken as x, y, z)"),
           f"load: pandas.read_csv({req.local!r}, sep={sep!r}, header=None, skiprows={skip}, comment='#')"]
  lines.extend(_cloud_stats(cols, len(df)))
  return "XYZ point list", [f"{len(df)} points"], lines


def _las(req: _Req) -> tuple:
  import numpy as np  # pylint: disable=import-outside-toplevel
  with open(req.local, "rb") as f:
    h = f.read(375)
    if len(h) < 227 or h[:4] != b"LASF":
      raise _ReadError("not a LAS file")
    major, minor = h[24], h[25]
    offset = struct.unpack_from("<I", h, 96)[0]
    fmt_id, rec_len = h[104], struct.unpack_from("<H", h, 105)[0]
    n = struct.unpack_from("<I", h, 107)[0]
    if (major, minor) >= (1, 4) and len(h) >= 255:
      n = struct.unpack_from("<Q", h, 247)[0] or n
    scale = struct.unpack_from("<3d", h, 131)
    off = struct.unpack_from("<3d", h, 155)
    mx, mnx, my, mny, mz, mnz = struct.unpack_from("<6d", h, 179)
    facts = [f"LAS {major}.{minor}", f"point format {fmt_id & 0x3f}", f"{n} points"]
    lines = [f"scale {scale}, offset {off}, point record {rec_len} bytes, data offset {offset}",
             f"header bounding box: min ({_num(mnx)}, {_num(mny)}, {_num(mnz)}) max ({_num(mx)}, {_num(my)}, {_num(mz)})"]
    if _ext(req.name) == ".laz" or fmt_id & 0x80:
      lines.append("(compressed LAZ: header values only)")
      return "LAS/LAZ point cloud", facts, lines
    if rec_len >= 12 and n:
      f.seek(offset)
      dt = np.dtype({"names": ["X", "Y", "Z"], "formats": ["<i4", "<i4", "<i4"], "offsets": [0, 4, 8], "itemsize": rec_len})
      arr = np.fromfile(f, dtype=dt, count=min(n, CLOUD_POINT_CAP))
      cols = {k: arr[K] * s + o for k, K, s, o in zip("xyz", "XYZ", scale, off)}
      lines.extend(_cloud_stats(cols, len(arr)))
  return "LAS point cloud", facts, lines


def _mesh(req: _Req) -> tuple:
  import numpy as np  # pylint: disable=import-outside-toplevel
  ext = _ext(req.name)
  with open(req.local, "rb") as f:
    head = f.read(1024)
    if ext == ".stl":
      f.seek(0, 2)
      size = f.tell()
      n_tri = struct.unpack_from("<I", head, 80)[0] if len(head) >= 84 else 0
      if size == 84 + 50 * n_tri and n_tri:
        f.seek(84)
        dt = np.dtype([("n", "<f4", (3,)), ("v", "<f4", (3, 3)), ("a", "<u2")])
        arr = np.fromfile(f, dtype=dt, count=min(n_tri, CLOUD_POINT_CAP // 3))
        v = arr["v"].reshape(-1, 3)
        cols = {"x": v[:, 0], "y": v[:, 1], "z": v[:, 2]}
        return "STL mesh (binary)", [f"{n_tri} triangles"], [f"header: {_one_line(head[:80].decode('latin-1').strip(chr(0)), 80)!r}"] + _cloud_stats(cols, len(v))
      f.seek(0)
      text = _decode(f.read(TEXT_READ_CAP))[0]
      pts = re.findall(r"vertex\s+(\S+)\s+(\S+)\s+(\S+)", text)
      if not pts:
        raise _ReadError("neither a binary nor an ASCII STL")
      v = np.array(pts[:CLOUD_POINT_CAP], dtype=float)
      cols = {"x": v[:, 0], "y": v[:, 1], "z": v[:, 2]}
      return "STL mesh (ASCII)", [f"{len(pts) // 3} triangles"], _cloud_stats(cols, len(v))
  text = _decode(open(req.local, "rb").read(TEXT_READ_CAP))[0]
  verts, faces, groups = [], 0, []
  for line in text.splitlines():
    if line.startswith("v "):
      tok = line.split()
      if len(tok) >= 4:
        verts.append(tok[1:4])
    elif line.startswith("f "):
      faces += 1
    elif line.startswith(("o ", "g ")):
      groups.append(line[2:].strip())
  if not verts:
    raise _ReadError("no vertices found")
  v = np.array(verts, dtype=float)
  cols = {"x": v[:, 0], "y": v[:, 1], "z": v[:, 2]}
  lines = ([f"objects/groups: {', '.join(groups[:40])}"] if groups else []) + _cloud_stats(cols, len(v))
  return "OBJ mesh", [f"{len(v)} vertices", f"{faces} faces"], lines


def _read_cloud(req: _Req) -> _Out:
  ext = _ext(req.name)
  with open(req.local, "rb") as f:
    magic = f.read(8)
  if magic.startswith(b"ply"):
    what, facts, lines = _ply(req)
  elif magic.startswith(b"LASF"):
    what, facts, lines = _las(req)
  elif ext == ".pcd" or magic.startswith((b"# .PCD", b"VERSION")):
    what, facts, lines = _pcd(req)
  elif ext in (".stl", ".obj"):
    what, facts, lines = _mesh(req)
  elif ext in (".ply", ".las", ".laz"):
    raise _ReadError(f"the file does not start with the {ext[1:].upper()} signature")
  else:
    what, facts, lines = _xyz(req)
  head = _title(req, what, *facts) + f"\nlocal copy for python_run (numpy): {req.local}"
  return _Out(head=head, lines=lines)


def _read_image(req: _Req) -> _Out:
  from PIL import Image  # pylint: disable=import-outside-toplevel
  Image.MAX_IMAGE_PIXELS = 400_000_000
  try:
    with Image.open(req.local) as im:
      w, h = im.size
      frames = getattr(im, "n_frames", 1)
      dpi = im.info.get("dpi")
      facts = [f"{im.format}", f"{w}x{h} px", f"mode {im.mode}"]
      if dpi:
        try:
          facts.append(f"{_num(float(dpi[0]), 0)} dpi ({_num(w / float(dpi[0]), 2)}x{_num(h / float(dpi[1]), 2)} in)")
        except Exception:  # pylint: disable=broad-exception-caught
          pass
      if frames and frames > 1:
        facts.append(f"{frames} frames/pages")
  except Exception as exc:  # pylint: disable=broad-exception-caught
    raise _ReadError(f"not a readable image ({type(exc).__name__}: {_one_line(exc, 120)})") from exc
  lines = ["An image has no text layer here (no OCR is installed).",
           "Look at it with view_image(path); zoom with region='x0,y0,x1,y1' in fractions of the image, "
           "e.g. region='0.6,0.75,1,1' for the bottom-right corner (title block), and tile large sheets in quadrants."]
  if max(w, h) > 2 * IMAGE_LONG_EDGE:
    lines.append(f"The image is {w}x{h} px: a full view is downscaled to {IMAGE_LONG_EDGE} px, so small text needs region zooms.")
  return _Out(head=_title(req, "image", *facts), lines=lines)


def _read_svg(req: _Req) -> _Out:
  from lxml import etree  # pylint: disable=import-outside-toplevel
  with open(req.local, "rb") as f:
    data = f.read(TEXT_READ_CAP)
  root = etree.fromstring(data, etree.XMLParser(recover=True, huge_tree=True, resolve_entities=False, no_network=True))
  if root is None:
    raise _ReadError("not parseable as SVG/XML")
  counts = collections.Counter(_xml_tag(el) for el in root.iter() if isinstance(el.tag, str))
  lines = []
  for el in root.iter():
    if _xml_tag(el) in ("text", "title", "desc"):
      text = _one_line("".join(el.itertext()))
      if text:
        pos = f" at ({el.get('x')}, {el.get('y')})" if el.get("x") else ""
        lines.append(f"[{_xml_tag(el)}{pos}] {text}")
  facts = [f"width={root.get('width')} height={root.get('height')} viewBox={root.get('viewBox')}",
           ", ".join(f"{k} {v}" for k, v in counts.most_common(8))]
  head = _title(req, "SVG drawing", *facts) + "\ntext content below; view_image(path) renders it"
  return _Out(head=head, lines=lines or ["(no text elements)"])


def _magic_name(head: bytes) -> str:
  for magic, name in _MAGIC_NAMES:
    if head.startswith(magic):
      return name
  if len(head) > 262 and head[257:262] == b"ustar":
    return "tar archive"
  return "unknown"


def _read_binary(req: _Req, reason: str = "") -> _Out:
  with open(req.local, "rb") as f:
    data = f.read(2 << 20)
    tail = b""
    if req.size > (2 << 20) + 65536:
      f.seek(-65536, 2)
      tail = f.read()
  head = data[:64]
  guess = _magic_name(head)
  lines = [f"magic bytes: {head[:16].hex(' ')}", f"type guess: {guess}"]
  label = req.was or req.kind
  if reason:
    lines.insert(0, f"could not be parsed as {label}: {reason}")
  strs = _strings(data, limit=600)
  if tail:
    strs += ["[... end of file ...]"] + _strings(tail, limit=100)
  lines.append(f"printable strings ({len(strs)} found" + ("" if len(data) >= req.size else f" in the first {_size(len(data))}") + "):")
  lines.extend(_clip_line(s, 300) for s in strs)
  what = "binary file" if not reason else f"{label} file, unparsed (strings view)"
  out = _Out(head=_title(req, what, guess), lines=lines)
  if reason:
    out.note = f"could not be parsed as {label}: {reason}"
    out.extra["fallback"] = True
  return out


# ---------------------------------------------------------------------------
# the job: dispatch, fallback, view assembly (runs in a worker thread or a child process)
# ---------------------------------------------------------------------------

_READERS = {
    "pdf": _read_pdf, "sheet": _read_sheet, "docx": _read_docx, "pptx": _read_pptx, "odt": _read_odt,
    "dxf": _read_dxf, "dwg": _read_dwg, "ifc": _read_ifc, "csv": _read_csv, "xml": _read_xml,
    "html": _read_html, "data": _read_data, "email": _read_email, "archive": _read_archive,
    "fcstd": _read_fcstd, "cloud": _read_cloud, "image": _read_image, "svg": _read_svg,
    "text": _read_text, "binary": lambda req: _read_binary(req, req.reason),
}
# Kinds whose plain view is a window over the cached extract (no re-parse needed).
_WINDOW_KINDS = frozenset(("docx", "pptx", "odt", "dwg", "dxf", "ifc", "csv", "xml", "html", "data", "email",
                           "archive", "fcstd", "cloud", "image", "svg", "text", "binary"))
_LOCAL_HINT_KINDS = frozenset(("sheet", "csv", "ifc", "dxf", "data"))


def _special_query(req: _Req) -> bool:
  q = (req.query or "").strip()
  if not q or req.regex:
    return False
  if req.kind == "ifc":
    return bool(re.fullmatch(r"(?i)ifc[a-z0-9_]+|#?\d+", q)) or (len(q) == 22 and " " not in q)
  if req.kind == "data":
    return q.startswith("$")
  return False


def _cache_serves(req: _Req, meta: dict) -> bool:
  if not meta or not meta.get("complete"):
    return False
  if req.full_only:
    return True
  if req.query:
    return not _special_query(req)
  if req.pages or req.sheet or req.cells or req.layer:
    return False
  if req.kind == "data" and not req.start:
    return False
  return req.kind in _WINDOW_KINDS


def _fallback(req: _Req, reason: str) -> _Out:
  """A reader failed: a text view when the bytes are text, else a strings view."""
  try:
    with open(req.local, "rb") as f:
      head = f.read(4096)
  except OSError as exc:
    return _Out(head=_title(req, "unreadable"), lines=[f"could not be parsed as {req.kind}: {reason}",
                                                         f"and the local copy cannot be opened: {exc}"], note=reason)
  if req.kind not in ("text", "binary") and head and _looks_text(head) and not head.startswith(b"%PDF"):
    try:
      out = _read_text(req)
      out.head += f"\nnote: could not be parsed as {req.kind}: {reason}; shown as plain text"
      out.note = f"could not be parsed as {req.kind}: {reason}"
      out.extra["fallback"] = True
      return out
    except Exception:  # pylint: disable=broad-exception-caught
      pass
  out = _read_binary(req, reason)
  out.extra["fallback"] = True
  return out


def _assemble(req: _Req, head: str, lines: list, numbered: bool, raw: bool, view: str | None, foot: str,
              note: str, complete: bool, short_head: bool = False) -> str:
  budget = max(MIN_VIEW_CHARS, req.max_chars)
  title = head.split("\n", 1)[0]
  parts = []
  if view is not None:
    shown_head = title if (short_head or req.start > 1) else head
    if len(shown_head) > 0.6 * budget:
      shown_head = shown_head[:int(0.6 * budget)] + "\n[summary cut: the full summary is at the top of the extract]"
    parts = [shown_head, view, foot]
  elif req.query:
    all_lines = lines if raw else head.split("\n") + lines
    body, foot = _query_view(req, all_lines, numbered)
    parts = [title, body, foot] if body else [title, foot]
  else:
    if raw:
      sub = dataclasses.replace(req, max_chars=max(MIN_VIEW_CHARS, budget - (len(head) if req.start <= 1 else len(title))))
      body, foot = _window_view(sub, lines, numbered)
      parts = [head if req.start <= 1 else title, body, foot]
    else:
      all_lines = head.split("\n") + lines
      body, foot = _window_view(req, all_lines, numbered, unit="lines of the extract")
      parts = ([title] if req.start > 1 else []) + [body, foot]
  if note:
    parts.append(f"note: {note}")
  if req.extract_path:
    state = "" if complete else " (partial)"
    parts.append(f"full text extract{state}: {req.extract_path} - search many files at once with find_in_docs")
  if req.kind in _LOCAL_HINT_KINDS and req.start <= 1 and not req.query:
    parts.append(f"local copy for python_run: {req.local}")
  return "\n".join(p for p in parts if p)


def _run_job(job: dict) -> dict:
  """Parses one file and returns {"text", "ok", "kind", "complete", "note", "extract"}."""
  req = _Req(**{k: v for k, v in job.items() if k in _Req.__dataclass_fields__})
  req.t_end = time.monotonic() + max(5.0, req.budget)
  switched = ""
  try:
    if req.kind == "archive":
      flavour = _zip_flavour(req.local)
      if flavour:
        switched, req.kind = f"a {flavour} document inside a zip container", flavour
    meta = _load_meta(req)
    if _cache_serves(req, meta):
      extra = meta.get("extra") or {}
      if req.rkey and req.rkey not in (meta.get("rkeys") or []):
        _add_rkey(req, meta)
      if req.full_only:
        return {"text": "", "ok": not extra.get("fallback"), "kind": req.kind, "complete": True,
                "note": meta.get("note", ""), "extract": req.extract_path, "cached": True}
      lines = _read_extract_lines(req)
      raw = bool(extra.get("raw"))
      if raw:
        head = extra.get("head", req.name)
        if lines and lines[-1] == "":
          lines.pop()
      else:
        n_head = int(extra.get("head_lines") or 1)
        head, lines = "\n".join(lines[:n_head]), lines[n_head:]
      text = _assemble(req, head, lines, bool(extra.get("numbered")), raw, None, "", meta.get("note", ""), True)
      return {"text": text, "ok": not extra.get("fallback"), "kind": req.kind, "complete": True,
              "note": meta.get("note", ""), "extract": req.extract_path, "cached": True}
    reader = _READERS.get(req.kind, _read_binary)
    try:
      out = reader(req)
    except _UsageError as exc:
      return {"text": f"error: {req.name}: {exc}", "ok": False, "kind": req.kind, "complete": bool(meta.get("complete")),
              "note": "", "extract": req.extract_path if meta else "", "cached": False}
    except _ReadError as exc:
      out = _fallback(req, str(exc))
    except MemoryError:
      out = _fallback(req, "out of memory while parsing")
    except Exception as exc:  # pylint: disable=broad-exception-caught
      out = _fallback(req, f"{type(exc).__name__}: {_one_line(exc, 200)}")
    if switched and out.head:
      out.head += f"\nnote: detected as {switched}"
    if out.lines is not None:
      extra = dict(out.extra)
      extra.update({"numbered": out.numbered, "raw": out.raw})
      if out.raw:
        extra["head"] = out.head
        full = "\n".join(out.lines) + "\n"
      else:
        extra["head_lines"] = out.head.count("\n") + 1
        full = out.head + "\n" + "\n".join(out.lines) + "\n"
      if not (extra.get("fallback") and _good_extract(req)):  # a failed retry never replaces a parsed extract
        _write_extract(req, full, out.complete, extra, out.note)
      lines = out.lines
    else:
      lines = None
    ok = not out.extra.get("fallback")
    if req.full_only:
      return {"text": "", "ok": ok, "kind": req.kind, "complete": out.complete, "note": out.note,
              "extract": req.extract_path, "cached": False}
    if lines is None and out.view is None:
      lines = _read_extract_lines(req)
      n_head = out.head.count("\n") + 1
      meta_now = _load_meta(req)
      n_head = int((meta_now.get("extra") or {}).get("head_lines") or n_head)
      lines = lines[n_head:]
    text = _assemble(req, out.head, lines or [], out.numbered, out.raw, out.view, out.foot, out.note,
                     out.complete, bool(out.extra.get("short_head")))
    return {"text": text, "ok": ok, "kind": req.kind, "complete": out.complete, "note": out.note,
            "extract": req.extract_path, "cached": False}
  except Exception as exc:  # pylint: disable=broad-exception-caught
    return {"text": f"error: could not read {req.name}: {type(exc).__name__}: {_one_line(exc, 200)}",
            "ok": False, "kind": req.kind, "complete": False, "note": "reader crashed", "extract": "", "cached": False}


# ---------------------------------------------------------------------------
# rendering (view_image); runs in a worker thread or a child process
# ---------------------------------------------------------------------------

def _parse_region(region: Any) -> tuple | None:
  """'x0,y0,x1,y1' in fractions (or percent) of the page -> a clamped tuple, or None."""
  if region in (None, "", [], ()):
    return None
  if isinstance(region, (list, tuple)):
    vals = [float(v) for v in region]
  else:
    vals = [float(v) for v in re.findall(r"-?\d+(?:\.\d+)?", str(region))]
  if len(vals) != 4:
    raise _ReadError("region must be 'x0,y0,x1,y1' as fractions of the page, e.g. '0.5,0.5,1,1'")
  if max(vals) > 1.0001:
    vals = [v / 100.0 for v in vals]
  x0, y0, x1, y1 = (min(1.0, max(0.0, v)) for v in vals)
  x0, x1 = min(x0, x1), max(x0, x1)
  y0, y1 = min(y0, y1), max(y0, y1)
  if x1 - x0 < 0.005 or y1 - y0 < 0.005:
    raise _ReadError("region is empty: use fractions like '0.5,0.5,1,1' (x grows right, y grows down)")
  return (x0, y0, x1, y1)


def _zoom_region(zoom: Any, region: tuple | None) -> tuple | None:
  """Without a region, zoom > 1 means the central 1/zoom of the page."""
  try:
    z = float(zoom or 1.0)
  except (TypeError, ValueError):
    z = 1.0
  if region is not None or z <= 1.0:
    return region
  half = 0.5 / min(z, 20.0)
  return (0.5 - half, 0.5 - half, 0.5 + half, 0.5 + half)


def _region_text(region: tuple | None) -> str:
  if region is None:
    return "whole page"
  return "region " + ",".join(_num(v, 3) for v in region)


def _render_pdf(job: dict) -> dict:
  import pymupdf  # pylint: disable=import-outside-toplevel
  doc = _pdf_open(job["local"])
  try:
    n = doc.page_count
    pno = int(job.get("page") or 1)
    if not 1 <= pno <= n:
      raise _ReadError(f"page {pno} does not exist: the document has pages 1-{n}")
    page = doc[pno - 1]
    rect = page.rect
    region = _zoom_region(job.get("zoom"), _parse_region(job.get("region")))
    clip = rect
    if region is not None:
      clip = pymupdf.Rect(rect.x0 + region[0] * rect.width, rect.y0 + region[1] * rect.height,
                          rect.x0 + region[2] * rect.width, rect.y0 + region[3] * rect.height)
    scale = min(IMAGE_LONG_EDGE / max(clip.width, clip.height, 1.0), 6.0)
    gray = False
    png = b""
    for _ in range(12):
      pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), clip=clip, alpha=False,
                            colorspace=pymupdf.csGRAY if gray else pymupdf.csRGB)
      png = pix.tobytes("png")
      if len(png) <= IMAGE_MAX_BYTES:
        break
      if not gray:
        gray = True
      else:
        scale *= 0.8
    with open(job["out"], "wb") as f:
      f.write(png)
    words = len(page.get_text("words"))
    dpi = 72 * scale
    note = (f"{job['name']} p.{pno} of {n} | page {_num(rect.width, 0)}x{_num(rect.height, 0)} pt "
            f"({_num(rect.width / 72, 1)}x{_num(rect.height / 72, 1)} in) | {_region_text(region)} | "
            f"{pix.width}x{pix.height} px at about {_num(dpi, 0)} dpi" + (" (grayscale)" if gray else ""))
    if dpi < 110:
      note += ("\nscale hint: at this resolution small text is not legible; zoom with region='x0,y0,x1,y1' "
               "(fractions, y down), e.g. '0,0,0.5,0.5' top-left quadrant or '0.6,0.75,1,1' for a title block")
    if words >= 5:
      note += f"\nthis page has a text layer ({words} words): read_any(path, pages='{pno}') gives the exact text and numbers"
    else:
      note += "\nno text layer on this page: the image is the only source"
    return {"ok": True, "note": note}
  finally:
    doc.close()


def _render_image(job: dict) -> dict:
  from PIL import Image  # pylint: disable=import-outside-toplevel
  Image.MAX_IMAGE_PIXELS = 400_000_000
  with Image.open(job["local"]) as im:
    frames = getattr(im, "n_frames", 1) or 1
    pno = int(job.get("page") or 1)
    if not 1 <= pno <= frames:
      raise _ReadError(f"frame {pno} does not exist: the image has {frames} frame(s)")
    if frames > 1:
      im.seek(pno - 1)
    w, h = im.size
    region = _zoom_region(job.get("zoom"), _parse_region(job.get("region")))
    if region is not None:
      box = (int(region[0] * w), int(region[1] * h), max(int(region[0] * w) + 1, int(region[2] * w)),
             max(int(region[1] * h) + 1, int(region[3] * h)))
      im = im.crop(box)
    else:
      im.load()
    if im.mode in ("RGBA", "LA", "P"):
      rgba = im.convert("RGBA")
      bg = Image.new("RGB", rgba.size, (255, 255, 255))
      bg.paste(rgba, mask=rgba.split()[-1])
      im = bg
    elif im.mode not in ("RGB", "L"):
      im = im.convert("L" if im.mode in ("1", "I", "I;16", "F") else "RGB")
    cw, ch = im.size
    scale = min(1.0, IMAGE_LONG_EDGE / max(cw, ch))
    png = b""
    out_size = (cw, ch)
    for step in range(12):
      out_size = (max(1, int(cw * scale)), max(1, int(ch * scale)))
      shot = im if out_size == (cw, ch) else im.resize(out_size, Image.LANCZOS)
      buf = io.BytesIO()
      shot.save(buf, format="PNG", optimize=True)
      png = buf.getvalue()
      if len(png) <= IMAGE_MAX_BYTES:
        break
      if step == 0 and im.mode == "RGB":
        im = im.convert("L")
      else:
        scale *= 0.8
    with open(job["out"], "wb") as f:
      f.write(png)
  note = (f"{job['name']}" + (f" frame {pno} of {frames}" if frames > 1 else "") + f" | image {w}x{h} px | "
          f"{_region_text(region).replace('page', 'image')} | sent as {out_size[0]}x{out_size[1]} px")
  if out_size[0] < cw * 0.7:
    note += (f"\nscale hint: downscaled to {_num(100 * out_size[0] / cw, 0)}% - small text may be illegible; zoom with "
             "region='x0,y0,x1,y1' (fractions, y down), e.g. quadrants '0,0,0.5,0.5', '0.5,0,1,0.5', '0,0.5,0.5,1', '0.5,0.5,1,1'")
  return {"ok": True, "note": note}


def _render_dxf(job: dict) -> dict:
  import matplotlib  # pylint: disable=import-outside-toplevel
  matplotlib.use("Agg", force=True)
  from matplotlib.backends.backend_agg import FigureCanvasAgg  # pylint: disable=import-outside-toplevel
  from matplotlib.figure import Figure  # pylint: disable=import-outside-toplevel
  from ezdxf.addons.drawing import Frontend, RenderContext  # pylint: disable=import-outside-toplevel
  from ezdxf.addons.drawing.matplotlib import MatplotlibBackend  # pylint: disable=import-outside-toplevel
  doc, _ = _dxf_load(job["local"])
  layouts = [doc.modelspace()] + [lay for lay in doc.layouts if lay.name != "Model"]
  pno = int(job.get("page") or 1)
  if not 1 <= pno <= len(layouts):
    raise _ReadError(f"layout {pno} does not exist: 1=Model" + "".join(f", {i}={lay.name}" for i, lay in enumerate(layouts[1:], 2)))
  layout = layouts[pno - 1]
  if len(layout) == 0:
    raise _ReadError(f"layout {getattr(layout, 'name', 'Model')!r} has no entities to draw")
  fig = Figure(figsize=(8, 8), dpi=200)
  FigureCanvasAgg(fig)
  ax = fig.add_axes([0, 0, 1, 1])
  config = None
  try:
    from ezdxf.addons.drawing.config import BackgroundPolicy, ColorPolicy, Configuration  # pylint: disable=import-outside-toplevel
    config = Configuration(background_policy=BackgroundPolicy.WHITE, color_policy=ColorPolicy.BLACK)
  except Exception:  # pylint: disable=broad-exception-caught
    config = None
  rc = RenderContext(doc)
  backend = MatplotlibBackend(ax)
  frontend = Frontend(rc, backend, config=config) if config is not None else Frontend(rc, backend)
  frontend.draw_layout(layout, finalize=True)
  x0, x1 = ax.get_xlim()
  y0, y1 = ax.get_ylim()
  region = _zoom_region(job.get("zoom"), _parse_region(job.get("region")))
  if region is not None:
    w, h = x1 - x0, y1 - y0
    x0, x1 = x0 + region[0] * w, x0 + region[2] * w
    y0, y1 = y1 - region[3] * h, y1 - region[1] * h  # image y grows down, drawing y grows up
    ax.set_xlim(x0, x1)
    ax.set_ylim(y0, y1)
  w, h = max(x1 - x0, 1e-9), max(y1 - y0, 1e-9)
  ax.set_aspect("equal", adjustable="box")
  ax.set_axis_off()
  long_in = IMAGE_LONG_EDGE / 200.0
  fig_w, fig_h = (long_in, max(0.5, long_in * h / w)) if w >= h else (max(0.5, long_in * w / h), long_in)
  fig.set_size_inches(fig_w, fig_h)
  dpi = 200
  png = b""
  for _ in range(8):
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=dpi, facecolor="white")
    png = buf.getvalue()
    if len(png) <= IMAGE_MAX_BYTES:
      break
    dpi = int(dpi * 0.8)
  with open(job["out"], "wb") as f:
    f.write(png)
  px = int(max(fig_w, fig_h) * dpi)
  note = (f"{job['name']} layout {getattr(layout, 'name', 'Model')!r} ({pno} of {len(layouts)}) | {_region_text(region).replace('page', 'drawing')} | "
          f"shown x {_num(x0, 2)}..{_num(x1, 2)}, y {_num(y0, 2)}..{_num(y1, 2)} drawing units | about {px} px long edge, "
          f"1 px = {_num(max(w, h) / max(px, 1), 4)} units | drawn black on white, colours and lineweights dropped")
  note += "\nexact coordinates and texts: read_any(path) / read_any(path, layer='NAME'); zoom with region='x0,y0,x1,y1' (fractions, y down)"
  return {"ok": True, "note": note}


def _render_job(job: dict) -> dict:
  try:
    kind = job.get("kind")
    if kind == "pdf" or kind == "svg":
      return _render_pdf(job)
    if kind == "image":
      return _render_image(job)
    if kind == "dxf":
      return _render_dxf(job)
    return {"ok": False, "note": f"view_image cannot render a {kind} file"}
  except _ReadError as exc:
    return {"ok": False, "note": str(exc)}
  except Exception as exc:  # pylint: disable=broad-exception-caught
    return {"ok": False, "note": f"rendering failed ({type(exc).__name__}: {_one_line(exc, 200)})"}


# ---------------------------------------------------------------------------
# off-loop execution: private thread pool and killable child processes
# ---------------------------------------------------------------------------

_POOL: concurrent.futures.ThreadPoolExecutor | None = None
_CHILD_FUNCS = {"read": _run_job, "render": _render_job}


def _pool() -> concurrent.futures.ThreadPoolExecutor:
  global _POOL  # pylint: disable=global-statement
  if _POOL is None:
    _POOL = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="reader")
  return _POOL


async def _in_thread(fn, arg: Any, timeout: float) -> Any:
  """Runs fn(arg) in the readers' pool; None on timeout (the thread ends on its own deadline)."""
  fut = asyncio.get_running_loop().run_in_executor(_pool(), fn, arg)
  try:
    return await asyncio.wait_for(fut, timeout)
  except asyncio.TimeoutError:
    return None


async def _in_child(fn_name: str, job: dict, scratch: str, timeout: float, env: dict | None = None) -> tuple:
  """Runs a job in a child interpreter -> (result dict or None, reason)."""
  try:
    os.makedirs(scratch, exist_ok=True)
    stamp = f"{os.getpid()}-{time.monotonic_ns()}"
    job_path = os.path.join(scratch, f"job-{stamp}.json")
    res_path = os.path.join(scratch, f"res-{stamp}.json")
    with open(job_path, "w", encoding="utf-8") as f:
      json.dump({"fn": fn_name, "job": job, "result": res_path}, f)
  except OSError as exc:
    return None, f"cannot write the job file ({exc})"
  proc = None
  try:
    proc = await asyncio.create_subprocess_exec(
        sys.executable, str(Path(__file__).resolve()), "--job", job_path,
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        env=env if env is not None else _child_env(None))
    try:
      _, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
      proc.kill()
      await proc.wait()
      return None, f"timed out after {int(timeout)} s"
    try:
      with open(res_path, "r", encoding="utf-8") as f:
        return json.load(f), ""
    except (OSError, ValueError):
      tail = _one_line((err or b"").decode("utf-8", "replace")[-300:], 300)
      return None, f"the parser process ended with code {proc.returncode}" + (f" ({tail})" if tail else "")
  except OSError as exc:
    return None, f"cannot start a parser process ({exc})"
  finally:
    if proc is not None and proc.returncode is None:
      try:
        proc.kill()
      except ProcessLookupError:
        pass
    for p in (job_path, res_path):
      try:
        os.unlink(p)
      except OSError:
        pass


def _child_main(argv: list) -> int:
  try:
    with open("/proc/self/oom_score_adj", "w", encoding="ascii") as f:
      f.write("800")
  except OSError:
    pass
  spec = json.loads(Path(argv[argv.index("--job") + 1]).read_text(encoding="utf-8"))
  result = _CHILD_FUNCS[spec["fn"]](spec["job"])
  tmp = spec["result"] + ".tmp"
  Path(tmp).write_text(json.dumps(result), encoding="utf-8")
  os.replace(tmp, spec["result"])
  return 0


# ---------------------------------------------------------------------------
# the async API
# ---------------------------------------------------------------------------

def _dir_bytes(path: str) -> int:
  total = 0
  for root, _, names in os.walk(path):
    for n in names:
      try:
        total += os.lstat(os.path.join(root, n)).st_size
      except OSError:
        pass
  return total


def _child_env(ctx) -> dict:
  """The environment of a parser child: pyrun's whitelist, never a copy of ours."""
  try:
    from harness.tools.pyrun import child_env  # pylint: disable=import-outside-toplevel
    env = dict(child_env(ctx))
  except Exception:  # pylint: disable=broad-exception-caught
    env = {"PATH": os.environ.get("PATH") or "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8",
           "LC_ALL": "C.UTF-8", "PYTHONIOENCODING": "utf-8", "PYTHONDONTWRITEBYTECODE": "1"}
    try:
      env["HOME"] = env["TMPDIR"] = os.path.join(str(ctx.state.work), "tmp")
    except Exception:  # pylint: disable=broad-exception-caught
      env["HOME"] = "/tmp"
  if env.get("TMPDIR"):
    try:
      os.makedirs(env["TMPDIR"], exist_ok=True)
    except OSError:
      env.pop("TMPDIR", None)
  return env


def _infra_refusal(exc: BaseException) -> bool:
  return "application/evaluation infrastructure" in str(exc)


def _norm_path(ctx, path: Any) -> str:
  import posixpath  # pylint: disable=import-outside-toplevel
  p = str(path or "").strip().strip("\"'").strip()
  if not p:
    return ""
  if not p.startswith("/"):
    p = posixpath.join(str(ctx.workdir or "/"), p)
  return posixpath.normpath(p)


def _extract_path_for(ctx, path: str, member: str = "") -> str:
  parts = [re.sub(r"[\x00-\x1f]", "_", p)[:180] for p in path.split("/") if p not in ("", ".", "..")]
  if not parts:
    parts = ["root"]
  name = parts[-1]
  if member:
    name += "!" + re.sub(r"[^A-Za-z0-9._-]", "_", member)[-80:]
  return str(Path(ctx.state.extracts).joinpath(*parts[:-1], name + ".txt"))


def _rkey(size: Any, mtime: Any) -> str:
  try:
    return f"{int(size)}:{int(float(mtime))}"
  except (TypeError, ValueError):
    return ""


def _peek_meta(extract_path: str) -> dict:
  try:
    meta = json.loads(Path(extract_path + ".meta.json").read_text(encoding="utf-8"))
    if meta.get("v") == VERSION and os.path.isfile(extract_path):
      return meta
  except (OSError, ValueError):
    pass
  return {}


def _event(ctx, event: str, **fields: Any) -> None:
  try:
    ctx.state.event(event, **fields)
  except Exception:  # pylint: disable=broad-exception-caught
    pass


def _digest(path: str) -> str:
  try:
    from harness.state import digest  # pylint: disable=import-outside-toplevel
    return digest(path)
  except Exception:  # pylint: disable=broad-exception-caught
    return ""


def _view_chars(ctx, value: Any = None) -> int:
  default = DEFAULT_VIEW_CHARS
  try:
    cfg = ctx.cfg
    if getattr(cfg, "context_policy", "digest") == "raw":
      default = max(default, int(getattr(cfg, "raw_result_chars", default)))
    else:
      default = max(default, int(getattr(cfg, "tool_result_chars", 0)))
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  try:
    n = int(value) if value not in (None, "") else default
  except (TypeError, ValueError):
    n = default
  return max(MIN_VIEW_CHARS, min(MAX_VIEW_CHARS, n))


def _budget(ctx) -> float:
  """Parser budget for one call, shortened when the task clock is nearly out."""
  budget = JOB_BUDGET_SEC
  try:
    left = ctx.clock.left()
    if left is not None:
      budget = max(6.0, min(budget, float(left) - 30.0))
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  return budget


async def _prepare(ctx, path: str, known: dict | None = None) -> Any:
  """Fetches a file and classifies it -> a dict for the job, or a ToolResult describing why not."""
  if getattr(ctx, "io", None) is None:
    return tooling.ToolResult(text="error: the task-container bridge (ctx.io) is not available", ok=False)
  st = known
  if st is None:
    try:
      st = await ctx.io.stat(path)
    except Exception as exc:  # pylint: disable=broad-exception-caught
      if _is_cancel(exc):
        raise
      return tooling.ToolResult(text=f"error: cannot stat {path}: {_one_line(exc, 200)}", ok=False)
    if st is None:
      return tooling.ToolResult(text=await _not_found(ctx, path), ok=False)
    if st.get("is_dir"):
      return tooling.ToolResult(text=await _dir_listing(ctx, path))
  size = int(st.get("size") or 0)
  if size == 0:
    return tooling.ToolResult(text=f"{path} | empty file (0 bytes)")
  note = ""
  try:
    local = await ctx.io.local_copy(path)
  except Exception as exc:  # pylint: disable=broad-exception-caught
    if _is_cancel(exc):
      raise
    if _infra_refusal(exc):
      return tooling.ToolResult(text=f"error: {path}: application/evaluation infrastructure: not a project file", ok=False)
    # the mirror refused (size cap, transfer error): work from the head of the file
    try:
      head = await ctx.io.read_head(path, 1 << 20)
    except Exception as exc2:  # pylint: disable=broad-exception-caught
      if _is_cancel(exc2):
        raise
      return tooling.ToolResult(text=f"error: cannot fetch {path} ({_one_line(exc, 160)}; {_one_line(exc2, 160)})", ok=False)
    part_dir = Path(ctx.state.work) / "_partial"
    part_dir.mkdir(parents=True, exist_ok=True)
    local = part_dir / (_digest(path) + _ext(path))
    local.write_bytes(head)
    note = (f"only the first {_size(len(head))} of {_size(size)} could be fetched ({_one_line(exc, 160)}); "
            "inspect the file in the task container with bash for the rest")
  local = str(local)
  try:
    with open(local, "rb") as f:
      head_bytes = f.read(4096)
  except OSError as exc:
    return tooling.ToolResult(text=f"error: the local copy of {path} cannot be opened: {exc}", ok=False)
  kind = kind_of(path, head_bytes)
  if note:
    kind = "text" if _looks_text(head_bytes) else "binary"
  return {"local": local, "name": path, "kind": kind, "size": size, "rkey": _rkey(size, st.get("mtime")),
          "note": note, "head": head_bytes}


async def _not_found(ctx, path: str) -> str:
  import posixpath  # pylint: disable=import-outside-toplevel
  parent, base = posixpath.dirname(path) or "/", posixpath.basename(path)
  text = f"error: {path} does not exist"
  try:
    entries = await ctx.io.find(parent, max_depth=1, limit=500)
  except Exception as exc:  # pylint: disable=broad-exception-caught
    if _is_cancel(exc):
      raise
    entries = []
  names = [posixpath.basename(e.get("path", "")) for e in entries or [] if e.get("path") != parent]
  if names:
    close = [n for n in names if n.lower() == base.lower()] or difflib.get_close_matches(base, names, n=5, cutoff=0.5)
    if close:
      text += "; did you mean: " + ", ".join(posixpath.join(parent, c) for c in close)
    else:
      text += f"; {parent} holds: " + ", ".join(sorted(names)[:25]) + (" ..." if len(names) > 25 else "")
  elif not entries:
    text += f" (and {parent} is missing or empty)"
  return text


async def _dir_listing(ctx, path: str) -> str:
  try:
    entries = await ctx.io.find(path, max_depth=1, limit=400)
  except Exception as exc:  # pylint: disable=broad-exception-caught
    if _is_cancel(exc):
      raise
    return f"error: {path} is a directory and could not be listed: {_one_line(exc, 160)}"
  rows = []
  for e in sorted(entries or [], key=lambda x: (x.get("type") != "d", x.get("path", ""))):
    if e.get("path") == path:
      continue
    name = e.get("path", "")[len(path):].lstrip("/")
    rows.append(f"{name}/" if e.get("type") == "d" else f"{name} | {_size(e.get('size'))}")
  return (f"{path} | directory | {len(rows)} entries (read_any reads files; use the inventory for the whole tree)\n"
          + "\n".join(rows[:300]))


_LOCKS: dict = {}  # extract path -> (event loop, asyncio.Lock)


def _extract_lock(extract_path: str) -> asyncio.Lock:
  """One lock per extract file, so two calls never build the same extract at once."""
  loop = asyncio.get_running_loop()
  got = _LOCKS.get(extract_path)
  if got is None or got[0] is not loop:
    if len(_LOCKS) > 2000:
      for k in [k for k, (lp, lk) in _LOCKS.items() if lp is not loop or not lk.locked()][:1000]:
        _LOCKS.pop(k, None)
    got = (loop, asyncio.Lock())
    _LOCKS[extract_path] = got
  return got[1]


async def _read_job(ctx, prep: dict, opts: dict, budget: float | None = None) -> dict:
  """Runs the parse job for a prepared file, isolated when the format calls for it."""
  budget = budget or _budget(ctx)
  job = {k: prep[k] for k in ("local", "name", "kind", "size", "rkey")}
  job.update(opts)
  job["budget"] = budget
  job.setdefault("extract_path", _extract_path_for(ctx, prep["name"]))
  async with _extract_lock(job["extract_path"]):
    return await _read_job_locked(ctx, prep, job, budget)


async def _read_job_locked(ctx, prep: dict, job: dict, budget: float) -> dict:
  timeout = budget + JOB_GRACE_SEC
  scratch = str(Path(ctx.state.work) / "_jobs")
  env = _child_env(ctx)
  reason = ""
  if prep["kind"] == "ifc":
    res, reason = await _in_child("read", job, scratch, timeout, env)
    if res is None:
      res, reason2 = await _in_child("read", {**job, "geom": False}, scratch, timeout, env)
      if res is not None and reason:
        res["text"] += f"\nnote: the first attempt (with the geometry kernel) failed: {reason}; no bounding boxes"
      reason = reason2 or reason
    if res is None:
      res = await _in_thread(_run_job, {**job, "reason": reason or "the parser process failed"}, timeout)
  elif ((prep["size"] >= CHILD_SIZE and prep["kind"] not in ("text", "binary", "csv", "image"))
        or (prep["kind"] == "sheet" and prep["size"] >= SHEET_CHILD_SIZE)):
    res, reason = await _in_child("read", job, scratch, timeout, env)
    if res is None:
      res = await _in_thread(_run_job, {**job, "kind": "binary", "was": prep["kind"], "reason": reason}, 30.0)
  else:
    res = await _in_thread(_run_job, job, timeout)
    if res is None:
      reason = f"the parser did not finish within {int(timeout)} s"
      res = await _in_thread(_run_job, {**job, "kind": "binary", "was": prep["kind"], "reason": reason}, 30.0)
  if res is None:
    res = {"text": f"error: could not read {prep['name']}: {reason or 'the reader timed out'}", "ok": False,
           "kind": prep["kind"], "complete": False, "note": reason, "extract": "", "cached": False}
  if "timed out" in reason or "did not finish" in reason:
    res["timed_out"] = True  # what came back is a stand-in, not the document's text
  return res


async def _extract(ctx, path: Any, opts: dict) -> tooling.ToolResult:
  p = _norm_path(ctx, path)
  if not p:
    return tooling.ToolResult(text="error: read_any needs a path", ok=False)
  prep = await _prepare(ctx, p)
  if isinstance(prep, tooling.ToolResult):
    return prep
  member = str(opts.get("member") or "").strip()
  start = opts.get("start")
  try:
    start = max(0, int(start)) if start not in (None, "") else 0
  except (TypeError, ValueError):
    start = 0
  job_opts = {
      "pages": str(opts.get("pages") or "").strip(), "sheet": str(opts.get("sheet") or "").strip(),
      "cells": str(opts.get("cells") or "").strip(), "layer": str(opts.get("layer") or "").strip(),
      "query": str(opts.get("query") or "").strip(), "regex": bool(opts.get("regex")),
      "start": start, "max_chars": _view_chars(ctx, opts.get("max_chars")),
      "full_only": bool(opts.get("full_only")),
  }
  if member:
    if prep["kind"] not in ("archive", "email", "fcstd", "docx", "sheet", "pptx", "odt"):
      return tooling.ToolResult(
          text=f"error: member= applies to archives and emails; {p} is a {prep['kind']} file", ok=False)
    members_root = Path(ctx.state.work) / "_members"
    if _dir_bytes(str(members_root)) > MEMBERS_TOTAL_CAP:
      return tooling.ToolResult(text=f"error: {p}: too many unpacked members are open at once "
                                f"(over {_size(MEMBERS_TOTAL_CAP)}); retry shortly, or unpack with python_run", ok=False)
    dest = str(members_root / f"{_digest(p + '!' + member)}-{time.monotonic_ns()}")
    unpack_kind = "email" if prep["kind"] == "email" else "archive"
    try:
      got = await _in_thread(lambda a: _unpack_member(*a), (prep["local"], unpack_kind, member, dest), 90.0)
    except _ReadError as exc:
      shutil.rmtree(dest, ignore_errors=True)
      return tooling.ToolResult(text=f"error: {p}: {exc}", ok=False)
    except Exception as exc:  # pylint: disable=broad-exception-caught
      if _is_cancel(exc):
        raise
      shutil.rmtree(dest, ignore_errors=True)
      return tooling.ToolResult(text=f"error: cannot unpack member {member!r} of {p}: {type(exc).__name__}: {_one_line(exc, 160)}", ok=False)
    if got is None:
      shutil.rmtree(dest, ignore_errors=True)
      return tooling.ToolResult(text=f"error: unpacking member {member!r} of {p} timed out", ok=False)
    inner_local, inner_name = got
    try:
      with open(inner_local, "rb") as f:
        head = f.read(4096)
      inner_size = os.path.getsize(inner_local)
    except OSError as exc:
      shutil.rmtree(dest, ignore_errors=True)
      return tooling.ToolResult(text=f"error: member {member!r} of {p} could not be unpacked: {exc}", ok=False)
    if inner_size == 0:
      shutil.rmtree(dest, ignore_errors=True)
      return tooling.ToolResult(text=f"{p}!{inner_name} | empty member (0 bytes)")
    prep = {"local": inner_local, "name": f"{p}!{inner_name}", "kind": kind_of(inner_name, head),
            "size": inner_size, "rkey": prep["rkey"], "note": "", "head": head}
    job_opts["extract_path"] = _extract_path_for(ctx, p, inner_name)
    try:
      res = await _read_job(ctx, prep, job_opts)
    finally:  # the unpacked copy is only needed by the parse; the extract stays
      shutil.rmtree(dest, ignore_errors=True)
    res = dict(res, text="\n".join(l for l in str(res.get("text", "")).split("\n")
                                   if not l.startswith("local copy for python_run:")))
  else:
    res = await _read_job(ctx, prep, job_opts)
  text = res.get("text", "")
  if prep.get("note"):
    text += f"\nnote: {prep['note']}"
  if member and prep["kind"] in ("archive", "email"):
    text += "\nnote: this is a member of a container; its own members cannot be addressed (unpack with python_run)"
  if prep["kind"] == "dwg":
    text += await _siblings_note(ctx, p)
  _event(ctx, "read", path=_digest(p), fmt=res.get("kind", prep["kind"]), chars=len(text),
         ok=bool(res.get("ok")), cached=bool(res.get("cached")), complete=bool(res.get("complete")))
  return tooling.ToolResult(text=text, ok=bool(res.get("ok", True)), full_path=res.get("extract") or None)


async def _siblings_note(ctx, path: str) -> str:
  import posixpath  # pylint: disable=import-outside-toplevel
  parent, base = posixpath.dirname(path), posixpath.basename(path)
  stem = base.rsplit(".", 1)[0].lower()
  try:
    entries = await ctx.io.find(parent, max_depth=1, limit=500)
  except Exception as exc:  # pylint: disable=broad-exception-caught
    if _is_cancel(exc):
      raise
    return ""
  sib = [e["path"] for e in entries or [] if e.get("type") == "f" and e.get("path") != path
         and posixpath.basename(e["path"]).lower().startswith(stem[:max(4, len(stem) - 6)])]
  other = [e["path"] for e in entries or [] if e.get("type") == "f" and _ext(e.get("path", "")) in (".dxf", ".pdf")
           and e["path"] not in sib]
  if sib:
    return "\nsiblings with a similar name: " + ", ".join(sorted(sib)[:8])
  if other:
    return "\nDXF/PDF files in the same folder: " + ", ".join(sorted(other)[:8])
  return "\nno DXF/PDF sibling was found in the same folder"


async def extract(ctx, path: Any, **opts: Any) -> tooling.ToolResult:
  """Reads one file through the format readers (what `read_any` calls).

  opts: pages, sheet, cells, layer, query, regex, member, start, max_chars,
  full_only (build the cached extract and return no view). Never raises for
  an ordinary failure.
  """
  try:
    return await _extract(ctx, path, opts)
  except Exception as exc:  # pylint: disable=broad-exception-caught
    if _is_cancel(exc):
      raise
    _event(ctx, "read_error", path=_digest(str(path)), error=type(exc).__name__)
    return tooling.ToolResult(text=f"error: read_any failed on {path}: {type(exc).__name__}: {_one_line(exc, 200)}", ok=False)


async def _ensure_extract(ctx, path: str, size: Any = None, mtime: Any = None, budget: float | None = None) -> dict:
  """Makes sure the cached full extract of `path` exists -> {"extract", "complete", "kind", "error", "cached"}."""
  ep = _extract_path_for(ctx, path)
  known = None
  if size is not None and mtime is not None:
    key = _rkey(size, mtime)
    meta = _peek_meta(ep)
    if key and meta.get("complete") and key in (meta.get("rkeys") or []):
      extra = meta.get("extra") or {}
      if extra.get("fallback"):  # this exact file already failed to parse: not searchable, and not retried here
        return {"extract": "", "complete": False, "kind": meta.get("kind", ""), "cached": True,
                "error": "could not be parsed" + (f" ({meta.get('note')})" if meta.get("note") else "")}
      return {"extract": ep, "complete": True, "kind": meta.get("kind", ""), "error": "", "cached": True,
              "raw": bool(extra.get("raw")), "numbered": bool(extra.get("numbered"))}
    known = {"size": size, "mtime": mtime, "is_dir": False}
  prep = await _prepare(ctx, path, known)
  if isinstance(prep, tooling.ToolResult):
    return {"extract": "", "complete": False, "kind": "", "error": prep.text, "cached": False}
  if prep["kind"] in ("image", "cloud", "dwg") and size is not None:
    return {"extract": "", "complete": False, "kind": prep["kind"], "error": "not a text document", "cached": False}
  res = await _read_job(ctx, prep, {"full_only": True, "extract_path": ep}, budget)
  meta = _peek_meta(ep)
  extra = meta.get("extra") or {}
  if res.get("timed_out") or (extra.get("fallback") and not res.get("ok", True)):
    why = "timed out" if res.get("timed_out") else "could not be parsed"
    return {"extract": "", "complete": False, "kind": res.get("kind", prep["kind"]), "cached": False,
            "error": why + (f" ({res.get('note')})" if res.get("note") else ""), "timed_out": bool(res.get("timed_out"))}
  return {"extract": ep if meta else "", "complete": bool(res.get("complete")), "kind": res.get("kind", prep["kind"]),
          "error": "" if meta else (res.get("text") or res.get("note") or "no extract was produced"),
          "cached": bool(res.get("cached")), "raw": bool(extra.get("raw")), "numbered": bool(extra.get("numbered"))}


async def extract_text(ctx, path: Any) -> str:
  """The full cached text extract of a file ('' when it cannot be read). For other modules."""
  try:
    p = _norm_path(ctx, path)
    if not p:
      return ""
    got: dict = {}
    for _ in range(4):  # a long PDF is extracted over several bounded passes
      got = await _ensure_extract(ctx, p)
      if got.get("complete") or not got.get("extract") or got.get("kind") != "pdf":
        break
    if not got.get("extract"):
      return ""
    return await _in_thread(lambda ep: Path(ep).read_text(encoding="utf-8", errors="replace"), got["extract"], 30.0) or ""
  except Exception as exc:  # pylint: disable=broad-exception-caught
    if _is_cancel(exc):
      raise
    return ""


# ---------------------------------------------------------------------------
# find_in_docs
# ---------------------------------------------------------------------------

_SKIP_DIRS = ("/.git/", "/node_modules/", "/__pycache__/", "/.venv/", "/site-packages/", "/.cache/")


def _inventory_files(ctx) -> list:
  """Files from the inventory carried by the run state, when one is there.

  Reads `state.meta["inventory"]` (or `state.inventory`): the full row list
  named by its "files_path" when that file is readable, else its "files".
  """
  inv = getattr(ctx.state, "inventory", None)
  if inv is None:
    inv = (getattr(ctx.state, "meta", None) or {}).get("inventory")
  files = inv.get("files") if isinstance(inv, dict) else inv
  full = inv.get("files_path") if isinstance(inv, dict) else None
  if isinstance(full, str) and full:
    try:
      if os.path.getsize(full) <= (32 << 20):
        with open(full, "r", encoding="utf-8") as f:
          rows = json.load(f)
        if isinstance(rows, list) and rows:
          files = rows
    except (OSError, ValueError):
      pass
  out = []
  if isinstance(files, list):
    for f in files:
      if isinstance(f, dict) and isinstance(f.get("path"), str) and f.get("type", "f") in ("f", "file", None):
        out.append({"path": f["path"], "size": f.get("size"), "mtime": f.get("mtime")})
  return out


def _float(v: Any) -> float:
  try:
    return float(v)
  except (TypeError, ValueError):
    return 0.0


def _infra_dirs(ctx) -> list:
  """Folders the inventory marked as application / evaluation infrastructure (never swept by find_in_docs)."""
  dirs = (getattr(ctx.state, "meta", None) or {}).get("infra_dirs")
  return [d.rstrip("/") for d in dirs if isinstance(d, str) and d.strip("/")] if isinstance(dirs, (list, tuple)) else []


def _app_dirs(ctx) -> list:
  """Application folders the inventory found (`inv["app_dirs"]`): only their `files/` overlay holds documents."""
  meta = getattr(ctx.state, "meta", None) or {}
  inv = meta.get("inventory") if isinstance(meta.get("inventory"), dict) else {}
  dirs = inv.get("app_dirs") or meta.get("app_dirs")
  return [d.rstrip("/") for d in dirs if isinstance(d, str) and d.strip("/")] if isinstance(dirs, (list, tuple)) else []


def _in_app_outside_overlay(path: str, apps: list) -> bool:
  """True for a file under an application folder but not under its `files/` overlay (e.g. tools/uv.lock)."""
  for a in apps:
    if path.startswith(a + "/"):
      inner = path[len(a) + 1:].split("/")
      return "files" not in [c.lower() for c in inner[:-1]]
  return False


def _glob_root(ctx, glob: str) -> tuple:
  """(root to list, absolute pattern or '') for a glob given by the model."""
  import posixpath  # pylint: disable=import-outside-toplevel
  g = str(glob or "").strip().strip("\"'")
  workdir = str(ctx.workdir or "/")
  if not g:
    return workdir, ""
  if not g.startswith("/"):
    return workdir, g
  fixed = re.split(r"[*?\[]", g, maxsplit=1)[0]
  root = fixed if fixed.endswith("/") else posixpath.dirname(fixed)
  if not re.search(r"[*?\[]", g):
    root = g
  return (root.rstrip("/") or "/"), g


def _glob_match(path: str, pattern: str, workdir: str) -> bool:
  if not pattern:
    return True
  p, g = path.lower(), pattern.lower().rstrip("/")
  base = p.rsplit("/", 1)[-1]
  rel = p[len(workdir):].lstrip("/") if p.startswith(workdir.lower().rstrip("/") + "/") else p
  if not re.search(r"[*?\[]", g):
    full = g if g.startswith("/") else workdir.lower().rstrip("/") + "/" + g
    return p == full or p.startswith(full + "/") or base == g or rel == g or ("/" + g + "/") in p or p.endswith("/" + g)
  return (fnmatch.fnmatchcase(p, g) or fnmatch.fnmatchcase(rel, g) or fnmatch.fnmatchcase(base, g)
          or fnmatch.fnmatchcase(p, "*/" + g) or (g.startswith("**/") and fnmatch.fnmatchcase(rel, g[3:])))


async def _candidate_files(ctx, glob: str) -> tuple:
  """([{path, size, mtime}], notes) to search, smallest first."""
  notes = []
  root, pattern = _glob_root(ctx, glob)
  workdir = str(ctx.workdir or "/")
  files = []
  if not (pattern.startswith("/") and not root.startswith(workdir.rstrip("/"))):
    files = [f for f in _inventory_files(ctx) if _glob_match(f["path"], pattern, workdir)]
  # one fresh listing: current size/mtime for inventory rows, and files made since the inventory
  entries, list_error = None, ""
  try:
    entries = await ctx.io.find(root, max_depth=8, limit=5000)
  except Exception as exc:  # pylint: disable=broad-exception-caught
    if _is_cancel(exc):
      raise
    list_error = _one_line(exc, 160)
  if files and entries:
    fresh = {e["path"]: e for e in entries if e.get("type") == "f"}
    complete_listing = not getattr(entries, "truncated", False)
    merged, seen = [], set()
    for f in files:
      e = fresh.get(f["path"])
      if e is not None:
        merged.append({"path": f["path"], "size": e.get("size"), "mtime": e.get("mtime")})
      elif not complete_listing:
        merged.append(f)
      seen.add(f["path"])  # a file gone since the inventory is dropped when the listing is complete
    # files the inventory does not know: only those written after its newest row (made during the run);
    # older ones were left out of it on purpose
    newest = max((_float(f.get("mtime")) for f in files), default=0.0)
    merged += [{"path": p, "size": e.get("size"), "mtime": e.get("mtime")} for p, e in fresh.items()
               if p not in seen and _float(e.get("mtime")) >= newest + 1 and _glob_match(p, pattern, workdir)]
    files = merged
  elif not files:
    if entries is None:
      return [], [f"could not list {root}: {list_error}"]
    if not entries:
      st = None
      try:
        st = await ctx.io.stat(root)
      except Exception as exc:  # pylint: disable=broad-exception-caught
        if _is_cancel(exc):
          raise
      if st and st.get("is_file"):
        entries = [{"path": root, "size": st.get("size"), "mtime": st.get("mtime"), "type": "f"}]
    files = [{"path": e["path"], "size": e.get("size"), "mtime": e.get("mtime")} for e in entries or []
             if e.get("type") == "f" and _glob_match(e["path"], pattern, workdir)]
  harness_dir = str(getattr(ctx.state, "task_workdir", "") or "").rstrip("/")
  infra = _infra_dirs(ctx)
  apps = _app_dirs(ctx)
  keep, skipped_kind, skipped_big, skipped_infra = [], 0, [], 0
  for f in files:
    path = f["path"]
    if any(d in path for d in _SKIP_DIRS) or (harness_dir and path.startswith(harness_dir + "/")):
      continue
    if any(path == d or path.startswith(d + "/") for d in infra) or _in_app_outside_overlay(path, apps):
      skipped_infra += 1
      continue
    ext = _ext(path)
    size = int(f.get("size") or 0)
    if size == 0:
      continue
    if ext not in DOC_EXTENSIONS and not (ext == "" and size <= (2 << 20)) and _EXT_KIND.get(ext) not in ("archive",):
      if not (pattern and ext and ext in pattern.lower() and _EXT_KIND.get(ext) not in ("image", "cloud", "dwg")):
        skipped_kind += 1
        continue
    if _EXT_KIND.get(ext) == "archive":
      skipped_kind += 1
      continue
    if size > FIND_FILE_CAP:
      skipped_big.append(f"{path} ({_size(size)})")
      continue
    keep.append(f)
  keep.sort(key=lambda f: int(f.get("size") or 0))
  if len(keep) > FIND_MAX_FILES:
    notes.append(f"{len(keep) - FIND_MAX_FILES} files beyond the first {FIND_MAX_FILES} were not searched: narrow the glob")
    keep = keep[:FIND_MAX_FILES]
  if skipped_big:
    notes.append("skipped as too large (search them one by one with read_any query=): " + "; ".join(skipped_big[:8]))
  if skipped_infra:
    notes.append(f"{skipped_infra} files in application / evaluation infrastructure folders were not searched")
  if skipped_kind:
    notes.append(f"{skipped_kind} non-document files (images, archives, point clouds, binaries) were not searched")
  return keep, notes


def _search_extract(job: dict) -> dict:
  """Greps one extract file -> {"total", "rows": [(location, line)], "mode"}."""
  try:
    with open(job["extract"], "r", encoding="utf-8", errors="replace") as f:
      lines = f.read().split("\n")
  except OSError as exc:
    return {"total": 0, "rows": [], "mode": "", "error": str(exc)}
  pat = _query_pattern(job["query"], job.get("regex", False))
  if pat is None:
    return {"total": 0, "rows": [], "mode": ""}
  hits, total = _search_lines(lines, pat, job.get("cap", 20))
  mode = ""
  if not hits and not job.get("regex"):
    alt = _words_pattern(job["query"])
    if alt is not None:
      hits, total = _search_lines(lines, alt, job.get("cap", 20))
      mode = "words"
  rows, seen = [], set()
  for lineno, marker, a, b in hits:
    line = lines[lineno - 1]
    row = (_locate(marker, line, lineno, a), _clip_around(_one_line(line), a, b, 240))
    if row not in seen:
      seen.add(row)
      rows.append(row)
  return {"total": total, "rows": rows, "mode": mode}


async def _find_in_docs(ctx, args: dict) -> tooling.ToolResult:
  query = str(args.get("query") or "").strip()
  if not query:
    return tooling.ToolResult(text="error: find_in_docs needs a query", ok=False)
  regex = bool(args.get("regex"))
  if regex:
    try:
      re.compile(query)
    except re.error as exc:
      return tooling.ToolResult(text=f"error: invalid regular expression: {exc}", ok=False)
  try:
    max_hits = max(5, min(200, int(args.get("max_hits") or 40)))
  except (TypeError, ValueError):
    max_hits = 40
  if getattr(ctx, "io", None) is None:
    return tooling.ToolResult(text="error: the task-container bridge (ctx.io) is not available", ok=False)
  t0 = time.monotonic()
  files, notes = await _candidate_files(ctx, str(args.get("glob") or ""))
  if not files:
    return tooling.ToolResult(text=f"find_in_docs {query!r}: no searchable documents match"
                              + (f" glob {args.get('glob')!r}" if args.get("glob") else "")
                              + ("\n" + "\n".join(notes) if notes else ""))
  budget = min(FIND_BUDGET_SEC, max(20.0, _budget(ctx) * 4))
  sem = asyncio.Semaphore(3)
  results: list = []

  async def one(entry: dict) -> None:
    async with sem:
      if time.monotonic() - t0 > budget:
        results.append((entry["path"], {"skipped": "time"}))
        return
      try:
        got = await _ensure_extract(ctx, entry["path"], entry.get("size"), entry.get("mtime"), budget=20.0)
        if not got.get("extract"):
          results.append((entry["path"], {"skipped": "timed out" if got.get("timed_out") else
                                          (got.get("error") or "unreadable")}))
          return
        found = await _in_thread(_search_extract, {"extract": got["extract"], "query": query, "regex": regex,
                                                   "cap": max_hits}, 30.0)
        if found is None:
          results.append((entry["path"], {"skipped": "search timed out"}))
          return
        found["partial"] = not got.get("complete")
        found["cached"] = bool(got.get("cached"))
        results.append((entry["path"], found))
      except Exception as exc:  # pylint: disable=broad-exception-caught
        if _is_cancel(exc):
          raise
        results.append((entry["path"], {"skipped": f"{type(exc).__name__}: {_one_line(exc, 80)}"}))

  await asyncio.gather(*(one(f) for f in files))
  exact = [(p, r) for p, r in results if r.get("total") and r.get("mode") != "words"]
  loose = [(p, r) for p, r in results if r.get("total") and r.get("mode") == "words"]
  use, mode_note = (exact, "") if exact else (loose, " (no exact phrase anywhere; lines containing every word)")
  use.sort(key=lambda x: (-x[1]["total"], x[0]))
  skipped = [(p, r["skipped"]) for p, r in results if r.get("skipped")]
  partial = [p for p, r in results if r.get("partial")]
  searched = len(results) - len(skipped)
  total = sum(r["total"] for _, r in use)
  out = [f"find_in_docs {query!r}{mode_note}: {total} matching lines in {len(use)} of {searched} documents searched"]
  per_file = max(2, max_hits // max(1, min(len(use), 10)))
  char_budget = _view_chars(ctx)
  shown_hits, used = 0, len(out[0])
  listed = 0
  for path, r in use:
    if shown_hits >= max_hits or used > char_budget:
      break
    rows = r["rows"][:per_file]
    block = [f"{path} | {r['total']} hits" + (" (extract partial)" if r.get("partial") else "")]
    block += [f"  {loc} | {line}" for loc, line in rows]
    if r["total"] > len(rows):
      block.append(f"  ... +{r['total'] - len(rows)} more: read_any({path!r}, query={query!r})")
    out.extend(block)
    used += sum(len(b) + 1 for b in block)
    shown_hits += len(rows)
    listed += 1
  rest = use[listed:]
  if rest:
    out.append("more documents with hits: " + "; ".join(f"{p} ({r['total']})" for p, r in rest[:40])
               + (" ..." if len(rest) > 40 else ""))
  if not use:
    out.append("no hits. Try a shorter or different term, or regex=true; scanned or image-only pages have no text to search.")
  if skipped:
    reasons = collections.Counter("time budget reached" if s == "time" else "parse timed out" if s == "timed out"
                                  else "unreadable" for _, s in skipped)
    out.append("not searched: " + "; ".join(f"{n} files ({why})" for why, n in reasons.items())
               + ": " + ", ".join(p for p, _ in skipped[:6]) + (" ..." if len(skipped) > 6 else "")
               + ("; repeat the call to continue (extracts are cached)" if "time budget reached" in reasons else ""))
  if partial:
    out.append("partially extracted (long documents; repeat to extend): " + ", ".join(partial[:6]))
  out.extend(notes)
  _event(ctx, "find_in_docs", files=len(files), hit_files=len(use), hits=total,
         cached=sum(1 for _, r in results if r.get("cached")), ms=int(1000 * (time.monotonic() - t0)))
  return tooling.ToolResult(text="\n".join(out))


async def find_in_docs(ctx, args: dict) -> tooling.ToolResult:
  try:
    return await _find_in_docs(ctx, args or {})
  except Exception as exc:  # pylint: disable=broad-exception-caught
    if _is_cancel(exc):
      raise
    return tooling.ToolResult(text=f"error: find_in_docs failed: {type(exc).__name__}: {_one_line(exc, 200)}", ok=False)


# ---------------------------------------------------------------------------
# view_image
# ---------------------------------------------------------------------------

def _vision_off(ctx) -> str:
  if getattr(getattr(ctx, "cfg", None), "vision", True) is False:
    return "image input is switched off for this run"
  model = getattr(ctx, "model", None)
  if model is not None and getattr(model, "supports_vision", True) is False:
    return "the current model does not accept images"
  return ""


async def _view_image(ctx, args: dict) -> tooling.ToolResult:
  p = _norm_path(ctx, args.get("path"))
  if not p:
    return tooling.ToolResult(text="error: view_image needs a path", ok=False)
  off = _vision_off(ctx)
  if off:
    return tooling.ToolResult(text=(
        f"view_image is not available: {off}. Use read_any({p!r}) for the text layer, tables and drawing "
        "entities; content that exists only as pixels (scans, raster drawings) cannot be read in this run - "
        "say so in the assumptions instead of guessing values."))
  prep = await _prepare(ctx, p)
  if isinstance(prep, tooling.ToolResult):
    return prep
  kind = prep["kind"]
  if prep.get("note"):
    return tooling.ToolResult(text=f"error: {p} could not be fetched whole ({prep['note']}); it cannot be rendered", ok=False)
  if kind not in ("pdf", "image", "dxf", "svg"):
    return tooling.ToolResult(text=(
        f"view_image renders PDF pages, images, DXF layouts and SVG; {p} is a {kind} file. "
        f"Use read_any({p!r}) for its content."), ok=False)
  try:
    page = int(args.get("page") or 1)
  except (TypeError, ValueError):
    page = 1
  views = Path(ctx.state.work) / "_views"
  views.mkdir(parents=True, exist_ok=True)
  out_path = str(views / f"{_digest(p)}-{time.monotonic_ns()}.png")
  job = {"local": prep["local"], "kind": kind, "name": p, "page": page, "zoom": args.get("zoom"),
         "region": args.get("region"), "out": out_path}
  try:
    if kind == "dxf":
      res, reason = await _in_child("render", job, str(Path(ctx.state.work) / "_jobs"), 120.0, _child_env(ctx))
      if res is None:
        res = {"ok": False, "note": f"DXF rendering did not complete ({reason})"}
    else:
      res = await _in_thread(_render_job, job, 90.0)
      if res is None:
        res = {"ok": False, "note": "rendering timed out"}
    if not res.get("ok"):
      text = f"error: view_image could not render {p}: {res.get('note')}"
      if kind in ("dxf", "svg"):
        fallback = await extract(ctx, p, max_chars=4000)
        text += "\nrendering this drawing is not robust here; its text view instead:\n" + fallback.text
      return tooling.ToolResult(text=text, ok=False)
    try:
      data = await _in_thread(lambda path: Path(path).read_bytes(), out_path, 30.0)
    except OSError as exc:
      return tooling.ToolResult(text=f"error: the rendered image of {p} could not be read back: {exc}", ok=False)
    if not data:
      return tooling.ToolResult(text=f"error: view_image produced no image for {p}", ok=False)
    _event(ctx, "view_image", path=_digest(p), fmt=kind, bytes=len(data))
    return tooling.ToolResult(
        text=res.get("note", "") + f"\n[image attached: {_size(len(data))} PNG]",
        images=[{"mime": "image/png", "data_b64": base64.b64encode(data).decode("ascii")}])
  finally:
    try:
      os.unlink(out_path)
    except OSError:
      pass


async def view_image(ctx, args: dict) -> tooling.ToolResult:
  try:
    return await _view_image(ctx, args or {})
  except Exception as exc:  # pylint: disable=broad-exception-caught
    if _is_cancel(exc):
      raise
    return tooling.ToolResult(text=f"error: view_image failed: {type(exc).__name__}: {_one_line(exc, 200)}", ok=False)


# ---------------------------------------------------------------------------
# tool specs
# ---------------------------------------------------------------------------

async def _read_any(ctx, args: dict) -> tooling.ToolResult:
  args = dict(args or {})
  path = args.pop("path", None)
  allowed = ("pages", "sheet", "cells", "layer", "query", "regex", "member", "start", "max_chars")
  return await extract(ctx, path, **{k: v for k, v in args.items() if k in allowed})


def specs(ctx) -> list:  # pylint: disable=unused-argument
  """The reading tools: read_any, find_in_docs, view_image (all READ)."""
  return [
      tooling.ToolSpec(
          name="read_any",
          description=(
              "Read ANY project file as precisely addressed text: PDF ([p.N] pages, tables, outline), "
              "XLSX/XLS/ODS (A1 cells, '=formula -> cached value', merged ranges, validations), DOCX/PPTX/ODT, "
              "DXF (units, layers, texts, dimensions, block attributes, entity coordinates), IFC (schema, units, "
              "storey tree, classes, property sets), CSV, XML/HTML, JSON/YAML/TOML, email (.eml), ZIP/TAR, FCStd, "
              "point clouds, images (metadata), text/logs/code. Never parse a binary format by hand: use this. "
              "The view is capped and ends with a '--' line saying what was shown and how to get the rest; the "
              "full text extract is saved and named at the end. Use query to jump to what you need."),
          parameters=tooling.params(
              ["path"],
              path="string: absolute path of the file in the task container (relative paths resolve against the workdir)",
              pages="string: PDF pages, e.g. '4-10' or '2,7,12-14' (default: from page 1 until the size cap)",
              sheet="string: spreadsheet sheet name or 1-based index",
              cells="string: spreadsheet range, e.g. 'B2:F40', 'A:C', '5:20' (use with sheet)",
              layer="string: DXF layer name: lists that layer's entities with coordinates",
              query=("string: show only matches with context. Any text (case-insensitive) for any format; an IFC "
                     "class name (IfcDuctSegment), GlobalId or #id for IFC element tables; '$.a.b[0]' for a JSON/YAML subtree"),
              member="string: member of a ZIP/TAR or attachment of an email to read through the same door",
              start={"type": "integer", "description": (
                  "continue from here: line number (text, CSV, DOCX and other extracts), row number (sheet), "
                  "line within the page (PDF with pages=), element or hit number (with query)")},
              max_chars={"type": "integer", "description": f"size of the view (default about {DEFAULT_VIEW_CHARS}, max {MAX_VIEW_CHARS})"},
          ),
          handler=_read_any, access=tooling.READ, clip=False),
      tooling.ToolSpec(
          name="find_in_docs",
          description=(
              "Search the text of MANY project documents at once (PDF, spreadsheets, Word, DXF texts, IFC, CSV, "
              "XML, JSON, email, text). Returns hits grouped by file, most hits first, each as "
              "'location | line' where location is p.N, Sheet!A1 or L<line>. Use it to find which document "
              "governs a quantity, every place a tag/value/clause appears, and conflicting sources. Extracts "
              "are cached, so repeated searches are fast."),
          parameters=tooling.params(
              ["query"],
              query="string: text to find (case-insensitive; spaces match any whitespace), or a regular expression with regex=true",
              glob="string: restrict to paths matching this glob or folder, e.g. '*.pdf', 'specs/**', '/abs/folder' (default: every document)",
              regex="boolean: treat query as a regular expression",
              max_hits={"type": "integer", "description": "hit lines to return in all (default 40)"},
          ),
          handler=find_in_docs, access=tooling.READ, clip=False),
      tooling.ToolSpec(
          name="view_image",
          description=(
              "Look at a PDF page, an image file (png/jpg/tif), a DXF layout or an SVG as a picture (PNG, long "
              "edge up to 1600 px). Use it for drawings, scanned pages, stamps, sketches and anything read_any "
              "flags as image-only. Zoom with region to read small text (title blocks, schedules, dimensions); "
              "prefer read_any for numbers that exist as text."),
          parameters=tooling.params(
              ["path"],
              path="string: absolute path of the file in the task container",
              page={"type": "integer", "description": "PDF page (1-based), TIFF frame, or DXF layout (1 = Model); default 1"},
              zoom={"type": "number", "description": "magnification about the page centre when no region is given (2 = central half)"},
              region="string: 'x0,y0,x1,y1' as fractions of the page, origin top-left, y down; e.g. '0.6,0.75,1,1' for a bottom-right title block",
          ),
          handler=view_image, access=tooling.READ, clip=False),
  ]


if __name__ == "__main__":
  sys.exit(_child_main(sys.argv))
