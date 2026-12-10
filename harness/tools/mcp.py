# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""The MCP router: the task's project applications as three small tools.

"World" tasks serve their applications (mail, documents, spreadsheets, CAD,
records ...) as MCP tool servers that only the task container can reach. A
catalog can hold hundreds of tools (about 500 KB of JSON), so it is never put
in the model's context. Instead the router

  * initialises every server once (Streamable HTTP, JSON-RPC over
    ``ctx.io.http``, so each request shares the in-flight semaphore),
  * caches ``tools/list`` in memory, a slim index in ``ctx.state.mcp_index``
    and the full catalog in ``<state.dir>/mcp_catalog.json``,
  * exposes ``search_tools`` / ``describe_tool`` (mcp_read) and ``call_tool``
    (mcp_call), plus one direct function per tool when the catalog is small.

Programmatic API (probe, verify and close phases):

  router = McpRouter(ctx); await router.start()      # never raises for a dead server; resumable
  router.tools                                       # [{server, name, qualified, description, schema, required, params, family, kind}]
  router.summary(max_chars=1800) -> str              # catalog overview for the prompt
  router.search(query, server=None, family=None, limit=None) -> str
  router.describe(name) -> str
  await router.call(name, arguments) -> ToolResult   # validate, coerce, call, convert
  router.calls                                       # in-memory log of app calls
  router.actions_summary() -> str                    # "app actions performed" for the closing summary
  router.status() -> list[dict]                      # per server: ok, tools, error class
  router.until = <seconds-left threshold>            # optional: calls never run past it
  sanitise_schema(schema, strict=False) -> dict      # a function schema every provider takes
  ROUTER_TOOLS                                       # the three names (the rest of specs() is direct tools)

State-changing calls are never retried blindly (an email must not be sent
twice): only a rejected session (HTTP 404/400) is re-initialised and the call
repeated, once. ``taskbridge.Cancelled`` and ``asyncio.CancelledError`` always
propagate.
"""

from __future__ import annotations

import asyncio
import base64
import difflib
import itertools
import json
import math
import re
import time
import urllib.parse
from typing import Any

import taskbridge

from harness import tooling
from harness.state import digest

PROTOCOL_VERSION = "2025-06-18"
OLDER_VERSIONS = ("2025-03-26", "2024-11-05")  # tried when a server refuses the newest
CLIENT_INFO = {"name": "ple-harness", "version": "1.0"}
MAX_BODY = 10_000_000  # the protocol's cap on an http body, either way
SMALL_CATALOG = 25  # summary() lists every tool up to this many
DIRECT_MAX_TOOLS = 24  # specs() adds one function per tool up to this many
DIRECT_MAX_CHARS = 40_000  # ... and only while their definitions stay this small
START_ATTEMPTS = 3
START_BACKOFF = (1.0, 3.0)
START_REQUEST_SEC = 60  # one initialize / tools/list request
START_SERVER_SEC = 150  # everything for one server, retries included
RESTART_INTERVAL_SEC = 20.0  # a failed server is retried lazily, at least this far apart
RESTART_SLOW_SEC = 5.0  # an attempt that took longer than this (a hanging server) backs off
RESTART_INTERVAL_MAX_SEC = 300.0
MAX_PAGES = 200
MAX_TOOLS = 5000
MAX_IMAGES = 4
MAX_IMAGE_BYTES = 5_000_000
MAX_SAVED_BYTES = 150 << 20  # disk budget for saved results (1 GB /tmp is shared)
ROUTER_TOOLS = ("search_tools", "describe_tool", "call_tool")

# ---------------------------------------------------------------------------
# vocabulary for search, families and the read/write classification
# ---------------------------------------------------------------------------

_VERB_GROUPS = {
    "read": "get read fetch list search find view show query lookup retrieve open load check",
    "create": "create add new insert make append write generate compose draft",
    "update": "update edit modify set patch change replace write revise close complete resolve finish mark",
    "delete": "delete remove clear trash drop erase",
    "send": "send reply submit export save forward post publish upload share",
}
_NOUN_GROUPS = {
    "mail": "mail email emails message inbox mailbox outlook gmail",
    "doc": "doc document docx word",
    "sheet": "sheet spreadsheet excel xlsx workbook worksheet cell tab",
    "slide": "slide presentation powerpoint pptx deck",
    "calendar": "calendar event meeting appointment schedule",
    "file": "file folder directory filesystem path drive",
    "cad": "cad model drawing freecad part geometry dxf solid sketch",
    "record": "record ticket issue task item entry workpackage",
    "wiki": "wiki page article",
    "chat": "chat channel conversation thread message",
    "code": "code python script execute exec run sandbox",
    "image": "image picture screenshot render preview png",
    "table": "table database sql row",
}
_READ_VERBS = set(
    "get read fetch list search find view show query lookup retrieve describe count check"
    " validate preview download inspect info status stat exists browse peek open load grep"
    .split())
_WRITE_VERBS = set(
    "create add new insert make append write generate compose draft update edit modify set"
    " patch change replace rename revise delete remove clear trash drop erase send reply"
    " submit export save forward post publish upload share move copy run execute exec apply"
    " format merge import assign comment close reopen complete approve reject archive"
    " restore schedule cancel accept decline mark toggle convert log".split())
_STOP = set(
    "a an the to of in on for and or with from by at is are be this that it as into i my me"
    " want need how do does can please tool tools use using via app mcp".split())
# what a query verb most likely means among tool-name verbs, best first
_VERB_AFFINITY = {
    "find": ("search", "find", "query", "list"), "search": ("search", "find", "query", "list"),
    "lookup": ("search", "find", "get"), "query": ("query", "search", "find"),
    "inbox": ("list", "search"), "browse": ("list", "search"),
    "schedule": ("create", "add", "new"), "book": ("create", "add", "new"),
    "compose": ("create", "send", "draft"), "make": ("create", "add", "new"),
    "modify": ("update", "edit", "set"), "edit": ("update", "edit", "set"),
    "change": ("update", "edit", "set"), "revise": ("update", "edit"),
    "remove": ("delete", "remove"), "erase": ("delete", "remove"),
}
_AFFINITY_BONUS = (2.0, 1.2, 0.8, 0.5)
# verbs that say nothing about reading or writing on their own ("open_ticket" creates one)
_AMBIGUOUS_VERBS = {"open", "check", "load"}
_GLOSS = (("read", _READ_VERBS), ("create", set(_VERB_GROUPS["create"].split())),
          ("update", set(_VERB_GROUPS["update"].split()) - {"write"}),
          ("delete", set(_VERB_GROUPS["delete"].split())),
          ("send", set(_VERB_GROUPS["send"].split())))


def _stem(word: str) -> str:
  """A very light stemmer; it only has to be consistent on both sides."""
  w = word.lower()
  if len(w) > 4 and w.endswith("ies"):
    w = w[:-3] + "y"
  elif len(w) > 4 and w.endswith(("sses", "xes", "ches", "shes")):
    w = w[:-2]
  elif len(w) > 3 and w.endswith("s") and not w.endswith(("ss", "us", "is")):
    w = w[:-1]
  cut = False
  if len(w) > 5 and w.endswith("ing"):
    w, cut = w[:-3], True
  elif len(w) > 4 and w.endswith("ed"):
    w, cut = w[:-2], True
  if cut and len(w) >= 4 and w[-1] == w[-2] and w[-1] not in "lsz":
    w = w[:-1]
  if len(w) > 4 and w.endswith("e"):
    w = w[:-1]
  return w


def _words(text: str) -> list:
  """Lower-case word tokens of a name or sentence (camelCase and snake_case split)."""
  text = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", str(text or ""))
  return [w.lower() for w in re.findall(r"[A-Za-z]+|\d+", text) if len(w) > 1 or w.isdigit()]


def _stems(text: str) -> set:
  return {_stem(w) for w in _words(text)}


def _build_groups() -> dict:
  out: dict = {}
  for table in (_VERB_GROUPS, _NOUN_GROUPS):
    for gid, words in table.items():
      for w in words.split():
        out.setdefault(_stem(w), set()).add(gid)
  return out


_GROUP_OF = _build_groups()
# stemmed like the query and the names it is compared with
_AFFINITY = {_stem(k): tuple(_stem(v) for v in vs) for k, vs in _VERB_AFFINITY.items()}
_VERB_STEMS = {_stem(w) for w in _READ_VERBS | _WRITE_VERBS}


def _groups(stems) -> set:
  out: set = set()
  for s in stems:
    out |= _GROUP_OF.get(s, set())
  return out


def _first_sentence(text: str, limit: int = 140) -> str:
  text = " ".join(str(text or "").split())
  if not text:
    return ""
  m = re.search(r"(?<=[.!?])\s", text)
  if m and m.start() >= 12:
    text = text[:m.start()]
  if len(text) > limit:
    text = text[:max(1, limit - 1)].rstrip() + "…"
  return text


def _strip_lead(name: str) -> str:
  """Drops the leading namespace or word of a tool name (for family refinement)."""
  for sep in ("__", "/", ":", "."):
    head, found, tail = name.partition(sep)
    if found and head and tail:
      return tail
  m = re.match(r"^[A-Za-z0-9]+[_\-]+(.+)$", name)
  return m.group(1) if m else name


def family_of(name: str) -> str:
  """A generic grouping key for a tool name.

  The namespace before ``__`` ``/`` ``:`` ``.`` when there is one, else the
  first word; for verb-first names (``send_mail``) the first noun after the verb.
  """
  name = str(name or "").strip()
  for sep in ("__", "/", ":", "."):
    head, found, tail = name.partition(sep)
    if found and head and tail:
      return re.sub(r"[^a-z0-9]+", "_", head.lower()).strip("_") or "misc"
  words = _words(name)
  if not words:
    return "misc"
  if words[0] in _READ_VERBS | _WRITE_VERBS and len(words) > 1:
    for w in words[1:]:
      if w in _READ_VERBS or w in _WRITE_VERBS or w in _STOP or w.isdigit() or len(w) < 3:
        continue
      if len(w) > 3 and w.endswith("s") and not w.endswith(("ss", "us", "is")):
        w = w[:-1]
      return w
  return words[0]


def _kind(name: str, annotations: Any) -> str:
  """"read" | "write" | "other": whether a tool looks state-changing."""
  if isinstance(annotations, dict) and isinstance(annotations.get("readOnlyHint"), bool):
    return "read" if annotations["readOnlyHint"] else "write"
  words = _words(name)
  for i, w in enumerate(words):  # the first verb of the name decides ("get_comment" reads)
    if w in _AMBIGUOUS_VERBS:
      return "other"
    if w in _WRITE_VERBS:
      return "write"
    if w in _READ_VERBS:
      rest = words[i + 1:]
      if "and" in rest and set(rest[rest.index("and") + 1:]) & _WRITE_VERBS:
        return "write"  # "search_and_replace"
      return "read"
  return "other"


# ---------------------------------------------------------------------------
# JSON Schema helpers (display, validation, sanitising)
# ---------------------------------------------------------------------------

def _deref(schema: Any, root: dict, depth: int = 0) -> dict:
  """Follows local ``$ref`` and merges ``allOf``; always returns a dict."""
  if not isinstance(schema, dict):
    return {}
  seen = 0
  while isinstance(schema.get("$ref"), str) and seen < 8:
    ref = schema["$ref"]
    target: Any = None
    if ref.startswith("#/"):
      target = root
      for part in ref[2:].split("/"):
        part = part.replace("~1", "/").replace("~0", "~")
        target = target.get(part) if isinstance(target, dict) else None
    if not isinstance(target, dict):
      return {k: v for k, v in schema.items() if k != "$ref"}
    schema = {**target, **{k: v for k, v in schema.items() if k != "$ref"}}
    seen += 1
  if isinstance(schema.get("allOf"), list) and depth < 6:
    merged = {k: v for k, v in schema.items() if k != "allOf"}
    for part in schema["allOf"]:
      part = _deref(part, root, depth + 1)
      for k, v in part.items():
        if k == "properties" and isinstance(v, dict):
          merged["properties"] = {**(merged.get("properties") or {}), **v}
        elif k == "required" and isinstance(v, list):
          merged["required"] = list(dict.fromkeys((merged.get("required") or []) + v))
        else:
          merged.setdefault(k, v)
    schema = merged
  return schema


def _top(schema: dict) -> tuple:
  """(properties, required) of a tool's input schema."""
  s = _deref(schema, schema)
  props = s.get("properties") if isinstance(s.get("properties"), dict) else {}
  req = [r for r in (s.get("required") or []) if isinstance(r, str)] if isinstance(s.get("required"), list) else []
  return props, req


