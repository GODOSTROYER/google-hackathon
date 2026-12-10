# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""Memory tools: the notebook, the two ledgers, and contract / plan submission.

Everything here changes harness-side state only (access class MEMORY). The
contract and the plan are also mirrored into the task container's harness
working directory (`state.task_workdir`, never a deliverable folder) so that a
shell in the task container can read them.

Public API:
  specs(ctx) -> list[ToolSpec]            notebook, ledger_number, ledger_constraint,
                                          ledger_show, submit_contract, submit_plan
  validate_contract(obj, workdir=None) -> (contract, problems)
  render_contract(contract, max_chars=3000) -> str
  render_ledger(ledger, max_chars=2500) -> str
  extract_json(text) -> obj | None
  parse_number(value) -> (float | None, text, trailing)
  ledger_tally(ledger) -> dict
  plan_coverage(contract, plan_md) -> list[str]
"""

from __future__ import annotations

import ast
import asyncio
import json
import math
import posixpath
import re

from harness import state as state_mod
from harness import tooling

TASK_TYPES = ("calculation", "drawing", "model", "memo", "review", "mixed", "unknown")
DISCIPLINES = ("electrical", "mechanical", "civil", "structural", "unknown")
KINDS = ("file", "zip", "dir", "app_record")
STATUSES = ("pass", "fail", "unknown", "assumed")
NOTEBOOK_SECTIONS = ("Facts", "Decisions", "Key numbers", "Deliverable status", "Open questions", "Next steps")

_MAX = {"deliverables": 60, "requirements": 250, "hard_constraints": 150, "ambiguities": 40, "app_actions": 40}


def _reraise_cancel(exc: BaseException) -> None:
  """Re-raises `exc` when it is a cancellation (hard rule 1)."""
  if isinstance(exc, asyncio.CancelledError):
    raise exc
  try:
    import taskbridge  # pylint: disable=import-outside-toplevel
    if isinstance(exc, taskbridge.Cancelled):
      raise exc
  except ImportError:
    if type(exc).__name__ == "Cancelled":
      raise exc


# --------------------------------------------------------------------------
# JSON from model text
# --------------------------------------------------------------------------

_SMART = {"“": '"', "”": '"', "‘": "'", "’": "'", "﻿": ""}
_BARE = {"True": "true", "False": "false", "None": "null", "NaN": "null", "nan": "null",
         "Infinity": "null", "-Infinity": "null", "undefined": "null"}


def _repair_json(s: str, close: bool = False) -> str:
  """Best-effort repair of almost-JSON: comments, trailing commas, single
  quotes, Python literals; with `close`, also closes a truncated document."""
  out: list = []
  stack: list = []
  i, n = 0, len(s)
  while i < n:
    ch = s[i]
    if ch in "\"'":
      quote = ch
      j = i + 1
      buf = []
      closed = False
      while j < n:
        c = s[j]
        if c == "\\" and j + 1 < n:
          nxt = s[j + 1]
          buf.append("'" if nxt == "'" else c + nxt)
          j += 2
          continue
        if c == quote:
          closed = True
          break
        if c == '"':
          buf.append('\\"')
        elif c == "\n":
          buf.append("\\n")
        elif c == "\r":
          buf.append("\\r")
        elif c == "\t":
          buf.append("\\t")
        else:
          buf.append(c)
        j += 1
      out.append('"' + "".join(buf) + '"')
      i = j + 1 if closed else n
      continue
    if ch == "/" and i + 1 < n and s[i + 1] == "/":
      j = s.find("\n", i)
      i = n if j < 0 else j
      continue
    if ch == "/" and i + 1 < n and s[i + 1] == "*":
      j = s.find("*/", i + 2)
      i = n if j < 0 else j + 2
      continue
    if ch in "{[":
      stack.append("}" if ch == "{" else "]")
      out.append(ch)
      i += 1
      continue
    if ch in "}]":
      # drop a trailing comma before the closer
      k = len(out) - 1
      while k >= 0 and out[k].isspace():
        k -= 1
      if k >= 0 and out[k] == ",":
        del out[k]
      if stack:
        stack.pop()
      out.append(ch)
      i += 1
      continue
    if ch.isdigit() or (ch in "-+." and i + 1 < n and (s[i + 1].isdigit() or s[i + 1] == ".")):
      j = i + 1
      while j < n and (s[j].isdigit() or s[j] in ".eE" or (s[j] in "+-" and s[j - 1] in "eE")):
        j += 1
      out.append(s[i:j])
      i = j
      continue
    if ch.isalpha() or ch == "_":
      j = i
      while j < n and (s[j].isalnum() or s[j] == "_"):
        j += 1
      word = s[i:j]
      if word in _BARE:
        out.append(_BARE[word])
      elif word in ("true", "false", "null"):
        out.append(word)
      else:
        # a bare key (JavaScript style) becomes a quoted key; other bare words
        # are kept quoted too, so the document still parses
        out.append(json.dumps(word))
      i = j
      continue
    out.append(ch)
    i += 1
  text = "".join(out)
  if close and stack:
    text = text.rstrip()
    text = re.sub(r"[,:]\s*$", "", text)
    # a dangling key without a value: `{"a": 1, "b"` -> drop the key
    text = re.sub(r',\s*"(?:[^"\\]|\\.)*"\s*$', "", text) if stack[-1] == "}" else text
    if stack[-1] == "}" and re.search(r'\{\s*"(?:[^"\\]|\\.)*"\s*$', text):
      text = re.sub(r'"(?:[^"\\]|\\.)*"\s*$', "", text)
    text += "".join(reversed(stack))
  return text


def _loads_lenient(text: str, info: dict | None = None):
  text = text.strip()
  if not text:
    return None
  try:
    return json.loads(text)
  except (ValueError, RecursionError):
    pass
  for old, new in _SMART.items():
    text = text.replace(old, new)
  for close in (False, True):
    try:
      obj = json.loads(_repair_json(text, close=close))
    except (ValueError, RecursionError, IndexError):
      continue
    if close and info is not None and isinstance(obj, (dict, list)):
      info["cut"] = True  # the text ended inside the document: it was closed best-effort
    return obj
  try:
    py = re.sub(r"\btrue\b", "True", re.sub(r"\bfalse\b", "False", re.sub(r"\bnull\b", "None", text)))
    return ast.literal_eval(py)
  except (ValueError, SyntaxError, MemoryError, RecursionError, TypeError):
    return None


def _balanced_spans(s: str) -> list:
  """Top-level {...} / [...] spans of `s` (string-aware); an unclosed span
  runs to the end of the text."""
  spans = []
  i, n = 0, len(s)
  while i < n:
    if s[i] not in "{[":
      i += 1
      continue
    depth, j, quote = 0, i, ""
    while j < n:
      c = s[j]
      if quote:
        if c == "\\":
          j += 1
        elif c == quote:
          quote = ""
      elif c == '"':
        quote = c
      elif c in "{[":
        depth += 1
      elif c in "}]":
        depth -= 1
        if depth == 0:
          break
      j += 1
    spans.append(s[i:j + 1])
    i = j + 1
  return spans


def extract_json(text, info: dict | None = None):
  """Returns the JSON object/array found in model text, or None.

  `info`, when given, gets `info["cut"] = True` if the text ended inside the
  document and it had to be closed (a reply cut at the output limit).

  Accepts a dict/list as is, plain JSON, JSON inside ``` fences, JSON with
  prose around it, trailing commas, comments, single quotes, Python literals,
  and a document cut off at the output limit (closed best-effort).
  """
  if isinstance(text, (dict, list)):
    return text
  if isinstance(text, (bytes, bytearray)):
    text = bytes(text).decode("utf-8", "replace")
  if not isinstance(text, str):
    return None
  s = text.strip().lstrip("﻿")
  if not s:
    return None
  candidates = [s]
  fenced = [m.group(1).strip() for m in re.finditer(r"```[A-Za-z0-9_+-]*[ \t]*\r?\n?(.*?)```", s, re.S)]
  candidates += sorted((f for f in fenced if f), key=len, reverse=True)
  open_fence = re.search(r"```[A-Za-z0-9_+-]*[ \t]*\r?\n", s)
  if open_fence and not fenced:
    candidates.append(s[open_fence.end():])
  candidates += sorted(_balanced_spans(s), key=len, reverse=True)[:6]
  seen = set()
  for cand in candidates:
    if cand in seen:
      continue
    seen.add(cand)
    found: dict = {}
    obj = _loads_lenient(cand, found)
    if isinstance(obj, str):  # double-encoded JSON
      inner = _loads_lenient(obj, found)
      obj = inner if isinstance(inner, (dict, list)) else None
    if isinstance(obj, tuple):
      obj = list(obj)
    if isinstance(obj, (dict, list)):
      if info is not None and found.get("cut"):
        info["cut"] = True
      return obj
  return None


# --------------------------------------------------------------------------
# small coercion helpers
# --------------------------------------------------------------------------

