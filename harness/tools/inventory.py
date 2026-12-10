# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""Phase 0 as code: what the task container can run and what files it holds.

`build_inventory(ctx)` costs no model tokens. It asks the task container a
handful of questions through `ctx.io` (two capability probes, one listing per
root, one follow-up script) and classifies every file from its NAME and PLACE
only: format family, role (brief, template, output folder, reference library,
superseded, draft, correspondence ...), revision family, duplicates. The
conventions are general document-control conventions; nothing here knows which
task is running.

`render_inventory(inv, max_chars)` turns the result into the compact markdown
report every phase starts from. It is paid for on many turns, so it is dense,
and it is cut to `max_chars` by dropping detail in a fixed order that never
removes templates, output folders or conflict flags.

Evaluation and application infrastructure (MCP server sources, runner and
grading scripts, vendored packages, app state) is never listed. A name alone
never makes a folder infrastructure: `tests/`, `runner/`, `grading/` ... count
only inside an application stack or as a document-free folder directly in a
root. A folder holding an app stack is reported as one line (its `files/`
overlay documents are project documents and are listed);
`state.meta["infra_dirs"]` records the hidden folders and
`state.meta["infra_guard_dirs"]` the evaluation folders no tool may read.
"""

from __future__ import annotations

import asyncio
import collections
import difflib
import json
import posixpath
import re
import shlex
import time
from typing import Any

from harness.tooling import READ, ToolResult, ToolSpec, params

try:
  import taskbridge
  _Cancelled = taskbridge.Cancelled
except Exception:  # pylint: disable=broad-exception-caught
  class _Cancelled(Exception):  # type: ignore[no-redef]
    """Stand-in when taskbridge is not importable (never raised)."""

# ---------------------------------------------------------------- constants

FIND_DEPTH = 6
FIND_LIMIT = 5000
STATE_FILE_ROWS = 1200  # file rows kept in state.meta["inventory"]
DEFAULT_MAX_CHARS = 9000
FULL_MAX_CHARS = 24000
LARGE_FILE = 20 << 20
SCRIPT_BUDGET = 60_000  # bytes of one follow-up script (bash -c argument limit is 128 KB)
SECONDARY_MAX_FILES = 400  # a root nobody named ($HOME, /data ...) with more files than this is checked for noise
BULK_FOLDERS = 12  # a folder with this many sub-folders ...
BULK_FILES = 200  # ... and this many files below it is shown as one subtree line
BIG_FOLDER = 40  # a folder with more files than this shows only its first few

# Command-line tools worth knowing about. The first group is always reported
# (present or absent); the second only when present.
KEY_TOOLS = (
    "python3", "pip", "node", "java", "libreoffice", "soffice", "pdftotext", "pdftoppm",
    "unzip", "zip", "tar", "7z", "jq", "git", "gcc", "make", "gs", "convert", "tesseract",
    "ogr2ogr", "octave", "R", "awk", "sed", "bc",
)
MORE_TOOLS = ("python", "pip3", "sha256sum", "md5sum", "od", "file", "timeout", "pandoc",
              "mutool", "qpdf", "freecadcmd", "FreeCADCmd")
PY_MODULES = ("numpy", "pandas", "openpyxl", "scipy", "ezdxf", "ifcopenshell", "reportlab",
              "docx", "fitz", "shapely", "matplotlib", "yaml", "lxml")

WELL_KNOWN_ROOTS = ("/filesystem", "/app", "/data", "/workspace", "/mnt/data")
# Never a root, nor anything below them.
SYSTEM_DIRS = ("/bin", "/sbin", "/usr", "/lib", "/lib32", "/lib64", "/libx32", "/etc", "/proc",
               "/sys", "/dev", "/var", "/run", "/boot", "/snap", "/nix")
# Never a root themselves (too broad), though a folder below them can be.
SHALLOW_DIRS = ("/", "/tmp", "/home", "/mnt", "/opt", "/media", "/srv", "/root")

# Folders that are not entered. JUNK: tooling noise. INFRA: evaluation and
# application infrastructure, which must never be listed, read or surfaced.
JUNK_DIRS = frozenset((
    ".git", ".svn", ".hg", "node_modules", "__pycache__", ".venv", "venv", ".tox",
    "site-packages", "dist-packages", ".mypy_cache", ".pytest_cache", ".ipynb_checkpoints",
    ".cache", ".npm", ".local", ".config", "lost+found",
))
# Always infrastructure (distinctive names): not entered.
INFRA_DIRS = frozenset(("mcp_servers", ".apps_data"))
# Infrastructure only by place: inside an application stack, or a document-free
# folder directly in a root. A project folder may well be called "Tests" or "Grading".
MAYBE_INFRA_DIRS = frozenset(("runner", "helpers", "tests", "grading", "grader", "verifier"))
PRUNE_NAMES = tuple(sorted(JUNK_DIRS | INFRA_DIRS))
# Build and deployment files: never project documents.
INFRA_FILES = frozenset((
    "uv.lock", "pyproject.toml", "docker-compose.yml", "docker-compose.yaml", "dockerfile",
    "network_policy.json", "required_secrets.txt", ".dockerignore", "mcp.json", "webapps.json",
    "start.sh", "snapshot.sh",
))
APP_MARKERS = ("mcp.json", "webapps.json")
APP_HINTS = ("start.sh",) + APP_MARKERS  # a folder holding one of these (or mcp_servers/) is app-like
PLACEHOLDERS = frozenset((".keep", ".gitkeep", ".placeholder", ".empty", ".gitignore"))

_FAMILIES = {
    "pdf": "pdf",
    "sheet": "xlsx xlsm xls xlsb xltx xltm xlt ods csv tsv",
    "drawing": "dxf dwg dgn svg dwf",
    "model": "ifc ifczip rvt rfa fcstd step stp iges igs stl obj brep skp nwd nwc 3dm idf osm gbxml inp",
    "doc": "docx doc dotx dotm dot odt rtf pptx ppt potx odp html htm",
    "text": "md txt rst log sec ies tex text",
    "data": "json xml yaml yml toml geojson kml kmz shp dbf shx prj gpkg sqlite db parquet h5 hdf5"
            " nc mat ini cfg epw ics dat",
    "image": "png jpg jpeg tif tiff bmp gif webp",
    "email": "eml msg mbox pst",
    "archive": "zip 7z tar gz tgz bz2 xz rar",
    "code": "py js ts tsx jsx c cc cpp cxx h hh hpp java m r sh bat ps1 ipynb sql f f90 go rs css"
            " lua pl rb cs j2 lock",
    "pointcloud": "ply las laz e57 pcd xyz pts",
}
EXT_FAMILY = {"." + e: fam for fam, exts in _FAMILIES.items() for e in exts.split()}
TEXT_NAMES = frozenset((
    "readme", "license", "licence", "notice", "makefile", "sha256sums", "md5sums", "sha1sums",
    "changelog", "authors", "copying", "controldict", "fvschemes", "fvsolution", "blockmeshdict",
))
# What `harness.tools.readers.kind_of` may answer, mapped to the families here.
_KIND_FAMILY = {
    "pdf": "pdf", "sheet": "sheet", "csv": "sheet", "docx": "doc", "pptx": "doc", "odt": "doc",
    "html": "doc", "dxf": "drawing", "dwg": "drawing", "svg": "drawing", "ifc": "model",
    "fcstd": "model", "xml": "data", "data": "data", "email": "email", "archive": "archive",
    "cloud": "pointcloud", "image": "image", "text": "text",
}
# Families that count as project documents inside an application tree's `files/`.
OVERLAY_FAMILIES = frozenset(("pdf", "sheet", "doc", "text", "email", "drawing", "model", "image"))
DOC_FAMILIES = OVERLAY_FAMILIES
FAMILY_ORDER = ("pdf", "sheet", "doc", "drawing", "model", "text", "data", "image", "email",
                "pointcloud", "archive", "code", "other")

# First bytes (hex) a file of that extension normally starts with.
_ZIP, _OLE = ("504b0304", "504b0506", "504b0708"), ("d0cf11e0",)
MAGIC = {
    ".pdf": ("25504446",), ".xlsx": _ZIP, ".xlsm": _ZIP, ".docx": _ZIP, ".pptx": _ZIP,
    ".dotx": _ZIP, ".xltx": _ZIP, ".zip": _ZIP, ".fcstd": _ZIP, ".ods": _ZIP, ".odt": _ZIP,
    ".kmz": _ZIP, ".ifczip": _ZIP, ".xls": _OLE, ".doc": _OLE, ".ppt": _OLE, ".msg": _OLE,
    ".png": ("89504e47",), ".jpg": ("ffd8ff",), ".jpeg": ("ffd8ff",), ".gif": ("47494638",),
    ".tif": ("49492a00", "4d4d002a"), ".tiff": ("49492a00", "4d4d002a"), ".bmp": ("424d",),
    ".ifc": ("49534f2d",), ".ply": ("706c79",), ".dwg": ("41433130",), ".7z": ("377abcaf",),
    ".gz": ("1f8b",), ".tgz": ("1f8b",),
}
LFS_POINTER = "76657273696f6e20"  # "version " : a git-lfs pointer instead of the file

# Folder-name vocabulary (lower-case alphabetic tokens of one path component).
OUTPUT_TOKENS = frozenset(("output", "outputs", "out", "deliverable", "deliverables", "submission",
                           "submissions", "results", "result"))
# Names that are an output folder only beside a brief or templates, or when the brief points there.
WEAK_OUTPUT_TOKENS = frozenset(("out", "results", "result", "submission", "submissions"))
OUTPUT_MAX_DEPTH = 2
TEMPLATE_TOKENS = frozenset(("template", "templates"))
LIBRARY_TOKENS = frozenset(("library", "libraries", "standards", "codes", "references",
                            "reference", "criteria", "regulations"))
SUPERSEDED_TOKENS = frozenset(("superseded", "archive", "archived", "archives", "obsolete", "void",
                               "old", "withdrawn", "cancelled", "canceled", "backup", "deprecated",
                               "previous", "legacy", "history", "historical"))
CORR_TOKENS = frozenset(("correspondence", "emails", "email", "mail", "letters", "transmittals",
                         "rfi", "rfis", "minutes", "meetings", "meeting", "memos", "comments"))


def _word(pattern: str, flags: int = re.I) -> re.Pattern:
  return re.compile(r"(?<![A-Za-z])(?:" + pattern + r")(?![A-Za-z])", flags)


# "supersedes" names the NEW document: only the past participle marks the old one.
RE_SUP_STRONG = _word(r"superseded|obsolete|cancell?ed|withdrawn|deprecated|rescinded")
RE_VOID = _word(r"VOID", 0)
# Weak words are ordinary English too ("Old Mill Road", "Backup Generator"): see _status.
RE_SUP_WEAK = _word(r"old|void|voided|backup|bak|previous|prev|legacy|outdated|archived?|copy|replaced")
RE_DRAFT = _word(
    r"draft|prelim(?:inary)?|check[ _-]?print|wip|work[ _-]in[ _-]progress|"
    r"for[ _-]review|for[ _-]comments?|for[ _-]information|for[ _-]approval|"
    r"not[ _-]for[ _-]construction|nfc")
RE_DRAFT_WEAK = _word(r"interim|partial|markup|redline")
RE_PCT = re.compile(r"(?<![A-Za-z0-9])(\d{2,3})[ _-]?(?:pct|percent|%)(?![A-Za-z])", re.I)
RE_ISSUED = _word(
    r"issued[ _-]for[ _-]construction|for[ _-]construction|approved|approval|final|current|"
    r"revised|executed|signed|as[ _-]?builts?|record|recorded|accepted|acceptance|certified|"
    r"stamped|sealed")
RE_IFC_TOKEN = _word(r"IFC", 0)
RE_ORIGINAL = _word(r"original|orig")
RE_CHANGE = re.compile(
    r"(?<![A-Za-z])(change|chg|amd|amdt|amendment|mod|modification)[ _.\-]?(\d{1,4})(?![A-Za-z0-9])",
    re.I)
AMEND_WORDS = frozenset(("amd", "amdt", "amendment", "mod", "modification"))
RE_YEAR_CHANGE = re.compile(r"(?<=(?:19|20)\d\d[ _.\-])C(\d{1,2})(?![A-Za-z0-9])")
RE_ADDENDUM = _word(
    r"addendum|addenda|add[ _-]\d+|bulletin|errata|erratum|supplement|change[ _-]order|variation")
RE_SCOPE = re.compile(r"other[ _-]scope|other[ _-]agenc(?:y|ies)|other[ _-]discipline|by[ _-]others", re.I)
RE_EXCERPT = _word(r"excerpt|extract")
# Rev A, REV_C, revD, RevAA (two upper-case letters), Rev 1, Rev 1.2; not "Revit".
RE_REV = re.compile(
    r"(?<![A-Za-z])rev(?:ision)?[ _.\-]*(?!it(?![A-Za-z0-9]))"
    r"((?-i:[A-Z]{2})|[A-Za-z]|\d{1,3}(?:\.\d{1,2})?)(?![A-Za-z0-9])", re.I)
# _R10 / _P01 suffix codes; never after a hyphen or a space (LP-R1, Reactor R1, Pump P-101 are tags).
RE_R_NUM = re.compile(r"(?<=_)([RP])(\d{1,2})(?=$|[_.])")
# v2, V2.1, ver 3, version_4; a bare V with a separator is a tag or a unit (V-101, 480 V 3ph).
RE_VER = re.compile(
    r"(?<![A-Za-z0-9])(?:v|ver[ _.\-]*|version[ _.\-]*)(\d{1,3})(?:\.(\d{1,3}))?(?![A-Za-z0-9])", re.I)
RE_DATE_ISO = re.compile(r"(?<!\d)((?:19|20)\d{2})[-_.](0[1-9]|1[0-2])[-_.](0[1-9]|[12]\d|3[01])(?!\d)")
RE_DATE_YMD = re.compile(r"(?<!\d)((?:19|20)\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])(?!\d)")
RE_DATE_MDY = re.compile(r"(?<!\d)(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])((?:19|20)\d{2})(?!\d)")
RE_YEAR = re.compile(r"(?<![A-Za-z0-9])((?:19|20)\d{2})(?![A-Za-z0-9])")
# "template" as a word or a CamelCase part; never inside another word ("Contemplated").
RE_TEMPLATE = re.compile(r"(?:(?<![A-Za-z])(?:[Tt]emplate|TEMPLATE)|(?<=[a-z])Template)(?:s|S)?(?![a-z])")
RE_FORM = _word(r"form|proforma|pro[ _-]forma|skeleton|stub|boilerplate")
RE_EXAMPLE = _word(r"example|sample|exemplar|specimen")
RE_BRIEF = re.compile(
    r"^(?:task|tasks|instructions?|brief|assignment|scope|statement[ _-]of[ _-]work|sow)"
    r"(?:[ _\-.].*)?$", re.I)
RE_INDEX = _word(
    r"index|register|transmittal|drawing[ _-]?list|document[ _-]?list|doc[ _-]?list|"
    r"sheet[ _-]?list|issue[ _-]?sheet|manifest")
RE_CORR = _word(
    r"transmittal|rfis?|letter|memo|memorandum|minutes|meeting|comments?|e-?mail|"
    r"correspondence|notice|ncr")
RE_LOG = _word(r"logs?|logbook|diary|journal")
RE_CHECKSUM = re.compile(r"^(?:sha256sums?|sha256sum|checksums?)(?:\.txt)?$|\.sha256$", re.I)

TEMPLATE_EXTS = frozenset((".dotx", ".dotm", ".dot", ".xltx", ".xltm", ".xlt", ".potx"))

# ---------------------------------------------------------------- small helpers


def _q(text: Any) -> str:
  return shlex.quote(str(text))


def _norm(path: str) -> str:
  path = posixpath.normpath(str(path or "/"))
  return "/" if path in ("", ".", "//") else path


def _under(path: str, root: str) -> bool:
  return path == root or path.startswith(root.rstrip("/") + "/")


def _rel(path: str, root: str) -> str:
  if path == root:
    return ""
  return path[len(root.rstrip("/")) + 1:]


def _sz(n: Any) -> str:
  """Short size: 812B, 17K, 1.2M, 54M."""
  if not isinstance(n, (int, float)) or n < 0:
    return "?"
  if n < 1000:
    return f"{int(n)}B"
  for unit, div in (("K", 1 << 10), ("M", 1 << 20), ("G", 1 << 30)):
    v = n / div
    if v < 999.5 or unit == "G":
      return f"{v:.1f}{unit}" if v < 9.95 else f"{v:.0f}{unit}"
  return "?"


def _day(mtime: Any) -> str:
  try:
    return time.strftime("%Y-%m-%d", time.gmtime(int(mtime))) if mtime else ""
  except (ValueError, OverflowError, OSError):
    return ""


def _short(path: str, workdir: str) -> str:
  """A path as the report writes it: relative to the workdir when below it."""
  if not workdir or workdir == "/":
    return path
  if path == workdir:
    return "."
  return _rel(path, workdir) if _under(path, workdir) else path


def _files(n: int) -> str:
  return f"{n} file" if n == 1 else f"{n} files"


def _cap(items: list, n: int) -> tuple:
  return items[:n], max(0, len(items) - n)


async def _gather(*coros) -> list:
  """`asyncio.gather` that cancels and reaps the siblings when one of them fails."""
  tasks = [asyncio.ensure_future(c) for c in coros]
  try:
    return list(await asyncio.gather(*tasks))
  except BaseException:
    for t in tasks:
      if not t.done():
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    raise


def _remaining(deadline: float, cap: float, floor: float = 3.0) -> int:
  return int(max(floor, min(cap, deadline - time.monotonic())))


def _exc(exc: BaseException) -> str:
  return f"{type(exc).__name__}: {str(exc)[:160]}"


def split_ext(name: str) -> tuple:
  """(stem, ext) on the LAST dot only; the extension is lower-cased."""
  low = name.lower()
  if low.endswith(".schema.json"):
    return name[:-12], ".schema.json"
  if low.endswith(".tar.gz"):
    return name[:-7], ".tar.gz"
  dot = name.rfind(".")
  if dot <= 0 or dot == len(name) - 1 or len(name) - dot > 10:
    return name, ""
  return name[:dot], low[dot:]


def family_of(name: str) -> str:
  """Format family of a file, from its name alone."""
  stem, ext = split_ext(posixpath.basename(name))
  if ext == ".schema.json":
    return "data"
  if ext == ".tar.gz":
    return "archive"
  fam = EXT_FAMILY.get(ext)
  if fam:
    return fam
  if not ext:
    return "text" if stem.lower() in TEXT_NAMES else "other"
  try:  # an extension unknown here: ask the reading layer, when it is there
    from harness.tools import readers  # pylint: disable=import-outside-toplevel
    return _KIND_FAMILY.get(str(readers.kind_of(name)), "other")
  except Exception:  # pylint: disable=broad-exception-caught
    return "other"


def _tokens(component: str) -> set:
  return {t for t in re.split(r"[^a-z]+", component.lower()) if t}


# ---------------------------------------------------------------- capability probe


def capability_script(workdir: str, extra_dirs: tuple | list = (), candidates: tuple | list = ()) -> str:
  """Plain POSIX sh: one `@@<TAB>key<TAB>value...` line per fact. Needs no python."""
  tools = " ".join(KEY_TOOLS + MORE_TOOLS)
  dirs = " ".join(_q(d) for d in dict.fromkeys([workdir, "/tmp", *extra_dirs]) if d)
  lines = [
      "p() { printf '@@\\t%s\\t%s\\n' \"$1\" \"$2\"; }",
      "p3() { printf '@@\\t%s\\t%s\\t%s\\n' \"$1\" \"$2\" \"$3\"; }",
      f"WD={_q(workdir)}",
      'p uname "$(uname -a 2>/dev/null)"',
      'p id "$(id 2>/dev/null)"',
      'p pwd "$(pwd 2>/dev/null)"',
      'p home "${HOME:-}"',
      'p real "$(cd "$WD" 2>/dev/null && pwd -P)"',
      'p shell "$(readlink "/proc/$$/exe" 2>/dev/null || echo "${SHELL:-sh}")"',
      'p bash "${BASH_VERSION:-}"',
      'p os "$( (. /etc/os-release 2>/dev/null; printf %s "${PRETTY_NAME:-}") )"',
      'p coreutils "$( (ls --version 2>/dev/null || busybox 2>&1) | head -n 1)"',
      f'for t in {tools}; do x=$(command -v "$t" 2>/dev/null) && p3 tool "$t" "$x"; done',
      'command -v python3 >/dev/null 2>&1 && p3 ver python3 "$(python3 --version 2>&1 | head -n 1)"',
      'command -v python >/dev/null 2>&1 && p3 ver python "$(python --version 2>&1 | head -n 1)"',
      'command -v node >/dev/null 2>&1 && p3 ver node "$(node --version 2>&1 | head -n 1)"',
      'p nproc "$(nproc 2>/dev/null || getconf _NPROCESSORS_ONLN 2>/dev/null'
      ' || grep -c "^processor" /proc/cpuinfo 2>/dev/null)"',
      'p mem_total_kb "$(grep "^MemTotal:" /proc/meminfo 2>/dev/null | tr -dc 0-9)"',
      'p mem_avail_kb "$(grep "^MemAvailable:" /proc/meminfo 2>/dev/null | tr -dc 0-9)"',
      'p mem_limit "$(cat /sys/fs/cgroup/memory.max 2>/dev/null'
      ' || cat /sys/fs/cgroup/memory/memory.limit_in_bytes 2>/dev/null)"',
      'p cpu_limit "$(cat /sys/fs/cgroup/cpu.max 2>/dev/null)"',
      f'for d in {dirs}; do if [ -d "$d" ]; then'
      ' p3 df "$d" "$(df -Pk "$d" 2>/dev/null | tail -n 1)";'
      ' if [ -w "$d" ]; then p3 w "$d" 1; else p3 w "$d" 0; fi; fi; done',
  ]
  cands = [c for c in dict.fromkeys(candidates) if c]
  if cands:
    lines.append(
        "for c in " + " ".join(_q(c) for c in cands) + ' "${HOME:-/}"; do'
        ' if [ -d "$c" ]; then p3 path d "$c"; elif [ -e "$c" ]; then p3 path f "$c";'
        ' else q=$c; while [ "$q" != "/" ] && [ "$q" != "." ] && [ ! -e "$q" ]; do q=$(dirname "$q"); done;'
        " printf '@@\\tpath\\t-\\t%s\\t%s\\n' \"$c\" \"$q\"; fi; done")
  lines.append("p end 1")
  return "\n".join(lines)


def python_probe_script() -> str:
  """One python process importing each library in its own try/except."""
  mods = ", ".join(f'"{m}"' for m in PY_MODULES)
  code = (
      "import sys\n"
      'sys.stdout.write("@@\\tpyexe\\t" + sys.executable + "\\t" + sys.version.split()[0] + "\\n")\n'
      f"for name in ({mods}):\n"
      "    try:\n"
      "        m = __import__(name)\n"
      '        v = ""\n'
      '        for a in ("__version__", "version", "VersionBind", "Version"):\n'
      "            x = getattr(m, a, None)\n"
      "            if isinstance(x, str) and x:\n"
      "                v = x\n"
      "                break\n"
      '        sys.stdout.write("@@\\tpymod\\t" + name + "\\t1\\t" + v + "\\n")\n'
      "    except Exception as e:\n"
      '        sys.stdout.write("@@\\tpymod\\t" + name + "\\t0\\t" + type(e).__name__ + "\\n")\n'
      "    sys.stdout.flush()\n")
  return (
      "PY=$(command -v python3 2>/dev/null || command -v python 2>/dev/null)\n"
      'if [ -n "$PY" ]; then "$PY" -c ' + _q(code) + " 2>/dev/null; "
      "else printf '@@\\tnopython\\t1\\n'; fi\n"
      "printf '@@\\tpyend\\t1\\n'")


def _records(output: str) -> list:
  out = []
  for line in (output or "").splitlines():
    if line.startswith("@@\t"):
      out.append(line.rstrip("\r").split("\t")[1:])
  return out


def _mb(kb: Any) -> int | None:
  try:
    return int(kb) // 1024
  except (TypeError, ValueError):
    return None


def parse_capabilities(sys_out: str, py_out: str = "") -> tuple:
  """-> (capabilities dict, {candidate path: ("d"|"f"|"-", nearest existing ancestor)})."""
  caps: dict = {"ok": False, "tools": {}, "versions": {}, "disk": {}, "writable": {},
                "python": None, "python_modules": {}, "python_missing": {}}
  paths: dict = {}
  for rec in _records(sys_out):
    key, vals = rec[0], rec[1:]
    val = vals[0].strip() if vals else ""
    if key in ("uname", "id", "pwd", "home", "real", "shell", "os", "coreutils", "bash"):
      caps[key] = val[:200]
    elif key == "tool" and len(vals) >= 2:
      caps["tools"][vals[0]] = vals[1].strip()
    elif key == "ver" and len(vals) >= 2:
      m = re.search(r"\d+(?:\.\d+)+", vals[1])
      caps["versions"][vals[0]] = m.group(0) if m else vals[1].strip()[:40]
    elif key == "nproc":
      m = re.search(r"\d+", val)
      caps["cpus"] = int(m.group(0)) if m else None
    elif key == "mem_total_kb":
      caps["mem_total_mb"] = _mb(val)
    elif key == "mem_avail_kb":
      caps["mem_avail_mb"] = _mb(val)
    elif key == "mem_limit":
      if val.isdigit() and int(val) < (1 << 50):
        caps["mem_limit_mb"] = int(val) >> 20
    elif key == "cpu_limit":
      parts = val.split()
      if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit() and int(parts[1]) > 0:
        caps["cpu_limit"] = round(int(parts[0]) / int(parts[1]), 2)
    elif key == "df" and len(vals) >= 2:
      cols = vals[1].split()
      if len(cols) >= 4 and cols[-3].isdigit():  # ... 1024-blocks used available capacity mount
        caps["disk"][vals[0]] = {"free_mb": int(cols[-3]) // 1024}
    elif key == "w" and len(vals) >= 2:
      caps["writable"][vals[0]] = vals[1].strip() == "1"
    elif key == "path" and len(vals) >= 2:
      paths[vals[1]] = (vals[0], vals[2] if len(vals) > 2 else "")
    elif key == "end":
      caps["ok"] = True
  have = caps["tools"]
  caps["missing_tools"] = [
      t for t in KEY_TOOLS
      if t not in have and not (t in ("libreoffice", "soffice") and ("libreoffice" in have or "soffice" in have))]
  m = re.search(r"uid=(\d+)", caps.get("id", ""))
  caps["uid"] = int(m.group(1)) if m else None
  py_seen = False
  for rec in _records(py_out):
    key, vals = rec[0], rec[1:]
    if key == "pyexe" and len(vals) >= 2:
      caps["python"] = {"exe": vals[0], "version": vals[1].strip()}
      py_seen = True
    elif key == "pymod" and len(vals) >= 2:
      if vals[1] == "1":
        caps["python_modules"][vals[0]] = (vals[2].strip() if len(vals) > 2 else "")[:20]
      else:
        caps["python_missing"][vals[0]] = (vals[2].strip() if len(vals) > 2 else "")[:40]
    elif key in ("nopython", "pyend"):
      py_seen = True
  if caps["python"] is None and py_seen:
    caps["python"] = False  # probed: no python in the task container
  if caps["python"] is None and caps["ok"]:
    caps["python"] = False if not ("python3" in have or "python" in have) else None
  return caps, paths


# ---------------------------------------------------------------- mentions in the brief

_EXT_ALT = "|".join(sorted({e[1:] for e in EXT_FAMILY} | {"schema.json"}, key=len, reverse=True))
_RE_QUOTED = re.compile(r"`([^`\n]{2,240})`|\"([^\"\n]{2,240})\"|“([^”\n]{2,240})”|(?<![A-Za-z])'([^'\n]{2,240})'(?![A-Za-z])")
_RE_ABS = re.compile(r"(?<![\w.:/~\-])(/[A-Za-z0-9_.+\-@%~()]+(?:/[A-Za-z0-9_.+\-@%~()]+)*/?)")
_RE_NAME = re.compile(
    r"(?<![\w/.\-])((?:[A-Za-z0-9_.+\-()]+/)*[A-Za-z0-9_+\-()][A-Za-z0-9_.+\-()]*\.(?:" + _EXT_ALT + r"))(?![A-Za-z0-9])",
    re.I)
_RE_PATHISH = re.compile(r"^[\w .+\-()/@%~]+$")


def extract_mentions(text: str, limit: int = 80) -> list:
  """Paths and file names a brief mentions: [{"text", "kind": abs|rel|name|dir, "pos"}]."""
  text = text or ""
  out: list = []
  seen: set = set()

  def add(value: str, kind: str, pos: int) -> None:
    value = value.strip().rstrip(".,;:")
    while value.endswith(")") and value.count(")") > value.count("("):
      value = value[:-1].rstrip(".,;:")
    if kind == "abs":
      value = _norm(value) if value != "/" else value
    if len(value) < 2 or value in seen or "://" in value or "@" in value or value.lower().startswith("www."):
      return
    if kind == "abs" and value.count("/") < 1:
      return
    seen.add(value)
    out.append({"text": value, "kind": kind, "pos": pos})

  spans: list = []
  for m in _RE_QUOTED.finditer(text):
    inner = next(g for g in m.groups() if g is not None).strip()
    if not _RE_PATHISH.match(inner):
      continue
    has_ext = bool(re.search(r"\.(?:" + _EXT_ALT + r")$", inner, re.I))
    if inner.startswith("/") and len(inner) > 1:
      add(inner, "abs", m.start() + 1)
    elif has_ext:
      add(inner, "rel" if "/" in inner else "name", m.start() + 1)
    elif "/" in inner and " / " not in inner:
      add(inner.rstrip("/"), "dir", m.start() + 1)
    else:
      continue
    spans.append(m.span())
  for a, b in spans:  # a quoted path is taken whole: do not also match its pieces
    text = text[:a] + " " * (b - a) + text[b:]
  for m in _RE_ABS.finditer(text):
    add(m.group(1), "abs", m.start(1))
  for m in _RE_NAME.finditer(text):
    value = m.group(1)
    if text[max(0, m.start(1) - 1):m.start(1)] == "/":
      continue  # the tail of an absolute path already taken
    add(value, "rel" if "/" in value else "name", m.start(1))
  return out[:limit]


# ---------------------------------------------------------------- roots


def _is_system(path: str) -> bool:
  return any(_under(path, s) for s in SYSTEM_DIRS)


def choose_roots(workdir: str, mentions: list, path_info: dict, home: str, task_workdir: str) -> list:
  """-> [{"path", "why"}], workdir first; nested roots are folded into their parent."""
  cands: list = [(workdir, "workdir")]
  for m in mentions:
    if m["kind"] != "abs":
      continue
    kind, anc = path_info.get(m["text"], ("?", ""))
    if kind == "d":
      cands.append((m["text"], "named in the brief"))
      parent = posixpath.dirname(m["text"])
      if parent.count("/") >= 2 or parent in WELL_KNOWN_ROOTS:
        cands.append((parent, "parent of a path named in the brief"))
    elif kind == "f":
      cands.append((posixpath.dirname(m["text"]), "holds a file named in the brief"))
    elif kind == "-" and anc and anc.count("/") >= 2:
      cands.append((anc, "nearest existing folder of a path named in the brief"))
  for p in WELL_KNOWN_ROOTS:
    if path_info.get(p, ("?",))[0] == "d":
      cands.append((p, "well-known folder"))
  if home and path_info.get(home, ("?",))[0] == "d":
    cands.append((home, "$HOME"))
  roots: list = []
  for path, why in cands:
    path = _norm(path)
    if path != workdir:
      if path in SHALLOW_DIRS and why != "$HOME":
        continue
      if path == "/" or _is_system(path):
        continue
    if task_workdir and _under(path, task_workdir):
      continue
    if any(r["path"] == path for r in roots):
      continue
    roots.append({"path": path, "why": why})
  kept: list = []
  for r in roots:
    outer = [o for o in roots if o is not r and _under(r["path"], o["path"])]
    # a nested root is listed on its own only when the outer listing cannot reach its depth
    if r["path"] != workdir and outer and all(_rel(r["path"], o["path"]).count("/") + 1 < FIND_DEPTH - 2 for o in outer):
      continue
    kept.append(r)
  return kept


# ---------------------------------------------------------------- listing and filtering


async def _find(ctx, root: str, deadline: float, depth: int | None = None, limit: int | None = None) -> tuple:
  """-> (entries, truncated, error). Never raises for an ordinary failure."""
  depth = FIND_DEPTH if depth is None else depth
  limit = FIND_LIMIT if limit is None else limit
  finder = getattr(ctx.io, "find", None)
  if finder is None:
    return [], False, "no find"
  wait = _remaining(deadline, 90)
  try:
    try:
      result = await asyncio.wait_for(finder(root, max_depth=depth, limit=limit, prune=PRUNE_NAMES), wait)
    except TypeError:  # a TaskIO without `prune`
      result = await asyncio.wait_for(finder(root, max_depth=depth, limit=limit), wait)
  except _Cancelled:
    raise
  except asyncio.TimeoutError:
    return [], False, "listing timed out"
  except Exception as exc:  # pylint: disable=broad-exception-caught
    return [], False, _exc(exc)
  entries = [e for e in (result or []) if isinstance(e, dict) and isinstance(e.get("path"), str)]
  truncated = bool(getattr(result, "truncated", len(entries) >= limit))
  return entries, truncated, str(getattr(result, "error", "") or "")


def filter_entries(entries: list, root: str, task_workdir: str = "") -> dict:
  """Drops junk and infrastructure; -> {"files", "dirs", "infra", "guard", "apps", "deep"}.

  files/dirs are entry dicts with normalised absolute paths. `apps` are the
  application-stack folders (a folder, never `root` itself, holding `start.sh`
  with an `mcp.json`/`webapps.json`, or an `mcp_servers/` folder): only their `files/`
  overlay documents are listed. `infra` lists the hidden infrastructure
  folders; `guard` the subset that is evaluation tooling (runner, tests,
  grading ...) no tool should read. A MAYBE_INFRA_DIRS name is infrastructure
  only inside an app-like folder, or directly in `root` when it holds no
  document-family file.
  """
  norm: list = []
  for e in entries:
    path = e["path"] if e["path"].startswith("/") else posixpath.join(root, e["path"])
    path = _norm(path)
    if path == root or not _under(path, root):
      continue
    norm.append({"path": path, "size": e.get("size") if isinstance(e.get("size"), int) else -1,
                 "mtime": e.get("mtime") if isinstance(e.get("mtime"), int) else 0,
                 "type": e.get("type") if e.get("type") in ("f", "d", "l") else "o"})
  by_dir: dict = collections.defaultdict(set)
  subdirs: dict = collections.defaultdict(set)
  doc_dirs: set = set()
  for e in norm:
    parent, name = posixpath.dirname(e["path"]), posixpath.basename(e["path"]).lower()
    if e["type"] == "d":
      subdirs[parent].add(name)
      continue
    by_dir[parent].add(name)
    if family_of(name) in DOC_FAMILIES and name not in PLACEHOLDERS:
      d = parent
      while _under(d, root) and d not in doc_dirs:
        doc_dirs.add(d)
        if d == root:
          break
        d = posixpath.dirname(d)

  def app_like(d: str) -> bool:
    return bool(by_dir.get(d, set()) & set(APP_HINTS)) or "mcp_servers" in subdirs.get(d, set())

  def plain(d: str) -> bool:  # no hidden or junk folder on the way
    return not any(c.startswith(".") or c.lower() in JUNK_DIRS for c in _rel(d, root).split("/"))

  apps = sorted(d for d in set(by_dir) | set(subdirs)
                if d != root and _under(d, root) and plain(d)
                and (("start.sh" in by_dir.get(d, set()) and by_dir.get(d, set()) & set(APP_MARKERS))
                     or "mcp_servers" in subdirs.get(d, set())))
  venvs = [d for d, names in by_dir.items() if "pyvenv.cfg" in names and d != root]
  infra: set = set()
  guard: set = set()
  files, dirs, deep = [], [], []
  for e in norm:
    path = e["path"]
    if task_workdir and _under(path, task_workdir):
      continue
    comps = _rel(path, root).split("/")
    dir_comps = comps if e["type"] == "d" else comps[:-1]
    drop = False
    for i, c in enumerate(dir_comps):
      low = c.lower()
      here = posixpath.join(root, *dir_comps[:i + 1])
      if low in INFRA_DIRS:
        infra.add(here)
        drop = True
      elif low in JUNK_DIRS or (c.startswith(".") and len(c) > 1):
        drop = True
      elif low in MAYBE_INFRA_DIRS and (app_like(posixpath.dirname(here))
                                        or (i == 0 and here not in doc_dirs)):
        infra.add(here)
        guard.add(here)
        drop = True
      if drop:
        break
    if drop:
      continue
    if any(_under(path, v) for v in venvs):
      continue
    app = next((a for a in apps if _under(path, a)), None)
    if app is not None:
      inner = _rel(path, app).split("/") if path != app else []
      if e["type"] == "d":
        if len(inner) == 1 and inner[0].lower() != "files":
          infra.add(path)  # the app's own folders; `files/` holds overlay documents
        continue
      if "files" not in [c.lower() for c in inner[:-1]]:
        continue
      if family_of(comps[-1]) not in OVERLAY_FAMILIES:
        continue
      e["overlay"] = True
    name = comps[-1]
    if e["type"] == "d":
      dirs.append(e)
      if len(comps) >= FIND_DEPTH:
        deep.append(path)
      continue
    low = name.lower()
    if low in INFRA_FILES or (low.startswith(".") and low not in PLACEHOLDERS):
      continue  # build files and hidden files are not project documents
    files.append(e)
  return {"files": files, "dirs": dirs, "infra": sorted(infra), "guard": sorted(guard), "apps": apps,
          "deep": deep}


def find_duplicate_trees(files: list, min_files: int = 3, near: list | None = None) -> list:
  """A folder stored twice: a child folder repeating everything else in its parent.

  -> [{"copy": child, "of": parent, "n": files}], outermost first. When `near`
  is a list, a child that matches except for parent files whose copy would lie
  beyond the listing depth (rows carry "root") is appended to it as
  {"copy", "of", "inner": {(rel, size)}, "outer": {...}} so the caller can
  list the child in full and compare again.
  """
  by_dir: dict = collections.defaultdict(list)
  for f in files:
    by_dir[posixpath.dirname(f["path"])].append(f)
  all_dirs: set = set()
  for d in by_dir:
    while d and d != "/":
      all_dirs.add(d)
      d = posixpath.dirname(d)
  children: dict = collections.defaultdict(list)
  for d in all_dirs:
    children[posixpath.dirname(d)].append(d)
  found: list = []
  for parent in sorted(all_dirs, key=lambda d: (d.count("/"), d)):
    if any(_under(parent, x["copy"]) for x in found):
      continue
    under = [f for f in files if _under(f["path"], parent) and f["path"] != parent]
    if len(under) < 2 * min_files:
      continue
    kids = sorted(children.get(parent, ()), key=lambda c: (posixpath.basename(c) != posixpath.basename(parent), c))
    for child in kids:
      inner = {(_rel(f["path"], child), f["size"]) for f in under if _under(f["path"], child)}
      outer = {(_rel(f["path"], parent), f["size"]) for f in under if not _under(f["path"], child)}
      if len(inner) >= min_files and inner == outer:
        found.append({"copy": child, "of": parent, "n": len(inner)})
        break
      if near is not None and len(inner) >= min_files and inner < outer:
        roots = {f.get("root") for f in under}
        root = next(iter(roots)) if len(roots) == 1 else None
        if root and all(_rel(child, root).count("/") + 1 + rel.count("/") + 1 > FIND_DEPTH
                        for rel, _ in outer - inner):
          near.append({"copy": child, "of": parent, "inner": inner, "outer": outer})
  return found


# ---------------------------------------------------------------- classification


def _dir_roles(rel_dir: str) -> list:
  """Roles a file inherits from its folders: [(role, component)]."""
  out = []
  for comp in [c for c in rel_dir.split("/") if c]:
    toks = _tokens(comp)
    if not toks:
      continue
    if toks & TEMPLATE_TOKENS or toks == {"forms"}:
      out.append(("template", comp))
    if len(toks) == 1 and toks & OUTPUT_TOKENS:
      out.append(("output", comp))
    if toks & SUPERSEDED_TOKENS:
      out.append(("superseded", comp))
    elif "current" in toks:
      out.append(("issued", comp))
    elif toks & {"draft", "drafts", "wip"}:
      out.append(("draft", comp))
    elif {"as", "builts"} <= toks or {"as", "built"} <= toks or "asbuilt" in toks or "record" in toks:
      out.append(("issued", comp))
    if toks & LIBRARY_TOKENS:
      out.append(("library", comp))
    if toks & CORR_TOKENS:
      out.append(("correspondence", comp))
    if RE_SCOPE.search(comp):
      out.append(("scope", comp))
  return out


def _as_status(stem: str, m: re.Match | None) -> bool:
  """A weak status word counts only where a status sits: not as the adjective of the next word.

  "Spec_old", "Report - Copy", "Plan (final)", "old_layout", "Copy of Plan" are statuses;
  "Old Mill Road", "Final Grade Elevations", "IFC Model Notes" are names."""
  if m is None:
    return False
  after = stem[m.end():]
  if m.group(0).lower() == "copy" and re.match(r" +of(?![A-Za-z])", after, re.I):
    return True
  return not re.match(r" +[A-Za-z]", after)


def _status(rx: re.Pattern, stem: str) -> re.Match | None:
  return next((m for m in rx.finditer(stem) if _as_status(stem, m)), None)


def _name_date(stem: str) -> str:
  m = RE_DATE_ISO.search(stem) or RE_DATE_YMD.search(stem)
  if m:
    return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
  m = RE_DATE_MDY.search(stem)
  if m:
    return f"{m.group(3)}-{m.group(1)}-{m.group(2)}"
  m = RE_YEAR.search(stem)
  return m.group(1) if m else ""


def classify_file(row: dict, root: str) -> None:
  """Fills name, ext, family, roles, signals, rev/date tokens. Names and places only."""
  path = row["path"]
  name = posixpath.basename(path)
  stem, ext = split_ext(name)
  rel_dir = posixpath.dirname(_rel(path, root))
  roles: list = []
  signals: list = []  # (kind, exact text, "name"|"folder")

  def role(r: str) -> None:
    if r not in roles:
      roles.append(r)

  row.update({"name": name, "ext": ext, "dir": posixpath.dirname(path), "root": root,
              "family": family_of(name), "depth": (rel_dir.count("/") + 1) if rel_dir else 0})
  low = name.lower()
  for r, comp in _dir_roles(rel_dir):
    if r == "template":
      row["tpl_why"] = f"folder {comp}/"
    if r == "output":
      continue  # decided by build_inventory (place, brief, neighbours), not by the name alone
    if r in ("superseded", "draft", "issued", "scope"):
      if r in ("superseded", "draft"):
        role(r)
      signals.append((r, comp, "folder"))
    else:
      role(r)
  if row.get("overlay"):
    role("overlay")
  if row["type"] == "l":
    role("link")
  if low in PLACEHOLDERS:
    role("placeholder")
  elif row["size"] == 0:
    role("empty")
  # brief / readme / index / checksum
  if low.startswith("readme"):
    role("readme")
  elif RE_BRIEF.match(stem) and ext in ("", ".md", ".txt", ".pdf", ".docx", ".rst", ".html") and row["depth"] <= 2:
    role("brief")
  if RE_CHECKSUM.search(name) or low in ("md5sums", "sha1sums"):
    role("checksum")
  if RE_INDEX.search(stem):
    role("index")
  # template / form / example
  if RE_TEMPLATE.search(name) or ext in TEMPLATE_EXTS or ext == ".schema.json":
    role("template")
    row.setdefault("tpl_why", "schema" if ext == ".schema.json" else "name")
  if "template" in roles and "readme" in roles:
    roles.remove("template")
  if _status(RE_FORM, stem) and "template" not in roles:
    role("form")
  if RE_EXAMPLE.search(stem):
    role("example")
  # status
  m = RE_SUP_STRONG.search(stem) or RE_VOID.search(stem)
  if m:
    role("superseded")
    signals.append(("superseded", m.group(0), "name"))
  else:
    m = _status(RE_SUP_WEAK, stem)
    if m:
      role("superseded?")
      signals.append(("superseded?", m.group(0), "name"))
  m = RE_DRAFT.search(stem) or _status(RE_DRAFT_WEAK, stem)
  if m:
    role("draft")
    signals.append(("draft", m.group(0), "name"))
  pct = RE_PCT.search(stem)
  if pct:
    role("draft")
    row["pct"] = int(pct.group(1))
    signals.append(("draft", pct.group(0), "name"))
  if not (m and "construction" in m.group(0).lower()) and "template" not in roles:
    mi = _status(RE_ISSUED, stem) or (_status(RE_IFC_TOKEN, stem) if ext != ".ifc" else None)
    if mi:
      row["status_word"] = mi.group(0).lower()
      signals.append(("issued", mi.group(0), "name"))
  mo = _status(RE_ORIGINAL, stem)
  if mo:
    row["original"] = True
    signals.append(("superseded?", mo.group(0), "name"))
  mc = RE_CHANGE.search(stem)
  if mc:
    row["change"] = int(mc.group(2))
    if mc.group(1).lower() in AMEND_WORDS:
      row["amendment"] = True  # amendments / modifications add up; none replaces the base
  else:
    mc = RE_YEAR_CHANGE.search(stem)
    if mc:
      row["change"] = int(mc.group(1))
  if mc:
    signals.append(("change", mc.group(0), "name"))
  ma = RE_ADDENDUM.search(stem)
  if ma:
    signals.append(("addendum", ma.group(0), "name"))
  ms = RE_SCOPE.search(stem)
  if ms:
    signals.append(("scope", ms.group(0), "name"))
  me = RE_EXCERPT.search(stem)
  if me:
    signals.append(("excerpt", me.group(0), "name"))
  # revision / version / date tokens
  mr = RE_REV.search(stem)
  if mr:
    row["rev"] = mr.group(1).upper()
    row["rev_text"] = mr.group(0)
  else:
    mr = RE_R_NUM.search(stem)
    if mr:
      row["rev"] = str(int(mr.group(2))) if mr.group(1) == "R" else "P" + str(int(mr.group(2)))
      row["rev_text"] = mr.group(0)
  mv = RE_VER.search(stem)
  if mv:
    row["ver"] = (int(mv.group(1)), int(mv.group(2) or 0))
    row["ver_text"] = mv.group(0)
  date = _name_date(stem)
  if date:
    row["date"] = date
  # correspondence and logs
  if row["family"] == "email" or RE_CORR.search(stem):
    role("correspondence")
  if RE_LOG.search(stem):
    role("log")
  if "template" in roles and "correspondence" in roles:
    roles.remove("correspondence")  # a memo or letter template is a template
  row["roles"] = roles
  row["signals"] = signals


_STRIP = (RE_REV, RE_R_NUM, RE_VER, RE_PCT, RE_CHANGE, RE_YEAR_CHANGE, RE_DATE_ISO, RE_DATE_YMD,
          RE_DATE_MDY, RE_YEAR, RE_SUP_STRONG, RE_VOID, RE_SUP_WEAK, RE_DRAFT, RE_DRAFT_WEAK, RE_ISSUED,
          RE_ORIGINAL)


def family_key(stem: str) -> str:
  """The name with revision, version, date and status tokens removed."""
  s = stem
  for rx in _STRIP:
    s = rx.sub(" ", s)
  return re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_")


def _rev_rank(rev: str) -> tuple:
  """(kind, order key): numbers (1 < 1.2 < 10), P-codes, letters (Z < AA)."""
  if re.fullmatch(r"\d+(?:\.\d+)?", rev):
    return ("n", tuple(int(x) for x in rev.split(".")))
  if re.fullmatch(r"P\d+", rev):
    return ("p", (int(rev[1:]),))
  return ("a", (len(rev), rev))


def revision_families(rows: list) -> tuple:
  """Groups files whose names differ only by revision/status/date tokens.

  -> (families, dated_sets). Marks rows with `rev_latest` / `rev_earlier` /
  `rev_conflict` roles. A family: {"key", "basis", "members": [...], "latest":
  [paths], "conflict": str, "note": str}.
  """
  groups: dict = collections.defaultdict(list)
  for r in rows:
    if {"placeholder", "readme", "checksum", "dup_tree"} & set(r["roles"]):
      continue
    key = family_key(split_ext(r["name"])[0])
    if len(key) >= 3:
      groups[key].append(r)
  families, dated = [], []
  for key, members in sorted(groups.items()):
    if len(members) < 2:
      continue

    def sup(r):
      return "superseded" in r["roles"]

    def sig(r):
      return (r.get("rev"), r.get("ver"), r.get("pct"), r.get("change"), r.get("date"), sup(r),
              "superseded?" in r["roles"], "draft" in r["roles"], r.get("status_word"), r.get("original"))

    if len({sig(r) for r in members}) < 2:
      continue
    note = ""
    if any(r.get("rev") for r in members):
      basis = "rev"
      kinds = {_rev_rank(r["rev"])[0] for r in members if r.get("rev")}
      if len(kinds) > 1:
        note = "letter and number revisions mixed: order not decidable from names"
        rank = None
      else:
        def rank(r):
          return _rev_rank(r["rev"])[1] if r.get("rev") else (-1,)
        if any(not r.get("rev") for r in members):
          note = "one copy carries no revision token"
    elif any(r.get("ver") for r in members):
      basis = "version"

      def rank(r):
        return r.get("ver") or (-1, 0)
    elif any(r.get("amendment") for r in members):
      # a base document and its amendments / modifications: all apply together, none is "earlier"
      families.append({
          "key": key, "basis": "series", "conflict": "", "latest": [], "fallback": [],
          "note": "amendments/modifications form a cumulative series: the base and every amendment apply",
          "members": [{"path": r["path"], "label": _label(r), "marks": []}
                      for r in sorted(members, key=lambda r: (r.get("change") or -1, r["path"]))]})
      for r in members:
        r["roles"].append("series")
      continue
    elif any(r.get("change") is not None for r in members):
      basis = "change"

      def rank(r):
        return r.get("change") if r.get("change") is not None else -1
    elif any(r.get("pct") for r in members):
      basis = "stage"

      def rank(r):
        return r.get("pct") or 1000  # no percentage: taken as the complete issue
    elif len({(sup(r), "superseded?" in r["roles"], "draft" in r["roles"], r.get("status_word"),
               r.get("original")) for r in members}) > 1:
      basis = "status"

      def rank(r):
        if sup(r):
          return -3
        if "superseded?" in r["roles"] or r.get("original") or "draft" in r["roles"]:
          return -1
        return 1 if r.get("status_word") else 0
    else:
      basis = "date"
      rank = None
    if basis == "date":
      if any({"correspondence", "log"} & set(r["roles"]) for r in members):
        continue
      dates = sorted({r.get("date") or "" for r in members} - {""})
      if len(dates) < 2:
        continue
      dated.append({"key": key, "n": len(members), "first": dates[0], "last": dates[-1],
                    "newest": [r["path"] for r in members if r.get("date") == dates[-1]][:2],
                    "dir": posixpath.commonpath([r["dir"] for r in members])})
      for r in members:
        r["roles"].append("dated")
      continue
    fam = {"key": key, "basis": basis, "note": note, "conflict": "", "latest": [], "fallback": [],
           "members": [], "_rows": members}
    tops: list = []
    if rank is not None:
      best = max(rank(r) for r in members)
      tops = [r for r in members if rank(r) == best]
      members = sorted(members, key=lambda r: (rank(r), r["path"]), reverse=True)
    if tops and all(sup(r) for r in tops):
      where = next((s[1] for s in tops[0]["signals"] if s[0] == "superseded"), "superseded")
      fam["conflict"] = (f"the highest {basis} ({_label(tops[0])}) is itself marked superseded"
                         f" (\"{where}\")")
      live = [r for r in members if not sup(r)]
      if live and rank is not None:
        best = max(rank(r) for r in live)
        fam["fallback"] = [r["path"] for r in live if rank(r) == best]
      for r in members:
        r["roles"].append("rev_conflict")
    elif tops:
      tops = [r for r in tops if not sup(r)]
      fam["latest"] = [r["path"] for r in tops]
      if any("draft" in r["roles"] for r in tops):
        fam["conflict"] = f"the highest {basis} ({_label(tops[0])}) is marked draft/preliminary"
    elif rank is None:
      fam["conflict"] = note
      for r in members:
        r["roles"].append("rev_conflict")
    for r in members:
      if r["path"] in fam["latest"]:
        r["roles"].append("rev_latest")
      elif "rev_conflict" not in r["roles"]:
        r["roles"].append("rev_earlier")
      marks = [f'"{s[1]}"' + (" folder" if s[2] == "folder" else "")
               for s in r["signals"] if s[0] in ("superseded", "superseded?", "draft")]
      fam["members"].append({"path": r["path"], "label": _label(r), "marks": marks[:3]})
    families.append(fam)
  return families, dated


def _label(r: dict) -> str:
  if r.get("rev"):
    return r.get("rev_text") or ("Rev" + r["rev"])
  if r.get("ver"):
    return r.get("ver_text") or "v?"
  if r.get("change") is not None:
    return f"change {r['change']}"
  if r.get("pct"):
    return f"{r['pct']}pct"
  return r.get("status_word") or r.get("date") or "no token"


def find_duplicates(rows: list) -> list:
  """Same (name, size) groups: [{"paths", "size", "by": "name+size"}]."""
  groups: dict = collections.defaultdict(list)
  for r in rows:
    if r["size"] >= 32 and r["type"] == "f" and "dup_tree" not in r["roles"]:
      groups[(r["name"].lower(), r["size"])].append(r)
  out = []
  for (_, size), members in sorted(groups.items(), key=lambda kv: kv[1][0]["path"]):
    if len(members) > 1:
      out.append({"paths": sorted(m["path"] for m in members), "size": size, "by": "name+size"})
      for m in members:
        if "dup" not in m["roles"]:
          m["roles"].append("dup")
  return out


# ---------------------------------------------------------------- follow-up script

_FOLLOW_HEAD = r"""p() { printf '@@\t%s\t%s\t%s\n' "$1" "$2" "$3"; }
u() { if [ ! -r "$2" ] || [ ! -x "$2" ]; then p u "$1" 1; fi; }
w() { if [ -d "$2" ]; then if [ -w "$2" ]; then p w "$1" 1; else p w "$1" 0; fi; else p w "$1" -; fi; }
s() { p s "$1" "$(head -c 512 "$2" 2>/dev/null | LC_ALL=C tr -d '\11\12\15\40-\176' | wc -c | tr -d ' ')"; }
e() { sed -n '1,80p' "$2" 2>/dev/null | grep -i -E '^(from|to|date|subject):' | head -n 4 | while IFS= read -r l; do p e "$1" "$l"; done; }
z() { if command -v unzip >/dev/null 2>&1; then unzip -l "$2" 2>&1 | head -n 80 | while IFS= read -r l; do p z "$1" "$l"; done; else p z "$1" "@nounzip"; fi; }
m() { if [ -r "$2" ]; then p m "$1" "$(head -c 8 "$2" 2>/dev/null | od -An -tx1 2>/dev/null | tr -d ' \n')"; else p m "$1" unreadable; fi; }
c() { if command -v "$4" >/dev/null 2>&1; then ( cd "$2" 2>/dev/null || exit 0; o=$("$4" -c "$3" 2>&1); p cs "$1" "$(printf '%s\n' "$o" | grep -c ': OK$')"; printf '%s\n' "$o" | grep -v ': OK$' | head -n 12 | while IFS= read -r l; do p cb "$1" "$l"; done ); else p cs "$1" "@notool"; fi; }
h() { p h "$1" "$(sha256sum "$2" 2>/dev/null | cut -c1-64)"; }
"""


def followup_script(plan: dict) -> str:
  """plan: {"w": [dirs], "u": [dirs], "s": [files], "e": [files], "z": [files], "m": [files],
  "c": [(dir, name, tool)], "h": [files]}. Cheap checks first, hashing last."""
  lines = [_FOLLOW_HEAD]
  used = len(_FOLLOW_HEAD)
  for key in ("w", "u", "s", "e", "z", "m", "c", "h"):
    kept = 0
    for i, item in enumerate(plan.get(key) or ()):
      if key == "c":
        line = f"c {i} {_q(item[0])} {_q(item[1])} {_q(item[2])}"
      else:
        line = f"{key} {i} {_q(item)}"
      if used + len(line) + 1 > SCRIPT_BUDGET:
        break
      lines.append(line)
      used += len(line) + 1
      kept += 1
    plan[key] = list(plan.get(key) or ())[:kept]
  lines.append("p end 0 1")
  return "\n".join(lines)


def _follow_records(output: str) -> dict:
  got: dict = collections.defaultdict(lambda: collections.defaultdict(list))
  for rec in _records(output):
    if len(rec) >= 3 and rec[1].isdigit():
      got[rec[0]][int(rec[1])].append("\t".join(rec[2:]))
  return got


_RE_UNZIP = re.compile(r"^\s*(\d+)\s+\S+\s+\S+\s+(.+?)\s*$")


# ---------------------------------------------------------------- build


async def _sh(ctx, command: str, timeout: int) -> tuple:
  """-> (output, error). `ctx.io.sh` should not raise; this is the belt to its braces."""
  try:
    res = await ctx.io.sh(command, timeout=timeout)
  except _Cancelled:
    raise
  except Exception as exc:  # pylint: disable=broad-exception-caught
    return "", _exc(exc)
  out = getattr(res, "output", "") or ""
  code = getattr(res, "exit_code", 0)
  if code == -1 and out.startswith("error:"):
    return "", out[:200]
  if getattr(res, "timed_out", False):
    return out, "timed out"
  return out, ""


async def _probe_container(ctx, workdir: str, candidates: list, deadline: float, errors: list,
                           reuse: bool) -> tuple:
  state = ctx.state
  old = state.capabilities if isinstance(state.capabilities, dict) else {}
  extra = [d for d in (getattr(state, "task_workdir", ""),) if d]
  sys_cmd = capability_script(workdir, extra, candidates)
  if reuse and old.get("ok"):
    out, err = await _sh(ctx, sys_cmd, _remaining(deadline, 45))
    if err:
      errors.append({"stage": "capabilities", "error": err})
    fresh, paths = parse_capabilities(out)
    caps = dict(old)
    if fresh.get("ok"):
      caps["writable"] = {**old.get("writable", {}), **fresh["writable"]}
      caps["disk"] = fresh["disk"] or old.get("disk", {})
    return caps, paths
  (out, err), (py_out, py_err) = await _gather(
      _sh(ctx, sys_cmd, _remaining(deadline, 45)),
      _sh(ctx, python_probe_script(), _remaining(deadline, 75)))
  if err:
    errors.append({"stage": "capabilities", "error": err})
  if py_err:
    errors.append({"stage": "python_probe", "error": py_err})
  caps, paths = parse_capabilities(out, py_out)
  if py_err and caps.get("python") is False and not caps.get("ok"):
    caps["python"] = None  # unknown, not absent
  return caps, paths


async def _stat_candidates(ctx, candidates: list) -> dict:
  """Existence of a few paths through `ctx.io.stat` when the probe script failed."""
  out: dict = {}
  stat = getattr(ctx.io, "stat", None)
  if stat is None:
    return out
  for c in candidates[:8]:
    try:
      st = await asyncio.wait_for(stat(c), 20)
    except _Cancelled:
      raise
    except Exception:  # pylint: disable=broad-exception-caught
      continue
    if st:
      out[c] = ("d" if st.get("is_dir") else "f", "")
  return out


def _mcp_block(ctx) -> dict:
  servers = getattr(ctx.session, "mcp_servers", None) or []
  names = [str(s.get("name") or "?") for s in servers if isinstance(s, dict)]
  block = {"servers": names, "n_tools": 0, "summary": ""}
  mcp = getattr(ctx, "mcp", None)
  if mcp is None:
    return block
  try:
    block["summary"] = str(mcp.summary() or "")[:4000]
  except _Cancelled:
    raise
  except Exception as exc:  # pylint: disable=broad-exception-caught
    block["summary"] = ""
    block["error"] = _exc(exc)
  try:
    tools = getattr(mcp, "tools", None)
    block["n_tools"] = len(tools) if tools is not None else len(ctx.state.mcp_index or [])
  except Exception:  # pylint: disable=broad-exception-caught
    block["n_tools"] = 0
  return block


def attach_mcp(ctx, inv: dict) -> dict:
  """(Re)reads the MCP summary into `inv`: call after MCP discovery finished."""
  inv["mcp"] = _mcp_block(ctx)
  return inv


def _resolve_mentions(mentions: list, text: str, path_info: dict, rows: list, dirs: set, source: str) -> list:
  """Marks each mention found / missing against the listing."""
  by_name: dict = collections.defaultdict(list)
  for r in rows:
    by_name[r["name"].lower()].append(r["path"])
  paths = {r["path"] for r in rows}
  names = list(by_name)
  out = []
  for m in mentions:
    t, kind = m["text"], m["kind"]
    item = {"text": t, "kind": kind, "source": source, "exists": False, "where": []}
    if kind == "abs":
      info = path_info.get(t, ("?", ""))
      if info[0] in ("d", "f") or t in paths or t in dirs:
        item["exists"] = True
        item["where"] = [t]
      else:
        # a path with spaces, written without quotes: the listing knows the rest of it
        longer = [p for p in list(paths) + list(dirs) if p.startswith(t) and text.startswith(p, m["pos"])]
        if longer:
          item["exists"] = True
          item["text"] = max(longer, key=len)
          item["where"] = [item["text"]]
        else:
          item["nearest"] = info[1] if info[0] == "-" else ""
          if t.count("/") < 2:
            continue
          if info[0] == "?" and not any(_under(t, d) for d in dirs):
            continue  # not checked and outside every listed folder: say nothing
    elif kind == "dir":
      hit = [d for d in dirs if d.lower().endswith("/" + t.lower())]
      if not hit:
        continue  # an unresolved bare phrase with a slash proves nothing
      item["exists"], item["where"] = True, sorted(hit)[:3]
    else:
      low = t.lower()
      base = posixpath.basename(low)
      if kind == "rel":
        hit = [p for p in paths if p.lower().endswith("/" + low)]
        if not hit:
          parent = posixpath.dirname(t)
          item["folder"] = sorted((d for d in dirs if d.lower().endswith("/" + parent.lower())),
                                  key=lambda d: (d.count("/"), d))[:2]
          also = by_name.get(base)
          if also:
            item["elsewhere"] = sorted(also)[:2]
      else:
        hit = list(by_name.get(base, ()))
        if not hit:  # the tail of a name with spaces
          hit = [p for n in names if n.endswith(" " + base) for p in by_name[n]]
      if hit:
        item["exists"], item["where"] = True, sorted(hit)[:3]
    out.append(item)
  return out


async def build_inventory(ctx, *, budget_sec: float | None = None, reuse_capabilities: bool = False) -> dict:
  """Probes the task container and classifies its files. No model call.

  Stores `ctx.state.capabilities`, `ctx.state.meta["inventory"]` (capped lists)
  and `ctx.state.meta["infra_dirs"]`; the full file list goes to
  `<state.dir>/inventory_files.json`. Ordinary failures are recorded in
  `inv["errors"]`, never raised.
  """
  t0 = time.monotonic()
  deadline = t0 + (budget_sec if budget_sec and budget_sec > 0 else 240.0)
  state = ctx.state
  workdir = _norm(ctx.workdir or "/")
  instruction = ctx.instruction or ""
  task_wd = _norm(state.task_workdir) if getattr(state, "task_workdir", "") else ""
  errors: list = []
  mentions = extract_mentions(instruction)
  abs_mentions = [m["text"] for m in mentions if m["kind"] == "abs"]

  # 1. capabilities and which candidate folders exist
  candidates = list(dict.fromkeys([*abs_mentions[:40], *WELL_KNOWN_ROOTS]))
  caps, path_info = await _probe_container(ctx, workdir, candidates, deadline, errors, reuse_capabilities)
  home = _norm(caps.get("home")) if caps.get("home") else ""
  if not caps.get("ok"):
    path_info = await _stat_candidates(ctx, [*abs_mentions, *WELL_KNOWN_ROOTS])
  state.capabilities = caps

  # 2-3. roots and their trees
  roots = choose_roots(workdir, mentions, path_info, home, task_wd)
  listings = await _gather(*[_find(ctx, r["path"], deadline) for r in roots])
  real = _norm(caps.get("real")) if caps.get("real") else ""
  if roots and not listings[0][0] and real and real != workdir:  # the workdir is a link
    entries, cut, err = await _find(ctx, real, deadline)
    for e in entries:
      e["path"] = workdir + e["path"][len(real):] if _under(e["path"], real) else e["path"]
    listings[0] = (entries, cut, err)
  rows: list = []
  dir_entries: list = []
  infra: list = []
  guard: list = []
  apps: list = []
  deep: list = []
  seen: set = set()
  truncated = False
  for root, (entries, cut, err) in zip(roots, listings):
    root["truncated"] = bool(cut)
    if err:
      root["error"] = err
      errors.append({"stage": "listing", "error": err, "root": root["path"]})
    part = filter_entries(entries, root["path"], task_wd)
    if root["why"] in ("$HOME", "well-known folder") and len(part["files"]) > SECONDARY_MAX_FILES:
      noise = sum(1 for e in part["files"] if family_of(e["path"]) in ("code", "other", "data"))
      if noise > 0.6 * len(part["files"]):  # a toolchain or a cache, not project documents
        root["skipped"] = f"{len(part['files'])}+ files, mostly code/config: not listed"
        root["truncated"] = False
        continue
    infra += [d for d in part["infra"] if d not in infra]
    guard += [d for d in part["guard"] if d not in guard]
    apps += [d for d in part["apps"] if d not in apps]
    deep += part["deep"]
    for e in part["dirs"]:
      if e["path"] not in seen:
        seen.add(e["path"])
        dir_entries.append(e)
    for e in part["files"]:
      if e["path"] in seen:
        continue
      seen.add(e["path"])
      rows.append(e)
    truncated = truncated or bool(root["truncated"])
  # every file belongs to its deepest root (the workdir wins a tie)
  root_paths = sorted((r["path"] for r in roots), key=len, reverse=True)
  for r in rows:
    r["_root"] = next((p for p in root_paths if _under(r["path"], p)), workdir)

  # 4. classification, duplicated trees
  for r in rows:
    classify_file(r, r.pop("_root"))
  near: list = []
  dup_trees = find_duplicate_trees(rows, near=near)
  for cand in near[:3]:  # a copy that only looked different because the listing stopped at FIND_DEPTH
    if any(_under(cand["copy"], t["copy"]) for t in dup_trees) or time.monotonic() > deadline - 10:
      continue
    entries, cut, err = await _find(ctx, cand["copy"], deadline)
    if err or cut:
      continue
    full = {(_rel(e["path"], cand["copy"]), e["size"])
            for e in filter_entries(entries, cand["copy"], task_wd)["files"]}
    if full == cand["outer"]:
      dup_trees.append({"copy": cand["copy"], "of": cand["of"], "n": len(full)})
      deep = [d for d in deep if not _under(d, cand["copy"])]
  for r in rows:
    if any(_under(r["path"], t["copy"]) for t in dup_trees):
      r["roles"] = ["dup_tree"]
      r["signals"] = []
  live = [r for r in rows if "dup_tree" not in r["roles"]]
  all_dirs = {e["path"] for e in dir_entries} | {r["dir"] for r in rows} | {r["path"] for r in roots}
  live_dirs = {d for d in all_dirs if not any(_under(d, t["copy"]) for t in dup_trees)}

  # 5-6. revision families and duplicates
  families, dated = revision_families(live)
  duplicates = find_duplicates(live)

  # output-like folders (outermost only), named folders, templates
  # A folder named like an output folder is one only near the top of a root (depth <= 2), and a
  # weak name (results/, out/, submission/) only beside a brief or a templates folder; at any
  # depth when the brief points into it (below).
  out_dirs: dict = {}
  brief_dirs = {r["dir"] for r in live if "brief" in r["roles"]}
  tpl_parents = {posixpath.dirname(d) for d in live_dirs if _tokens(posixpath.basename(d)) & TEMPLATE_TOKENS}
  out_named: set = set()
  for d in sorted(live_dirs):
    root = next((p for p in root_paths if _under(d, p)), workdir)
    comps = [c for c in _rel(d, root).split("/") if c]
    toks = _tokens(comps[-1]) if comps else set()
    if len(toks) != 1 or not toks & OUTPUT_TOKENS:
      continue
    out_named.add(d)
    beside = posixpath.dirname(d) in brief_dirs or posixpath.dirname(d) in tpl_parents
    if len(comps) > OUTPUT_MAX_DEPTH or (toks & WEAK_OUTPUT_TOKENS and not beside):
      continue
    if not any(_under(d, o) for o in out_dirs):
      out_dirs[d] = {"path": d, "why": "folder name", "writable": None}

  # 7. follow-up: brief files, writability, checksums, zips, magic bytes, e-mail heads
  briefs = [r for r in live if "brief" in r["roles"] and r["family"] in ("text", "other")
            and 0 < r["size"] <= 200_000][:2]
  brief_texts = await _read_briefs(ctx, briefs, deadline, errors)
  brief_notes = []
  resolved = _resolve_mentions(mentions, instruction, path_info, live, live_dirs, "instruction")
  known = {m["text"] for m in resolved}
  norm_instruction = " ".join(instruction.split())
  for r, text in zip(briefs, brief_texts):
    if text is None:
      continue
    norm_text = " ".join(text.split())
    same = norm_text == norm_instruction
    note = {"path": r["path"], "same_as_instruction": same, "chars": len(text)}
    if not same and norm_instruction:
      note["contains_instruction"] = norm_instruction in norm_text
      note["similarity"] = _similarity(norm_text, norm_instruction)
    brief_notes.append(note)
    if not same:
      extra = [m for m in extract_mentions(text) if m["text"] not in known]
      resolved += _resolve_mentions(extra, text, {}, live, live_dirs, r["name"])
      known |= {m["text"] for m in extra}
  for m in resolved:  # an output-named folder the brief points into
    hits = list(m.get("where") or []) + sorted(m.get("folder") or [], key=lambda d: (d.count("/"), d))[:1]
    if m["kind"] == "abs":
      hits.append(m["text"])
    for h in hits:
      q = h
      while q and q != "/" and q not in out_named:
        q = posixpath.dirname(q)
      if q in out_named and not any(_under(q, o) for o in out_dirs):
        for inner in [o for o in out_dirs if _under(o, q)]:
          del out_dirs[inner]
        out_dirs[q] = {"path": q, "why": "named in the brief", "writable": None}
  for m in resolved:  # a folder that will hold a named, not yet existing file
    if m["exists"] or m["kind"] not in ("abs", "rel"):
      continue
    parent = posixpath.dirname(m["text"])
    folders = sorted(m.get("folder") or [], key=lambda d: (d.count("/"), d))
    target = parent if m["kind"] == "abs" and parent in live_dirs else next(iter(folders), "")
    if target and not any(_under(target, o) for o in out_dirs) and family_of(m["text"]) != "other":
      out_dirs[target] = {"path": target, "why": "the brief names a file here that does not exist yet",
                          "writable": None}
  for r in live:
    if any(_under(r["path"], o) for o in out_dirs):
      r["roles"].append("in_output")
      if "placeholder" not in r["roles"]:
        r["roles"].append("starter_deliverable")
  for d in out_dirs.values():
    inside = sorted((r for r in live if _under(r["path"], d["path"])), key=lambda r: r["path"])
    shown, more = _cap(inside, 25)
    d["contents"] = [{"path": r["path"], "size": r["size"],
                      "note": "placeholder" if "placeholder" in r["roles"] else
                              ("empty" if r["size"] == 0 else "")} for r in shown]
    d["contents_more"] = more
    d["n_real"] = sum(1 for r in inside if "placeholder" not in r["roles"])

  plan = {
      "w": list(out_dirs),
      # folders the listing shows as empty: an unreadable folder looks the same
      "u": sorted(live_dirs - {posixpath.dirname(x) for x in live_dirs} - {r["dir"] for r in live})[:60],
      "s": [r["path"] for r in live if r["family"] == "other" and not r["ext"] and 0 < r["size"]][:30],
      "e": [r["path"] for r in live if r["ext"] == ".eml"][:40],
      "z": [r["path"] for r in live if r["ext"] == ".zip" and
            ("in_output" in r["roles"] or "template" in r["roles"] or any(_under(r["path"], o) for o in out_dirs))][:6],
      "m": [r["path"] for r in sorted(live, key=lambda r: ("library" in r["roles"], r["path"]))
            if r["ext"] in MAGIC and r["size"] > 0 and r["type"] == "f"][:300],
      "c": [], "h": [],
  }
  sums = [r for r in live if "checksum" in r["roles"] and 0 < r["size"] < 200_000][:4]
  for r in sums:
    total = sum(x["size"] for x in live if _under(x["path"], r["dir"]) and x["size"] > 0)
    tool = "md5sum" if "md5" in r["name"].lower() else ("sha1sum" if "sha1" in r["name"].lower() else "sha256sum")
    if total <= 400 << 20:
      plan["c"].append((r["dir"], r["name"], tool))
    else:
      r["_skip_sum"] = True
  hash_budget, hash_files = 256 << 20, []
  for g in duplicates:
    if len(hash_files) + len(g["paths"]) > 40 or g["size"] * len(g["paths"]) > hash_budget:
      continue
    hash_budget -= g["size"] * len(g["paths"])
    hash_files += g["paths"]
  if caps.get("tools", {}).get("sha256sum") or not caps.get("ok"):
    plan["h"] = hash_files
  follow: dict = {}
  if time.monotonic() < deadline - 4 and any(plan.values()):
    out, err = await _sh(ctx, followup_script(plan), _remaining(deadline, 120))
    if err:
      errors.append({"stage": "followup", "error": err})
    follow = _follow_records(out)

  by_path = {r["path"]: r for r in rows}
  unreadable_dirs = [d for i, d in enumerate(plan.get("u") or []) if follow.get("u", {}).get(i)]
  for i, d in enumerate(plan["w"]):
    val = (follow.get("w", {}).get(i) or [""])[0]
    out_dirs[d]["writable"] = True if val == "1" else (False if val == "0" else None)
  for i, p in enumerate(plan["s"]):
    val = (follow.get("s", {}).get(i) or [""])[0]
    if val == "0":
      by_path[p]["family"] = "text"
  mails = []
  for i, p in enumerate(plan["e"]):
    head = {}
    for line in follow.get("e", {}).get(i, []):
      k, _, v = line.partition(":")
      head.setdefault(k.strip().lower(), " ".join(v.split())[:90])
    if head:
      by_path[p]["mail"] = head
      mails.append(p)
  zips = []
  for i, p in enumerate(plan["z"]):
    lines = follow.get("z", {}).get(i, [])
    if lines == ["@nounzip"] or not lines:
      zips.append({"path": p, "members": [], "members_more": 0,
                   "note": "members not listed (no unzip in the task container)" if lines else "not listed"})
      continue
    members = [(m.group(2), int(m.group(1))) for m in map(_RE_UNZIP.match, lines)
               if m]
    shown, more = _cap(members, 30)
    zips.append({"path": p, "members": [{"name": n, "size": s} for n, s in shown], "members_more": more,
                 "note": "" if members else "could not read the member list"})
  bad_magic = []
  for i, p in enumerate(plan["m"]):
    val = (follow.get("m", {}).get(i) or [""])[0].strip().lower()
    r = by_path[p]
    if val == "unreadable":
      r["roles"].append("unreadable")
      bad_magic.append({"path": p, "problem": "not readable by the task user"})
    elif val and not val.startswith(MAGIC[r["ext"]]):
      if val.startswith(LFS_POINTER) and r["size"] < 400:
        problem = "a git-lfs pointer, not the file itself"
      elif val.startswith(_OLE) and r["ext"] in (".xlsx", ".docx", ".pptx", ".xlsm"):
        problem = "an OLE container (legacy or password-protected Office file), not a zip"
      else:
        try:
          shown = bytes.fromhex(val[:16]).decode("ascii")
          shown = repr(shown) if shown.isprintable() else val[:16]
        except ValueError:
          shown = val[:16]
        problem = f"does not start like a {r['ext']} file (first bytes {shown})"
      r["roles"].append("bad_magic")
      bad_magic.append({"path": p, "problem": problem})
  checksums = []
  for i, (d, name, tool) in enumerate(plan["c"]):
    head = (follow.get("cs", {}).get(i) or [""])[0]
    item = {"path": posixpath.join(d, name), "ok": None, "mismatch": [], "missing": [], "note": ""}
    if head == "@notool":
      item["note"] = f"not verified (no {tool} in the task container)"
    elif head.isdigit():
      item["ok"] = int(head)
      for line in follow.get("cb", {}).get(i, []):
        target, _, verdict = line.rpartition(": ")
        if not target or "WARNING" in line:
          continue
        if "open or read" in verdict or "No such file" in line:
          item["missing"].append(target.split(": ")[-1] if "No such file" in line else target)
        elif "FAILED" in verdict:
          item["mismatch"].append(target)
      item["missing"] = sorted(set(item["missing"]) - {""})[:10]
      item["mismatch"] = [m for m in dict.fromkeys(item["mismatch"]) if m not in item["missing"]][:10]
    else:
      item["note"] = "not verified"
    checksums.append(item)
  for r in sums:
    if r.pop("_skip_sum", False):
      checksums.append({"path": r["path"], "ok": None, "mismatch": [], "missing": [],
                        "note": "not verified (the folder is large)"})
  hashes = {p: (follow.get("h", {}).get(i) or [""])[0] for i, p in enumerate(plan["h"])}
  for g in duplicates:
    got = [hashes.get(p, "") for p in g["paths"]]
    if all(len(h) == 64 for h in got):
      g["by"] = "sha256" if len(set(got)) == 1 else "name+size only (content differs)"

  # folders
  folders = _folder_table(live, live_dirs, root_paths, workdir)
  for f in folders:
    f["roles"] = [x for x in f["roles"] if x != "output"]
    if f["path"] in out_dirs:
      f["roles"].append("output")
  for root in roots:
    mine = [r for r in live if r["root"] == root["path"]]
    root["files"] = len(mine)
    root["bytes"] = sum(max(0, r["size"]) for r in mine)
    root["folders"] = sum(1 for f in folders if f["root"] == root["path"] and f["n"])

  # collected views
  signals = []
  for r in live:
    for kind, text, where in r["signals"]:
      signals.append({"path": r["path"], "kind": kind, "text": text, "where": where})
  templates = [{"path": r["path"], "size": r["size"], "why": r.get("tpl_why", "name")}
               for r in live if "template" in r["roles"]]
  wanted = {re.sub(r"[^a-z0-9]+", "", posixpath.basename(m["text"]).lower()): m["text"]
            for m in resolved if not m["exists"] and m["kind"] != "dir"}
  for t in templates:
    plain = re.sub(r"[^a-z0-9]+", "", re.sub(r"(?i)[ _\-]?template", "", posixpath.basename(t["path"])).lower())
    if plain in wanted:
      t["matches"] = wanted[plain]
  correspondence = sorted(
      ({"path": r["path"], "date": r.get("date", ""), "size": r["size"], **({"mail": r["mail"]} if r.get("mail") else {})}
       for r in live if "correspondence" in r["roles"] and "template" not in r["roles"]),
      key=lambda c: (c["date"] or "9999", c["path"]))
  logs = [r["path"] for r in live if "log" in r["roles"] and "correspondence" not in r["roles"]]
  missing = [m for m in resolved if not m["exists"]]

  by_family: dict = {}
  for r in live:
    slot = by_family.setdefault(r["family"], {"n": 0, "bytes": 0})
    slot["n"] += 1
    slot["bytes"] += max(0, r["size"])
  days = collections.Counter(_day(r["mtime"]) for r in live if r["mtime"])
  modal = days.most_common(1)[0] if days else ("", 0)

  conflicts = _conflicts(live, families, dup_trees, duplicates, checksums, bad_magic, missing, brief_notes,
                         roots, deep, out_dirs, workdir, unreadable_dirs)
  inv: dict = {
      "version": 1, "workdir": workdir, "task_workdir": task_wd, "seconds": 0.0,
      "capabilities": caps, "roots": roots, "truncated": truncated,
      "n_files": len(live), "n_dirs": len(live_dirs), "total_bytes": sum(max(0, r["size"]) for r in live),
      "by_family": by_family,
      "mtime": {"modal": modal[0], "share": round(modal[1] / max(1, sum(days.values())), 2),
                "first": min(days) if days else "", "last": max(days) if days else ""},
      "folders": folders[:400], "folders_more": max(0, len(folders) - 400),
      "folders_more_files": sum(f["n"] for f in folders[400:]),
      "unreadable_dirs": unreadable_dirs[:20],
      "briefs": [{"path": r["path"], "size": r["size"]} for r in live if "brief" in r["roles"]][:10],
      "brief_notes": brief_notes,
      "readmes": [r["path"] for r in live if "readme" in r["roles"]][:20],
      "indexes": [r["path"] for r in live if "index" in r["roles"] and "template" not in r["roles"]][:20],
      "output_dirs": list(out_dirs.values())[:12],
      "zips": zips,
      "checksums": checksums,
      "duplicate_trees": dup_trees,
      "infra_dirs": sorted(set(infra)), "infra_guard_dirs": sorted(set(guard)), "app_dirs": apps,
      "mentions": resolved[:80],
      "bad_files": bad_magic[:30],
      "dated_sets": dated[:20],
      "conflicts": conflicts,
      "errors": errors[:20],
  }
  for key, items, n in (
      ("templates", templates, 60),
      ("forms", [{"path": r["path"], "size": r["size"]} for r in live if "form" in r["roles"]], 20),
      ("examples", [{"path": r["path"], "size": r["size"]} for r in live if "example" in r["roles"]], 20),
      ("starters", [{"path": r["path"], "size": r["size"]} for r in live if "starter_deliverable" in r["roles"]], 40),
      ("signals", signals, 300),
      ("revision_families", [{k: v for k, v in f.items() if k != "_rows"} for f in families], 60),
      ("duplicates", duplicates, 60),
      ("correspondence", correspondence, 80),
      ("logs", logs, 40),
      ("missing_mentions", missing, 40),
      ("empty_files", [r["path"] for r in live if "empty" in r["roles"]], 30),
      ("large_files", [{"path": r["path"], "size": r["size"]} for r in sorted(live, key=lambda r: -r["size"])
                       if r["size"] >= LARGE_FILE], 20),
      ("links", [r["path"] for r in live if "link" in r["roles"]], 20),
  ):
    inv[key], inv[key + "_more"] = _cap(items, n)
  inv["mcp"] = _mcp_block(ctx)
  inv["open_questions"] = _open_questions(inv)

  # rows: the full list on disk, a capped one in state
  public = [_public_row(r) for r in sorted(live, key=lambda r: r["path"])]
  files_path = ""
  try:
    target = state.dir / "inventory_files.json"
    target.write_text(json.dumps(public, separators=(",", ":")), encoding="utf-8")
    files_path = str(target)
  except (OSError, AttributeError, TypeError, ValueError):
    files_path = ""
  per_dir = collections.Counter(posixpath.dirname(r["path"]) for r in public)
  prio = sorted(public, key=lambda r: (  # rows of bulk folders go first when the state copy is capped
      _row_priority(r) + (10 if per_dir[posixpath.dirname(r["path"])] > BIG_FOLDER else 0), r["path"]))
  inv["files"] = sorted(prio[:STATE_FILE_ROWS], key=lambda r: r["path"])
  inv["files_more"] = max(0, len(public) - STATE_FILE_ROWS)
  inv["files_path"] = files_path
  inv["seconds"] = round(time.monotonic() - t0, 1)
  try:
    state.meta["inventory"] = inv
    state.meta["infra_dirs"] = list(inv["infra_dirs"])
    state.meta["infra_guard_dirs"] = list(inv["infra_guard_dirs"])
    state.event("inventory", n_files=inv["n_files"], n_dirs=inv["n_dirs"], roots=len(roots),
                truncated=truncated, templates=len(templates), families=len(families),
                infra=len(inv["infra_dirs"]), errors=len(errors), seconds=inv["seconds"])
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  return inv


def _similarity(a: str, b: str) -> float:
  """Word-level likeness of two texts, 0..1 (the first 3000 words of each)."""
  wa, wb = a.split()[:3000], b.split()[:3000]
  if not wa or not wb:
    return 0.0
  return round(difflib.SequenceMatcher(None, wa, wb, autojunk=False).ratio(), 2)


def _brief_relation(b: dict) -> str:
  if b.get("same_as_instruction"):
    return "same text as the instruction"
  if b.get("contains_instruction"):
    return "CONTAINS the instruction text plus more: read the rest"
  sim = b.get("similarity") or 0.0
  if sim >= 0.9:
    return f"NEARLY the same text as the instruction ({int(sim * 100)}% alike): find the differences"
  return "DIFFERS from the instruction"


async def _read_briefs(ctx, briefs: list, deadline: float, errors: list) -> list:
  out = []
  for r in briefs:
    try:
      out.append(await asyncio.wait_for(ctx.io.read_text(r["path"], max_chars=60_000), _remaining(deadline, 30)))
    except _Cancelled:
      raise
    except Exception as exc:  # pylint: disable=broad-exception-caught
      errors.append({"stage": "brief", "error": _exc(exc)})
      out.append(None)
  return out


def _public_row(r: dict) -> dict:
  row = {"path": r["path"], "size": r["size"], "mtime": r["mtime"], "family": r["family"],
         "roles": list(r["roles"])}
  if r.get("rev"):
    row["rev"] = r["rev"]
  if r.get("date"):
    row["date"] = r["date"]
  return row


def _row_priority(row: dict) -> int:
  roles = set(row["roles"])
  if roles & {"brief", "readme", "template", "starter_deliverable", "placeholder", "index", "checksum"}:
    return 0
  if row["family"] == "code":
    return 4
  if "library" in roles:
    return 3
  if "superseded" in roles:
    return 2
  return 1


def _folder_table(rows: list, dirs: set, root_paths: list, workdir: str) -> list:
  table: dict = {}
  for d in dirs:
    root = next((p for p in root_paths if _under(d, p)), workdir)
    rel = _rel(d, root)
    table[d] = {"path": d, "root": root, "depth": (rel.count("/") + 1) if rel else 0,
                "n": 0, "bytes": 0, "families": {}, "roles": [],
                "days": collections.Counter()}
    for role, _ in _dir_roles(rel):
      if role not in table[d]["roles"] and role in ("template", "output", "superseded", "library",
                                                    "correspondence", "draft"):
        table[d]["roles"].append(role)
  for r in rows:
    slot = table.get(r["dir"])
    if slot is None:
      continue
    slot["n"] += 1
    slot["bytes"] += max(0, r["size"])
    slot["families"][r["family"]] = slot["families"].get(r["family"], 0) + 1
    if r["mtime"]:
      slot["days"][_day(r["mtime"])] += 1
  out = []
  for d in sorted(table):
    slot = table[d]
    days = slot.pop("days")
    slot["day"] = days.most_common(1)[0][0] if days else ""
    out.append(slot)
  return out



def _conflicts(rows, families, dup_trees, duplicates, checksums, bad, missing, brief_notes, roots,
               deep, out_dirs, workdir: str = "", unreadable_dirs: list | None = None) -> list:
  """Short factual lines; every one names exact paths (relative ones are below the workdir)."""
  def sp(path: str) -> str:
    return _short(path, workdir)

  out: list = []
  for t in dup_trees:
    out.append(f"DUPLICATED TREE: {sp(t['copy'])}/ repeats {sp(t['of'])}/ ({t['n']} files, same names and sizes);"
               " listed once here. Write deliverables at the path the brief names.")
  for f in families:
    if f["conflict"]:
      paths = "; ".join(sp(m["path"]) for m in f["members"][:3])
      out.append(f"REVISION CONFLICT \"{f['key']}\": {f['conflict']}: {paths}")
  for c in checksums:
    if c["mismatch"] or c["missing"]:
      bits = []
      if c["mismatch"]:
        bits.append("hash mismatch: " + ", ".join(c["mismatch"][:5]))
      if c["missing"]:
        bits.append("listed but missing: " + ", ".join(c["missing"][:5]))
      out.append(f"CHECKSUM {sp(c['path'])}: " + "; ".join(bits))
  for b in bad[:8]:
    out.append(f"UNREADABLE? {sp(b['path'])}: {b['problem']}")
  if missing:
    bits = []
    for m in missing[:12]:
      tail = ""
      if m.get("folder"):
        tail = f" (folder {sp(m['folder'][0])}/ exists)"
      elif m.get("nearest"):
        tail = f" (nearest existing folder {m['nearest']})"
      elif m.get("elsewhere"):
        tail = f" (same name at {sp(m['elsewhere'][0])})"
      src = "" if m["source"] == "instruction" else f" [in {m['source']}]"
      bits.append(f"{m['text']}{tail}{src}")
    more = f"; +{len(missing) - 12} more" if len(missing) > 12 else ""
    out.append("NAMED IN THE BRIEF, NOT ON DISK (deliverables to create, or missing inputs): "
               + "; ".join(bits) + more)
  for b in brief_notes:
    if not b["same_as_instruction"]:
      how = _brief_relation(b)
      how = "" if how.startswith("DIFFERS") else f" ({how})"
      out.append(f"BRIEF FILE {sp(b['path'])} differs from the instruction text{how}: read both")
  for d in (unreadable_dirs or [])[:8]:
    out.append(f"UNREADABLE FOLDER: {sp(d)}/ cannot be listed by the task user: its contents are unknown")
  empties = [sp(r["path"]) for r in rows if "empty" in r["roles"]]
  if empties:
    out.append("ZERO-BYTE: " + ", ".join(empties[:6]) + (f" (+{len(empties) - 6} more)" if len(empties) > 6 else ""))
  big = [r for r in rows if r["size"] >= LARGE_FILE]
  if big:
    out.append("LARGE (read by page/row range, never whole): "
               + ", ".join(f"{sp(r['path'])} {_sz(r['size'])}" for r in sorted(big, key=lambda r: -r["size"])[:5]))
  tiny = [r for r in rows if r["ext"] in MAGIC and 0 < r["size"] < 200 and "placeholder" not in r["roles"]
          and "bad_magic" not in r["roles"]]
  if tiny:
    out.append("TINY (stub?): " + ", ".join(f"{sp(r['path'])} {_sz(r['size'])}" for r in tiny[:5]))
  links = [sp(r["path"]) for r in rows if "link" in r["roles"]]
  if links:
    out.append("SYMLINKS (a deliverable must be a regular file): " + ", ".join(links[:5]))
  differ = [g for g in duplicates if g["by"].startswith("name+size only")]
  for g in differ[:4]:
    out.append("SAME NAME AND SIZE, DIFFERENT CONTENT: " + " vs ".join(sp(x) for x in g["paths"][:3]))
  for root in roots:
    if root.get("truncated"):
      out.append(f"LISTING CUT: {root['path']} has more entries than listed (deepest levels dropped);"
                 " use inventory(path=<subfolder>)")
    if root.get("error") and not root.get("files"):
      out.append(f"LISTING FAILED: {root['path']} ({root['error'][:80]})")
  if deep:
    out.append(f"DEPTH: folders at level {FIND_DEPTH} not entered: " + ", ".join(sp(d) for d in sorted(deep)[:4])
               + (f" (+{len(deep) - 4} more)" if len(deep) > 4 else ""))
  for d in out_dirs.values():
    if d.get("writable") is False:
      out.append(f"NOT WRITABLE: {d['path']}/")
  return out


def _open_questions(inv: dict) -> list:
  out: list = []
  n_sup = sum(1 for s in inv["signals"] if s["kind"] in ("superseded", "superseded?")) + inv.get("signals_more", 0)
  if inv["revision_families"] or n_sup:
    out.append("Which revision governs each parameter: names and folders are signals only;"
               " confirm from transmittals, registers and title blocks.")
  if not inv["output_dirs"] and not any(m["kind"] == "abs" for m in inv["mentions"]):
    out.append("Where deliverables go: no output-like folder exists and the brief names no absolute path.")
  if any(not b["same_as_instruction"] for b in inv["brief_notes"]):
    out.append("Whether the brief file in the workspace adds requirements beyond the instruction.")
  if inv["missing_mentions"]:
    out.append("Whether each named-but-missing file is a deliverable to create or an input that is absent.")
  if inv["truncated"]:
    out.append("What the unlisted part of the tree holds (listing was cut).")
  caps = inv["capabilities"]
  if not caps.get("ok"):
    out.append("What the task container can run (the capability probe failed).")
  if inv["mcp"]["servers"] and not inv["mcp"]["n_tools"]:
    out.append("What the MCP servers offer (no tool catalog was read).")
  out.append("File contents (page counts, sheet names, layers, title blocks) were not read in this probe.")
  return out


# ---------------------------------------------------------------- rendering

_FLAG = {
    "brief": "BRIEF", "readme": "README", "template": "TEMPLATE", "form": "form?", "example": "example?",
    "starter_deliverable": "STARTER", "placeholder": "placeholder", "empty": "EMPTY",
    "superseded": "SUPERSEDED", "superseded?": "superseded?", "draft": "draft",
    "rev_latest": "latest-by-name", "rev_earlier": "earlier", "rev_conflict": "REV-CONFLICT",
    "index": "index", "checksum": "checksums", "correspondence": "corr", "log": "log",
    "dup": "dup", "bad_magic": "BAD-BYTES", "unreadable": "UNREADABLE", "link": "symlink",
    "overlay": "overlay", "dated": "dated", "series": "amendment-series",
}
_FOLDER_TAG = {"template": "templates", "output": "output", "superseded": "archive/superseded",
               "library": "reference library", "correspondence": "correspondence", "draft": "drafts"}


def _fam_counts(families: dict, limit: int = 5) -> str:
  items = sorted(families.items(), key=lambda kv: (-kv[1], kv[0]))
  text = ", ".join(f"{k} {v}" for k, v in items[:limit])
  return text + (f", +{len(items) - limit} types" if len(items) > limit else "")


# Extensions that tell the format family by themselves: the family word is left out for them.
PLAIN_EXTS = frozenset((
    "pdf", "xlsx", "xlsm", "xls", "csv", "docx", "doc", "pptx", "dxf", "dwg", "ifc", "md", "txt", "json",
    "xml", "yaml", "yml", "html", "png", "jpg", "jpeg", "tif", "tiff", "gif", "eml", "msg", "zip", "py"))


def _file_line(row: dict, modal_day: str = "", with_day: bool = False) -> str:
  name = posixpath.basename(row["path"])
  ext = split_ext(name)[1].lstrip(".")
  bits = [f"- {name}", _sz(row["size"])]
  if ext not in PLAIN_EXTS and row["family"] != "other":
    bits.append(row["family"])
  if row.get("rev"):
    bits.append(f"rev {row['rev']}")
  flags = [_FLAG[r] for r in row["roles"] if r in _FLAG]
  bits += flags
  day = _day(row.get("mtime"))
  if day and (with_day or (modal_day and day != modal_day)):
    bits.append(day)
  return " ".join(bits)


def _sec_container(inv: dict, level: int) -> list:
  caps = inv.get("capabilities") or {}
  if not caps.get("ok"):
    lines = ["## Task container", "capability probe failed: check tools with bash before relying on them"]
    py = caps.get("python")
    if isinstance(py, dict):
      lines.append(f"python {py.get('version', '?')} imports: " + (", ".join(caps.get("python_modules") or {}) or "?"))
    return lines
  un = (caps.get("uname") or "").split()
  arch = next((t for t in un if re.fullmatch(r"x86_64|aarch64|arm64|i[3-6]86|armv\w+|riscv64", t)), "")
  sysline = " ".join(x for x in (un[0] if un else "", un[2] if len(un) > 2 else "", arch) if x)
  shell = posixpath.basename(caps.get("shell") or "sh")
  if caps.get("bash"):
    shell = "bash " + caps["bash"].split("(")[0]
  core = caps.get("coreutils") or ""
  m = re.search(r"GNU coreutils\)? ?([\d.]+)", core)
  core = f"GNU coreutils {m.group(1)}" if m else ("BusyBox" if "busybox" in core.lower() else core[:30])
  mem = caps.get("mem_limit_mb") or caps.get("mem_total_mb")
  twd = inv.get("task_workdir") or ""
  disk = "; ".join(f"{k} {_sz(v['free_mb'] << 20)} free" for k, v in caps.get("disk", {}).items() if k != twd)
  idtxt = (caps.get("id") or "").split(" groups=")[0]
  cpus = caps.get("cpu_limit") or caps.get("cpus")
  head = " | ".join(x for x in (
      sysline, caps.get("os") or "", idtxt, shell, core,
      f"{cpus} cpu" if cpus else "", f"mem {_sz(mem << 20)}" if mem else "", ("disk: " + disk) if disk else "") if x)
  lines = ["## Task container", head]
  py = caps.get("python")
  if py:
    mods = caps.get("python_modules") or {}
    miss = caps.get("python_missing") or {}
    have = ", ".join(f"{k} {v}".strip() if level < 2 else k for k, v in mods.items()) or "none of the probed libraries"
    line = f"python {py.get('version', '?')} ({py.get('exe', '')}) imports: {have}"
    if miss:
      line += " | NOT importable: " + ", ".join(miss)
    lines.append(line)
  elif py is False:
    lines.append("python: NONE in the task container (only shell tools run there; compute on the harness side"
                 " and write the results over)")
  else:
    lines.append("python: unknown (probe failed)")
  tools = caps.get("tools") or {}
  present = [t for t in KEY_TOOLS + MORE_TOOLS if t in tools and t not in ("python3", "python")]
  line = "tools: " + (" ".join(present) or "none of the probed ones")
  if caps.get("missing_tools") and level < 3:
    line += " | absent: " + " ".join(t for t in caps["missing_tools"] if t != "python3")
  lines.append(line)
  wr = caps.get("writable") or {}
  outs = {d["path"]: d.get("writable") for d in inv.get("output_dirs") or []}
  both = {**{k: v for k, v in wr.items() if k != twd}, **{k: v for k, v in outs.items() if v is not None}}
  if both:
    lines.append("writable: " + "; ".join(f"{k} {'yes' if v else 'NO'}" for k, v in list(both.items())[:8]))
  return lines



def _sec_roots(inv: dict, level: int) -> list:
  wd = inv.get("workdir", "")
  lines = ["## Roots and types"]
  for r in inv.get("roots") or []:
    if r.get("skipped"):
      lines.append(f"{r['path']}/ ({r['why']}): {r['skipped']}")
      continue
    if not r.get("files") and r["why"] != "workdir" and not r.get("error"):
      continue
    line = (f"{r['path']}/ ({r['why']}): {_files(r.get('files', 0))} in {r.get('folders', 0)} folders,"
            f" {_sz(r.get('bytes', 0))}")
    if r.get("truncated"):
      line += " [LISTING CUT]"
    if r.get("error"):
      line += f" [listing error: {r['error'][:60]}]"
    lines.append(line)
  fams = inv.get("by_family") or {}
  order = [f for f in FAMILY_ORDER if f in fams] + sorted(set(fams) - set(FAMILY_ORDER))
  if order:
    lines.append("by type: " + ", ".join(f"{f} {fams[f]['n']} ({_sz(fams[f]['bytes'])})" for f in order))
  mt = inv.get("mtime") or {}
  if mt.get("modal") and level < 2:
    if mt.get("share", 0) >= 0.9:
      lines.append(f"mtime: {int(mt['share'] * 100)}% of files {mt['modal']} (not a revision signal)")
    else:
      lines.append(f"mtime: {mt.get('first')}..{mt.get('last')}; shown per file when not {mt['modal']}")
  for d in inv.get("app_dirs") or []:
    lines.append(f"application infrastructure (not project files; use the MCP apps): {d}/")
  roots = [r for r in inv.get("roots") or [] if not r.get("skipped")]
  if roots and roots[0].get("why") == "workdir" and not roots[0].get("files"):
    others = [r["path"] for r in roots[1:] if r.get("files")]
    if others:
      lines.append("the workdir holds no project files; they are under: " + ", ".join(f"{p}/" for p in others[:4]))
    elif not inv.get("n_files"):
      lines.append("no project files found in the workdir or the usual folders: look with bash"
                   " (ls -la / and the folders the brief names)")
  rel = {b["path"]: _brief_relation(b) for b in inv.get("brief_notes") or []}
  first = [("brief", [b["path"] for b in inv.get("briefs") or []]), ("README", inv.get("readmes") or []),
           ("index/register", inv.get("indexes") or [])]
  for label, paths in first:
    if paths:
      n = 6 if level < 2 else 3
      shown = [_short(p, wd) + (f" ({rel[p]})" if p in rel else "") for p in paths[:n]]
      lines.append(f"read first, {label}: " + "; ".join(shown)
                   + (f" (+{len(paths) - n} more)" if len(paths) > n else ""))
  for c in (inv.get("checksums") or [])[:4]:
    if c.get("ok") is None:
      state = c.get("note") or "not verified"
    else:
      state = f"{c['ok']} OK" + (f", {len(c['mismatch'])} MISMATCH" if c.get("mismatch") else "") + (
          f", {len(c['missing'])} MISSING" if c.get("missing") else "")
    lines.append(f"checksums {_short(c['path'], wd)}: {state}")
  return lines



def _folder_header(f: dict, workdir: str = "") -> str:
  tags = "".join(f" [{_FOLDER_TAG[r]}]" for r in f["roles"] if r in _FOLDER_TAG)
  path = _short(f["path"], workdir)
  if f.get("folders", 1) > 1 or f.get("folded"):
    return (f"{path}/{tags} subtree: {_files(f['n'])} in {f['folders']} folders, {_sz(f['bytes'])}"
            f" ({_fam_counts(f['families'])}); inventory(path=...) lists it")
  if not f["n"]:
    return f"{path}/{tags} (empty)"
  return f"{path}/{tags} {_files(f['n'])}, {_sz(f['bytes'])}"


def _fold_bulk(all_folders: list, room: int | None = None, workdir: str = "") -> list:
  """Bulk subtrees (many folders, many files) become one line each.

  A folder whose sub-folders are a numbered series (batch_01, batch_02, ...) is
  always folded. Any other bulk subtree is folded only while the folder lines
  would not fit in `room` characters, deepest and largest first, so named
  folders keep a line of their own whenever there is space."""
  alive = {f["path"]: {**f, "folders": 1 if f["n"] else 0, "folded": False} for f in all_folders}
  cut = len(workdir.rstrip("/")) + 1 if workdir else 0

  def below_of(path: str) -> list:
    return [g for q, g in alive.items() if q != path and _under(q, path)]

  def bulk(path: str) -> tuple:
    f = alive.get(path)
    if f is None or f["depth"] == 0 or {"template", "output"} & set(f["roles"]):
      return 0, 0
    below = below_of(path)
    units = sum(1 for g in below if g["n"])
    files = f["n"] + sum(g["n"] for g in below)
    return (units, files) if units >= BULK_FOLDERS and files >= BULK_FILES else (0, 0)

  def fold(path: str) -> None:
    f, below = alive[path], below_of(path)
    fams = dict(f["families"])
    for g in below:
      for k, v in g["families"].items():
        fams[k] = fams.get(k, 0) + v
      del alive[g["path"]]
    f.update({"n": f["n"] + sum(g["n"] for g in below), "bytes": f["bytes"] + sum(g["bytes"] for g in below),
              "families": fams, "folders": f["folders"] + sum(g["folders"] for g in below), "folded": True})

  def series(path: str) -> bool:
    kids = [posixpath.basename(q) for q, g in alive.items() if posixpath.dirname(q) == path and g["n"]]
    if len(kids) < BULK_FOLDERS:
      return False
    shapes = collections.Counter(re.sub(r"\d+", "#", k) for k in kids)
    shape, n = shapes.most_common(1)[0]
    return "#" in shape and n >= 0.8 * len(kids)

  for path in sorted(alive, key=lambda q: (-alive[q]["depth"], q)):
    if path in alive and series(path) and bulk(path)[0]:
      fold(path)
  if room is not None:
    def cost() -> int:
      return sum(max(8, len(q) - cut) + 28 for q, g in alive.items() if g["n"] or g["folded"])
    while cost() > room:
      cands = [(alive[q]["depth"], bulk(q)[0], q) for q in alive]
      cands = [c for c in cands if c[1]]
      if not cands:
        break
      fold(max(cands, key=lambda c: (c[0], c[1], c[2]))[2])
  return [alive[q] for q in sorted(alive)]


def _tree_lines(inv: dict, budget: int) -> tuple:
  """The tree within `budget` characters: folders in path order, files where they fit.

  -> (lines, number of files without a line of their own)."""
  wd = inv.get("workdir", "")
  folders = [f for f in _fold_bulk(inv.get("folders") or [], budget // 2, wd)
             if f["n"] or "output" in f["roles"] or "template" in f["roles"]]
  if not folders:
    return ["(no files listed)"], 0
  modal = (inv.get("mtime") or {}).get("modal", "")
  show_days = (inv.get("mtime") or {}).get("share", 1) < 0.9
  by_dir: dict = collections.defaultdict(list)
  for row in inv.get("files") or []:
    by_dir[posixpath.dirname(row["path"])].append(row)
  headers = {f["path"]: _folder_header(f, wd) for f in folders}
  cost = sum(len(h) + 1 for h in headers.values())
  more_dirs, more_files = int(inv.get("folders_more") or 0), int(inv.get("folders_more_files") or 0)
  extra = []
  if more_dirs:
    extra.append(f"+{more_dirs} more folders ({_files(more_files)}) not in this report:"
                " inventory(path=<folder>) lists them")
  budget -= sum(len(x) + 1 for x in extra) + 90
  if cost > budget:
    lines = _collapsed_tree(folders, budget, wd)
    return lines + extra + ["(files have no line of their own here: inventory(path=<folder>) lists them)"], \
        sum(f["n"] for f in folders) + more_files
  left = budget - cost
  hidden = sum(f["n"] for f in folders if f["folded"])

  def prio(f: dict) -> tuple:
    roles = set(f["roles"])
    codey = f["families"].get("code", 0) > 0.6 * max(1, f["n"])
    if f["depth"] == 0 or roles & {"template", "output"}:
      p = 0
    elif codey or f["n"] > BIG_FOLDER:
      p = 5
    elif "library" in roles:
      p = 4
    elif "superseded" in roles:
      p = 3
    elif "correspondence" in roles:
      p = 2
    else:
      p = 1
    return (p, f["n"], f["path"])

  body: dict = {}
  for f in sorted(folders, key=prio):
    rows = by_dir.get(f["path"]) or []
    if not rows or f["folded"]:
      if not f["folded"]:
        hidden += f["n"]
      continue
    rows = sorted(rows, key=lambda r: (_row_priority(r), r["path"].lower()))
    shown = rows[:8] if f["n"] > BIG_FOLDER else rows
    lines = [_file_line(r, modal if show_days else "") for r in shown]
    total = sum(len(x) + 1 for x in lines)
    if total <= left and len(shown) == f["n"]:
      body[f["path"]] = sorted(lines, key=lambda x: x.lower())
      left -= total
      continue
    hidden += f["n"]
    kept, used = [], 0
    for x in lines:
      if used + len(x) + 1 + 60 > left:
        break
      kept.append(x)
      used += len(x) + 1
    if len(kept) >= 3 or (kept and len(kept) == f["n"]):
      rest = f["n"] - len(kept)
      fams = collections.Counter(r["family"] for r in rows[len(kept):])
      tail = f"  +{_files(rest)} more" + (f" ({_fam_counts(dict(fams), 4)})" if fams else "")
      body[f["path"]] = kept + ([tail] if rest > 0 else [])
      left -= used + (len(tail) + 1 if rest > 0 else 0)
    else:
      note = f"  ({_fam_counts(f['families'], 4)})"
      if len(note) + 1 <= left:
        body[f["path"]] = [note]
        left -= len(note) + 1
  out: list = []
  for f in folders:
    out.append(headers[f["path"]])
    out += body.get(f["path"], [])
  out += extra
  if hidden:
    out.append(f"({_files(hidden)} without a line of their own: inventory(path=<folder>) lists every file)")
  return out, hidden + more_files


def _collapsed_tree(folders: list, budget: int, workdir: str = "") -> list:
  """Too many folders for one line each: fold them into ancestors, deepest level first."""
  max_depth = max(f["depth"] for f in folders)
  for depth in range(max_depth - 1, -1, -1):
    groups: dict = {}
    order: list = []
    for f in folders:
      anc = f["path"]
      for _ in range(max(0, f["depth"] - depth)):
        anc = posixpath.dirname(anc)
      g = groups.get(anc)
      if g is None:
        g = groups[anc] = {"n": 0, "bytes": 0, "folders": 0, "families": {}, "roles": [], "path": anc,
                           "folded": False}
        order.append(anc)
      g["n"] += f["n"]
      g["bytes"] += f["bytes"]
      g["folders"] += f.get("folders", 1)
      g["folded"] = g["folded"] or f["path"] != anc or f.get("folded", False)
      if f["path"] == anc:
        g["roles"] = f["roles"]
      for k, v in f["families"].items():
        g["families"][k] = g["families"].get(k, 0) + v
    lines = [_folder_header(groups[a], workdir) for a in order]
    if sum(len(x) + 1 for x in lines) <= budget or depth == 0:
      kept, used = [], 0
      for x in lines:
        if used + len(x) + 1 > max(0, budget - 40):
          kept.append(f"+{len(lines) - len(kept)} more folders")
          break
        kept.append(x)
        used += len(x) + 1
      return kept
  return []


def _sec_templates(inv: dict, limit: int | None = None) -> list:
  """Templates, output folders and what is already in them. Never dropped."""
  lines = ["## Templates and starting deliverables"]
  templates = inv.get("templates") or []
  shown = templates if limit is None else templates[:limit]
  if templates:
    lines.append("templates (keep their structure; fill in, do not rebuild):")
    for t in shown:
      extra = f" -> matches named deliverable {t['matches']}" if t.get("matches") else ""
      lines.append(f"- {t['path']} {_sz(t['size'])} ({t['why']}){extra}")
    rest = len(templates) - len(shown) + inv.get("templates_more", 0)
    if rest:
      lines.append(f"- +{rest} more templates: inventory(path=<templates folder>)")
  else:
    lines.append("templates: none found by name or folder")
  for key, label in (("forms", "forms/stubs by name"), ("examples", "examples/samples by name")):
    items = inv.get(key) or []
    if items:
      n = 6 if limit is None else 3
      lines.append(f"{label}: " + "; ".join(i["path"] for i in items[:n])
                   + (f" (+{len(items) - n + inv.get(key + '_more', 0)} more)" if len(items) > n else ""))
  outs = inv.get("output_dirs") or []
  if outs:
    for d in outs:
      w = {True: "writable", False: "NOT WRITABLE", None: "writability unknown"}[d.get("writable")]
      real = [c for c in d.get("contents") or [] if c["note"] != "placeholder"]
      place = [c for c in d.get("contents") or [] if c["note"] == "placeholder"]
      n = len(real) if limit is None else min(len(real), 8)
      inside = "; ".join(f"{_rel(c['path'], d['path'])} {_sz(c['size'])}" + (" EMPTY" if c["note"] == "empty" else "")
                         for c in real[:n])
      if len(real) > n or d.get("contents_more"):
        inside += f" (+{len(real) - n + d.get('contents_more', 0)} more)"
      if not real:
        inside = "nothing yet" + (f" (only {posixpath.basename(place[0]['path'])})" if place else "")
      else:
        inside = "ALREADY HOLDS: " + inside
      lines.append(f"output folder {d['path']}/ ({d['why']}; {w}): {inside}")
  else:
    lines.append("output folders: none found by name (use the paths the brief gives)")
  for z in inv.get("zips") or []:
    members = ", ".join(m["name"] for m in z["members"][:12 if limit is None else 6])
    more = z.get("members_more", 0) + max(0, len(z["members"]) - (12 if limit is None else 6))
    lines.append(f"zip {z['path']}: " + (members + (f" (+{more} more)" if more else "") if members else z["note"]))
  return lines



def _sec_signals(inv: dict, level: int) -> list:
  wd = inv.get("workdir", "")
  lines = ["## Revision and status signals (names and folders only: they do NOT settle precedence;"
           " confirm from transmittals, registers, title blocks)"]
  start = len(lines)
  fams = inv.get("revision_families") or []
  n_f = (12, 8, 5, 3)[min(level, 3)]
  for f in fams[:n_f]:
    parts = []
    for m in f["members"][:4]:
      mark = ""
      if m["path"] in f["latest"]:
        mark = " LATEST-BY-NAME"
      elif m["path"] in (f.get("fallback") or []):
        mark = " (highest not marked superseded)"
      marks = (" " + " ".join(m["marks"])) if m["marks"] else ""
      parts.append(f"{m['label']}{mark}{marks} {_short(m['path'], wd)}")
    more = f" | +{len(f['members']) - 4} more" if len(f["members"]) > 4 else ""
    note = f" [{f['conflict'] or f['note']}]" if (f["conflict"] or f["note"]) else ""
    lines.append(f"- family \"{f['key']}\" by {f['basis']}{note}: " + " | ".join(parts) + more)
  rest = len(fams) - n_f + inv.get("revision_families_more", 0)
  if rest > 0:
    lines.append(f"- +{rest} more revision families")
  sig = inv.get("signals") or []
  kinds = ("superseded", "superseded?", "draft", "issued", "change", "addendum", "scope", "excerpt")
  per = (10, 6, 4, 2)[min(level, 3)]
  labels = {"superseded": "superseded/archived", "superseded?": "possibly superseded", "draft": "draft/preliminary",
            "issued": "issued/approved/current", "change": "change counters", "addendum": "addenda/supplements",
            "scope": "other scope/authority", "excerpt": "excerpts"}
  for kind in kinds:
    mine = [s for s in sig if s["kind"] == kind]
    if not mine:
      continue
    if level >= 2 and kind in ("issued", "excerpt", "addendum", "change"):
      lines.append(f"{labels[kind]}: {_files(len({s['path'] for s in mine}))}")
      continue
    by_folder: dict = collections.defaultdict(list)
    named = []
    for s in mine:
      if s["where"] == "folder":
        by_folder[s["text"]].append(s["path"])
      else:
        named.append(s)
    items = []
    covered: set = set()
    for comp, paths in by_folder.items():
      top = posixpath.commonpath([posixpath.dirname(p) for p in paths])
      idx = top.find("/" + comp)
      folder = top[:idx + len(comp) + 1] if idx >= 0 else top
      tagged = sum(1 for s in named if s["path"] in paths)
      covered |= set(paths)
      items.append(f"{_short(folder, wd)}/ (folder \"{comp}\"): {_files(len(paths))}"
                   + (f", {tagged} also tagged in the name" if tagged else ""))
    seen: set = set()
    for s in named:
      if s["path"] in seen or s["path"] in covered:
        continue
      seen.add(s["path"])
      items.append(f"{_short(s['path'], wd)} (\"{s['text']}\")")
    shown = items[:per]
    lines.append(f"{labels[kind]}: " + "; ".join(shown) + (f"; +{len(items) - per} more" if len(items) > per else ""))
  dated = inv.get("dated_sets") or []
  if dated and level < 2:
    lines.append("dated sets (editions or a series?): " + "; ".join(
        f"\"{d['key']}\" x{d['n']} {d['first']}..{d['last']} in {_short(d['dir'], wd)}/" for d in dated[:5])
                 + (f"; +{len(dated) - 5} more" if len(dated) > 5 else ""))
  if len(lines) == start:
    lines.append("none in file or folder names")
  return lines



def _sec_corr(inv: dict, level: int) -> list:
  wd = inv.get("workdir", "")
  corr = inv.get("correspondence") or []
  logs = inv.get("logs") or []
  total = len(corr) + inv.get("correspondence_more", 0)
  lines = ["## Correspondence and logs"]
  if not corr and not logs:
    return lines + ["none found by name, folder or extension"]
  if level >= 2 and corr:
    folders = collections.Counter(posixpath.dirname(c["path"]) for c in corr)
    lines.append(f"{total} correspondence files: "
                 + "; ".join(f"{_short(d, wd)}/ {n}" for d, n in folders.most_common(4)))
  else:
    n = 14 if level == 0 else 7
    for c in corr[:n]:
      mail = c.get("mail") or {}
      head = ""
      if mail:
        head = " | " + "; ".join(f"{k}: {mail[k]}" for k in ("date", "from", "subject") if mail.get(k))
      lines.append(f"- {_short(c['path'], wd)}" + (f" [{c['date']}]" if c["date"] and not mail else "") + head)
    if total > n:
      lines.append(f"- +{total - n} more (sorted by the date in the name)")
  if logs:
    n = 6 if level == 0 else 3
    lines.append("logs: " + "; ".join(_short(p, wd) for p in logs[:n])
                 + (f" (+{len(logs) - n + inv.get('logs_more', 0)} more)" if len(logs) > n else ""))
  return lines


def _sec_traps(inv: dict, level: int, limit: int | None = None) -> list:
  wd = inv.get("workdir", "")
  lines = ["## Possible conflicts and traps"]
  items = list(inv.get("conflicts") or [])
  shown = items if limit is None else items[:limit]
  lines += [f"- {c}" for c in shown]
  if len(items) > len(shown):
    lines.append(f"- +{len(items) - len(shown)} more flags")
  dups = inv.get("duplicates") or []
  if dups and level < 3:
    pairs: dict = collections.Counter()
    singles = []
    for g in dups:
      a = g["paths"][0]
      for b in g["paths"][1:]:
        ca, cb = a.split("/"), b.split("/")
        k = 0
        while k < min(len(ca), len(cb)) - 1 and ca[-1 - k] == cb[-1 - k]:
          k += 1
        key = ("/".join(ca[:len(ca) - k]), "/".join(cb[:len(cb) - k]))
        pairs[key] += 1
        singles.append((key, f"{_short(a, wd)} == {_short(b, wd)} ({g['by']})"))
    done: set = set()
    n = 0
    cap = (6, 3, 2)[min(level, 2)]
    for key, text in singles:
      if n >= cap:
        break
      if pairs[key] >= 3:
        if key not in done:
          done.add(key)
          n += 1
          lines.append(f"- duplicates: {pairs[key]} files under {_short(key[1], wd)}/ repeat"
                       f" {_short(key[0], wd)}/ (same names and sizes)")
      else:
        n += 1
        lines.append(f"- duplicate: {text}")
    total = len(dups) + inv.get("duplicates_more", 0)
    if total > n:
      lines.append(f"- {total} duplicate groups in all (same name and size)")
  elif dups:
    lines.append(f"- {len(dups) + inv.get('duplicates_more', 0)} duplicate groups (same name and size)")
  for e in (inv.get("errors") or [])[:3]:
    lines.append(f"- probe step failed: {e.get('stage')} ({str(e.get('error'))[:70]})")
  if len(lines) == 1:
    lines.append("none visible from names, sizes and checksums")
  return lines


def _sec_mcp(inv: dict, level: int) -> list:
  mcp = inv.get("mcp") or {}
  lines = ["## MCP servers and tool families"]
  if not mcp.get("servers") and not mcp.get("summary"):
    return lines + ["none listed in the task frame"]
  cap = (1800, 900, 400, 200)[min(level, 3)]
  summary = (mcp.get("summary") or "").strip()
  if summary:
    lines.append(summary if len(summary) <= cap else summary[:cap].rstrip() + " … (search_tools for the rest)")
  else:
    lines.append(f"servers: {', '.join(mcp.get('servers') or [])}; no tool catalog yet"
                 + (f" ({mcp['error'][:80]})" if mcp.get("error") else "") + ": use search_tools")
  return lines


def _sec_questions(inv: dict, level: int) -> list:
  items = inv.get("open_questions") or []
  n = len(items) if level < 2 else 3
  return ["## Open questions"] + [f"- {q}" for q in items[:n]]


def _minimal(inv: dict, max_chars: int) -> str:
  head = ("# Inventory (minimal: the probe failed; list folders yourself with bash)\n"
          f"workdir: {inv.get('workdir', '?')}\n")
  if (inv.get("capabilities") or {}).get("ok"):
    head += "\n".join(_sec_container(inv, 2)) + "\n"
  if (inv.get("mcp") or {}).get("summary"):
    head += "\n".join(_sec_mcp(inv, 2)) + "\n"
  head += "## ls -la of the workdir\n"
  body = inv.get("ls") or "(no listing available)"
  note = "\n".join(f"- probe step failed: {e.get('stage')} ({str(e.get('error'))[:80]})"
                   for e in (inv.get("errors") or [])[:4])
  text = head + "```\n" + body.strip() + "\n```\n" + note
  if len(text) > max_chars:
    room = max(0, max_chars - len(head) - len(note) - 60)
    text = head + "```\n" + body.strip()[:room] + "\n[cut]\n```\n" + note
  return text[:max_chars]


def render_inventory(inv: dict, max_chars: int = DEFAULT_MAX_CHARS) -> str:
  """The compact markdown report. Always `len(result) <= max_chars`.

  Detail is dropped in this order as space runs out: (1) per-file lines of the
  largest, library, archive and code folders, then of all folders; (2) lists
  of duplicates, correspondence and status signals shrink to counts; (3) the
  capability and MCP blocks shrink; (4) the tree becomes per-root totals;
  (5) only then are the templates / output folders / conflict lists capped,
  with explicit "+N more" counts.
  """
  max_chars = max(400, int(max_chars or DEFAULT_MAX_CHARS))
  if not isinstance(inv, dict) or inv.get("minimal"):
    return _minimal(inv if isinstance(inv, dict) else {}, max_chars)
  title = ("# Inventory (probe: names, sizes, places and checksums; contents not read)\n"
           f"Paths without a leading / are relative to the workdir {inv.get('workdir', '?')} (the cwd of bash).")
  tree_head = "## Tree (folder: files, size; file: name size [type] flags)"

  def compose(level: int, with_tree: bool) -> tuple:
    t_lim = None if level < 4 else (12 if level == 4 else 5)
    # Order: what must survive a head+tail clip sits at both ends, the bulky tree in the middle.
    fixed = [[title], _sec_container(inv, level), _sec_roots(inv, level),
             _sec_templates(inv, t_lim), _sec_traps(inv, level, t_lim)]
    after = [_sec_signals(inv, level), _sec_corr(inv, level), _sec_mcp(inv, level), _sec_questions(inv, level)]
    budget = max_chars - sum(len(x) + 1 for sec in fixed + after for x in sec) - len(tree_head) - 12
    hidden = int(inv.get("n_files") or 0)
    tree: list = []
    if with_tree:
      if budget < min(300, max_chars // 10):
        return None, hidden
      lines, hidden = _tree_lines(inv, budget)
      tree = [tree_head] + lines
    elif budget + len(tree_head) >= 110:
      n_fold = len(inv.get("folders") or []) + inv.get("folders_more", 0)
      tree = [f"## Tree omitted for space: {_files(hidden)} in {n_fold} folders; use inventory(path=<folder>)"]
    return "\n".join("\n".join(sec) for sec in fixed + [tree] + after if sec), hidden

  # 1. the first detail level whose tree lists every file; 2. else the level with the fewest unlisted files
  best = None
  for level in (0, 1, 2):
    text, hidden = compose(level, True)
    if text is None or len(text) > max_chars:
      continue
    if hidden == 0:
      return text
    if best is None or hidden < best[1]:
      best = (text, hidden)
  if best is not None:
    return best[0]
  # 3. no room for a tree; 4-5. cap even the protected lists
  last = ""
  for level in (3, 4, 5):
    text, _ = compose(level, False)
    last = text or last
    if text is not None and len(text) <= max_chars:
      return text
  # last resort: keep the head of the most cut version, with a marker
  note = "\n[inventory cut at the size limit: use inventory(path=...)]"
  return last[:max(0, max_chars - len(note))] + note


# ---------------------------------------------------------------- the tool


def _load_rows(ctx, inv: dict) -> list:
  path = inv.get("files_path")
  if path:
    try:
      with open(path, encoding="utf-8") as f:
        rows = json.load(f)
      if isinstance(rows, list):
        return rows
    except (OSError, ValueError):
      pass
  return list(inv.get("files") or [])


def render_subtree(rows: list, path: str, max_chars: int = DEFAULT_MAX_CHARS, note: str = "") -> str:
  """Every file under `path`, one line each, grouped by folder."""
  mine = sorted((r for r in rows if _under(r["path"], path)), key=lambda r: r["path"])
  total = sum(max(0, r["size"]) for r in mine)
  head = f"# Inventory of {path}/: {len(mine)} files, {_sz(total)}" + (f" ({note})" if note else "")
  if not mine:
    return head + "\n(no files listed under this path)"
  lines = [head]
  used = len(head) + 1
  current = None
  for i, r in enumerate(mine):
    d = posixpath.dirname(r["path"])
    add = []
    if d != current:
      add.append(f"{d}/")
    add.append(_file_line(r, with_day=True))
    cost = sum(len(x) + 1 for x in add)
    if used + cost + 70 > max_chars:
      rest = mine[i:]
      fams = collections.Counter(x["family"] for x in rest)
      lines.append(f"+{len(rest)} more files ({_fam_counts(dict(fams))}): narrow `path` or use detail=\"full\"")
      break
    current = d
    lines += add
    used += cost
  return "\n".join(lines)[:max_chars]


def _truthy(value: Any) -> bool:
  if isinstance(value, str):
    return value.strip().lower() in ("1", "true", "yes", "on")
  return bool(value)


async def _inventory_tool(ctx, args: dict):
  args = args if isinstance(args, dict) else {}
  path = str(args.get("path") or "").strip()
  refresh = _truthy(args.get("refresh"))
  full = str(args.get("detail") or "").strip().lower() == "full"
  base = int(getattr(ctx.cfg, "inventory_chars", DEFAULT_MAX_CHARS) or DEFAULT_MAX_CHARS)
  limit = FULL_MAX_CHARS if full else base
  state = ctx.state
  try:
    inv = state.meta.get("inventory") if isinstance(state.meta, dict) else None
    if refresh or not isinstance(inv, dict) or inv.get("minimal"):
      inv = await build_inventory(ctx, budget_sec=150, reuse_capabilities=True)
      state.inventory_md = render_inventory(inv, base)
      state.save()
    if not path:
      if full:
        return ToolResult(render_inventory(inv, limit))
      if not state.inventory_md:
        state.inventory_md = render_inventory(inv, base)
      return ToolResult(state.inventory_md)
    path = _norm(path if path.startswith("/") else posixpath.join(ctx.workdir or "/", path))
    if any(_under(path, d) for d in inv.get("infra_dirs") or []):
      return ToolResult(f"{path} is application or evaluation infrastructure, not project files: it is not"
                        " listed. Use the MCP app tools for app data.")
    rows = _load_rows(ctx, inv)
    covered = any(_under(r["path"], path) for r in rows)
    cut = any(r.get("truncated") and _under(path, r["path"]) for r in inv.get("roots") or [])
    in_app = any(_under(path, a) for a in inv.get("app_dirs") or [])  # only its overlay files are listed
    note = "cached"
    if (not covered or cut) and not in_app:
      entries, truncated, err = await _find(ctx, path, time.monotonic() + 90)
      if err and not entries:
        return ToolResult(f"error: could not list {path}: {err}", ok=False)
      part = filter_entries(entries, path, _norm(state.task_workdir) if state.task_workdir else "")
      fresh = part["files"]
      for r in fresh:
        classify_file(r, path)
      revision_families(fresh)
      rows = [_public_row(r) for r in fresh]
      note = "listed now" + ("; LISTING CUT" if truncated else "")
    return ToolResult(render_subtree(rows, path, limit, note))
  except _Cancelled:
    raise
  except Exception as exc:  # pylint: disable=broad-exception-caught
    try:
      state.failure("inventory", "tool_call_error", tool="inventory", note=type(exc).__name__)
    except Exception:  # pylint: disable=broad-exception-caught
      pass
    return ToolResult(f"error: inventory failed ({_exc(exc)}); list the folder with bash instead", ok=False)


def specs(ctx) -> list:  # pylint: disable=unused-argument
  return [ToolSpec(
      name="inventory",
      description=(
          "The probe's file inventory of the task container (cached; never re-list folders by hand)."
          " No arguments: the report (capabilities, tree, templates and output folders, revision and"
          " status signals, correspondence, traps, MCP). `path`: every file under one folder with size,"
          " date, type and flags. `refresh=true`: rebuild after files were written or changed."
          " `detail=\"full\"`: a longer report."),
      parameters=params(
          path="string: absolute folder (or one relative to the workdir) to list in full",
          refresh="boolean: rebuild the inventory first (after writing deliverables)",
          detail={"type": "string", "enum": ["summary", "full"], "description": "full = longer, less collapsed"}),
      handler=_inventory_tool,
      access=READ,
      clip=False,
  )]