def _variants(schema: dict, root: dict) -> list:
  for key in ("anyOf", "oneOf"):
    if isinstance(schema.get(key), list) and schema[key]:
      return [_deref(v, root) for v in schema[key] if isinstance(v, dict)]
  return []


_JSON_TYPES = ("string", "integer", "number", "boolean", "array", "object")


def _accepted(schema: dict, root: dict, depth: int = 0) -> set | None:
  """JSON types a property accepts, or None when the schema does not say."""
  schema = _deref(schema, root)
  t = schema.get("type")
  known = _JSON_TYPES + ("null",)
  if isinstance(t, str):
    return {t} if t in known else None  # "int", "any", "STRING": not checkable, never a reason to refuse
  if isinstance(t, list):
    names = {x for x in t if isinstance(x, str)}
    return names if names and names <= set(known) else None
  variants = _variants(schema, root)
  if variants and depth < 4:
    out: set = set()
    for v in variants:
      got = _accepted(v, root, depth + 1)
      if got is None:
        return None
      out |= got
    return out or None
  if "properties" in schema:
    return {"object"}
  if "items" in schema:
    return {"array"}
  return None


def _type_label(schema: Any, root: dict, depth: int = 0) -> str:
  schema = _deref(schema, root)
  if not schema or depth > 4:
    return "any"
  if "const" in schema:
    return f"const {json.dumps(schema['const'])}"
  t = schema.get("type")
  if isinstance(t, list):
    return " | ".join(str(x) for x in t)
  variants = _variants(schema, root)
  if variants and not t:
    labels = list(dict.fromkeys(_type_label(v, root, depth + 1) for v in variants))
    return " | ".join(labels)
  if t == "array" or (not t and "items" in schema):
    items = schema.get("items")
    if isinstance(items, dict) and items:
      return f"array of {_type_label(items, root, depth + 1)}"
    return "array"
  if not t:
    if "properties" in schema:
      return "object"
    if "enum" in schema:
      return "enum"
    return "any"
  if isinstance(schema.get("format"), str) and t == "string":
    return f"string ({schema['format']})"
  return str(t)


def _short(value: Any, limit: int = 40) -> str:
  try:
    text = json.dumps(value, ensure_ascii=False)
  except (TypeError, ValueError):
    text = str(value)
  return text if len(text) <= limit else text[:limit - 1] + "…"


def _render_params(schema: dict, root: dict, indent: int, depth: int, out: list, budget: list) -> None:
  """Appends one line per parameter of an object schema (nested ones indented)."""
  schema = _deref(schema, root)
  props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
  required = set(r for r in (schema.get("required") or []) if isinstance(r, str)) \
      if isinstance(schema.get("required"), list) else set()
  names = [n for n in props if n in required] + [n for n in props if n not in required]
  for name in names:
    if budget[0] <= 0:
      budget[1] += 1
      continue
    p = _deref(props[name], root)
    line = f"{' ' * indent}{name}: {_type_label(p, root)}, {'required' if name in required else 'optional'}"
    if isinstance(p.get("enum"), list):
      vals = "|".join(_short(v, 24).strip('"') for v in p["enum"][:16])
      line += f", one of [{vals}{'|…' if len(p['enum']) > 16 else ''}]"
    if "default" in p and p["default"] is not None:
      line += f", default {_short(p['default'], 30)}"
    lo, hi = p.get("minimum", p.get("exclusiveMinimum")), p.get("maximum", p.get("exclusiveMaximum"))
    if lo is not None or hi is not None:
      line += f", range {'' if lo is None else lo}..{'' if hi is None else hi}"
    desc = " ".join(str(p.get("description") or p.get("title") or "").split())
    if desc:
      line += " — " + (desc if len(desc) <= 220 else desc[:219] + "…")
    out.append(line)
    budget[0] -= len(line) + 1
    if depth >= 4:
      continue
    nested = [p]
    if isinstance(p.get("items"), dict):
      nested.append(_deref(p["items"], root))
    nested += _variants(p, root)
    for sub in nested:
      if isinstance(sub.get("items"), dict) and sub is not p:
        sub = _deref(sub["items"], root)
      if isinstance(sub.get("properties"), dict) and sub["properties"]:
        _render_params(sub, root, indent + 2, depth + 1, out, budget)
        break


def _jtype(value: Any) -> str:
  if value is None:
    return "null"
  if isinstance(value, bool):
    return "boolean"
  if isinstance(value, int):
    return "integer"
  if isinstance(value, float):
    return "number"
  if isinstance(value, str):
    return "string"
  if isinstance(value, (list, tuple)):
    return "array"
  if isinstance(value, dict):
    return "object"
  return type(value).__name__


def _matches(value: Any, types: set) -> bool:
  jt = _jtype(value)
  return jt in types or (jt == "integer" and "number" in types)


def _coerce(value: Any, types: set, schema: dict, root: dict) -> tuple:
  """(value, changed) after fixing an obvious type slip; raises ValueError when it cannot."""
  if _matches(value, types):
    return value, False
  jt = _jtype(value)
  if jt == "number" and "integer" in types and math.isfinite(value) and float(value).is_integer():
    return int(value), True
  if jt == "string":
    s = value.strip()
    if types & {"integer", "number"}:
      if re.fullmatch(r"[+-]?\d+", s):
        return (int(s) if "integer" in types else float(s)), True
      try:
        f = float(s)
      except ValueError:
        f = None
      if f is not None and math.isfinite(f):
        if "number" in types:
          return f, True
        if f.is_integer():
          return int(f), True
    if "boolean" in types and s.lower() in ("true", "false"):
      return s.lower() == "true", True
    if types & {"object", "array"} and s[:1] in ("{", "["):
      try:
        parsed = json.loads(s)
      except ValueError:
        parsed = None
      if parsed is not None and _matches(parsed, types):
        return parsed, True
  if "array" in types and jt != "array":
    items = _deref(schema.get("items"), root) if isinstance(schema.get("items"), dict) else {}
    want = _accepted(items, root) if items else None
    if want is None or _matches(value, want):
      return [value], True
  if "string" in types and jt in ("integer", "number", "boolean"):
    return (str(value).lower() if jt == "boolean" else str(value)), True
  raise ValueError(f"must be {' | '.join(sorted(types))}, got {jt}")