def _s(v, limit: int = 600) -> str:
  if v is None:
    return ""
  if isinstance(v, str):
    out = v.strip()
  elif isinstance(v, bool):
    out = "true" if v else "false"
  elif isinstance(v, (int, float)):
    out = repr(v) if isinstance(v, float) and not v.is_integer() else str(int(v) if isinstance(v, float) else v)
  elif isinstance(v, (list, tuple)):
    out = "; ".join(_s(x, limit) for x in v if x is not None)
  else:
    try:
      out = json.dumps(v, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
      out = str(v)
  if out.lower() in ("null", "none", "n/a", "na"):
    return ""
  return out if len(out) <= limit else out[:limit - 1].rstrip() + "…"


def _bool(v, default: bool) -> bool:
  if isinstance(v, bool):
    return v
  if isinstance(v, (int, float)):
    return bool(v)
  if isinstance(v, str):
    t = v.strip().lower()
    if t in ("true", "yes", "y", "1", "hard", "mandatory", "must", "required", "critical", "high", "blocker",
             "safety", "gate"):
      return True
    if t in ("false", "no", "n", "0", "soft", "optional", "preference", "low", "minor", "info"):
      return False
  return default


def _get(d: dict, *names):
  for name in names:
    if name in d and d[name] is not None:
      return d[name]
  lowered = {str(k).lower().replace("-", "_").replace(" ", "_"): v for k, v in d.items()}
  for name in names:
    if name in lowered and lowered[name] is not None:
      return lowered[name]
  return None


_BULLET = re.compile(r"^\s*(?:[-*•]+|\d{1,3}[.)])\s+")


def _str_list(v, split_commas: bool = True, limit: int = 200) -> list:
  """A list of non-empty strings from a list, a JSON string or a delimited string."""
  if v is None:
    return []
  if isinstance(v, str):
    t = v.strip()
    if not t or t.lower() in ("null", "none", "n/a", "[]"):
      return []
    if t[0] in "[{":
      obj = extract_json(t)
      if isinstance(obj, list):
        return _str_list(obj, split_commas, limit)
    if "\n" in t or ";" in t or "|" in t:
      parts = re.split(r"[\n;|]+", t)
    elif split_commas and "," in t:
      parts = t.split(",")
    else:
      parts = [t]
    items = [_BULLET.sub("", p).strip().strip("`\"'").strip() for p in parts]
  elif isinstance(v, dict):
    items = [_s(x, limit) for x in v.values()] if not any(isinstance(x, (dict, list)) for x in v.values()) \
        else [_s(k, limit) for k in v]
  elif isinstance(v, (list, tuple, set)):
    items = []
    for x in v:
      if isinstance(x, dict):
        name = _get(x, "name", "title", "text", "value")
        items.append(_s(name if name is not None else x, limit))
      else:
        items.append(_s(x, limit))
  else:
    items = [_s(v, limit)]
  out, seen = [], set()
  for it in items:
    if it and it not in seen:
      seen.add(it)
      out.append(it)
  return out


def _obj_list(v, single_keys: tuple) -> list:
  """A list of items (dicts or scalars) from whatever the model sent."""
  if v is None:
    return []
  if isinstance(v, str):
    t = v.strip()
    if not t or t.lower() in ("null", "none", "n/a", "[]"):
      return []
    obj = extract_json(t) if t[0] in "[{`" else None
    if obj is not None:
      return _obj_list(obj, single_keys)
    return [_BULLET.sub("", p).strip() for p in re.split(r"[\n;]+", t) if _BULLET.sub("", p).strip()]
  if isinstance(v, dict):
    lowered = {str(k).lower() for k in v}
    if lowered & set(single_keys):
      return [v]
    out = []
    for k, item in v.items():  # mapping id -> item
      if isinstance(item, dict):
        out.append({"id": k, **item} if "id" not in item else item)
      elif item is not None:
        out.append({"id": k, "_text": item})
    return out
  if isinstance(v, (list, tuple)):
    return [x for x in v if x is not None and x != ""]
  return [v]


_NUM = re.compile(
    r"^([-+]?(?:\d{1,3}(?:[ \u00a0_]\d{3})+(?:\.\d+)?|\d[\d,]*(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?)\s*(.*)$", re.S)


def parse_number(v) -> tuple:
  """(float | None, original text, trailing text) for a number or numeric string.

  Accepts thousands separators ("1,234.5"), a decimal comma ("12,5"), a
  unicode minus, and a trailing unit or percent sign (returned as `trailing`).
  """
  if isinstance(v, bool) or v is None:
    return None, _s(v), ""
  if isinstance(v, (int, float)):
    f = float(v)
    return (f if math.isfinite(f) else None), _s(v), ""
  text = str(v).strip()
  t = text.replace("−", "-").replace("–", "-")
  m = _NUM.match(t)
  if not m:
    return None, text, ""
  num, rest = m.group(1).strip(), m.group(2).strip()
  num = num.replace("_", "").replace(" ", "").replace(" ", "")
  if "," in num:
    head, _, tail = num.rpartition(",")
    if "." not in num and num.count(",") == 1 and len(tail) != 3:
      num = head + "." + tail  # decimal comma
    else:
      num = num.replace(",", "")
  try:
    f = float(num)
  except ValueError:
    return None, text, ""
  if not math.isfinite(f):
    return None, text, ""
  return f, text, rest


def _fmt_num(v) -> str:
  if v is None or v == "":
    return ""
  if isinstance(v, bool):
    return str(v)
  if isinstance(v, (int, float)):
    f = float(v)
    if not math.isfinite(f):
      return str(v)
    if f.is_integer() and abs(f) < 1e15:
      return str(int(f))
    return f"{f:.6g}"
  return str(v)


def _cut(text, n: int) -> str:
  text = " ".join(str(text or "").split())
  return text if len(text) <= n else text[:max(1, n - 1)].rstrip() + "…"


# --------------------------------------------------------------------------
# contract validation
# --------------------------------------------------------------------------

_ID_OK = re.compile(r"^[A-Za-z][A-Za-z0-9_.\-]{0,15}$")
_TYPE_SYN = {
    "calculation": ("calc", "sizing", "schedule", "analysis", "estimate", "workbook", "design"),
    "drawing": ("dxf", "cad", "sheet", "plan set"),
    "model": ("ifc", "bim", "3d", "simulation"),
    "memo": ("report", "letter", "narrative", "memorandum", "note", "specification", "response"),
    "review": ("verification", "check", "audit", "disposition"),
}
_DISC_SYN = {
    "electrical": ("power", "electric", "lighting", "solar", "pv"),
    "mechanical": ("hvac", "piping", "plumbing", "thermal", "fire", "mep", "fluid"),
    "civil": ("geotech", "site", "drainage", "grading", "stormwater", "earthwork"),
    "structural": ("structure", "seismic", "steel", "concrete", "framing"),
}
_SUSPICIOUS = re.compile(r"[<>{}*?|\"\n\r\t]|\.\.\.|/path/to/|/absolute/path|^/?path/")


def _enum(value, allowed: tuple, synonyms: dict) -> str:
  t = _s(value, 200).lower()
  if not t:
    return "unknown"
  if t in allowed:
    return t
  hits = [a for a in allowed if a != "unknown" and re.search(rf"\b{a}", t)]
  if len(hits) == 1:
    return hits[0]
  if len(hits) > 1:
    return "mixed" if "mixed" in allowed else hits[0]
  syn = [k for k, words in synonyms.items() if any(w in t for w in words)]
  if len(syn) == 1:
    return syn[0]
  if len(syn) > 1 and "mixed" in allowed:
    return "mixed"
  return "unknown"


def _strip_wrappers(p: str) -> str:
  p = p.strip()
  for _ in range(4):
    if len(p) >= 2 and p[0] == p[-1] and p[0] in "`'\"":
      p = p[1:-1].strip()
    elif len(p) >= 2 and p[0] in "“‘" and p[-1] in "”’":
      p = p[1:-1].strip()
    else:
      break
  return p.strip("`").strip()


def normalise_path(raw, workdir: str | None = None) -> tuple:
  """(path, is_dir_hint, problems). Keeps the exact case; makes it absolute."""
  problems: list = []
  p = _strip_wrappers(_s(raw, 1000))
  if p.startswith("file://"):
    p = p[7:]
  if not p:
    return "", False, ["empty path"]
  is_dir = p.endswith("/") and len(p) > 1
  if "\\" in p:
    problems.append("contains a backslash (write it exactly as the brief does, with / separators)")
  if p.startswith("~"):
    problems.append("starts with ~ (use the absolute path)")
  elif not p.startswith("/"):
    if workdir:
      resolved = posixpath.join(workdir, p)
      problems.append(f"relative path '{p}' resolved against the workdir -> '{posixpath.normpath(resolved)}' "
                      "(confirm this is where the brief wants it)")
      p = resolved
    else:
      problems.append(f"relative path '{p}' (give the absolute path)")
  if p.startswith("/"):
    p = posixpath.normpath(p)
    if p.startswith("//"):
      p = "/" + p.lstrip("/")
  if _SUSPICIOUS.search(p):
    problems.append("looks like a placeholder or contains characters a real path would not (<>{}*?|\" or ...)")
  if any(part != part.strip() for part in p.split("/")):
    problems.append("has a space next to a path separator")
  if p.endswith(".") and not is_dir:
    problems.append("ends with a dot")
  return p, is_dir, problems


def _format_of(path: str) -> str:
  base = posixpath.basename(path)
  if "." not in base.strip("."):
    return ""
  return base.rsplit(".", 1)[1].lower()


def _assign_ids(rows: list, prefix: str) -> None:
  used = set()
  for r in rows:
    rid = _s(r.get("id"), 40)
    if rid and _ID_OK.match(rid) and rid not in used:
      r["id"] = rid
      used.add(rid)
    else:
      r["id"] = ""
  n = 1
  for r in rows:
    if not r["id"]:
      while f"{prefix}{n}" in used:
        n += 1
      r["id"] = f"{prefix}{n}"
      used.add(r["id"])


def _norm_key(text: str) -> str:
  return re.sub(r"[^a-z0-9]+", " ", str(text).lower()).strip()


def _template(v, workdir, label: str, problems: list):
  t = _strip_wrappers(_s(v, 1000))
  if not t or t.lower() in ("null", "none", "n/a", "no", "false", "-"):
    return None
  path, _, probs = normalise_path(t, workdir)
  for p in probs:
    problems.append(f"{label} template: {p}")
  return path or None


def _layout(v, workdir, label: str, problems: list) -> list:
  out, seen = [], set()
  for item in _obj_list(v, ("member", "path", "name", "file")):
    if isinstance(item, dict):
      member = _strip_wrappers(_s(_get(item, "member", "path", "name", "file", "_text"), 500))
      fmt = _s(_get(item, "format", "type"), 20).lower().lstrip(".")
      tpl = _template(_get(item, "template"), workdir, f"{label} member '{member}'", problems)
    else:
      member, fmt, tpl = _strip_wrappers(_s(item, 500)), "", None
    member = member.lstrip("/") if member.startswith("./") or member.startswith("/") else member
    member = member[2:] if member.startswith("./") else member
    if not member or member in seen:
      continue
    seen.add(member)
    out.append({"member": member, "format": fmt or _format_of(member), "template": tpl})
  return out


def _deliverables(raw, workdir, problems: list) -> list:
  rows: list = []
  by_path: dict = {}
  for item in _obj_list(raw, ("path", "file", "filename", "file_path", "filepath", "output_path", "kind")):
    if (isinstance(item, dict) and "_text" in item and isinstance(item.get("id"), str)
        and _get(item, "path", "file", "file_path", "filepath", "output_path", "filename") is None
        and ("/" in item["id"] or _format_of(item["id"]))):
      item = {"path": item["id"], "note": item["_text"]}  # a mapping path -> description
    if isinstance(item, dict):
      d = item
      raw_path = _get(d, "path", "file", "file_path", "filepath", "output_path", "filename", "_text")
    else:
      d, raw_path = {}, item
    kind = _s(_get(d, "kind"), 30).lower().replace(" ", "_").replace("-", "_")
    if kind in ("directory", "folder"):
      kind = "dir"
    if kind in ("app", "record", "app_action", "email", "record_update"):
      kind = "app_record"
    rid = _s(d.get("id"), 40) if d else ""
    label = rid or f"deliverable {len(rows) + 1}"
    if kind == "app_record" and not _s(raw_path):
      path, is_dir, probs = "", False, []
    else:
      path, is_dir, probs = normalise_path(raw_path, workdir)
    if not path and kind != "app_record":
      problems.append(f"{label}: no path given (dropped)")
      continue
    for p in probs:
      problems.append(f"{label}: {p}")
    wd = (workdir or "").rstrip("/")
    if wd and path.startswith("/") and not probs and path != wd and not path.startswith(wd + "/"):
      problems.append(f"note: {label}: '{path}' is outside the task workdir {wd} (keep it only if the brief "
                      "names exactly this path)")
    ext = _format_of(path)
    if kind not in KINDS:
      kind = "dir" if is_dir else ("zip" if ext == "zip" else "file")
    elif kind == "file" and is_dir:
      kind = "dir"
    elif kind in ("file", "dir") and ext == "zip":
      kind = "zip"
    given_fmt = _s(_get(d, "format", "type", "extension"), 20).lower().lstrip(".") if d else ""
    if kind == "dir":
      fmt = "dir"
    elif kind == "app_record":
      fmt = given_fmt or "record"
    else:
      fmt = ext or given_fmt
      if ext and given_fmt and given_fmt != ext and not (given_fmt, ext) in (("markdown", "md"), ("text", "txt"), ("excel", "xlsx"), ("word", "docx")):
        problems.append(f"{label}: format says '{given_fmt}' but the path ends in '.{ext}' (kept '.{ext}'; "
                        "fix whichever is wrong)")
      if not fmt:
        problems.append(f"note: {label}: path '{path}' has no extension (is it a folder? then set kind to 'dir')")
    row = {
        "id": rid, "path": path, "kind": kind, "format": fmt,
        "required_contents": _str_list(_get(d, "required_contents", "required_content", "contents", "required",
                                            "must_contain") if d else None),
        "layout": _layout(_get(d, "layout", "members") if d else None, workdir, label, problems),
        "template": _template(_get(d, "template") if d else None, workdir, label, problems),
        "grading_surface": _s(_get(d, "grading_surface", "graded_by") if d else None, 200),
    }
    if kind == "app_record":
      row["note"] = _s(_get(d, "note", "description", "action"), 300)
    if path and path in by_path:
      first = by_path[path]
      for name in row["required_contents"]:
        if name not in first["required_contents"]:
          first["required_contents"].append(name)
      known = {m["member"] for m in first["layout"]}
      first["layout"] += [m for m in row["layout"] if m["member"] not in known]
      first["template"] = first["template"] or row["template"]
      first["grading_surface"] = first["grading_surface"] or row["grading_surface"]
      problems.append(f"note: {label}: duplicate of {first['id'] or 'an earlier deliverable'} "
                      f"('{path}'), merged")
      continue
    if path:
      by_path[path] = row
    rows.append(row)
  lower: dict = {}
  for r in rows:
    if r["path"]:
      lower.setdefault(r["path"].lower(), []).append(r["path"])
  for paths in lower.values():
    if len(paths) > 1:
      problems.append("deliverable paths differ only by letter case: " + " vs ".join(f"'{p}'" for p in paths)
                      + " (keep the one the brief writes)")
  return rows


def _requirements(raw, problems: list) -> list:
  rows, seen = [], set()
  for item in _obj_list(raw, ("statement", "requirement", "text", "description", "check")):
    d = item if isinstance(item, dict) else {"statement": item}
    statement = _s(_get(d, "statement", "requirement", "text", "description", "name", "title", "_text"))
    if not statement:
      problems.append(f"requirement {_s(d.get('id'), 40) or len(rows) + 1}: no statement (dropped)")
      continue
    key = (_norm_key(statement), _norm_key(_s(_get(d, "value"), 80)), _norm_key(_s(_get(d, "unit", "units"), 40)),
           _norm_key(_s(d.get("item"), 80)))
    if key in seen:
      continue
    seen.add(key)
    value = _get(d, "value")
    if isinstance(value, str):
      f, text, rest = parse_number(value)
      value = (f if f is not None and not rest else (text or None))
    elif isinstance(value, bool) or not isinstance(value, (int, float, type(None))):
      value = _s(value, 200) or None
    typ = _s(_get(d, "type"), 30).lower()
    if typ.startswith("quant"):
      typ = "quantitative"
    elif typ.startswith("qual"):
      typ = "qualitative"
    else:
      typ = "quantitative" if isinstance(value, (int, float)) else "qualitative"
    hard = _get(d, "hard", "is_hard", "severity")
    rows.append({
        "id": _s(d.get("id"), 40), "type": typ, "statement": statement, "value": value,
        "unit": _s(_get(d, "unit", "units"), 40), "source": _s(_get(d, "source", "reference", "clause"), 300),
        "hard": _bool(hard, False), "check": _s(_get(d, "check", "test", "verification"), 400),
    })
  return rows


def _hard_constraints(raw, problems: list) -> list:
  rows, seen = [], set()
  for item in _obj_list(raw, ("statement", "constraint", "text", "description", "limit", "check")):
    d = item if isinstance(item, dict) else {"statement": item}
    statement = _s(_get(d, "statement", "constraint", "text", "description", "requirement", "name", "title",
                        "rule", "_text"))
    if not statement:
      problems.append(f"hard constraint {_s(d.get('id'), 40) or len(rows) + 1}: no statement (dropped)")
      continue
    # the same wording with another limit or item is another constraint
    key = (_norm_key(statement), _norm_key(_s(_get(d, "limit", "value"), 200)), _norm_key(_s(d.get("item"), 120)))
    if key in seen:
      continue
    seen.add(key)
    row = {
        "id": _s(d.get("id"), 40), "statement": statement,
        "source": _s(_get(d, "source", "reference", "clause"), 300),
        "limit": _s(_get(d, "limit", "value"), 200), "check": _s(_get(d, "check", "test", "verification"), 400),
    }
    for extra in ("unit", "item", "deliverable"):
      val = _s(d.get(extra), 120)
      if val:
        row[extra] = val
    sense = _sense_word(d.get("sense"))
    if sense:
      row["sense"] = sense
    rows.append(row)
  return rows


def _sense_word(v) -> str:
  """'min' / 'max' for an explicit sense value, else ''."""
  t = _s(v, 20).lower()
  if t in ("min", "minimum", "lower", "lower limit", "at least", ">=", ">", "≥"):
    return "min"
  if t in ("max", "maximum", "upper", "upper limit", "at most", "<=", "<", "≤"):
    return "max"
  return ""


_MIN_WORDS = re.compile(r"\b(minimi[sz]e|minimum|lowest|least|cheapest|reduce|shortest|smallest)\b", re.I)
_MAX_WORDS = re.compile(r"\b(maximi[sz]e|maximum|highest|most|largest|greatest)\b", re.I)


def _objective(raw, problems: list) -> dict:
  out = {"statement": "", "direction": "none", "metric": "", "baseline": ""}
  if raw is None or raw == "":
    return out
  if isinstance(raw, str):
    obj = extract_json(raw) if raw.strip()[:1] == "{" else None
    raw = obj if isinstance(obj, dict) else {"statement": raw}
  if isinstance(raw, list):
    raw = raw[0] if raw and isinstance(raw[0], dict) else {"statement": _s(raw)}
  if not isinstance(raw, dict):
    return out
  out["statement"] = _s(_get(raw, "statement", "objective", "text", "description"))
  out["metric"] = _s(_get(raw, "metric", "measure"), 200)
  out["baseline"] = _s(_get(raw, "baseline", "naive_baseline", "naive"), 400)
  direction = _s(_get(raw, "direction", "sense"), 60).lower()
  text = f"{out['statement']} {out['metric']}"
  if direction in ("min", "max", "none"):
    out["direction"] = direction
  elif direction.startswith("min") or direction in ("lower", "lower is better", "down", "decrease"):
    out["direction"] = "min"
  elif direction.startswith("max") or direction in ("higher", "higher is better", "up", "increase"):
    out["direction"] = "max"
  elif not direction or direction in ("n/a", "na", "null", "-"):
    if _MIN_WORDS.search(text) and not _MAX_WORDS.search(text):
      out["direction"] = "min"
    elif _MAX_WORDS.search(text) and not _MIN_WORDS.search(text):
      out["direction"] = "max"
    elif direction == "" and out["statement"] and out["statement"].lower() not in ("none", "no objective"):
      problems.append("objective: direction missing (use 'min', 'max' or 'none')")
  else:
    problems.append(f"objective: direction '{direction}' is invalid (use 'min', 'max' or 'none')")
  if out["statement"].lower() in ("none", "no objective", "not applicable"):
    out["statement"] = ""
  if out["direction"] in ("min", "max"):
    if not out["metric"]:
      problems.append("objective: no metric (name the quantity that is minimised or maximised, with its unit)")
    if not out["baseline"]:
      problems.append("objective: no baseline (describe the unoptimised but compliant design the result is "
                      "compared with)")
  return out


def _simple_rows(raw, single_keys: tuple, fields: dict) -> list:
  """fields: output key -> tuple of accepted input keys (first is the text fallback)."""
  rows, seen = [], set()
  first = next(iter(fields))
  for item in _obj_list(raw, single_keys):
    d = item if isinstance(item, dict) else {first: item}
    row = {"id": _s(d.get("id"), 40)}
    for key, names in fields.items():
      row[key] = _s(_get(d, *names, *(("_text",) if key == first else ())), 400)
    if not any(row[k] for k in fields):
      continue
    sig = _norm_key(" ".join(row[k] for k in fields))
    if sig in seen:
      continue
    seen.add(sig)
    rows.append(row)
  return rows


def validate_contract(obj, workdir: str | None = None) -> tuple:
  """Normalises whatever the model sent into the contract shape.

  Returns (contract, problems). `problems` are short human-readable lines the
  model should fix by submitting again; lines starting with "note:" are
  observations that need no resubmission when they are intended.
  """
  problems: list = []
  contract = state_mod.empty_contract()
  info: dict = {}
  if not isinstance(obj, (dict, list)):
    obj = extract_json(obj, info)
  if isinstance(obj, list):
    obj = {"deliverables": obj}
  if not isinstance(obj, dict):
    return contract, ["the contract could not be parsed as a JSON object"]
  for wrapper in ("contract", "requirement_ledger", "ledger"):
    inner = obj.get(wrapper)
    if isinstance(inner, str):
      inner = extract_json(inner, info)
    if isinstance(inner, dict) and ("deliverables" in inner or "requirements" in inner):
      obj = inner
      break
  known = ("deliverables", "requirements", "hard_constraints", "objective", "task_type", "discipline")
  if not any(_get(obj, k) is not None for k in known):
    return contract, ["the contract has none of the expected keys (deliverables, requirements, "
                      "hard_constraints, objective)"]

  contract["task_type"] = _enum(_get(obj, "task_type", "type"), TASK_TYPES, _TYPE_SYN)
  contract["discipline"] = _enum(_get(obj, "discipline", "domain"), DISCIPLINES, _DISC_SYN)

  sections = {
      "deliverables": _deliverables(_get(obj, "deliverables", "outputs"), workdir, problems),
      "requirements": _requirements(_get(obj, "requirements"), problems),
      "hard_constraints": _hard_constraints(_get(obj, "hard_constraints", "constraints"), problems),
      "ambiguities": _simple_rows(
          _get(obj, "ambiguities", "assumptions"), ("issue", "adopted", "why"),
          {"issue": ("issue", "ambiguity", "question", "text", "description"),
           "adopted": ("adopted", "assumption", "resolution", "reading"), "why": ("why", "reason", "rationale")}),
      "app_actions": _simple_rows(
          _get(obj, "app_actions", "actions"), ("action", "app", "check"),
          {"action": ("action", "description", "text"), "app": ("app", "server", "tool"),
           "check": ("check", "test", "verification")}),
  }
  prefixes = {"deliverables": "D", "requirements": "Q", "hard_constraints": "H", "ambiguities": "A",
              "app_actions": "M"}
  for name, rows in sections.items():
    if len(rows) > _MAX[name]:
      problems.append(f"note: {name}: {len(rows)} rows, kept the first {_MAX[name]} (merge near-duplicates)")
      rows = rows[:_MAX[name]]
    _assign_ids(rows, prefixes[name])
    contract[name] = rows
  # ids must be unique across sections too (the ledger and the plan refer to them)
  seen_ids: dict = {}
  for name, rows in sections.items():
    for r in contract[name]:
      if r["id"] in seen_ids:
        n = 1
        while f"{prefixes[name]}{n}" in seen_ids:
          n += 1
        r["id"] = f"{prefixes[name]}{n}"
      seen_ids[r["id"]] = name
  contract["objective"] = _objective(_get(obj, "objective"), problems)
  contract["notes"] = _s(_get(obj, "notes", "note"), 2000)

  # ---- problems that need the whole picture ----
  if info.get("cut"):
    problems.insert(0, "the contract text was CUT before its end (output limit?): the last rows and every later "
                       "section are missing or truncated; submit the full contract again")
  if not contract["deliverables"] and not contract["app_actions"]:
    problems.insert(0, "no deliverables: list every file the brief asks for with its exact absolute path")
  no_check = [h["id"] for h in contract["hard_constraints"] if not h["check"]]
  if no_check:
    problems.append("hard constraints without a check (state the exact test that proves each): "
                    + ", ".join(no_check[:20]) + (f" (+{len(no_check) - 20})" if len(no_check) > 20 else ""))
  req_no_check = [r["id"] for r in contract["requirements"] if r["hard"] and not r["check"]]
  if req_no_check:
    problems.append("hard requirements without a check: " + ", ".join(req_no_check[:20])
                    + (f" (+{len(req_no_check) - 20})" if len(req_no_check) > 20 else ""))
  open_amb = [a["id"] for a in contract["ambiguities"] if not a["adopted"]]
  if open_amb:
    problems.append("ambiguities without an adopted reading (never leave one open): " + ", ".join(open_amb[:20]))
  if not contract["hard_constraints"] and not any(r["hard"] for r in contract["requirements"]):
    problems.append("note: no hard constraints listed; if the brief or its documents impose any limit that must "
                    "hold (code, safety, feasibility, format), add it with its check")
  for d in contract["deliverables"]:
    if d["kind"] == "zip" and not d["layout"]:
      problems.append(f"note: {d['id']}: zip without a layout (list the members the brief or the example zip "
                      "requires, with their exact inner paths)")
  # de-duplicate problem lines, keep order
  out, seen = [], set()
  for p in problems:
    if p not in seen:
      seen.add(p)
      out.append(p)
  return contract, out


# --------------------------------------------------------------------------
# rendering
# --------------------------------------------------------------------------

def _contract_md(c: dict, w: int, max_req: int, extras: bool) -> str:
  lines = [f"CONTRACT  type: {c.get('task_type', 'unknown')} | discipline: {c.get('discipline', 'unknown')}"]
  dels = [d for d in c.get("deliverables") or [] if isinstance(d, dict)]
  lines.append(f"Deliverables ({len(dels)}; exact paths, never change them):")
  for d in dels:
    head = f"- {d.get('id', '?')} {d.get('path') or '(app record)'} [{d.get('kind', 'file')} {d.get('format', '')}]"
    if d.get("template"):
      head += f" template: {d['template']}"
    if d.get("grading_surface") and extras:
      head += f" | graded by: {_cut(d['grading_surface'], w // 2)}"
    lines.append(head)
    rc = d.get("required_contents") or []
    if rc:
      shown = "; ".join(f'"{_cut(x, 60)}"' for x in rc)
      lines.append("    must contain: " + (shown if len(shown) <= w * 3 else shown[:w * 3] + f"… ({len(rc)} names)"))
    lay = d.get("layout") or []
    if lay:
      parts = [m.get("member", "") + (f" (template {m['template']})" if m.get("template") else "")
               for m in lay if isinstance(m, dict)]
      shown = "; ".join(parts)
      lines.append("    layout: " + (shown if len(shown) <= w * 3 else shown[:w * 3] + f"… ({len(lay)} members)"))
  hcs = [h for h in c.get("hard_constraints") or [] if isinstance(h, dict)]
  if hcs:
    lines.append(f"Hard constraints ({len(hcs)}; every one must hold for every item):")
    for h in hcs:
      line = f"- {h.get('id', '?')} {_cut(h.get('statement', ''), w)}"
      if h.get("limit"):
        line += f" | limit: {_cut(h['limit'], 40)}"
      if h.get("check"):
        line += f" | check: {_cut(h['check'], w // 2)}"
      if h.get("source"):  # the governing source is never dropped, only shortened
        line += f" [{_cut(h['source'], 50 if extras else max(24, w // 2))}]"
      lines.append(line)
  obj = c.get("objective") or {}
  if isinstance(obj, dict) and (obj.get("statement") or obj.get("direction") in ("min", "max")):
    line = f"Objective: {obj.get('direction', 'none')} {_cut(obj.get('metric', ''), 60)}".rstrip()
    if obj.get("statement"):
      line += f" — {_cut(obj['statement'], w)}"
    if obj.get("baseline"):
      line += f" | baseline: {_cut(obj['baseline'], w)}"
    lines.append(line)
  reqs = [r for r in c.get("requirements") or [] if isinstance(r, dict)]
  if reqs:
    ordered = [r for r in reqs if r.get("hard")] + [r for r in reqs if not r.get("hard")]
    lines.append(f"Requirements ({len(reqs)}; * = hard):")
    for r in ordered[:max_req]:
      line = f"- {r.get('id', '?')}{'*' if r.get('hard') else ''} {_cut(r.get('statement', ''), w)}"
      if r.get("value") not in (None, ""):
        line += f" = {_fmt_num(r['value'])} {r.get('unit', '')}".rstrip()
      if r.get("check") and extras:
        line += f" | check: {_cut(r['check'], w // 2)}"
      if r.get("source"):
        line += f" [{_cut(r['source'], 50 if extras else max(24, w // 2))}]"
      lines.append(line)
    if len(ordered) > max_req:
      rest = ordered[max_req:]
      lines.append(f"  (+{len(rest)} more: " + _cut(", ".join(str(r.get("id")) for r in rest), 200) + ")")
  ambs = [a for a in c.get("ambiguities") or [] if isinstance(a, dict)]
  if ambs:
    lines.append(f"Ambiguities ({len(ambs)}; adopted readings):")
    for a in ambs[:max(3, max_req // 2)]:
      lines.append(f"- {a.get('id', '?')} {_cut(a.get('issue', ''), w)} -> {_cut(a.get('adopted', ''), w)}")
  acts = [a for a in c.get("app_actions") or [] if isinstance(a, dict)]
  if acts:
    lines.append(f"App actions ({len(acts)}; confirm each by reading the record back):")
    for a in acts:
      line = f"- {a.get('id', '?')} {a.get('app', '')}: {_cut(a.get('action', ''), w)}"
      if a.get("check") and extras:
        line += f" | check: {_cut(a['check'], w // 2)}"
      lines.append(line)
  if c.get("notes"):  # the governing-document register: always shown
    lines.append("Notes: " + _cut(c["notes"], 2000 if w >= 220 else max(240, w * 4)))
  return "\n".join(lines)


def render_contract(contract: dict, max_chars: int = 3000) -> str:
  """Compact markdown of the contract for prompts. Deliverable paths come
  first and are never shortened; other fields shrink until the text fits.
  Sources and the notes are kept at every level, and any shortening is
  announced on the last line."""
  c = contract if isinstance(contract, dict) else {}
  if not (c.get("deliverables") or c.get("requirements") or c.get("hard_constraints")):
    return "CONTRACT: none submitted yet."
  short = "[contract shortened to fit: the full text is contract.json in the harness working folder]"
  text = ""
  for level, (w, max_req, extras) in enumerate(((220, 400, True), (140, 60, True), (100, 30, False),
                                                (70, 12, False), (45, 5, False), (30, 0, False))):
    text = _contract_md(c, w, max_req, extras)
    if level:
      text += "\n" + short
    if len(text) <= max_chars:
      return text
  return text[:max(0, max_chars - len(short) - 1)].rstrip() + "\n" + short


def is_red(r: dict) -> bool:
  """A hard row that fails, is unchecked, or says 'pass' while its own numbers breach the limit."""
  if not isinstance(r, dict) or not r.get("hard", True):
    return False
  st = r.get("status") if r.get("status") in STATUSES else "unknown"
  return st in ("fail", "unknown") or (st == "pass" and bool(r.get("warning")))


def ledger_tally(ledger: dict) -> dict:
  """{"pass","fail","unknown","assumed","rows","red": [ids]} for the constraint ledger.
  Red = hard and (fail, unknown, or 'pass' with a breach warning)."""
  out = {"pass": 0, "fail": 0, "unknown": 0, "assumed": 0, "rows": 0, "red": []}
  for r in (ledger or {}).get("constraints") or []:
    if not isinstance(r, dict):
      continue
    st = r.get("status") if r.get("status") in STATUSES else "unknown"
    out[st] += 1
    out["rows"] += 1
    if is_red(r):
      out["red"].append(str(r.get("id")))
  return out


def _tally_line(ledger: dict) -> str:
  t = ledger_tally(ledger)
  line = (f"constraints: {t['rows']} rows — {t['pass']} pass, {t['fail']} fail, {t['unknown']} unknown, "
          f"{t['assumed']} assumed")
  if t["red"]:
    by_id = {str(r.get("id")): ("pass but breaches" if r.get("status") == "pass" else r.get("status"))
             for r in ledger.get("constraints") or [] if isinstance(r, dict)}
    shown = ", ".join(f"{i} ({by_id.get(i)})" for i in t["red"][:12])
    line += f"; RED (hard, fail or unchecked): {shown}" + (f" (+{len(t['red']) - 12})" if len(t["red"]) > 12 else "")
  else:
    line += "; no red rows"
  return line


def _constraint_line(r: dict, w: int) -> str:
  red = is_red(r)
  parts = [f"{'!' if red else ' '} {r.get('id', '?')}", f"{r.get('status', 'unknown')}{'' if r.get('hard', True) else ' (soft)'}"]
  body = _cut(r.get("statement", ""), w)
  if r.get("item") and str(r["item"]) not in str(r.get("id", "")):
    body = f"[{_cut(r['item'], 30)}] {body}"
  parts.append(body)
  comp, lim = _fmt_num(r.get("computed")), _fmt_num(r.get("limit"))
  if comp or lim:
    op = {"min": ">=", "max": "<="}.get(r.get("sense"), "vs")
    parts.append(f"{_cut(comp, 24) or '?'} {op} {_cut(lim, 24) or '?'} {r.get('unit') or ''}".rstrip())
  if isinstance(r.get("utilisation"), (int, float)):
    parts.append(f"util {r['utilisation']:.3g}")
  if r.get("warning"):
    parts.append("WARNING: " + _cut(r["warning"], 80))
  elif r.get("note") and w >= 60:
    parts.append(_cut(r["note"], w // 2))
  return " | ".join(parts)


def _number_line(r: dict, w: int) -> str:
  text = r.get("text") or _fmt_num(r.get("value"))
  line = f"  {_cut(r.get('id', '?'), 40)}"
  if r.get("name") and r.get("name") != r.get("id"):
    line += f" {_cut(r['name'], 50)}"
  line += f" = {text} {r.get('unit') or ''}".rstrip()
  if r.get("formula") and w >= 60:
    line += f" | {_cut(r['formula'], w // 2)}"
  if r.get("source") and w >= 40:
    line += f" [{_cut(r['source'], w // 2)}]"
  return line


def render_ledger(ledger: dict, max_chars: int = 2500, what: str = "all") -> str:
  """Compact text of the ledgers: tally, constraint rows (red first), numbers."""
  led = ledger if isinstance(ledger, dict) else {}
  cons = [r for r in led.get("constraints") or [] if isinstance(r, dict)]
  nums = [r for r in led.get("numbers") or [] if isinstance(r, dict)]
  order = {"fail": 0, "unknown": 1, "assumed": 2, "pass": 3}
  cons = sorted(cons, key=lambda r: (0 if is_red(r) else 1, order.get(r.get("status"), 1)))
  if what == "red":
    cons = [r for r in cons if is_red(r)]
  show_c = what in ("all", "constraints", "red")
  show_n = what in ("all", "numbers")
  # many items passing the same contract constraint collapse into one line
  groups: dict = {}
  for r in cons:
    if r.get("status") == "pass" and r.get("ref") and r.get("item") and not r.get("warning"):
      groups.setdefault((str(r["ref"]), bool(r.get("hard", True))), []).append(r)
  grouped = {k: v for k, v in groups.items() if len(v) > 3}
  folded = {id(r) for v in grouped.values() for r in v}
  singles = [r for r in cons if id(r) not in folded]
  text = ""
  for w, cap_c, cap_n in ((120, 400, 400), (80, 80, 80), (60, 40, 40), (40, 25, 20), (30, 12, 8), (24, 6, 3)):
    lines = []
    if show_c:
      lines.append("LEDGER " + _tally_line(led))
      if cons:
        lines.append("  ('!' = red) id | status | statement | computed vs limit | utilisation")
        lines += [_constraint_line(r, w) for r in singles[:cap_c]]
        if len(singles) > cap_c:
          rest = singles[cap_c:]
          lines.append(f"  (+{len(rest)} more rows: "
                       + ", ".join(f"{k} {sum(1 for r in rest if r.get('status') == k)}" for k in STATUSES
                                   if any(r.get("status") == k for r in rest)) + ")")
        for (ref, hard), rows in list(grouped.items())[:cap_c]:
          utils = [(r["utilisation"], r) for r in rows if isinstance(r.get("utilisation"), (int, float))]
          line = f"  {ref} | pass x{len(rows)} items{'' if hard else ' (soft)'} | {_cut(rows[0].get('statement', ''), w)}"
          if utils:
            worst = max(utils, key=lambda u: u[0])
            line += f" | worst util {worst[0]:.3g} ({_cut(worst[1].get('item'), 24)})"
          lines.append(line)
      elif what == "red":
        lines.append("  no red rows")
    if show_n:
      lines.append(f"NUMBERS ({len(nums)} rows): id name = value unit | formula [source]")
      lines += [_number_line(r, w) for r in nums[-cap_n:]] if nums else ["  none recorded"]
      if len(nums) > cap_n:
        lines.insert(len(lines) - cap_n, f"  (+{len(nums) - cap_n} earlier rows not shown)")
    text = "\n".join(lines)
    if len(text) <= max_chars:
      return text
  return text[:max(0, max_chars - 40)].rstrip() + "\n[ledger cut: see ledger.json]"


# --------------------------------------------------------------------------
# plan coverage
# --------------------------------------------------------------------------

_RANGE = re.compile(r"(?<![A-Za-z0-9])([A-Za-z]{1,3})(\d{1,4})\s*(?:-|–|—|\.\.+|…|to|through|thru)\s*(?:\1)?(\d{1,4})(?![A-Za-z0-9])")


def plan_coverage(contract: dict, plan_md: str) -> list:
  """Contract row ids (deliverables, requirements, hard constraints, app
  actions) the plan text never mentions. Ranges like "Q1-Q5" count."""
  text = plan_md or ""
  mentioned = set(re.findall(r"(?<![A-Za-z0-9])([A-Za-z]{1,3}\d{1,4})(?![A-Za-z0-9])", text))
  for m in _RANGE.finditer(text):
    lo, hi = int(m.group(2)), int(m.group(3))
    if lo <= hi <= lo + 500:
      mentioned.update(f"{m.group(1)}{k}" for k in range(lo, hi + 1))
  upper = {x.upper() for x in mentioned}
  missing = []
  for name in ("deliverables", "hard_constraints", "requirements", "app_actions"):
    for r in (contract or {}).get(name) or []:
      if not isinstance(r, dict) or not r.get("id"):
        continue
      rid = str(r["id"])
      if rid.upper() in upper or re.search(rf"(?<![A-Za-z0-9]){re.escape(rid)}(?![A-Za-z0-9])", text):
        continue
      if name == "deliverables" and r.get("path"):
        base = posixpath.basename(str(r["path"]).rstrip("/"))
        if base and base in text:
          continue
      missing.append(rid)
  return missing


# --------------------------------------------------------------------------
# tool handlers
# --------------------------------------------------------------------------

async def _push_task_file(ctx, name: str, text: str) -> str | None:
  """Writes a harness working file into the task container's harness dir.
  Returns the path written, or None when there is no io / it failed."""
  io = getattr(ctx, "io", None)
  if io is None:
    return None
  try:
    workdir = getattr(ctx.state, "task_workdir", "") or ""
    if not workdir and hasattr(io, "ensure_task_workdir"):
      workdir = await io.ensure_task_workdir() or ""
    workdir = workdir or getattr(ctx.state, "task_workdir", "") or ""
    if not workdir:
      return None
    # hard rule 8: never inside (or as) a deliverable folder
    wd = workdir.rstrip("/") + "/"
    for p in ctx.state.deliverable_paths():
      pp = p.rstrip("/")
      if (pp + "/").startswith(wd) or wd.startswith(pp + "/") or posixpath.dirname(pp) + "/" == wd:
        return None
    path = posixpath.join(workdir, name)
    await io.write_bytes(path, text.encode("utf-8"), verify=False)
    return path
  except Exception as exc:  # pylint: disable=broad-exception-caught
    _reraise_cancel(exc)
    try:
      ctx.state.event("ledger_push_failed", file=name, error=type(exc).__name__)
    except Exception:  # pylint: disable=broad-exception-caught
      pass
    return None


def _save(ctx) -> None:
  try:
    ctx.state.save()
  except Exception:  # pylint: disable=broad-exception-caught
    pass


async def _notebook(ctx, args: dict) -> str:
  text = args.get("text")
  if not isinstance(text, str):
    text = _s(text, 100000)
  if not text.strip():
    return "error: notebook text is empty; send the complete rewritten notebook (the old one was kept)"
  limit = int(getattr(ctx.cfg, "notebook_max_chars", 4000) or 4000)
  was = len(text.strip())
  saved = ctx.state.set_notebook(text, limit)
  ctx.state.event("notebook", chars=len(saved), cut=was > limit)
  notes = []
  if was > limit:
    notes.append(f"CUT at {limit} characters ({was} sent): the tail was lost; rewrite it shorter now")
  low = saved.lower()
  missing = [s for s in NOTEBOOK_SECTIONS if s.lower() not in low]
  if missing and len(missing) < len(NOTEBOOK_SECTIONS):
    notes.append("sections missing: " + ", ".join(missing))
  elif missing:
    notes.append("use the sections: " + ", ".join(NOTEBOOK_SECTIONS))
  return f"notebook saved ({min(was, len(saved))} of {limit} characters)" + ("; " + "; ".join(notes) if notes else "")


def _number_row(args: dict) -> tuple:
  """(row, note) or (None, error text)."""
  name = _s(args.get("name"), 120)
  rid = _s(args.get("id"), 60)
  if not name and not rid:
    return None, "name is required"
  value, text, trailing = parse_number(args.get("value"))
  if value is None:
    return None, (f"value {args.get('value')!r} is not a number; pass the number alone in `value` "
                  "and the unit in `unit`")
  unit = _s(args.get("unit"), 40)
  note = ""
  if trailing:
    if not unit:
      unit = trailing[:40]
    elif _norm_key(trailing) != _norm_key(unit):
      note = f"value carried '{trailing}' but unit says '{unit}' (kept '{unit}')"
    text = text[:len(text) - len(trailing)].strip() if text.endswith(trailing) else text
  if not unit:
    return None, "unit is required (use \"-\" for a dimensionless number)"
  inputs = args.get("inputs")
  if isinstance(inputs, (dict, list)):
    try:
      if len(json.dumps(inputs, default=str)) > 1500:
        inputs = _s(inputs, 1500)
    except (TypeError, ValueError):
      inputs = _s(inputs, 1500)
  else:
    inputs = _s(inputs, 1500)
  row = {
      "id": rid or name, "name": name or rid, "value": value, "text": text or _fmt_num(value), "unit": unit,
      "formula": _s(args.get("formula"), 400), "inputs": inputs, "source": _s(args.get("source"), 300),
      "script": _s(args.get("script"), 200),
  }
  deliverable = _s(args.get("deliverable"), 300)
  if deliverable:
    row["deliverable"] = deliverable
  return row, note


async def _ledger_number(ctx, args: dict) -> str:
  batch = args.get("rows")
  if isinstance(batch, str):
    batch = extract_json(batch)
  if isinstance(batch, dict):
    batch = [batch]
  single = not isinstance(batch, list) or not batch
  items = [args] if single else [b for b in batch if isinstance(b, dict)]
  done, errors, notes = [], [], []
  for a in items[:500]:
    row, note = _number_row(a)
    if row is None:
      errors.append(f"{_s(a.get('name') or a.get('id'), 40) or '?'}: {note}")
      continue
    before = next((r for r in ctx.state.ledger["numbers"] if r.get("id") == row["id"]), None)
    saved = ctx.state.upsert_number(row)
    if before is not None and (before.get("value") != saved["value"] or before.get("unit") != saved["unit"]):
      notes.append(f"{saved['id']}: replaced {_fmt_num(before.get('value'))} {before.get('unit', '')}".rstrip())
    if note:
      notes.append(f"{saved['id']}: {note}")
    done.append(saved)
  ctx.state.event("ledger_number", rows=len(done), errors=len(errors))
  if not done:
    return "error: " + "; ".join(errors[:5])
  total = len(ctx.state.ledger["numbers"])
  if single:
    r = done[0]
    out = f"recorded {r['id']} = {r['text']} {r['unit']} ({total} numbers in the ledger)"
  else:
    out = f"recorded {len(done)} numbers ({total} in the ledger)"
  if notes:
    out += "\nnotes: " + "; ".join(notes[:8]) + (f" (+{len(notes) - 8})" if len(notes) > 8 else "")
  if errors:
    out += "\nerrors (not recorded): " + "; ".join(errors[:8]) + (f" (+{len(errors) - 8})" if len(errors) > 8 else "")
  return out


_STATUS_SYN = {
    "pass": ("pass", "passed", "passes", "ok", "okay", "true", "yes", "compliant", "complies", "satisfied", "met",
             "green", "✓", "✔"),
    "fail": ("fail", "failed", "fails", "ng", "no", "false", "violated", "exceeded", "exceeds", "breach",
             "non-compliant", "noncompliant", "not met", "red", "✗", "x"),
    "unknown": ("unknown", "n/a", "na", "tbd", "pending", "unchecked", "not checked", "open", "todo", "?", ""),
    "assumed": ("assumed", "assumption", "assume", "declared", "waived"),
}
# Sense of a limit from its wording. Negated forms are read first ("not less
# than" is a minimum although it contains "less than"); a statement that names
# both senses, or neither, is not guessed.
_NEG_MIN = re.compile(
    r"\b(?:not|no|never)\s+(?:to\s+)?(?:be\s+|fall\s+|drop\s+|go\s+)?(?:(?:less|lower|fewer|smaller)\s+than|below|under)\b",
    re.I)
_NEG_MAX = re.compile(
    r"\b(?:not|no|never)\s+(?:to\s+)?(?:be\s+)?(?:exceed(?:ed|ing)?|(?:more|greater|higher|larger)\s+than|above|over)\b",
    re.I)
_POS_MIN = re.compile(
    r"\b(?:at least|minimum|min\.?|greater than|more than|higher than|larger than|above|or more|or greater|"
    r"exceeds?|exceeding)\b|(?<![-=<])>=?|≥", re.I)
_POS_MAX = re.compile(
    r"\b(?:at most|maximum|max\.?|less than|lower than|fewer than|smaller than|below|within|up to|limited to)\b|"
    r"<=?(?![-=>])|<=|≤", re.I)
_RANGE_REST = re.compile(r"^(?:-|–|—|to\b|\.\.+|…|through\b|thru\b|and\b)\s*[-+]?\.?\d", re.I)
_UNIT_REST = re.compile(r"^[^\s=<>]{1,12}(?:\s[^\s=<>\d]{1,8})?$")


def sense_from_text(statement: str) -> str:
  """'min', 'max', '' (the wording says nothing) or '?' (it names both)."""
  t = str(statement or "")
  neg_min = bool(_NEG_MIN.search(t))
  t = _NEG_MIN.sub(" ", t)
  neg_max = bool(_NEG_MAX.search(t))
  t = _NEG_MAX.sub(" ", t)
  has_min = neg_min or bool(_POS_MIN.search(t))
  has_max = neg_max or bool(_POS_MAX.search(t))
  if has_min and has_max:
    return "?"
  return "min" if has_min else ("max" if has_max else "")


def _unit_norm(u) -> str:
  return re.sub(r"\s+", "", str(u or "")).strip(".").replace("²", "2").replace("³", "3").replace("μ", "µ")


def _same_unit(a, b) -> bool:
  a, b = _unit_norm(a), _unit_norm(b)
  if a == b:
    return True
  # case-insensitive, except where the case is the prefix (mΩ / MΩ, mW / MW)
  return a.lower() == b.lower() and not (a[:1] != b[:1] and a[:1].lower() == "m")


def _status(v) -> str | None:
  t = _s(v, 40).lower()
  for name, words in _STATUS_SYN.items():
    if t in words:
      return name
  return None


def _contract_ids(contract: dict) -> dict:
  """id -> ("hard_constraints" | "requirements" | "app_actions", row)."""
  out = {}
  for name in ("hard_constraints", "requirements", "app_actions"):
    for r in (contract or {}).get(name) or []:
      if isinstance(r, dict) and r.get("id"):
        out[str(r["id"])] = (name, r)
  return out


def _next_free(rows: list, prefix: str) -> str:
  used = {str(r.get("id")) for r in rows}
  n = 1
  while f"{prefix}{n}" in used:
    n += 1
  return f"{prefix}{n}"


def _constraint_upsert(ctx, a: dict) -> tuple:
  """Applies one constraint row. Returns (row | None, warnings, error)."""
  rows = ctx.state.ledger["constraints"]
  cids = _contract_ids(ctx.state.contract)
  base = _s(a.get("id"), 60)
  item = _s(a.get("item"), 80)
  statement = _s(a.get("statement"), 500)
  ref = ""
  if base:
    head = base.split("/", 1)[0]
    ref = base if base in cids else (head if head in cids else "")
    if item and not base.endswith("/" + item) and "/" not in base:
      key = f"{base}/{item}"
      ref = ref or base
    else:
      key = base
      if "/" in base and not item:
        item = base.split("/", 1)[1]
  else:
    match = next((r for r in rows if statement and _norm_key(r.get("statement", "")) == _norm_key(statement)
                  and _s(r.get("item")) == item), None)
    if match is not None:
      key, ref = str(match["id"]), _s(match.get("ref"))
    elif not statement:
      return None, [], "give `id` (a contract id such as H1) or `statement`"
    else:
      key = _next_free(rows, "C")
  existing = next((r for r in rows if str(r.get("id")) == key), None)
  parent = next((r for r in rows if ref and str(r.get("id")) == ref), None) if key != ref else None
  origin = existing or parent or {}
  croot = cids.get(ref, (None, {}))[1] if ref else {}
  if not statement:
    statement = _s(origin.get("statement") or croot.get("statement") or croot.get("action"), 500)
  if not statement:
    return None, [], f"{key}: `statement` is required for a new row"

  warnings: list = []
  has_comp = a.get("computed") not in (None, "")
  comp_src = a.get("computed") if has_comp else (existing.get("computed") if existing else None)
  comp_f, comp_t, comp_rest = parse_number(comp_src)
  has_limit = a.get("limit") not in (None, "")
  lim_src = a.get("limit") if has_limit else (
      origin.get("limit") if origin.get("limit") not in (None, "") else croot.get("limit"))
  lim_f, lim_t, lim_rest = parse_number(lim_src)
  if lim_f is not None and _RANGE_REST.match(lim_rest):
    return None, [], (f"{key}: the limit '{_cut(lim_t, 40)}' is a range; use two rows: one with the lower limit and "
                      "sense='min', one with the upper limit and sense='max' (each `limit` a number alone)")
  unit = _s(a.get("unit"), 40) or _s(origin.get("unit"), 40) or _s(croot.get("unit"), 40)
  comp_unit = comp_rest if _UNIT_REST.match(comp_rest or "") else ""
  lim_unit = lim_rest if _UNIT_REST.match(lim_rest or "") else ""
  mismatch = ""
  if comp_f is not None and lim_f is not None:
    if comp_unit and lim_unit and not _same_unit(comp_unit, lim_unit):
      mismatch = f"computed is in '{comp_unit}' but the limit is in '{lim_unit}'"
    elif unit and comp_unit and not _same_unit(comp_unit, unit):
      mismatch = f"computed is in '{comp_unit}' but the row's unit is '{unit}'"
    elif unit and lim_unit and not _same_unit(lim_unit, unit):
      mismatch = f"the limit is in '{lim_unit}' but the row's unit is '{unit}'"
    elif not unit and has_comp and has_limit and bool(comp_unit) != bool(lim_unit) and "%" in (comp_unit or lim_unit):
      mismatch = (f"{'computed' if comp_unit else 'the limit'} is a percentage but "
                  f"{'the limit' if comp_unit else 'computed'} carries no unit")
  if not unit:
    unit = (comp_unit or lim_unit)[:40]
  comp_ok = comp_f is not None and not mismatch and (not comp_rest or _same_unit(comp_rest, unit))
  lim_ok = lim_f is not None and not mismatch and (not lim_rest or _same_unit(lim_rest, unit))
  computed = comp_f if comp_ok else (comp_t or None)
  limit = lim_f if lim_ok else (lim_t or None)
  numeric = isinstance(computed, float) and isinstance(limit, float)
  if not mismatch:
    for label, f, ok, text, sent in (("computed", comp_f, comp_ok, comp_t, has_comp),
                                     ("limit", lim_f, lim_ok, lim_t, has_limit)):
      if f is not None and not ok and sent:
        warnings.append(f"{label} '{_cut(text, 40)}' was not read as a number in '{unit}' and is not compared: "
                        f"pass the number alone in `{label}` and the unit in `unit`")
  raw_status = _s(a.get("status"), 40)
  status = _status(raw_status) if raw_status else None

  def breached(sense_: str) -> bool:
    tol = 1e-9 * max(1.0, abs(limit))
    return computed < limit - tol if sense_ == "min" else computed > limit + tol

  # the sense is stated (this call, the row, the contract) or read from the wording; it is never
  # chosen to agree with the stated status
  sense = _sense_word(a.get("sense")) or _sense_word(origin.get("sense")) or _sense_word(croot.get("sense"))
  wording = "" if sense else sense_from_text(statement)
  if wording in ("min", "max"):
    sense = wording
  ambiguous = not sense and wording == "?"
  assumed_max = not sense and not ambiguous  # nothing says it: the documented default is an upper limit
  eff = sense or "max"
  util_f, _, _ = parse_number(a.get("utilisation", a.get("utilization")))
  given_util = util_f is not None
  breach = None  # True / False when computed and limit decide it
  if numeric and not ambiguous:
    breach = breached(eff)
    if not given_util:
      if eff == "max" and limit != 0:
        util_f = computed / limit
      elif eff == "min" and computed != 0:
        util_f = limit / computed
      if util_f is not None and (util_f < 0 or not math.isfinite(util_f)):
        util_f = None
  elif given_util and sense != "min" and not numeric:
    breach = util_f > 1.0 + 1e-9
  elif not given_util and not has_comp and existing and isinstance(existing.get("utilisation"), (int, float)):
    util_f = float(existing["utilisation"])
  if numeric and "%" in unit and not comp_rest and 0 < abs(computed) < 1 <= abs(limit):
    warnings.append(f"computed {_fmt_num(computed)} is read as {_fmt_num(computed)} %: if it is a fraction "
                    f"({_fmt_num(computed)} = {_fmt_num(computed * 100)} %), resend it in percent")
  ask_sense = "resend the row with sense='max' (computed must not exceed the limit) or sense='min' (computed must be at least the limit)"
  if mismatch:
    warnings.append(f"unit mismatch: {mismatch}; not compared. Resend computed and limit as numbers in ONE unit "
                    "and set `unit`")
    if status in (None, "pass"):
      status = "unknown"
      warnings.append("stored 'unknown' until the units agree")
  elif numeric and ambiguous:
    warnings.append(f"the statement names both a minimum and a maximum, so the sense of the limit is unclear: {ask_sense}")
    if status in (None, "pass"):
      status = "unknown"
      warnings.append("stored 'unknown' until the sense is given")
  elif status is None:
    if breach is True:
      status = "fail"
      warnings.append(f"status {'missing' if not raw_status else repr(raw_status) + ' not recognised'}: set to "
                      "'fail' from computed vs limit"
                      + (" (read as an upper limit; if the limit is a minimum, resend with sense='min')"
                         if assumed_max and numeric else ""))
    elif breach is False and not (assumed_max and numeric):
      status = "pass"
      warnings.append(f"status {'missing' if not raw_status else repr(raw_status) + ' not recognised'}: set to "
                      "'pass' from computed vs limit")
    elif breach is False:
      status = "unknown"
      warnings.append(f"no status and the statement does not say whether the limit is a maximum or a minimum: {ask_sense}")
    else:
      status = _s(existing.get("status")) if existing and not raw_status else "unknown"
      status = status if status in STATUSES else "unknown"
      if raw_status:
        warnings.append(f"status '{raw_status}' not recognised (use pass, fail, unknown or assumed): "
                        f"stored '{status}'")
  hard_default = bool(origin.get("hard", True)) if origin else True
  if ref and ref in cids and not existing:
    kind, crow = cids[ref]
    hard_default = True if kind == "hard_constraints" else (bool(crow.get("hard")) if kind == "requirements" else False)
  hard = _bool(a.get("hard"), hard_default)
  note = _s(a.get("note"), 400)
  warning = ""
  if status == "pass" and breach:
    op = "below the minimum" if eff == "min" else "above the limit"
    detail = (f"computed {_fmt_num(computed)} is {op} {_fmt_num(limit)}" if numeric
              else f"utilisation {util_f:.3g} > 1")
    warning = (f"status is 'pass' but {detail} (sense '{eff}'). Fix the design or the status; if the limit is "
               f"a {'maximum' if eff == 'min' else 'minimum'}, resend with sense='{'max' if eff == 'min' else 'min'}'. "
               "The row counts as RED until then")
    warnings.append(warning)
  elif status == "fail" and breach is False:
    warnings.append(f"status is 'fail' but computed {_fmt_num(computed)} satisfies the limit {_fmt_num(limit)} "
                    f"(sense '{eff}'): check the row")
  if status == "pass" and hard and computed is None and not note and not (existing and existing.get("note")):
    warnings.append("pass without evidence: give `computed` and `limit`, or a `note` saying how it was verified")
  if status == "assumed" and not note and not (existing and existing.get("note")):
    warnings.append("assumed row without a note: say what is assumed (it must be declared in the closing summary)")
  row = {
      "id": key, "statement": statement,
      "source": _s(a.get("source"), 300) or _s(origin.get("source"), 300) or _s(croot.get("source"), 300),
      "computed": computed, "limit": limit, "unit": unit,
      "utilisation": round(util_f, 4) if util_f is not None else None,
      "status": status, "hard": hard, "sense": sense, "seed": False, "warning": warning,
      "note": note or (_s(existing.get("note"), 400) if existing and not existing.get("seed") else ""),
  }
  if item:
    row["item"] = item
  elif existing and existing.get("item"):
    row["item"] = existing["item"]
  if ref:
    row["ref"] = ref
  saved = ctx.state.upsert_constraint(row)
  # per-item rows replace the seeded placeholder of their contract constraint
  if parent is not None and parent.get("seed") and parent.get("status") == "unknown":
    try:
      rows.remove(parent)
    except ValueError:
      pass
  return saved, warnings, ""


async def _ledger_constraint(ctx, args: dict) -> str:
  batch = args.get("rows")
  if isinstance(batch, str):
    batch = extract_json(batch)
  if isinstance(batch, dict):
    batch = [batch]
  single = not isinstance(batch, list) or not batch
  items = [args] if single else [b for b in batch if isinstance(b, dict)]
  if not items:
    return "error: `rows` must be a list of objects with the fields id, item, computed, limit, unit, sense, status, note"
  done, errors, warns = [], [], []
  for a in items[:1000]:
    row, warnings, error = _constraint_upsert(ctx, a)
    if row is None:
      errors.append(error)
      continue
    done.append(row)
    warns += [f"{row['id']}: {w}" for w in warnings]
  if done:
    ctx.state.upsert_constraint(done[-1])  # persists ledger.json after any seed-row removal
  tally = ledger_tally(ctx.state.ledger)
  ctx.state.event("ledger_constraint", rows=len(done), errors=len(errors), warnings=len(warns),
                  red=len(tally["red"]), fail=tally["fail"])
  fails = [r for r in done if r.get("status") == "fail" and r.get("hard", True)]
  if fails:
    await ctx.log_json("constraint_fail", rows=len(fails), red=len(tally["red"]))  # counts only, no task text
  if not done:
    return "error: " + "; ".join(errors[:5])
  if single:
    out = "row " + _constraint_line(done[0], 160).strip()
  else:
    out = f"recorded {len(done)} rows"
  if warns:
    out += "\nWARNING: " + "\nWARNING: ".join(warns[:10]) + (f"\n(+{len(warns) - 10} more warnings)" if len(warns) > 10 else "")
  if errors:
    out += "\nerrors (not recorded): " + "; ".join(errors[:8]) + (f" (+{len(errors) - 8})" if len(errors) > 8 else "")
  return out + "\n" + _tally_line(ctx.state.ledger)


async def _ledger_show(ctx, args: dict) -> str:
  what = _s(args.get("what"), 20).lower() or "all"
  if what == "contract":
    return render_contract(ctx.state.contract, 6000)
  if what not in ("all", "constraints", "numbers", "red"):
    what = "all"
  limit = int(getattr(ctx.cfg, "tool_result_chars", 6000) or 6000)
  return render_ledger(ctx.state.ledger, max(1500, limit - 200), what)


def _seed_constraints(ctx, contract: dict) -> int:
  """One `unknown` ledger row per hard constraint; drops stale seeds. Returns the number seeded."""
  rows = ctx.state.ledger["constraints"]
  hard = {str(h["id"]): h for h in contract.get("hard_constraints") or []}
  for r in list(rows):
    if r.get("seed") and r.get("status") == "unknown" and str(r.get("id")) not in hard:
      rows.remove(r)
  seeded = 0
  for hid, h in hard.items():
    own = next((r for r in rows if str(r.get("id")) == hid), None)
    covered = own is not None or any(str(r.get("ref")) == hid for r in rows)
    if own is not None and own.get("seed"):
      own.update({"statement": h["statement"], "source": h.get("source", ""), "limit": h.get("limit") or None})
      continue
    if covered:
      continue
    row = {
        "id": hid, "statement": h["statement"], "source": h.get("source", ""), "computed": None,
        "limit": h.get("limit") or None, "unit": h.get("unit", ""), "utilisation": None, "status": "unknown",
        "hard": True, "seed": True, "ref": hid, "note": "not checked yet (seeded from the contract)",
        "sense": h.get("sense", ""),
    }
    if h.get("item"):
      row["item"] = h["item"]
    ctx.state.upsert_constraint(row)
    seeded += 1
  return seeded


def _repoint_rows(rows: list, old: dict, new: dict) -> int:
  """After a contract resubmission whose ids shifted, moves ledger rows to the
  id their constraint has now (matched by statement). Rows of a constraint that
  was removed while its id went to another one are renamed `<id>~old` and
  detached, so they cannot cover a constraint they never checked. Returns the
  number of rows moved."""
  def index(c):
    by_id, by_text, dup = {}, {}, set()
    for name in ("hard_constraints", "requirements", "app_actions"):
      for r in (c or {}).get(name) or []:
        if not isinstance(r, dict) or not r.get("id"):
          continue
        key = (name, _norm_key(r.get("statement") or r.get("action") or ""),
               _norm_key(_s(r.get("limit"), 200)), _norm_key(_s(r.get("item"), 120)))
        by_id[str(r["id"])] = key
        if key in by_text:
          dup.add(key)
        by_text[key] = str(r["id"])
    for key in dup:
      by_text.pop(key, None)
    return by_id, by_text, dup
  old_ids, old_text, old_dup = index(old)
  new_ids, new_text, _ = index(new)
  mapping: dict = {}
  for oid, key in old_ids.items():
    if not key[1] or key in old_dup:
      continue
    nid = new_text.get(key)
    if nid:
      if nid != oid:
        mapping[oid] = nid
    elif oid in new_ids and old_text.get(new_ids[oid]) not in (None, oid):
      mapping[oid] = None  # removed, and its id now names another existing constraint
  if not mapping:
    return 0
  moved = 0
  for r in list(rows):
    rid, ref = str(r.get("id")), str(r.get("ref") or "")
    head, sep, tail = rid.partition("/")
    key = ref if ref in mapping else (head if head in mapping else "")
    if not key:
      continue
    if r.get("seed") and r.get("status") == "unknown":
      rows.remove(r)  # re-seeded under the new id
      continue
    target = mapping[key]
    if target:
      r["id"] = f"{target}{sep}{tail}" if head == key else rid
      r["ref"] = target
    else:
      r["id"] = f"{rid}~old"
      r.pop("ref", None)
      r["note"] = (_s(r.get("note"), 300) + " [its constraint left the contract]").strip()
    moved += 1
  used: set = set()
  for r in rows:  # ids stay unique
    rid, n = str(r.get("id")), 2
    while rid in used:
      rid = f"{r.get('id')}~{n}"
      n += 1
    r["id"] = rid
    used.add(rid)
  return moved


async def _template_problems(ctx, contract: dict) -> list:
  """Templates named by the contract must exist in the task container."""
  io = getattr(ctx, "io", None)
  if io is None:
    return []
  paths = []
  for d in contract.get("deliverables") or []:
    if d.get("template"):
      paths.append((d["id"], d["template"]))
    for m in d.get("layout") or []:
      if m.get("template"):
        paths.append((f"{d['id']} member '{m['member']}'", m["template"]))
  out = []
  for label, path in paths[:20]:
    try:
      st = await asyncio.wait_for(io.stat(path), 20)
    except asyncio.TimeoutError:
      continue
    except Exception as exc:  # pylint: disable=broad-exception-caught
      _reraise_cancel(exc)
      continue
    if st is None:
      out.append(f"{label}: template '{path}' does not exist in the task container (give the real path or null)")
  return out


async def _submit_contract(ctx, args: dict) -> str:
  raw = args.get("contract")
  if raw is None or raw == "":
    raw = args if any(k in args for k in ("deliverables", "requirements", "hard_constraints")) else None
  if raw is None:
    return "error: pass the contract object in `contract`"
  contract, problems = validate_contract(raw, getattr(ctx, "workdir", None))
  unparsed = (not contract["deliverables"] and not contract["requirements"] and not contract["hard_constraints"]
              and contract["task_type"] == "unknown" and contract["discipline"] == "unknown"
              and not contract["objective"]["statement"])
  if unparsed:
    return ("error: " + (problems[0] if problems else "empty contract")
            + ". Send one JSON object with the keys task_type, discipline, deliverables, requirements, "
            "hard_constraints, objective, ambiguities, app_actions, notes. Nothing was stored.")
  task_wd = (getattr(ctx.state, "task_workdir", "") or getattr(ctx.cfg, "task_workdir", "") or "").rstrip("/")
  for d in contract["deliverables"]:
    p = d.get("path") or ""
    if task_wd and (p == task_wd or p.startswith(task_wd + "/")):
      problems.append(f"{d['id']}: '{p}' is inside the harness working folder {task_wd}; deliverables go where "
                      "the brief says")
  problems += await _template_problems(ctx, contract)
  moved = _repoint_rows(ctx.state.ledger["constraints"], ctx.state.contract, contract)
  ctx.state.contract = contract
  seeded = _seed_constraints(ctx, contract)
  pushed = await _push_task_file(ctx, "contract.json", json.dumps(contract, indent=1, ensure_ascii=False, default=str))
  _save(ctx)
  real = [p for p in problems if not p.startswith("note:")]
  notes = [p[5:].strip() for p in problems if p.startswith("note:")]
  hard_reqs = sum(1 for r in contract["requirements"] if r["hard"])
  ctx.state.event("contract", deliverables=len(contract["deliverables"]), requirements=len(contract["requirements"]),
                  hard_constraints=len(contract["hard_constraints"]), problems=len(real), seeded=seeded,
                  moved=moved, digest=state_mod.digest(contract))
  await ctx.log_json("contract", deliverables=len(contract["deliverables"]),
                     requirements=len(contract["requirements"]), hard=len(contract["hard_constraints"]),
                     problems=len(real))
  obj = contract["objective"]
  lines = [
      f"contract stored: {len(contract['deliverables'])} deliverables, {len(contract['requirements'])} requirements "
      f"({hard_reqs} hard), {len(contract['hard_constraints'])} hard constraints, objective {obj['direction']}"
      + (f" {_cut(obj['metric'], 40)}" if obj["metric"] else "")
      + f", {len(contract['ambiguities'])} ambiguities, {len(contract['app_actions'])} app actions."
  ]
  for d in contract["deliverables"][:25]:
    lines.append(f"  {d['id']} {d['path'] or '(app record)'} [{d['kind']} {d['format']}]"
                 + (f" template {d['template']}" if d["template"] else ""))
  if len(contract["deliverables"]) > 25:
    lines.append(f"  (+{len(contract['deliverables']) - 25} more)")
  if contract["hard_constraints"]:
    lines.append(f"ledger: {seeded} hard-constraint rows seeded as 'unknown' (red until checked with "
                 "ledger_constraint); " + _tally_line(ctx.state.ledger))
  if moved:
    lines.append(f"ledger: {moved} existing rows were moved to the new ids of their constraints (matched by statement)")
  if pushed:
    lines.append(f"copy: {pushed}")
  if real:
    lines.append(f"PROBLEMS ({len(real)}) — fix them and call submit_contract again with the full contract:")
    lines += [f"  - {p}" for p in real[:20]]
    if len(real) > 20:
      lines.append(f"  (+{len(real) - 20} more)")
  if notes:
    lines.append("Notes (resubmit only if one of these is a mistake):")
    lines += [f"  - {p}" for p in notes[:10]]
  if not real:
    lines.append("no blocking problems.")
  return "\n".join(lines)


async def _submit_plan(ctx, args: dict) -> str:
  plan = args.get("plan_md")
  if plan is None:
    plan = args.get("plan")
  if not isinstance(plan, str):
    plan = _s(plan, 200000)
  plan = plan.strip()
  if not plan:
    return "error: plan_md is empty (nothing stored)"
  cut = len(plan) > 40000
  if cut:
    plan = plan[:40000] + "\n[plan cut at 40000 characters]"
  ctx.state.plan_md = plan
  pushed = await _push_task_file(ctx, "plan.md", plan)
  try:
    ctx.state._write("plan.md", plan)  # pylint: disable=protected-access
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  _save(ctx)
  contract = ctx.state.contract or {}
  missing = plan_coverage(contract, plan)
  total = sum(len(contract.get(k) or []) for k in ("deliverables", "hard_constraints", "requirements", "app_actions"))
  ctx.state.event("plan", chars=len(plan), unmapped=len(missing), rows=total)
  out = [f"plan stored ({len(plan)} characters{', CUT' if cut else ''})" + (f"; copy: {pushed}" if pushed else "")]
  if not total:
    out.append("coverage: no contract rows to map (submit_contract first).")
  elif missing:
    out.append(f"coverage: {len(missing)} of {total} contract rows are NOT mapped to a plan step (unmapped rows "
               "must be zero): " + ", ".join(missing[:40]) + (f" (+{len(missing) - 40})" if len(missing) > 40 else "")
               + ". Call submit_plan again with every id named in the step that satisfies it.")
  else:
    out.append(f"coverage: all {total} contract rows are mapped (unmapped rows: 0).")
  obj = contract.get("objective") or {}
  if obj.get("direction") in ("min", "max") and not re.search(r"baseline|naive|unoptimi[sz]ed", plan, re.I):
    out.append("objective: the plan never mentions the naive compliant baseline; add the step that computes the "
               "objective for the baseline and for the chosen design.")
  return "\n".join(out)


# --------------------------------------------------------------------------
# tool specs
# --------------------------------------------------------------------------

_NUMBER_PROPS = {
    "id": {"type": "string", "description": "Short stable id (default: the name). Reusing it replaces the row."},
    "name": {"type": "string", "description": "Quantity name as the deliverable prints it."},
    "value": {"type": "string", "description": "The number alone, as printed (e.g. \"12.50\")."},
    "unit": {"type": "string", "description": "Unit; '-' if dimensionless."},
    "formula": {"type": "string", "description": "Formula or method."},
    "inputs": {"type": "string", "description": "Inputs with units and where each came from."},
    "source": {"type": "string", "description": "Governing document and location, or 'computed'."},
    "script": {"type": "string", "description": "Script / python_run step that computed it."},
    "deliverable": {"type": "string", "description": "Path of the deliverable printing it; 'none' if intermediate."},
}
_CONSTRAINT_PROPS = {
    "id": {"type": "string", "description": "Contract id (H1, Q3, M1); reusing it updates the row. Omit if not in the contract."},
    "item": {"type": "string", "description": "The item checked (schedule row, member, feeder...). With `id`: one row per item, H1/F-03."},
    "statement": {"type": "string", "description": "The constraint in one sentence (optional when `id` has a row)."},
    "source": {"type": "string", "description": "Document and clause / sheet / cell."},
    "computed": {"type": "string", "description": "Delivered value, number alone."},
    "limit": {"type": "string", "description": "Limit, number alone (a range needs two rows)."},
    "unit": {"type": "string", "description": "The one unit of computed and limit."},
    "sense": {"type": "string", "enum": ["max", "min"], "description": "max: computed <= limit. min: computed >= limit. Give it unless the statement says so."},
    "utilisation": {"type": "number", "description": "Demand / capacity (> 1 fails); derived when omitted."},
    "status": {"type": "string", "enum": list(STATUSES), "description": "unknown = not checked; assumed = cannot be checked (needs a note)."},
    "hard": {"type": "boolean", "description": "Default true (gates the score); false = soft."},
    "note": {"type": "string", "description": "Evidence, or what is assumed."},
}

_CONTRACT_SCHEMA = {
    "type": "object",
    "description": "Copy paths and names verbatim from the brief. Ids: D1.., Q1.., H1.., M1..",
    "properties": {
        "task_type": {"type": "string", "enum": list(TASK_TYPES)},
        "discipline": {"type": "string", "enum": list(DISCIPLINES)},
        "deliverables": {"type": "array", "items": {"type": "object", "properties": {
            "id": {"type": "string"},
            "path": {"type": "string", "description": "Absolute path exactly as the brief writes it."},
            "kind": {"type": "string", "enum": list(KINDS)},
            "format": {"type": "string", "description": "xlsx, docx, md, json, ifc, dxf, zip, ..."},
            "required_contents": {"type": "array", "items": {"type": "string"},
                                  "description": "Verbatim names of every required section, tab, column, key or layer."},
            "layout": {"type": "array", "description": "For a zip: every member with its exact inner path.",
                       "items": {"type": "object", "properties": {
                           "member": {"type": "string"}, "format": {"type": "string"},
                           "template": {"type": "string"}}}},
            "template": {"type": "string", "description": "Absolute path of a template in the container, or empty."},
            "grading_surface": {"type": "string", "description": "parsed values | named cells | headings | drawing entities | judged narrative"},
        }, "required": ["path"]}},
        "requirements": {"type": "array", "items": {"type": "object", "properties": {
            "id": {"type": "string"},
            "type": {"type": "string", "enum": ["quantitative", "qualitative"]},
            "statement": {"type": "string"},
            "value": {"type": "string", "description": "The imposed number alone, or empty."},
            "unit": {"type": "string"},
            "source": {"type": "string", "description": "File and page / sheet / clause."},
            "hard": {"type": "boolean"},
            "check": {"type": "string", "description": "The exact test that proves it."},
        }, "required": ["statement"]}},
        "hard_constraints": {"type": "array", "items": {"type": "object", "properties": {
            "id": {"type": "string"},
            "statement": {"type": "string"}, "source": {"type": "string"},
            "limit": {"type": "string", "description": "Limiting value with unit (one value, not a range)."},
            "sense": {"type": "string", "enum": ["max", "min"], "description": "max: must not exceed the limit; min: must be at least it."},
            "check": {"type": "string", "description": "The exact test, applied to every item it governs."},
        }, "required": ["statement", "check"]}},
        "objective": {"type": "object", "properties": {
            "statement": {"type": "string"},
            "direction": {"type": "string", "enum": ["min", "max", "none"]},
            "metric": {"type": "string", "description": "The quantity optimised, with unit."},
            "baseline": {"type": "string", "description": "The unoptimised but compliant design it is compared with."},
        }},
        "ambiguities": {"type": "array", "items": {"type": "object", "properties": {
            "id": {"type": "string"}, "issue": {"type": "string"}, "adopted": {"type": "string"},
            "why": {"type": "string"}}}},
        "app_actions": {"type": "array", "description": "Record updates, emails or app edits the brief asks for.",
                        "items": {"type": "object", "properties": {
                            "id": {"type": "string"}, "app": {"type": "string"},
                            "action": {"type": "string"},
                            "check": {"type": "string", "description": "The read-back that proves it happened."}}}},
        "notes": {"type": "string"},
    },
    "required": ["deliverables"],
}


def specs(ctx) -> list:  # pylint: disable=unused-argument
  """The memory tools."""
  limit = int(getattr(getattr(ctx, "cfg", None), "notebook_max_chars", 4000) or 4000)
  spec = tooling.ToolSpec
  # batch rows are plain objects: the fields were described once above, and tool schemas are paid
  # for on every request
  rows = {"type": "array", "description": "Batch: a list of objects with the fields above.",
          "items": {"type": "object"}}
  return [
      spec(
          name="notebook",
          description=(
              "REPLACE the working notebook with `text`. It is the ONLY memory that survives context "
              f"compaction: keep it complete and compact (2-4 KB, hard limit {limit} characters), rewrite it "
              "after every milestone. Sections: Facts (with source file and location), Decisions, Key numbers "
              "(with units), Deliverable status (path, state), Open questions, Next steps."),
          parameters=tooling.params(["text"], text="string: The complete new notebook (markdown)."),
          handler=_notebook, access=tooling.MEMORY),
      spec(
          name="ledger_number",
          description=(
              "Record (or replace) a number with its provenance. Every number printed in a deliverable needs a "
              "row, and only numbers produced by code you ran or read from a project document. `rows` records "
              "many at once."),
          parameters={"type": "object", "properties": {**_NUMBER_PROPS, "rows": rows}, "required": []},
          handler=_ledger_number, access=tooling.MEMORY),
      spec(
          name="ledger_constraint",
          description=(
              "Record (or update) one constraint checked for one deliverable item. The score gate is per item: "
              "check every hard constraint for EVERY item it governs (`item`, or `rows` for many). A hard row "
              "that is 'fail' or 'unknown', or 'pass' with numbers that breach the limit, is RED and blocks "
              "finishing until repaired or declared 'assumed' with a note. Returns the row and the tally."),
          parameters={"type": "object", "properties": {**_CONSTRAINT_PROPS, "rows": rows}, "required": []},
          handler=_ledger_constraint, access=tooling.MEMORY),
      spec(
          name="ledger_show",
          description="Show the ledgers as a compact table, red rows first.",
          parameters=tooling.params(
              [], what={"type": "string", "enum": ["all", "constraints", "red", "numbers", "contract"],
                        "description": "Default 'all'; 'red' = failing / unchecked hard rows."}),
          handler=_ledger_show, access=tooling.MEMORY, clip=False),
      spec(
          name="submit_contract",
          description=(
              "Submit the task contract: every deliverable with its exact absolute path, format and required "
              "contents; every requirement with its check; every hard constraint with limit, sense and check; "
              "the objective and its naive compliant baseline; adopted readings of ambiguities; app actions. "
              "Replaces the stored contract and seeds one 'unknown' ledger row per hard constraint. The reply "
              "lists problems: fix them and submit the full contract again."),
          parameters={"type": "object", "properties": {"contract": _CONTRACT_SCHEMA}, "required": ["contract"]},
          handler=_submit_contract, access=tooling.MEMORY),
      spec(
          name="submit_plan",
          description=(
              "Store the work plan (markdown). Name every contract id (D1.., Q1.., H1.., M1..) in the step that "
              "satisfies it: the reply lists unmapped ids, which must be zero. Include the naive compliant "
              "baseline when there is an objective."),
          parameters=tooling.params(["plan_md"], plan_md="string: The plan in markdown."),
          handler=_submit_plan, access=tooling.MEMORY),
  ]