_DROP_KEYS = {
    "$schema", "$id", "$defs", "definitions", "$comment", "$anchor", "examples", "example",
    "title", "default", "additionalProperties", "patternProperties", "unevaluatedProperties",
    "propertyNames", "pattern", "format", "minLength", "maxLength", "minimum", "maximum",
    "exclusiveMinimum", "exclusiveMaximum", "multipleOf", "minItems", "maxItems",
    "uniqueItems", "minProperties", "maxProperties", "contentEncoding", "contentMediaType",
    "readOnly", "writeOnly", "deprecated", "nullable", "not", "if", "then", "else",
    "dependentRequired", "dependentSchemas", "dependencies", "discriminator", "prefixItems",
    "contains", "allOf", "anyOf", "oneOf", "const", "$ref",
}
def sanitise_schema(schema: Any, root: dict | None = None, depth: int = 0, strict: bool = False) -> dict:
  """A conservative copy of a JSON Schema that strict providers accept.

  Inlines local ``$ref``, merges ``allOf``, collapses unions to their first
  non-null variant (the others are named in the description), turns ``const``
  into ``enum``, keeps string enums only, gives every array ``items``, and
  drops every keyword outside type / description / enum / properties /
  required / items (format, pattern and range are named in the description).
  A nested value of unknown type becomes an untyped schema (``{}`` plus a
  description) and a nested free-form object (no declared properties) keeps
  only its type and a note; with ``strict=True`` (providers that demand a
  type everywhere and emit only declared properties) both raise ValueError
  instead, because the declared shape would change what the model can send.
  """
  root = schema if root is None and isinstance(schema, dict) else (root or {})
  s = _deref(schema, root)
  if depth > 6:
    if s.get("type") in ("string", "integer", "number", "boolean"):
      return {"type": s["type"]}
    if strict:
      raise ValueError("the schema nests too deeply")
    return {"description": "any JSON value"}
  notes = []
  variants = [v for v in _variants(s, root)]
  if variants:
    real = [v for v in variants if v.get("type") != "null"]
    pick = real[0] if real else {}
    if len(real) > 1:
      notes.append("also accepts: " + ", ".join(
          dict.fromkeys(_type_label(v, root) for v in real[1:])))
    s = {**pick, **{k: v for k, v in s.items() if k not in ("anyOf", "oneOf")}}
    s = _deref(s, root)
  t = s.get("type")
  if isinstance(t, list):
    real_t = [x for x in t if x in _JSON_TYPES]
    t = real_t[0] if real_t else None
  if t not in _JSON_TYPES:
    if "properties" in s:
      t = "object"
    elif "items" in s:
      t = "array"
    elif isinstance(s.get("enum"), list) or "const" in s:
      t = "string"
    elif depth == 0:
      t = "object"
    elif strict:
      raise ValueError("a nested value has no declared type")
    else:
      t = None
      notes.append("any JSON value")
  out: dict = {"type": t} if t else {}
  enum = s.get("enum") if isinstance(s.get("enum"), list) else ([s["const"]] if "const" in s else None)
  if enum:
    if t == "string" and all(isinstance(v, str) and v for v in enum):
      out["enum"] = list(enum)
    else:
      notes.append("one of " + ", ".join(_short(v, 24) for v in enum[:16]))
  if "default" in s and s["default"] is not None:
    notes.append("default " + _short(s["default"], 40))
  if isinstance(s.get("format"), str) and s["format"]:
    notes.append("format " + s["format"][:40])
  if isinstance(s.get("pattern"), str) and s["pattern"]:
    notes.append("pattern " + _short(s["pattern"], 60))
  lo, hi = s.get("minimum", s.get("exclusiveMinimum")), s.get("maximum", s.get("exclusiveMaximum"))
  if any(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (lo, hi)):
    notes.append(f"range {'' if lo is None else lo}..{'' if hi is None else hi}")
  free_form = t == "object" and depth > 0 and not (
      isinstance(s.get("properties"), dict) and s["properties"])
  if free_form:
    if strict:
      raise ValueError("a nested object declares no properties")
    notes.append("free-form object: any keys")
  desc = " ".join(str(s.get("description") or "").split())
  if notes:
    desc = (desc + " " if desc else "") + "(" + "; ".join(notes) + ")"
  if desc:
    out["description"] = desc[:1024]
  if free_form:
    pass  # no `properties`: an empty list of them would read as "takes nothing"
  elif t == "object":
    props = s.get("properties") if isinstance(s.get("properties"), dict) else {}
    out["properties"] = {str(k): sanitise_schema(v, root, depth + 1, strict) for k, v in props.items()}
    req = [r for r in (s.get("required") or []) if isinstance(r, str) and r in out["properties"]] \
        if isinstance(s.get("required"), list) else []
    if req or depth == 0:
      out["required"] = req
  elif t == "array":
    items = s.get("items")
    if isinstance(items, list):
      items = items[0] if items else None
    if not isinstance(items, dict) and isinstance(s.get("prefixItems"), list) and s["prefixItems"]:
      items = s["prefixItems"][0]
    if isinstance(items, dict) and items:
      out["items"] = sanitise_schema(items, root, depth + 1, strict)
    elif strict:
      raise ValueError("an array has no declared item type")
    else:
      out["items"] = {}
  return out


def _names_ok(schema: dict) -> bool:
  """Whether every property name is a legal function-parameter name."""
  if not isinstance(schema, dict):
    return True
  for name, sub in (schema.get("properties") or {}).items():
    if not re.fullmatch(r"[A-Za-z0-9_.\-]{1,64}", str(name)) or not _names_ok(sub):
      return False
  return _names_ok(schema.get("items")) if isinstance(schema.get("items"), dict) else True


# ---------------------------------------------------------------------------
# transport
# ---------------------------------------------------------------------------

class McpError(Exception):
  """A transport or protocol failure talking to an MCP server.

  kind: "transport" | "timeout" | "http" | "rpc" | "session" | "truncated" | "protocol".
  """

  def __init__(self, message: str, kind: str = "protocol", status: int = 0):
    super().__init__(message)
    self.kind = kind
    self.status = status

  @property
  def label(self) -> str:
    """A content-free class for logs."""
    return f"http_{self.status}" if self.kind == "http" and self.status else self.kind


class McpSessionExpired(McpError):
  def __init__(self, message: str, status: int = 0):
    super().__init__(message, "session", status)


def _sniff_image(data: bytes) -> str:
  """The media type of image bytes a model can be shown, or "" for anything else."""
  if data[:8] == b"\x89PNG\r\n\x1a\n":
    return "image/png"
  if data[:3] == b"\xff\xd8\xff":
    return "image/jpeg"
  if data[:4] == b"GIF8":
    return "image/gif"
  if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
    return "image/webp"
  return ""


_SESSION_RE = re.compile(
    r"session[^.\n]{0,40}(not found|expired|invalid|terminated|unknown|missing|required|closed)"
    r"|(no valid|invalid|missing|unknown|expired|bad) session", re.I)


def parse_messages(body: str) -> list:
  """JSON-RPC messages in an HTTP body that is JSON (single or batch) or SSE."""
  text = (body or "").lstrip("\ufeff").strip()
  if not text:
    return []
  chunks = []
  if text[:1] in ("{", "["):
    chunks = [text]
  else:
    for block in re.split(r"\r\n\r\n|\n\n|\r\r", text):
      data = []
      for line in block.splitlines():
        if line.startswith("data:"):
          data.append(line[5:][1:] if line[5:6] == " " else line[5:])
      if data:
        chunks.append("\n".join(data))
  found = []
  for chunk in chunks:
    try:
      data = json.loads(chunk)
    except ValueError:
      continue
    found += [m for m in (data if isinstance(data, list) else [data]) if isinstance(m, dict)]
  return found


class _Gate:
  """Keeps the calls of one server in the order they were issued.

  Tool calls of one model turn run concurrently. Read-only calls issued
  together still run together, but a state-changing call waits for every call
  issued before it, and every later call waits for it: "write, then read
  back" in one turn reads what was written.
  """

  def __init__(self):
    self._write: asyncio.Event | None = None  # completion of the latest state-changing call
    self._reads: list = []  # completions of the reads issued after it

  def enter(self, exclusive: bool) -> tuple:
    """(done, before): wait for every event in `before`, run, then `done.set()`.

    Must be called without an intervening await once the call is issued.
    """
    done = asyncio.Event()
    self._reads = [r for r in self._reads if not r.is_set()]
    before = [self._write] if self._write is not None and not self._write.is_set() else []
    if exclusive:
      before += self._reads
      self._write, self._reads = done, []
    else:
      self._reads.append(done)
    return done, before


class _Server:
  """Connection state of one MCP server."""

  def __init__(self, name: str, spec: dict):
    self.name = name
    self.url = str(spec.get("url") or "")  # used verbatim: the evaluator matches it exactly
    self.transport = str(spec.get("transport") or "")
    self.session_id: str | None = None
    self.protocol: str | None = None
    self.info: dict = {}
    self.instructions = ""
    self.ok = False
    self.error = ""  # content-free class of the last failure
    self.detail = ""  # last failure text (shown to the model, never logged)
    self.tool_count = 0
    self.generation = 0
    self.attempts = 0
    self.last_attempt = 0.0
    self.last_cost = 0.0  # seconds the last connection attempt took
    self.retrying = False  # a lazy reconnection is under way
    self.lock = asyncio.Lock()  # initialise / re-initialise
    self.gate = _Gate()  # orders state-changing calls


# ---------------------------------------------------------------------------
# the router
# ---------------------------------------------------------------------------

class McpRouter:
  """Index of every MCP tool of the task and the three tools that reach them."""

  def __init__(self, ctx):
    self.ctx = ctx
    self.tools: list = []
    self.calls: list = []
    self.started = False
    self.until: float | None = None  # seconds-left threshold calls must not cross
    self._servers: list = []
    self._by_q: dict = {}
    self._by_bare: dict = {}
    self._tok: dict = {}
    self._idf: dict = {}
    self._raw: dict = {}  # server name -> raw tools/list entries
    self._ids = itertools.count(1)
    self._seq = itertools.count(1)
    self._saved_bytes = 0
    self._start_lock = asyncio.Lock()
    taken: set = set()
    specs_in = getattr(ctx.session, "mcp_servers", None) or []
    for i, spec in enumerate(specs_in if isinstance(specs_in, list) else []):
      if not isinstance(spec, dict) or not spec.get("url"):
        continue
      base = str(spec.get("name") or f"mcp{i + 1}")
      name, n = base, 1
      while name in taken:
        n += 1
        name = f"{base}_{n}"
      taken.add(name)
      self._servers.append(_Server(name, spec))

  # ---- low-level requests ----
  async def _http(self, server: _Server, body: bytes, timeout: int) -> dict:
    # only through ctx.io: it holds the in-flight limit of the session
    send = getattr(self.ctx.io, "http", None) if self.ctx.io is not None else None
    if send is None:
      raise McpError("the task I/O layer is not available", "transport")
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    if server.session_id:
      headers["Mcp-Session-Id"] = server.session_id
    if server.protocol:
      headers["MCP-Protocol-Version"] = server.protocol
    try:
      reply = await asyncio.wait_for(
          send(server.url, "POST", headers, body, timeout_sec=timeout), timeout + 20)
    except taskbridge.Cancelled:
      raise
    except asyncio.TimeoutError as exc:
      raise McpError(f"no answer within {timeout} s", "timeout") from exc
    except Exception as exc:  # pylint: disable=broad-exception-caught
      text = f"{type(exc).__name__}: {exc}"
      kind = "timeout" if "timed out" in text.lower() or "timeout" in text.lower() else "transport"
      raise McpError(text[:300], kind) from exc
    if not isinstance(reply, dict):
      raise McpError("the http request returned no result", "transport")
    return reply

  async def _rpc(self, server: _Server, method: str, params: dict | None = None, *,
                 notify: bool = False, timeout: int = START_REQUEST_SEC, redirected: bool = False) -> dict | None:
    """One JSON-RPC request; returns its `result` (None for a notification)."""
    message: dict = {"jsonrpc": "2.0", "method": method}
    if params is not None:
      message["params"] = params
    if not notify:
      message["id"] = next(self._ids)
    try:
      body = json.dumps(message).encode()
    except (TypeError, ValueError) as exc:
      raise McpError(f"the arguments are not JSON: {exc}", "protocol") from exc
    if len(body) > MAX_BODY:
      raise McpError(f"the request is {len(body)} bytes, over the 10 MB an http body may carry", "protocol")
    reply = await self._http(server, body, max(1, min(600, int(timeout))))
    headers = reply.get("headers") if isinstance(reply.get("headers"), dict) else {}
    for key, value in headers.items():
      if str(key).lower() == "mcp-session-id" and value:
        server.session_id = str(value)
    try:
      status = int(reply.get("status") or 0)
    except (TypeError, ValueError):
      status = 0
    if status in (301, 302, 307, 308) and not redirected:
      # the evaluator does not follow redirects: follow one ourselves when the
      # target is still one of the task's MCP URLs (a "/mcp/" <-> "/mcp/x/" mount)
      location = next((str(v) for k, v in headers.items() if str(k).lower() == "location" and v), "")
      target = urllib.parse.urljoin(server.url, location) if location else ""
      allowed = getattr(self.ctx.session, "mcp_servers", None) or []
      if target and target != server.url and taskbridge.mcp_allows(target, allowed):
        server.url = target
        return await self._rpc(server, method, params, notify=notify, timeout=timeout, redirected=True)
    if notify:
      return None
    raw = reply.get("body") or b""
    text = raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
    if method != "initialize" and (status == 404 or (status == 400 and "session" in text[:2000].lower())):
      raise McpSessionExpired(f"HTTP {status}: the MCP session is not valid", status)
    if status >= 400:
      raise McpError(f"HTTP {status}: {' '.join(text[:300].split())}", "http", status)
    answer = None
    messages = parse_messages(text)
    for m in messages:
      if "id" in m and str(m.get("id")) == str(message["id"]) and ("result" in m or "error" in m):
        answer = m
        break
    if answer is None:
      loose = [m for m in messages if ("result" in m or "error" in m) and m.get("id") is None]
      if len(loose) == 1:
        answer = loose[0]
    if answer is None:
      if reply.get("truncated"):
        raise McpError("the answer is larger than the 10 MB one http reply carries", "truncated")
      raise McpError(f"no JSON-RPC answer (HTTP {status}, {len(text)} bytes)", "protocol")
    if answer.get("error") is not None:
      err = answer["error"]
      msg = str(err.get("message") if isinstance(err, dict) else err)
      code = err.get("code") if isinstance(err, dict) else None
      # a tools/call is never repeated on the wording of an error: the tool may
      # have run (HTTP 404 / 400 above are the transport's own "no such session")
      if method not in ("initialize", "tools/call") and (code == -32001 or _SESSION_RE.search(msg)):
        raise McpSessionExpired(f"session error: {msg[:200]}")
      data = err.get("data") if isinstance(err, dict) else None
      extra = f" ({_short(data, 300)})" if data not in (None, "", {}, []) else ""
      raise McpError(f"JSON-RPC error {code}: {msg[:600]}{extra}", "rpc")
    result = answer.get("result")
    return result if isinstance(result, dict) else {}

  async def _initialize(self, server: _Server, timeout: int) -> None:
    result: dict = {}
    versions = (PROTOCOL_VERSION,) + OLDER_VERSIONS
    for i, asked in enumerate(versions):
      server.session_id, server.protocol = None, None
      try:
        result = await self._rpc(server, "initialize", {
            "protocolVersion": asked, "capabilities": {}, "clientInfo": CLIENT_INFO,
        }, timeout=timeout) or {}
        break
      except McpError as exc:
        refused = exc.kind == "rpc" and re.search(r"version|protocol", str(exc), re.I)
        if not refused or i + 1 == len(versions):
          raise
    version = result.get("protocolVersion")
    server.protocol = version if isinstance(version, str) and version else PROTOCOL_VERSION
    server.info = result.get("serverInfo") if isinstance(result.get("serverInfo"), dict) else {}
    server.instructions = str(result.get("instructions") or "")
    try:
      await self._rpc(server, "notifications/initialized", notify=True, timeout=min(timeout, 30))
    except McpError:
      pass  # a lost notification must not cost the server
    server.generation += 1

  async def _reinit(self, server: _Server, generation: int) -> None:
    """Starts a new MCP session unless another call already did."""
    async with server.lock:
      if server.generation == generation:
        await self._initialize(server, 30)
        self.ctx.state.event("mcp_reinit", server=server.name)

  async def _request(self, server: _Server, method: str, params: dict, timeout: int) -> dict:
    """A request that re-initialises an expired session and repeats, once."""
    generation = server.generation
    try:
      return await self._rpc(server, method, params, timeout=timeout) or {}
    except McpSessionExpired:
      await self._reinit(server, generation)
      return await self._rpc(server, method, params, timeout=timeout) or {}

  async def _list_tools(self, server: _Server, timeout: int) -> list:
    tools, cursor, seen = [], None, set()
    for _ in range(MAX_PAGES):
      page = await self._request(server, "tools/list", {"cursor": cursor} if cursor else {}, timeout)
      found = page.get("tools") if isinstance(page.get("tools"), list) else []
      tools += [t for t in found if isinstance(t, dict) and isinstance(t.get("name"), str) and t["name"]]
      cursor = page.get("nextCursor")
      if not cursor or not isinstance(cursor, str) or cursor in seen or len(tools) >= MAX_TOOLS:
        break
      seen.add(cursor)
    return tools[:MAX_TOOLS]

  # ---- start ----
  def _deadline_cap(self, want: float) -> float:
    """`want` seconds, shortened so that nothing runs past the step or the hard stop."""
    left = self.ctx.clock.left() if self.ctx.clock is not None else None
    if left is None:
      return want
    floor = max(float(getattr(self.ctx.clock, "hard_stop_sec", 0.0) or 0.0), float(self.until or 0.0))
    return min(want, left - floor - 2.0)

  async def _connect(self, server: _Server, attempts: int, request_sec: int) -> list | None:
    """initialize + tools/list with bounded retries; None when the server stays down."""
    server.last_attempt = time.monotonic()
    server.attempts += 1
    server.last_cost = 0.0
    for attempt in range(attempts):
      try:
        async with server.lock:
          await self._initialize(server, request_sec)
        raw = await self._list_tools(server, request_sec)
        server.ok, server.error, server.detail = True, "", ""
        return raw
      except taskbridge.Cancelled:
        raise
      except McpError as exc:
        server.ok, server.error, server.detail = False, exc.label, str(exc)[:300]
      except Exception as exc:  # pylint: disable=broad-exception-caught
        server.ok, server.error, server.detail = False, type(exc).__name__, f"{type(exc).__name__}: {exc}"[:300]
      if attempt + 1 < attempts:
        await asyncio.sleep(START_BACKOFF[min(attempt, len(START_BACKOFF) - 1)])
    return None

  async def _start_server(self, server: _Server, attempts: int = START_ATTEMPTS,
                          request_sec: int = START_REQUEST_SEC, budget: float = START_SERVER_SEC) -> bool:
    budget = self._deadline_cap(budget)
    if budget < 3:
      server.ok, server.error, server.detail = False, "no_time", "no time left to connect"
      return False
    t0 = time.monotonic()
    try:
      raw = await asyncio.wait_for(
          self._connect(server, attempts, int(max(1, min(request_sec, budget)))), budget)
    except asyncio.TimeoutError:
      server.ok, server.error, server.detail = False, "timeout", f"no answer within {int(budget)} s"
      raw = None
    finally:
      server.last_cost = time.monotonic() - t0
    if raw is None:
      return False
    self._raw[server.name] = raw
    server.tool_count = len(raw)
    try:
      self._build_index()  # at once: a start that is cut short keeps what it has
    except Exception as exc:  # pylint: disable=broad-exception-caught
      self.ctx.state.event("mcp_index_error", error=type(exc).__name__)
    return True

  async def start(self, quick: bool = False) -> "McpRouter":
    """Connects every server and builds the index. A dead server is skipped, never fatal.

    Idempotent. When a caller's timeout cuts it short, the servers that had
    answered stay indexed and the next call (or the first tool call, with
    `quick=True`: one short attempt per server) connects the rest.
    """
    async with self._start_lock:
      if self.started:
        return self
      if not self._servers:
        self.started = True
        return self
      t0 = time.monotonic()
      todo = [s for s in self._servers if not s.ok]
      limits = {"attempts": 1, "request_sec": 30, "budget": 45} if quick else {}
      results = await asyncio.gather(
          *(self._start_server(s, **limits) for s in todo), return_exceptions=True)
      for server, res in zip(todo, results):
        if isinstance(res, (taskbridge.Cancelled, asyncio.CancelledError)):
          raise res
        if isinstance(res, BaseException):
          server.ok, server.error, server.detail = False, type(res).__name__, str(res)[:300]
      self.started = True
      await self._reindex()
      failed = [s for s in self._servers if not s.ok]
      self.ctx.state.event(
          "mcp_start", servers=len(self._servers), ok=len(self._servers) - len(failed),
          tools=len(self.tools), dur=round(time.monotonic() - t0, 2))
      for s in failed:
        self.ctx.state.failure(
            "inventory", "missing_tool", detected_by="tool_error", tool="mcp_start",
            minutes_left=self._minutes_left(),
            note=f"MCP server unavailable ({s.error}); {len(failed)} of {len(self._servers)} servers down")
      await self.ctx.log(
          f"mcp: {len(self._servers) - len(failed)}/{len(self._servers)} servers, {len(self.tools)} tools")
      # a registry that was built before the catalog was known gets the direct tools now
      registry = getattr(self.ctx, "tools", None)
      try:
        if registry is not None and registry.get("call_tool") is not None:
          registry.extend(self.direct_specs())
      except Exception:  # pylint: disable=broad-exception-caught
        pass
      return self

  @staticmethod
  def _retry_interval(server: _Server) -> float:
    """Seconds between lazy reconnections: 20 s, growing while the server hangs instead of refusing."""
    if server.last_cost < RESTART_SLOW_SEC:
      return RESTART_INTERVAL_SEC
    return min(RESTART_INTERVAL_MAX_SEC, RESTART_INTERVAL_SEC * 2 ** min(max(server.attempts - 1, 0), 5))

  async def _ensure_started(self, retry: bool = True) -> None:
    """Lazy start and, with `retry`, a spaced-out reconnection of servers that are down.

    A reconnection never holds the start lock and is made by one caller only:
    calls to healthy servers (`retry=False`) and callers that arrive meanwhile
    go on at once.
    """
    if not self.started:
      await self.start(quick=True)
      return
    if not retry:
      return
    now = time.monotonic()
    due = [s for s in self._servers if not s.ok and not s.retrying
           and now - s.last_attempt >= self._retry_interval(s)]
    if not due:
      return
    for s in due:
      s.retrying = True
    try:
      results = await asyncio.gather(
          *(self._start_server(s, attempts=1, request_sec=30, budget=45) for s in due),
          return_exceptions=True)
    finally:
      for s in due:
        s.retrying = False
    changed = False
    for s, res in zip(due, results):
      if isinstance(res, (taskbridge.Cancelled, asyncio.CancelledError)):
        raise res
      if res is True:
        changed = True
        self.ctx.state.event("mcp_recovered", server=s.name, tools=s.tool_count)
    if changed:
      await self._reindex()

  def _minutes_left(self) -> float | None:
    try:
      left = self.ctx.clock.left()
    except Exception:  # pylint: disable=broad-exception-caught
      return None
    return None if left is None else round(left / 60.0, 1)

  # ---- index ----
  async def _reindex(self) -> None:
    try:
      self._build_index()
    except Exception as exc:  # pylint: disable=broad-exception-caught
      self.ctx.state.event("mcp_index_error", error=type(exc).__name__)
    try:
      await asyncio.to_thread(self._write_catalog)
    except OSError:
      pass

  def _build_index(self) -> None:
    tools, by_q, by_bare = [], {}, {}
    for server in self._servers:
      raw = self._raw.get(server.name) or []
      entries = []
      for t in raw:
        schema = t.get("inputSchema") if isinstance(t.get("inputSchema"), dict) else {}
        if not schema:
          schema = {"type": "object", "properties": {}}
        try:
          props, required = _top(schema)
        except Exception:  # pylint: disable=broad-exception-caught
          props, required = {}, []
        qualified = self._qualify(server.name, t["name"], by_q)
        desc = t.get("description")
        if not isinstance(desc, str) or not desc.strip():
          ann = t.get("annotations") if isinstance(t.get("annotations"), dict) else {}
          desc = str(t.get("title") or ann.get("title") or "")
        entry = {
            "server": server.name, "name": t["name"], "qualified": qualified,
            "description": desc.strip(), "schema": schema,
            "required": [r for r in required if r in props] or list(required),
            "params": [str(k) for k in props], "family": family_of(t["name"]),
            "kind": _kind(t["name"], t.get("annotations")),
        }
        by_q[qualified] = entry
        by_bare.setdefault(t["name"], []).append(entry)
        entries.append(entry)
      self._refine_families(entries)
      tools += entries
    self.tools, self._by_q, self._by_bare = tools, by_q, by_bare
    tok, df = {}, {}
    for e in tools:
      name_stems = _stems(e["name"])
      param_stems = set()
      for p in e["params"]:
        param_stems |= _stems(p)
      desc_stems = _stems(e["description"][:800])
      tok[e["qualified"]] = (name_stems, _groups(name_stems), param_stems, desc_stems, _stem(e["family"]))
      for s in name_stems | desc_stems | param_stems:
        df[s] = df.get(s, 0) + 1
    n = max(1, len(tools))
    self._tok = tok
    self._idf = {s: 0.5 + math.log((n + 1) / (c + 1)) / math.log(n + 1) for s, c in df.items()}
    self.ctx.state.mcp_index = [{
        "server": e["server"], "name": e["name"], "qualified": e["qualified"],
        "family": e["family"], "kind": e["kind"],
        "description": _first_sentence(e["description"], 160),
        "required": e["required"], "params": e["params"],
    } for e in tools]

  @staticmethod
  def _qualify(server: str, name: str, taken: dict) -> str:
    full = re.sub(r"[^A-Za-z0-9_-]", "_", f"{server}__{name}")
    q = full if len(full) <= 64 else f"{full[:57]}_{digest(full, 6)}"
    base, n = q, 1
    while q in taken or q in ROUTER_TOOLS:
      n += 1
      q = f"{base[:63 - len(str(n))]}_{n}"
    return q

  @staticmethod
  def _refine_families(entries: list) -> None:
    """When one prefix covers a whole big catalog, group by the next segment instead."""
    work = {id(e): e["name"] for e in entries}
    for _ in range(2):
      if len(entries) <= SMALL_CATALOG:
        return
      counts: dict = {}
      for e in entries:
        counts[e["family"]] = counts.get(e["family"], 0) + 1
      if max(counts.values()) < 0.9 * len(entries):
        return
      changed = False
      for e in entries:
        shorter = _strip_lead(work[id(e)])
        if shorter != work[id(e)]:
          work[id(e)] = shorter
          e["family"] = family_of(shorter)
          changed = True
      if not changed:
        return

  def _write_catalog(self) -> None:
    by_key = {(e["server"], e["name"]): e for e in self.tools}
    doc = {"servers": [], "tools": []}
    for s in self._servers:
      doc["servers"].append({
          "name": s.name, "transport": s.transport, "ok": s.ok, "error": s.error,
          "protocol": s.protocol, "serverInfo": s.info, "instructions": s.instructions,
          "tools": s.tool_count,
      })
      for t in self._raw.get(s.name) or []:
        e = by_key.get((s.name, t["name"]))
        doc["tools"].append({
            "server": s.name, "qualified": e["qualified"] if e else None,
            "family": e["family"] if e else None, **t})
    path = self.ctx.state.dir / "mcp_catalog.json"
    tmp = self.ctx.state.dir / "mcp_catalog.json.tmp"
    tmp.write_text(json.dumps(doc, separators=(",", ":"), default=str), encoding="utf-8")
    tmp.replace(path)

  def status(self) -> list:
    """Per server: name, ok, tool count, content-free error class."""
    return [{"name": s.name, "ok": s.ok, "tools": s.tool_count if s.ok else 0, "error": s.error}
            for s in self._servers]

  def families(self, server: str | None = None) -> list:
    """[(family, count)] by descending count."""
    counts: dict = {}
    for e in self.tools:
      if server and e["server"] != server:
        continue
      counts[e["family"]] = counts.get(e["family"], 0) + 1
    return sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))

  # ---- summary ----
  def _signature(self, e: dict, types: bool = True, qualified: bool = True, optional: bool = True) -> str:
    props, _ = _top(e["schema"])
    parts = []
    for r in e["required"]:
      if types and r in props:
        parts.append(f"{r}: {_type_label(props[r], e['schema'])}")
      else:
        parts.append(r)
    inner = ", ".join(parts)
    extra = len([p for p in e["params"] if p not in e["required"]])
    if optional and extra:
      inner += f"{'; ' if inner else ''}+{extra} optional"
    return f"{e['qualified'] if qualified else e['name']}({inner})"

  def _down_note(self) -> str:
    down = [s for s in self._servers if not s.ok]
    if not down:
      return ""
    return "Unavailable right now: " + ", ".join(f"{s.name} ({s.error or 'not connected'})" for s in down) \
        + f"; search_tools tries to connect again (at most every {int(RESTART_INTERVAL_SEC)} s per server)."

  def summary(self, max_chars: int = 1800) -> str:
    """Catalog overview for the prompt: never the catalog itself."""
    if not self._servers:
      return ""
    how = ("Find tools with search_tools(query), read a schema with describe_tool(name),"
           " run one with call_tool(name, arguments).")
    if 0 < len(self.tools) <= SMALL_CATALOG:
      how = ("Run one with call_tool(name, arguments); describe_tool(name) shows its full schema."
             if not self.direct_specs() else
             "Each is a function you can call directly (or through call_tool(name, arguments));"
             " describe_tool(name) shows the full schema.")
    down = self._down_note()
    if not self.tools:
      text = "App tools (MCP): none available yet. " + (down or "The servers list no tools.")
      return text[:max_chars]
    if len(self.tools) <= SMALL_CATALOG:
      text = self._summary_small(max_chars, how, down)
    else:
      text = self._summary_large(max_chars, how, down)
    return text if len(text) <= max_chars else text[:max(0, max_chars - 1)].rstrip() + "…"

  def _summary_small(self, max_chars: int, how: str, down: str) -> str:
    names = ", ".join(s.name for s in self._servers if s.ok)
    head = f"App tools (MCP): {len(self.tools)} tool{'s' if len(self.tools) != 1 else ''} on {names}. {how}"
    text = head
    for desc_len, types in ((110, True), (70, True), (40, False), (0, False)):
      lines = [head]
      for e in self.tools:
        line = "- " + self._signature(e, types=types)
        d = _first_sentence(e["description"], desc_len) if desc_len else ""
        lines.append(line + (f" — {d}" if d else ""))
      if down:
        lines.append(down)
      text = "\n".join(lines)
      if len(text) <= max_chars:
        break
    return text

  def _family_gloss(self, members: list) -> str:
    words: set = set()
    for e in members:
      words |= set(_words(e["name"]))
    return "/".join(label for label, verbs in _GLOSS if words & verbs)

  @staticmethod
  def _examples(members: list, n: int) -> list:
    """Up to n example names, spread over the verbs and the objects of the family."""
    if n <= 0:
      return []
    picked, used, seen_objects = [], set(), set()
    ordered = sorted(members, key=lambda e: (len(e["name"]), e["name"]))
    all_verbs = _READ_VERBS | _WRITE_VERBS

    def objects(e):
      return {w for w in _words(e["name"]) if w not in all_verbs and w != e["family"]}

    def take(e):
      picked.append(e["name"])
      used.add(e["name"])
      seen_objects.update(objects(e))

    for label in ("send", "delete", "update", "create", "read"):  # the rarer verbs first
      for verb in _VERB_GROUPS[label].split():  # the group's plainest verb first
        pool = [e for e in ordered if e["name"] not in used and verb in _words(e["name"])]
        fresh = [e for e in pool if not objects(e) & seen_objects]
        if fresh or pool:
          take((fresh or pool)[0])
          break
      if len(picked) >= n:
        return picked[:n]
    for e in ordered:
      if len(picked) >= n:
        break
      if e["name"] not in used:
        take(e)
    return picked

  def _summary_large(self, max_chars: int, how: str, down: str) -> str:
    head = (f"App tools (MCP): {len(self.tools)} tools; the catalog is too large to list. {how}"
            " search_tools(query=\"\", family=\"<family>\") lists one family.")
    text = head
    live = [s for s in self._servers if s.ok and s.tool_count]
    max_fams = max(len(self.families(s.name)) for s in live) if live else 0
    plans = [(5, True, max_fams), (4, True, max_fams), (3, True, max_fams)]
    plans += [(n, False, max_fams) for n in (3, 2, 1, 0)]
    plans += [(0, False, k) for k in (40, 30, 20, 12, 8, 5, 3) if k < max_fams]
    for n_examples, with_gloss, n_fams in plans:
      lines = [head]
      for s in live:
        members: dict = {}
        for e in self.tools:
          if e["server"] == s.name:
            members.setdefault(e["family"], []).append(e)
        fams = self.families(s.name)
        lines.append(f"{s.name}: {len([e for e in self.tools if e['server'] == s.name])} tools in"
                     f" {len(fams)} families (names below are without the \"{s.name}__\" prefix;"
                     " both forms work)")
        for fam, count in fams[:n_fams]:
          gloss = self._family_gloss(members[fam]) if with_gloss else ""
          line = f"  {fam} ({count}{': ' + gloss if gloss else ''})"
          ex = self._examples(members[fam], n_examples)
          if ex:
            line += " e.g. " + ", ".join(ex)
          lines.append(line)
        rest = fams[n_fams:]
        if rest:
          lines.append(f"  +{len(rest)} more families ({sum(c for _, c in rest)} tools): "
                       + ", ".join(f for f, _ in rest[:30]) + ("…" if len(rest) > 30 else ""))
      if down:
        lines.append(down)
      text = "\n".join(lines)
      if len(text) <= max_chars:
        break
    return text

  # ---- search ----
  def _rank(self, query: str, pool: list) -> list:
    """[(score, entry)] for the entries of `pool` matching `query`, best first."""
    words = _words(query)
    q = [w for w in words if w not in _STOP] or words
    q_stems = list(dict.fromkeys(_stem(w) for w in q))
    if not q_stems:
      return []
    raw = query.strip().lower()
    norm = re.sub(r"[^a-z0-9]+", "_", raw).strip("_")
    scored = []
    for e in pool:
      name_stems, name_groups, param_stems, desc_stems, fam = self._tok.get(
          e["qualified"], (set(), set(), set(), set(), ""))
      score, matched = 0.0, 0
      for qs in q_stems:
        part = 0.0
        if qs in name_stems:
          part = 6.0
        elif _GROUP_OF.get(qs, set()) & name_groups:
          part = 3.0
        elif len(qs) >= 4 and any(len(t) >= 4 and (qs in t or t in qs) for t in name_stems):
          part = 2.5
        if qs in param_stems:
          part += 1.5
        if qs in desc_stems:
          part += 1.5
        if qs == fam:
          part += 1.0
        if part:
          matched += 1
          score += part * self._idf.get(qs, 1.0)
      if not matched:
        continue
      for qs in q_stems:  # "find" means search before get; "schedule" means create
        wanted = _AFFINITY.get(qs)
        if wanted and qs not in name_stems:
          for rank_, verb in enumerate(wanted):
            if verb in name_stems:
              score += _AFFINITY_BONUS[min(rank_, len(_AFFINITY_BONUS) - 1)]
              break
      score += 4.0 * (matched / len(q_stems)) ** 2
      low = e["name"].lower()
      if raw in (low, e["qualified"].lower()):
        score += 100.0
      elif norm and len(norm) >= 4 and norm in re.sub(r"[^a-z0-9]+", "_", low):
        score += 5.0
      scored.append((score, e))
    scored.sort(key=lambda se: (-se[0], len(se[1]["name"]), se[1]["qualified"]))
    return scored

  def _footer(self, server: str | None = None, limit: int = 420) -> str:
    fams = self.families(server)
    parts, used = [], 0
    for i, (fam, count) in enumerate(fams):
      piece = f"{fam} {count}"
      if used + len(piece) > limit:
        parts.append(f"+{len(fams) - i} more")
        break
      parts.append(piece)
      used += len(piece) + 2
    return f"{len(self.tools)} tools in total; families: " + ", ".join(parts)

  def search(self, query: str = "", server: str | None = None, family: str | None = None,
             limit: int | None = None) -> str:
    """Keyword search over tool names, descriptions and parameter names."""
    cap = max(1, int(getattr(self.ctx.cfg, "mcp_search_limit", 8) or 8))
    try:
      limit = cap if limit in (None, "") else max(1, min(int(float(limit)), max(cap, 25)))
    except (TypeError, ValueError):
      limit = cap
    query = str(query or "").strip()
    down = self._down_note()
    if not self.tools:
      return "No app tools are available. " + (down or "The task's MCP servers list no tools.")
    pool = self.tools
    server = str(server or "").strip() or None
    if server:
      names = {s.name.lower(): s.name for s in self._servers}
      if server.lower() not in names:
        return f"error: no MCP server named {server!r}; servers: {', '.join(names.values())}"
      pool = [e for e in pool if e["server"] == names[server.lower()]]
      server = names[server.lower()]
    fam = re.sub(r"[_\-.*\s]+$", "", str(family or "").strip().lower())
    if fam:
      in_family = [e for e in pool if e["family"] == fam]
      if not in_family:
        in_family = [e for e in pool if _stem(e["family"]) == _stem(fam)]
      if not in_family:
        if not query:
          query = fam
        else:
          return f"No family named {family!r}. " + self._footer(server)
      else:
        pool = in_family
    if not query and not fam:
      return self.summary(2400)
    tail = "Next: describe_tool(name) for the full schema, then call_tool(name, arguments)."
    if not query:
      rows = sorted(pool, key=lambda e: e["name"])
      shown = rows[:max(limit, 60)]
      lines = [f"Family {fam}: {len(rows)} tools" + (f" on {server}" if server else "")]
      budget = 5000
      for i, e in enumerate(shown):
        d = _first_sentence(e["description"], 70)
        line = self._signature(e, types=False) + (f" — {d}" if d else "")
        budget -= len(line) + 1
        if budget < 0:
          shown = shown[:i]
          break
        lines.append(line)
      if len(shown) < len(rows):
        lines.append(f"[{len(rows) - len(shown)} more in this family: add a query to narrow]")
      lines.append(f"[{self._footer(server)}]")
      lines.append(tail)
      return "\n".join(lines)
    ranked = self._rank(query, pool)
    if not ranked:
      close = difflib.get_close_matches(query.lower(), [e["name"].lower() for e in pool], n=3, cutoff=0.6)
      hint = f" Closest names: {', '.join(close)}." if close else ""
      return (f"No tool matches {query!r}.{hint} Try other words (an app or object name plus a verb)"
              f" or list a family.\n[{self._footer(server)}]")
    lines = []
    for _, e in ranked[:limit]:
      d = _first_sentence(e["description"], 140)
      lines.append(self._signature(e) + (f" — {d}" if d else ""))
    more = f"{min(limit, len(ranked))} of {len(ranked)} matches shown; " if len(ranked) > limit else ""
    lines.append(f"[{more}{self._footer(server)}]")
    if down:
      lines.append(down)
    lines.append(tail)
    return "\n".join(lines)

  # ---- describe ----
  def resolve(self, name: Any) -> tuple:
    """(entry | None, candidates) for a qualified or bare tool name."""
    raw = str(name or "").strip().strip("`'\" ")
    raw = raw.split("(")[0].strip()
    if not raw:
      return None, []
    if raw in self._by_q:
      return self._by_q[raw], []
    hits = list(self._by_bare.get(raw) or [])
    if not hits:
      low = raw.lower()
      hits = [e for e in self.tools if low in (e["qualified"].lower(), e["name"].lower())]
    if not hits:
      norm = re.sub(r"[^a-z0-9]", "", raw.lower())
      hits = [e for e in self.tools if norm and norm in (
          re.sub(r"[^a-z0-9]", "", e["qualified"].lower()), re.sub(r"[^a-z0-9]", "", e["name"].lower()))]
    if len(hits) == 1:
      return hits[0], []
    if hits:
      return None, [e["qualified"] for e in hits[:8]]
    names = {e["name"].lower(): e for e in self.tools}
    names.update({e["qualified"].lower(): e for e in self.tools})
    close = [names[c]["qualified"] for c in difflib.get_close_matches(raw.lower(), list(names), n=4, cutoff=0.72)]
    for _, e in self._rank(raw, self.tools)[:4]:
      close.append(e["qualified"])
    return None, list(dict.fromkeys(close))[:5]

  def _unknown(self, name: Any) -> str:
    _, cands = self.resolve(name)
    shown = str(name)[:80]
    if not self.tools:
      return f"error: no app tools are available. {self._down_note()}".strip()
    if cands:
      exact = [c for c in cands if self._by_q[c]["name"].lower() == str(name).strip().lower()]
      if len(exact) > 1:
        return f"error: {shown!r} is ambiguous; use one of: {', '.join(exact)}"
      return f"error: no tool named {shown!r}. Did you mean: {', '.join(cands)}? (search_tools finds others)"
    return f"error: no tool named {shown!r}; find the real name with search_tools(query)"

  def describe(self, name: Any, max_chars: int = 6000) -> str:
    """Full description and compact input schema of one tool."""
    e, _ = self.resolve(name)
    if e is None:
      return self._unknown(name)
    lines = [f"{e['qualified']}  (server {e['server']}, tool {e['name']}, family {e['family']}, {e['kind']})"]
    desc = e["description"].strip()
    if desc:
      lines.append(desc if len(desc) <= 2500 else desc[:2500] + " […description cut]")
    out: list = []
    budget = [max(600, max_chars - sum(len(x) + 1 for x in lines) - 260), 0]
    try:
      _render_params(e["schema"], e["schema"], 2, 0, out, budget)
    except Exception:  # pylint: disable=broad-exception-caught
      out = ["  " + _short(e["schema"], 1500)]
    if out:
      lines.append("Parameters:")
      lines += out
      if budget[1]:
        lines.append(f"  [… {budget[1]} more parameters not shown; the full schema is in mcp_catalog.json]")
    else:
      lines.append("Parameters: none")
    example = ", ".join(f'"{r}": …' for r in e["required"][:8])
    lines.append(f'Call: call_tool(name="{e["qualified"]}", arguments={{{example}}})')
    return "\n".join(lines)

  # ---- call ----
  def _stage(self) -> str:
    return {"probe": "inventory", "contract": "requirements", "plan": "planning",
            "verify": "review", "repair": "repair", "close": "closeout",
            }.get(str(getattr(self.ctx.state, "phase", "")), "calculation")

  def validate(self, e: dict, arguments: dict) -> tuple:
    """(arguments, notes, errors): required list, top-level types, obvious slips fixed."""
    schema = e["schema"]
    props, required = _top(schema)
    top = _deref(schema, schema)
    args = dict(arguments)
    notes, errors = [], []
    if not props:
      return args, notes, errors
    norm = lambda k: re.sub(r"[^a-z0-9]", "", str(k).lower())  # noqa: E731
    by_norm: dict = {}
    for p in props:
      by_norm.setdefault(norm(p), []).append(p)
    for key in list(args):
      if key in props:
        continue
      alts = [p for p in by_norm.get(norm(key), []) if p not in args]
      if len(alts) == 1:
        args[alts[0]] = args.pop(key)
        notes.append(f"{key} -> {alts[0]}")
      elif top.get("additionalProperties") is False:
        close = difflib.get_close_matches(str(key), list(props), n=2, cutoff=0.6)
        errors.append(f"unknown argument {str(key)[:60]!r}" + (f" (did you mean {' or '.join(map(repr, close))}?)" if close else ""))
    for name in required:
      if name not in args and name in props:
        errors.append(f"missing required {name!r} ({_type_label(props[name], schema)})")
      elif name not in args:
        errors.append(f"missing required {name!r}")
    for key in list(args):
      if key not in props:
        continue
      p = _deref(props[key], schema)
      value = args[key]
      try:
        types = _accepted(p, schema)
      except Exception:  # pylint: disable=broad-exception-caught
        types = None
      if value is None and types is not None and "null" not in types:
        if key in required:
          errors.append(f"{key!r} must be {_type_label(p, schema)}, got null")
        else:
          del args[key]
          notes.append(f"{key}: null dropped")
        continue
      if types is not None:
        try:
          value, changed = _coerce(value, types, p, schema)
        except ValueError as exc:
          errors.append(f"{key!r} {exc}")
          continue
        if changed:
          args[key] = value
          notes.append(f"{key} -> {_jtype(value)}")
      enum = p.get("enum") if isinstance(p.get("enum"), list) else None
      if enum and value not in enum and not isinstance(value, (dict, list)):
        same = [v for v in enum if isinstance(v, str) and isinstance(value, str) and v.lower() == value.strip().lower()]
        if len(same) == 1:
          args[key] = same[0]
          notes.append(f"{key} -> {same[0]!r}")
        else:
          errors.append(f"{key!r} must be one of [{', '.join(_short(v, 24) for v in enum[:16])}], got {_short(value, 30)}")
    return args, notes, errors

  def _usage(self, e: dict) -> str:
    props, _ = _top(e["schema"])
    req = ", ".join(f"{r}: {_type_label(props.get(r), e['schema'])}" for r in e["required"])
    opt = [p for p in e["params"] if p not in e["required"]]
    text = f"{e['name']}({req})"
    if opt:
      text += f"; optional: {', '.join(opt[:12])}{'…' if len(opt) > 12 else ''}"
    return text

  @staticmethod
  def _brief(args: dict) -> str:
    """Short in-memory rendering of scalar arguments for the closing summary (never logged)."""
    parts = []
    for k, v in args.items():
      if isinstance(v, (dict, list)):
        compact = _short(v, 400)
        piece = f"{k}={compact}" if len(compact) <= 40 else f"{k}=<{_jtype(v)} of {len(v)}>"
      else:
        text = " ".join(str(v).split())
        piece = f"{k}={text if len(text) <= 40 else text[:39] + '…'}"
      if sum(len(p) + 2 for p in parts) + len(piece) > 140:
        parts.append("…")
        break
      parts.append(piece)
    return ", ".join(parts)

  def _record(self, e: dict, args: dict, ok: bool, sent: bool, size: int, dur: float,
              unconfirmed: bool = False) -> None:
    """`unconfirmed`: sent, no usable answer, and the tool may change state (it may have been applied)."""
    arg_digest = digest(args)
    self.calls.append({
        "tool": e["qualified"], "server": e["server"], "name": e["name"], "ok": ok, "sent": sent,
        "outcome": "ok" if ok else ("unconfirmed" if unconfirmed and sent else "failed"),
        "t": round(time.monotonic() - self.ctx.state.t0, 1), "args": arg_digest,
        "mutating": e["kind"] != "read", "kind": e["kind"], "bytes": size, "dur": round(dur, 2),
        "brief": self._brief(args),
    })
    if len(self.calls) > 5000:
      del self.calls[:1000]
    self.ctx.state.event("mcp", tool=e["qualified"], args=arg_digest, bytes=size, ok=ok,
                         sent=sent, dur=round(dur, 2))

  async def _save(self, name: str, data: bytes) -> str | None:
    """Writes a result under <state.work>/mcp/ and returns its path (None when it cannot)."""
    if self._saved_bytes + len(data) > MAX_SAVED_BYTES:
      return None
    folder = self.ctx.state.work / "mcp"
    path = folder / name

    def write():
      folder.mkdir(parents=True, exist_ok=True)
      path.write_bytes(data)

    try:
      await asyncio.to_thread(write)
    except OSError:
      return None
    self._saved_bytes += len(data)
    return str(path)

  async def _convert(self, e: dict, result: dict, seq: int) -> tuple:
    """(text, images, is_error) of a tools/call result."""
    stem = f"{seq:03d}_{re.sub(r'[^A-Za-z0-9_-]', '_', e['name'])[:48]}"
    content = result.get("content") if isinstance(result.get("content"), list) else []
    parts, images, has_text, n_img, n_res = [], [], False, 0, 0
    model = getattr(self.ctx, "model", None)
    vision = bool(getattr(self.ctx.cfg, "vision", True)) and bool(getattr(model, "supports_vision", True))
    for item in content:
      if not isinstance(item, dict):
        continue
      kind = item.get("type")
      if kind == "text":
        text = str(item.get("text") or "")
        if text.strip():
          has_text = True
        parts.append(text)
        continue
      blob, mime, label = None, "", ""
      if kind == "image":
        blob, mime, label = item.get("data"), str(item.get("mimeType") or "image/png"), "image"
      elif kind == "resource" and isinstance(item.get("resource"), dict):
        res = item["resource"]
        mime = str(res.get("mimeType") or "")
        label = f"resource {str(res.get('uri') or '')[:200]}".strip()
        if isinstance(res.get("text"), str):
          has_text = True
          parts.append(f"[{label}{' ' + mime if mime else ''}]\n{res['text']}")
          continue
        blob = res.get("blob")
        if not isinstance(blob, str):
          parts.append(_short(res, 600))
          continue
      elif kind == "resource_link":
        parts.append(_short(item, 600))
        continue
      else:
        parts.append(f"[{kind or 'unknown'} content not shown]")
        continue
      if not isinstance(blob, str) or not blob:
        parts.append(f"[{label}: empty]")
        continue
      try:
        data = base64.b64decode(blob, validate=False)
      except (ValueError, TypeError):
        data = b""
      if not data:
        parts.append(f"[{label}: empty or not valid base64, not shown]")
        continue
      sniffed = _sniff_image(data)
      if sniffed and (kind == "image" or mime.startswith("image/") or not mime):
        mime = sniffed
      is_image = mime.startswith("image/")
      if is_image:
        n_img += 1
        ext = re.sub(r"[^a-z0-9]", "", mime.split("/")[-1].split("+")[0].lower())[:5] or "png"
        fname = f"{stem}_{n_img}.{ext}"
      else:
        n_res += 1
        uri_ext = re.search(r"\.([A-Za-z0-9]{1,6})$", label)
        fname = f"{stem}_res{n_res}.{uri_ext.group(1).lower() if uri_ext else 'bin'}"
      path = await self._save(fname, data)
      where = f"; saved at {path}" if path else ""
      size = f"{len(data) / 1024:.0f} KB" if len(data) >= 1024 else f"{len(data)} bytes"
      if is_image and vision and sniffed and len(images) < MAX_IMAGES and len(data) <= MAX_IMAGE_BYTES:
        images.append({"mime": mime, "data_b64": base64.b64encode(data).decode()})
        parts.append(f"[image {n_img}: {mime}, {size}, attached{where}]")
      elif is_image:
        parts.append(f"[image {n_img}: {mime}, {size}, not attached{where}]")
      else:
        parts.append(f"[{label}: {mime or 'binary'}, {size}{where}]")
    if not has_text and result.get("structuredContent") is not None:
      parts.append(json.dumps(result["structuredContent"], ensure_ascii=False, separators=(",", ":"), default=str))
    text = "\n".join(p for p in parts if p != "") or "(no content)"
    return text, images, bool(result.get("isError"))

  async def call(self, name: Any, arguments: Any = None) -> tooling.ToolResult:
    """Validates, coerces and runs one MCP tool; ordinary failures come back as `error: ...`."""
    await self._ensure_started(retry=False)
    if arguments is None or arguments == "":
      arguments = {}
    if isinstance(arguments, str):
      try:
        arguments = json.loads(arguments)
      except ValueError:
        return tooling.ToolResult("error: `arguments` must be a JSON object, e.g. {\"id\": 1}", ok=False)
    if not isinstance(arguments, dict):
      return tooling.ToolResult(f"error: `arguments` must be an object, got {_jtype(arguments)}", ok=False)
    e, _ = self.resolve(name)
    if e is None and any(not s.ok for s in self._servers):
      await self._ensure_started()  # the tool may live on a server that was down
      e, _ = self.resolve(name)
    if e is None:
      self.ctx.state.failure(self._stage(), "tool_call_error", detected_by="tool_error", tool="call_tool",
                             minutes_left=self._minutes_left(), note="unknown or ambiguous MCP tool name")
      return tooling.ToolResult(self._unknown(name), ok=False)
    return await self._call(e, arguments)

  async def _call(self, e: dict, arguments: dict) -> tooling.ToolResult:
    q = e["qualified"]
    try:
      args, notes, errors = self.validate(e, arguments)
    except Exception:  # pylint: disable=broad-exception-caught
      args, notes, errors = dict(arguments), [], []  # an odd schema must never block a call
    if errors:
      self._record(e, arguments, False, False, 0, 0.0)
      self.ctx.state.failure(self._stage(), "mcp_schema_misread", detected_by="self_check", tool=q,
                             minutes_left=self._minutes_left(),
                             note=f"{len(errors)} argument problems caught before the call")
      return tooling.ToolResult(
          f"error: {q} was NOT called: {'; '.join(errors[:6])}. Signature: {self._usage(e)}."
          " Fix the arguments and call again.", ok=False)
    server = next((s for s in self._servers if s.name == e["server"]), None)
    if server is None:
      return tooling.ToolResult(f"error: the server of {q} is gone", ok=False)
    want = float(getattr(self.ctx.cfg, "mcp_timeout_sec", 300) or 300)
    seq = next(self._seq)
    done, before = server.gate.enter(e["kind"] != "read")
    t0 = time.monotonic()
    issued = False
    uncertain = ("timeout", "transport", "truncated", "protocol")
    try:
      for earlier in before:
        await earlier.wait()
      timeout = int(min(600.0, self._deadline_cap(want)))
      if timeout < 3:
        return tooling.ToolResult(f"error: {q} was NOT called: no time is left for an app call", ok=False)
      t0 = time.monotonic()
      issued = True
      result = await self._request(server, "tools/call", {"name": e["name"], "arguments": args}, timeout)
    except (taskbridge.Cancelled, asyncio.CancelledError):
      if issued:  # the request left: the closing summary must not lose it
        self._record(e, args, False, True, 0, time.monotonic() - t0, unconfirmed=e["kind"] != "read")
      raise
    except McpError as exc:
      dur = time.monotonic() - t0
      maybe = e["kind"] != "read" and (exc.kind in uncertain or (exc.kind == "http" and exc.status >= 500))
      self._record(e, args, False, True, 0, dur, unconfirmed=bool(maybe))
      misread = exc.kind == "rpc" and re.search(r"invalid param|-32602|validation|required|unexpected", str(exc), re.I)
      self.ctx.state.failure(
          self._stage(), "mcp_schema_misread" if misread else "tool_call_error", detected_by="tool_error",
          tool=q, minutes_left=self._minutes_left(), note=f"MCP call failed ({exc.label})")
      text = f"error: {q}: {exc}"
      if misread:
        text += f". Signature: {self._usage(e)}"
      elif maybe:
        text += (". The call may or may not have been applied: read the app's state back before"
                 " repeating a state-changing call.")
      elif exc.kind == "truncated":
        text += ". Ask for less at a time (a page, a range, fewer rows)."
      return tooling.ToolResult(text, ok=False)
    except Exception as exc:  # pylint: disable=broad-exception-caught
      self._record(e, args, False, True, 0, time.monotonic() - t0, unconfirmed=issued and e["kind"] != "read")
      self.ctx.state.failure(self._stage(), "tool_call_error", detected_by="tool_error", tool=q,
                             minutes_left=self._minutes_left(), note=f"MCP call raised {type(exc).__name__}")
      return tooling.ToolResult(f"error: {q}: {type(exc).__name__}: {exc}"[:600], ok=False)
    finally:
      done.set()
    dur = time.monotonic() - t0
    try:
      text, images, is_error = await self._convert(e, result, seq)
    except Exception as exc:  # pylint: disable=broad-exception-caught
      text, images, is_error = _short(result, 4000) + f"\n[result not converted: {type(exc).__name__}]", [], False
    size = len(text)
    self._record(e, args, not is_error, True, size, dur)
    if is_error:
      misread = re.search(
          r"validation|required|missing \w* ?(argument|param|field|propert)|invalid (argument|param|type|value|input)"
          r"|unexpected (keyword|argument|param|field)|unknown (argument|param|field)|not of type|schema|must be",
          text[:1500], re.I)
      self.ctx.state.failure(
          self._stage(), "mcp_schema_misread" if misread else "tool_call_error", detected_by="tool_error",
          tool=q, minutes_left=self._minutes_left(), note="MCP tool returned isError")
      text = f"error: {text}"
      if misread:
        text += f"\n[signature: {self._usage(e)}]"
    if notes:
      text += f"\n[arguments adjusted before the call: {'; '.join(notes[:8])}]"
    cfg = self.ctx.cfg
    limit = int(getattr(cfg, "raw_result_chars", 40000) if getattr(cfg, "context_policy", "digest") == "raw"
                else getattr(cfg, "tool_result_chars", 6000))
    full_path = None
    if size > limit:
      full_path = await self._save(f"{seq:03d}_{re.sub(r'[^A-Za-z0-9_-]', '_', e['name'])[:48]}.txt",
                                   text.encode("utf-8", "replace"))
      # the agent loop clips the text and its cut marker names `full_path`
    return tooling.ToolResult(text, images=images, ok=not is_error, full_path=full_path)

  def actions_summary(self, max_chars: int = 1500) -> str:
    """What was done in the apps, for the closing summary; "" when no call was sent.

    State-changing calls (and those whose effect the name does not tell) are
    listed per tool with their counts and the last arguments in brief;
    read-only calls are only counted. `self.calls` has the full log.
    """
    sent = [c for c in self.calls if c.get("sent")]
    if not sent:
      return ""
    writes = [c for c in sent if c["mutating"]]
    reads = [c for c in sent if not c["mutating"]]
    pending = len([c for c in sent if c.get("outcome") == "unconfirmed"])
    failed = len([c for c in sent if not c["ok"]]) - pending
    counts = [(len([c for c in writes if c["kind"] == "write"]), "state-changing"),
              (len([c for c in writes if c["kind"] != "write"]), "other"),
              (len(reads), "read-only"), (failed, "failed"),
              (pending, "unconfirmed: no answer came back, may have been applied")]
    lines = [f"App actions via MCP: {len(sent)} call{'s' if len(sent) != 1 else ''} ("
             + ", ".join(f"{n} {label}" for n, label in counts if n) + ")."]
    groups: dict = {}
    for c in writes:
      groups.setdefault(c["tool"], []).append(c)
    for tool, calls in groups.items():
      ok = [c for c in calls if c["ok"]]
      unsure = len([c for c in calls if c.get("outcome") == "unconfirmed"])
      bad = len(calls) - len(ok) - unsure
      line = f"- {tool} x{len(calls)}: {len(ok)} ok" + (f", {bad} failed" if bad else "") \
          + (f", {unsure} unconfirmed (may have been applied)" if unsure else "")
      last = (ok or calls)[-1]
      if last.get("brief"):
        line += f" (last: {last['brief']})"
      lines.append(line)
    if reads:
      counts: dict = {}
      for c in reads:
        counts[c["tool"]] = counts.get(c["tool"], 0) + 1
      lines.append("Read-only: " + ", ".join(f"{t} x{n}" for t, n in list(counts.items())[:12])
                   + ("…" if len(counts) > 12 else ""))
    text = "\n".join(lines)
    return text if len(text) <= max_chars else text[:max_chars - 1].rstrip() + "…"

  # ---- tool handlers ----
  async def _h_search(self, ctx, args: dict):
    del ctx
    await self._ensure_started()
    return self.search(args.get("query") or "", args.get("server"), args.get("family"), args.get("limit"))

  async def _h_describe(self, ctx, args: dict):
    del ctx
    await self._ensure_started()
    names = args.get("name") if args.get("name") is not None else args.get("names")
    if isinstance(names, str):
      names = [names] if self.resolve(names)[0] is not None else [n for n in re.split(r"[,\s]+", names) if n]
    if not isinstance(names, list) or not names:
      return tooling.ToolResult("error: describe_tool needs `name` (a tool name from search_tools)", ok=False)
    names = [str(n) for n in names[:4]]
    budget = 6000 if len(names) == 1 else max(1800, 7200 // len(names))
    texts = [self.describe(n, budget) for n in names]
    ok = not all(t.startswith("error:") for t in texts)
    return tooling.ToolResult("\n\n".join(texts), ok=ok)

  async def _h_call(self, ctx, args: dict):
    del ctx
    name = args.get("name") or args.get("tool") or args.get("tool_name")
    arguments = None
    for key in ("arguments", "args", "params", "input"):
      if key in args:
        arguments = args[key]
        break
    else:
      arguments = {k: v for k, v in args.items() if k not in ("name", "tool", "tool_name")}
    if not name:
      return tooling.ToolResult("error: call_tool needs `name` (a tool name from search_tools) and `arguments`",
                                ok=False)
    return await self.call(name, arguments)

  def _strict_provider(self) -> bool:
    """Providers that want a declared type at every level of a function schema."""
    model = getattr(self.ctx, "model", None)
    label = f"{getattr(model, 'family', '')} {getattr(model, 'name', '')}".lower()
    return "gemini" in label

  def direct_specs(self, max_tools: int = DIRECT_MAX_TOOLS, strict: bool | None = None) -> list:
    """One ToolSpec per MCP tool (schema sanitised), for a small catalog.

    All or nothing: [] when the catalog has more than `max_tools` tools, when
    the definitions are too large, or when one schema cannot be expressed for
    the provider (then every tool stays reachable through call_tool).
    """
    if not self.tools or len(self.tools) > max_tools:
      return []
    strict = self._strict_provider() if strict is None else strict
    out, size = [], 0
    for e in self.tools:
      try:
        schema = sanitise_schema(e["schema"], strict=strict)
        if schema.get("type") != "object" or not _names_ok(schema):
          return []
        json.dumps(schema)
      except Exception:  # pylint: disable=broad-exception-caught
        return []

      async def handler(ctx, args, _e=e):
        del ctx
        await self._ensure_started(retry=False)
        return await self._call(_e, args if isinstance(args, dict) else {})

      desc = (e["description"] or e["name"])[:1024]
      spec = tooling.ToolSpec(e["qualified"], desc, schema, handler, access=tooling.MCP_CALL)
      size += len(json.dumps(spec.schema()))
      out.append(spec)
    return out if size <= DIRECT_MAX_CHARS else []

  def specs(self) -> list:
    """The three router tools, plus the direct tools while the catalog is small."""
    if not self._servers:
      return []
    servers = ", ".join(s.name for s in self._servers)
    router = [
        tooling.ToolSpec(
            "search_tools",
            "Find tools of the task's applications (MCP servers: " + servers + ") by keyword: an app or"
            " object plus a verb, e.g. \"send email\", \"read spreadsheet range\". Returns matching tool"
            " names with their required parameters, the total tool count and the tool families. An empty"
            " query with `family` lists that family; an empty query alone gives the catalog overview.",
            tooling.params(
                ["query"],
                query="string: keywords or a tool name; may be empty when `family` is given",
                server="string: optional, only this MCP server",
                family="string: optional, only this tool family (as listed in the overview)",
                limit="integer: optional, maximum number of hits"),
            self._h_search, access=tooling.MCP_READ),
        tooling.ToolSpec(
            "describe_tool",
            "Show the full description and the input schema (parameter names, types, required, allowed"
            " values) of one application tool. Read it before the first call of a tool.",
            tooling.params(["name"], name="string: tool name as returned by search_tools (qualified or bare)"),
            self._h_describe, access=tooling.MCP_READ),
        tooling.ToolSpec(
            "call_tool",
            "Run one application tool (MCP). The arguments are checked against the tool's schema before"
            " anything is sent. Calls can change application state (mail, records, documents): after a"
            " state-changing call, read the state back to confirm it.",
            tooling.params(
                ["name", "arguments"],
                name="string: tool name as returned by search_tools (qualified or bare)",
                arguments={"type": "object", "description": "The tool's arguments, exactly as its schema"
                           " names them (see describe_tool). Use {} for a tool without parameters."}),
            self._h_call, access=tooling.MCP_CALL),
    ]
    return router + self.direct_specs()


def specs(ctx) -> list:
  """Tool specs of the MCP router; [] when the task has no MCP servers."""
  servers = getattr(ctx.session, "mcp_servers", None)
  if not servers:
    return []
  if getattr(ctx, "mcp", None) is None:
    ctx.mcp = McpRouter(ctx)  # not started yet: the tools start it on first use
  return ctx.mcp.specs()
