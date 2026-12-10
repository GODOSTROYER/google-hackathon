# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""A stdlib-only Streamable-HTTP MCP server on 127.0.0.1, for unit and integration tests.

API
---
    from tests import fake_mcp            # or `import fake_mcp` with tests/ on sys.path

    with fake_mcp.FakeMcp(tools=fake_mcp.office_tools(), sse=False) as fake:
        servers = [fake.spec("apps")]     # {"name": "apps", "url": fake.url, "transport": "streamable-http"}
        ctx = make_ctx(tmp_path, mcp_servers=servers)   # FakeSession.http reaches it
        ...
        fake.calls        # [{"name", "arguments", "session"}] of every tools/call, in arrival order
        fake.state        # dict the tool handlers read and change (documents, sent mail, sheets ...)
        fake.requests     # [{"method", "session", "protocol", "status"}] of every JSON-RPC message
        fake.count(method) -> int         # e.g. fake.count("initialize")

`FakeMcp(tools=None, sse=False, page_size=None, require_session=True, *, path="/mcp/",
         name="fake-apps", instructions="", strict_init=True, validate=True, state=None,
         versions=None, redirect_from=None, redirect_status=307)`

  tools            list of tool dicts (see `tool()`); default `office_tools()`.
  sse              True: every answer is framed as Server-Sent Events (CRLF lines, an
                   unrelated notification first); False: `application/json`.
  page_size        tools/list returns pages of this size with `nextCursor`.
  require_session  requests other than `initialize` need a live `Mcp-Session-Id`
                   (missing -> HTTP 400, unknown or expired -> HTTP 404).
  strict_init      tools/* before `notifications/initialized` -> JSON-RPC error -32002.
  validate         tools/call checks required arguments and primitive types first and
                   answers `isError: true` with "Input validation error: ..." on a miss.
  versions         protocol versions the server accepts (default: any); `initialize` with
                   another one gets JSON-RPC error -32602 "Unsupported protocol version".
  redirect_from    a path such as "/mcp/": `fake.url` then points there and every POST to
                   it is answered 307 (or `redirect_status`) with `Location: <path>` (the
                   real endpoint).

Controls: `fake.expire_session()` forgets every session (the next request gets 404);
`fake.fail_next(n=1, status=503)` makes the next n POSTs fail at the HTTP level;
`fake.delay = seconds` slows every tools/call; `fake.delays = {"initialize": 1.0}` slows
any JSON-RPC method. (A truncated reply is a property of the
evaluator's `http` request, not of the server: simulate it in the transport stand-in.)

Tool dicts: `tool(name, description, properties=None, required=(), handler=None, **extra)`.
`handler(arguments, state)` returns
  * a `str`                         -> one text block,
  * a dict with `content` / `structuredContent` / `isError` -> used as the raw result,
  * any other JSON value            -> text block with its JSON plus `structuredContent`,
and may raise `ToolError("...")` (-> `isError: true`) or `RpcError(code, message)`
(-> a JSON-RPC error). Helpers: `text_result`, `image_result`, `error_result`, `PNG_1X1`.

Catalogs: `office_tools()` is a small working office (docs_list / docs_read / docs_write /
mail_send / mail_list / sheets_get_range / sheets_set_range / records_update /
cad_render_preview) over `fake.state`; `big_catalog(n=500)` generates a realistic large
catalog (mail, docs, sheets, slides, calendar, files, pdf, cad, records, chat, wiki;
about 1 KB of schema per tool) whose handlers just acknowledge the call.

The server implements `initialize` (protocolVersion echo, `Mcp-Session-Id` header),
`notifications/initialized` (202), `ping`, `tools/list`, `tools/call`, JSON-RPC batches,
GET -> 405 and DELETE -> 200, like the kit's own stub.
"""

from __future__ import annotations

import base64
import json
import re
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")


class ToolError(Exception):
  """Raised by a handler: the call answers `isError: true` with this text."""


class RpcError(Exception):
  """Raised by a handler: the call answers a JSON-RPC error."""

  def __init__(self, code: int, message: str):
    super().__init__(message)
    self.code, self.message = code, message


def text_result(text: str) -> dict:
  return {"content": [{"type": "text", "text": text}], "isError": False}


def error_result(text: str) -> dict:
  return {"content": [{"type": "text", "text": text}], "isError": True}


def image_result(data: bytes = PNG_1X1, mime: str = "image/png", text: str | None = None) -> dict:
  content = [{"type": "text", "text": text}] if text else []
  content.append({"type": "image", "data": base64.b64encode(data).decode(), "mimeType": mime})
  return {"content": content, "isError": False}


def tool(name, description, properties=None, required=(), handler=None, **extra) -> dict:
  """Builds a tool dict; `properties` maps a name to a JSON-Schema dict or a type string."""
  props = {}
  for key, spec in (properties or {}).items():
    props[key] = spec if isinstance(spec, dict) else {"type": str(spec)}
  out = {"name": name, "description": description,
         "inputSchema": {"type": "object", "properties": props, "required": list(required)}}
  if handler is not None:
    out["handler"] = handler
  out.update(extra)
  return out


_JSON_TYPES = {
    "string": lambda v: isinstance(v, str),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
    "array": lambda v: isinstance(v, list),
    "object": lambda v: isinstance(v, dict),
}


def _validation_error(schema: dict, args: dict) -> str | None:
  props = schema.get("properties") or {}
  for name in schema.get("required") or []:
    if name not in args:
      return f"Input validation error: {name!r} is a required property"
  for name, value in args.items():
    want = (props.get(name) or {}).get("type")
    check = _JSON_TYPES.get(want) if isinstance(want, str) else None
    if check and not check(value):
      return f"Input validation error: {value!r} is not of type {want!r}"
    enum = (props.get(name) or {}).get("enum")
    if enum and value not in enum:
      return f"Input validation error: {value!r} is not one of {enum!r}"
  return None


class FakeMcp:
  """See the module docstring."""

  def __init__(self, tools=None, sse=False, page_size=None, require_session=True, *, path="/mcp/",
               name="fake-apps", instructions="", strict_init=True, validate=True, state=None,
               versions=None, redirect_from=None, redirect_status=307):
    self.tools = list(office_tools() if tools is None else tools)
    self.sse = sse
    self.page_size = page_size
    self.require_session = require_session
    self.path = path
    self.name = name
    self.instructions = instructions
    self.strict_init = strict_init
    self.validate = validate
    self.versions = list(versions) if versions else None
    self.redirect_from = redirect_from
    self.redirect_status = redirect_status
    self.state: dict = state if state is not None else {}
    self.calls: list = []
    self.requests: list = []
    self.sessions: dict = {}  # session id -> {"initialized": bool}
    self.delay = 0.0
    self.delays: dict = {}  # JSON-RPC method -> seconds to sleep before answering
    self._fail: list = []
    self._lock = threading.Lock()
    self._server: ThreadingHTTPServer | None = None
    self._thread: threading.Thread | None = None
    self.url = ""

  # ---- lifecycle ----
  def start(self) -> "FakeMcp":
    fake = self

    class Handler(BaseHTTPRequestHandler):
      protocol_version = "HTTP/1.1"

      def do_POST(self):  # pylint: disable=invalid-name
        fake._post(self)

      def do_GET(self):  # pylint: disable=invalid-name
        fake._reply(self, 405, b"", headers={"Allow": "POST, DELETE"})

      def do_DELETE(self):  # pylint: disable=invalid-name
        with fake._lock:
          fake.sessions.pop(self.headers.get("Mcp-Session-Id") or "", None)
        fake._reply(self, 200, b"")

      def log_message(self, *args):  # pylint: disable=arguments-differ
        pass

    self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    self._server.daemon_threads = True
    self.url = f"http://127.0.0.1:{self._server.server_address[1]}{self.redirect_from or self.path}"
    self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.02},
                                    daemon=True)
    self._thread.start()
    return self

  def stop(self) -> None:
    if self._server is not None:
      self._server.shutdown()
      self._server.server_close()
      self._server = None
    if self._thread is not None:
      self._thread.join(timeout=5)
      self._thread = None

  def __enter__(self) -> "FakeMcp":
    return self.start()

  def __exit__(self, *exc) -> None:
    self.stop()

  # ---- controls ----
  def spec(self, name: str = "apps") -> dict:
    return {"name": name, "url": self.url, "transport": "streamable-http"}

  def expire_session(self) -> None:
    with self._lock:
      self.sessions.clear()

  def fail_next(self, n: int = 1, status: int = 503) -> None:
    with self._lock:
      self._fail += [status] * n

  def count(self, method: str) -> int:
    with self._lock:
      return len([r for r in self.requests if r["method"] == method])

  # ---- HTTP ----
  @staticmethod
  def _reply(handler, status: int, body: bytes, content_type: str = "application/json", headers=None) -> None:
    handler.send_response(status)
    handler.send_header("Content-Type", content_type)
    handler.send_header("Content-Length", str(len(body)))
    for key, value in (headers or {}).items():
      handler.send_header(key, value)
    handler.end_headers()
    if body:
      handler.wfile.write(body)

  def _post(self, handler) -> None:
    raw = handler.rfile.read(int(handler.headers.get("Content-Length") or 0))
    if self.redirect_from and handler.path.split("?")[0] == self.redirect_from:
      self._reply(handler, self.redirect_status, b"", headers={"Location": self.path})
      return
    if handler.path.split("?")[0] != self.path:
      self._reply(handler, 404, b"Not Found", "text/plain")
      return
    with self._lock:
      status = self._fail.pop(0) if self._fail else None
    if status:
      self._reply(handler, status, b"upstream unavailable", "text/plain")
      return
    try:
      body = json.loads(raw or b"{}")
    except ValueError:
      self._reply(handler, 400, json.dumps(
          {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}).encode())
      return
    batch = body if isinstance(body, list) else [body]
    batch = [m for m in batch if isinstance(m, dict)]
    sid = handler.headers.get("Mcp-Session-Id") or ""
    protocol = handler.headers.get("MCP-Protocol-Version") or ""
    is_init = any(m.get("method") == "initialize" for m in batch)
    if self.require_session and not is_init:
      with self._lock:
        known = sid in self.sessions
      if not known:
        code = 400 if not sid else 404
        text = "Bad Request: Missing session ID" if not sid else "Session not found"
        with self._lock:
          for m in batch:
            self.requests.append({"method": m.get("method"), "session": sid, "protocol": protocol, "status": code})
        self._reply(handler, code, json.dumps(
            {"jsonrpc": "2.0", "id": None, "error": {"code": -32001, "message": text}}).encode())
        return
    answers = []
    for m in batch:
      answer, sid = self._answer(m, sid)
      with self._lock:
        self.requests.append({"method": m.get("method"), "session": sid, "protocol": protocol,
                              "status": 200 if answer is not None else 202})
      if answer is not None:
        answers.append(answer)
    headers = {"Mcp-Session-Id": sid} if sid else {}
    if not answers:
      self._reply(handler, 202, b"", headers=headers)
      return
    data = answers if isinstance(body, list) else answers[0]
    if self.sse:
      note = {"jsonrpc": "2.0", "method": "notifications/message",
              "params": {"level": "info", "data": "working"}}
      text = (f"event: message\r\ndata: {json.dumps(note)}\r\n\r\n"
              f"event: message\r\nid: {uuid.uuid4().hex[:8]}\r\ndata: {json.dumps(data)}\r\n\r\n")
      self._reply(handler, 200, text.encode(), "text/event-stream", headers)
    else:
      self._reply(handler, 200, json.dumps(data).encode(), "application/json", headers)

  # ---- JSON-RPC ----
  def _answer(self, message: dict, sid: str) -> tuple:
    method, params = message.get("method"), message.get("params") or {}
    if self.delays.get(method):
      time.sleep(self.delays[method])
    if "id" not in message:  # a notification
      if method == "notifications/initialized":
        with self._lock:
          if sid in self.sessions:
            self.sessions[sid]["initialized"] = True
      return None, sid

    def ok(result):
      return {"jsonrpc": "2.0", "id": message["id"], "result": result}

    def err(code, text):
      return {"jsonrpc": "2.0", "id": message["id"], "error": {"code": code, "message": text}}

    if method == "initialize":
      if self.versions and params.get("protocolVersion") not in self.versions:
        return {"jsonrpc": "2.0", "id": message["id"], "error": {
            "code": -32602, "message": "Unsupported protocol version",
            "data": {"supported": self.versions, "requested": params.get("protocolVersion")}}}, ""
      sid = uuid.uuid4().hex
      with self._lock:
        self.sessions[sid] = {"initialized": False}
      result = {"protocolVersion": params.get("protocolVersion") or "2025-06-18",
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": self.name, "version": "1.0"}}
      if self.instructions:
        result["instructions"] = self.instructions
      return ok(result), sid
    if method == "ping":
      return ok({}), sid
    if method in ("tools/list", "tools/call") and self.strict_init and self.require_session:
      with self._lock:
        ready = self.sessions.get(sid, {}).get("initialized")
      if not ready:
        return err(-32002, "Received request before initialization was complete"), sid
    if method == "tools/list":
      listed = [{k: v for k, v in t.items() if k != "handler"} for t in self.tools]
      if not self.page_size:
        return ok({"tools": listed}), sid
      try:
        start = int(params.get("cursor") or 0)
      except (TypeError, ValueError):
        return err(-32602, "Invalid cursor"), sid
      page = listed[start:start + self.page_size]
      result = {"tools": page}
      if start + self.page_size < len(listed):
        result["nextCursor"] = str(start + self.page_size)
      return ok(result), sid
    if method == "tools/call":
      name, args = params.get("name"), params.get("arguments")
      args = args if isinstance(args, dict) else {}
      with self._lock:
        self.calls.append({"name": name, "arguments": args, "session": sid})
      found = next((t for t in self.tools if t["name"] == name), None)
      if found is None:
        return err(-32602, f"Unknown tool: {name}"), sid
      if self.delay:
        time.sleep(self.delay)
      if self.validate:
        problem = _validation_error(found.get("inputSchema") or {}, args)
        if problem:
          return ok(error_result(problem)), sid
      handler = found.get("handler")
      try:
        value = handler(args, self.state) if handler else f"{name} ok"
      except ToolError as exc:
        return ok(error_result(str(exc))), sid
      except RpcError as exc:
        return err(exc.code, exc.message), sid
      except Exception as exc:  # pylint: disable=broad-exception-caught
        return ok(error_result(f"Error executing tool {name}: {exc}")), sid
      if isinstance(value, str):
        return ok(text_result(value)), sid
      if isinstance(value, dict) and ({"content", "structuredContent", "isError"} & set(value)):
        return ok(value), sid
      return ok({"content": [{"type": "text", "text": json.dumps(value)}],
                 "structuredContent": value if isinstance(value, dict) else {"result": value},
                 "isError": False}), sid
    return err(-32601, f"Method not found: {method}"), sid


# ---------------------------------------------------------------------------
# a small working office
# ---------------------------------------------------------------------------

def _cells(ref: str) -> list:
  """Rows of (column, row) pairs for an A1 range such as "A1:B3" or "C2"."""
  m = re.fullmatch(r"\s*([A-Za-z]+)(\d+)(?::([A-Za-z]+)(\d+))?\s*", ref or "")
  if not m:
    raise ToolError(f"Invalid range {ref!r}: use A1 notation such as 'A1:C3'")

  def col(letters):
    n = 0
    for ch in letters.upper():
      n = n * 26 + ord(ch) - 64
    return n

  c1, r1 = col(m.group(1)), int(m.group(2))
  c2, r2 = (col(m.group(3)), int(m.group(4))) if m.group(3) else (c1, r1)
  return [[(c, r) for c in range(min(c1, c2), max(c1, c2) + 1)] for r in range(min(r1, r2), max(r1, r2) + 1)]


def office_tools() -> list:
  """Nine working tools over `fake.state` (docs, sent, inbox, sheets, records)."""

  def docs_list(args, state):
    del args
    return {"documents": sorted(state.setdefault("docs", {}))}

  def docs_read(args, state):
    docs = state.setdefault("docs", {})
    if args["document_id"] not in docs:
      raise ToolError(f"Document {args['document_id']!r} not found")
    return docs[args["document_id"]]

  def docs_write(args, state):
    docs = state.setdefault("docs", {})
    old = docs.get(args["document_id"], "")
    docs[args["document_id"]] = old + args["content"] if args.get("mode") == "append" else args["content"]
    return f"Wrote {len(args['content'])} characters to {args['document_id']}"

  def mail_send(args, state):
    msg = {"id": f"m{len(state.setdefault('sent', [])) + 1}", "to": args["to"], "cc": args.get("cc") or [],
           "subject": args["subject"], "body": args["body"]}
    state["sent"].append(msg)
    return {"id": msg["id"], "status": "sent"}

  def mail_list(args, state):
    folder = args.get("folder") or "inbox"
    rows = state.setdefault("sent" if folder == "sent" else "inbox", [])
    return {"messages": rows[:args.get("limit") or 20], "total": len(rows)}

  def sheets_get_range(args, state):
    sheet = state.setdefault("sheets", {}).setdefault(args["sheet"], {})
    values = [[sheet.get(cell) for cell in row] for row in _cells(args["range"])]
    return {"content": [], "structuredContent": {"sheet": args["sheet"], "range": args["range"], "values": values}}

  def sheets_set_range(args, state):
    sheet = state.setdefault("sheets", {}).setdefault(args["sheet"], {})
    rows, n = _cells(args["range"]), 0
    for row, values in zip(rows, args["values"]):
      for cell, value in zip(row, values if isinstance(values, list) else [values]):
        sheet[cell] = value
        n += 1
    return f"Updated {n} cells in {args['sheet']}!{args['range']}"

  def records_update(args, state):
    records = state.setdefault("records", {})
    rec = records.setdefault(args["record_id"], {"status": "open"})
    rec.update(args.get("fields") or {})
    if args.get("status"):
      rec["status"] = args["status"]
    return {"record_id": args["record_id"], **rec}

  def cad_render_preview(args, state):
    del state
    return image_result(PNG_1X1, text=f"Preview of part {args['part_id']}")

  s = "string"
  return [
      tool("docs_list", "List the documents in the project library.", {}, (), docs_list),
      tool("docs_read", "Read the full text of a document. Returns the document body as plain text.",
           {"document_id": {"type": s, "description": "Id of the document, as listed by docs_list."}},
           ["document_id"], docs_read),
      tool("docs_write", "Create or overwrite a document, or append to it. The change is saved at once.",
           {"document_id": {"type": s, "description": "Id of the document."},
            "content": {"type": s, "description": "Text to write."},
            "mode": {"type": s, "enum": ["replace", "append"], "default": "replace",
                     "description": "replace the body or append to it"}},
           ["document_id", "content"], docs_write),
      tool("mail_send", "Send an email message from the project mailbox.",
           {"to": {"type": "array", "items": {"type": s}, "description": "Recipient addresses."},
            "cc": {"type": "array", "items": {"type": s}, "description": "Copy addresses."},
            "subject": {"type": s, "description": "Subject line."},
            "body": {"type": s, "description": "Plain-text body."}},
           ["to", "subject", "body"], mail_send),
      tool("mail_list", "List the email messages of a mailbox folder, newest first.",
           {"folder": {"type": s, "enum": ["inbox", "sent"], "description": "Folder to list."},
            "limit": {"type": "integer", "minimum": 1, "maximum": 100, "description": "Maximum messages."}},
           [], mail_list),
      tool("sheets_get_range", "Read the values of a cell range of a spreadsheet tab.",
           {"sheet": {"type": s, "description": "Tab name."},
            "range": {"type": s, "description": "A1 range, e.g. A1:C10."}},
           ["sheet", "range"], sheets_get_range),
      tool("sheets_set_range", "Write values into a cell range of a spreadsheet tab.",
           {"sheet": {"type": s, "description": "Tab name."},
            "range": {"type": s, "description": "A1 range, e.g. A1:C10."},
            "values": {"type": "array", "items": {"type": "array", "items": {}},
                       "description": "Rows of cell values."}},
           ["sheet", "range", "values"], sheets_set_range),
      tool("records_update", "Update the fields or the status of a tracking record.",
           {"record_id": {"type": "integer", "description": "Numeric id of the record."},
            "fields": {"type": "object", "description": "Field names and their new values.",
                       "additionalProperties": True},
            "status": {"type": s, "enum": ["open", "in_review", "closed"], "description": "New status."}},
           ["record_id"], records_update),
      tool("cad_render_preview", "Render a PNG preview image of a CAD part.",
           {"part_id": {"type": s, "description": "Id of the part."},
            "width": {"type": "integer", "description": "Image width in pixels.", "default": 640}},
           ["part_id"], cad_render_preview),
  ]


# ---------------------------------------------------------------------------
# a large generated catalog
# ---------------------------------------------------------------------------

_APPS = {
    "mail": ("message", "draft", "thread", "attachment", "folder", "label", "contact"),
    "docs": ("document", "paragraph", "heading", "table", "comment", "section", "image"),
    "sheets": ("workbook", "sheet", "range", "cell", "row", "column", "chart", "formula"),
    "slides": ("presentation", "slide", "shape", "note", "layout"),
    "calendar": ("event", "invite", "reminder", "availability"),
    "files": ("file", "folder", "share", "version"),
    "pdf": ("pdf", "page", "annotation", "form"),
    "cad": ("part", "sketch", "body", "assembly", "drawing", "constraint", "material"),
    "records": ("record", "work_package", "attachment", "status", "relation", "watcher"),
    "chat": ("channel", "post", "reaction"),
    "wiki": ("page", "tag", "revision"),
}
_VERBS = ("list", "get", "search", "create", "update", "delete", "export", "copy", "move", "rename")
_EXTRA = (("mail", "send", "message"), ("mail", "reply", "message"), ("mail", "forward", "message"),
          ("calendar", "send", "invite"), ("records", "submit", "record"), ("chat", "send", "post"))
_BLURB = {
    "list": "List the {objs} of the {app} application, optionally filtered and paged.",
    "get": "Get one {obj} of the {app} application with all of its fields.",
    "search": "Search the {objs} of the {app} application by keyword.",
    "create": "Create a new {obj} in the {app} application and return its id.",
    "update": "Update the fields of an existing {obj} in the {app} application.",
    "delete": "Delete a {obj} from the {app} application. This cannot be undone.",
    "export": "Export a {obj} of the {app} application to a file in the shared drive.",
    "copy": "Copy a {obj} of the {app} application to a new location.",
    "move": "Move a {obj} of the {app} application to another container.",
    "rename": "Rename a {obj} of the {app} application.",
    "send": "Send a {obj} from the {app} application to its recipients.",
    "reply": "Reply to a {obj} in the {app} application, quoting the original.",
    "forward": "Forward a {obj} of the {app} application to new recipients.",
    "submit": "Submit a {obj} of the {app} application for review.",
}


def _big_schema(app: str, verb: str, obj: str) -> dict:
  s = "string"
  ident = {"type": s, "description": f"Identifier of the {obj.replace('_', ' ')} as returned by the list and search tools of the {app} application."}
  paging = {
      "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 50,
                "description": "Maximum number of results to return in one page."},
      "offset": {"type": "integer", "minimum": 0, "default": 0, "description": "Number of results to skip."},
      "sort_by": {"type": s, "enum": ["created", "modified", "name", "relevance"],
                  "description": "Field the results are ordered by."},
      "filters": {"type": "object", "description": "Field filters combined with AND.",
                  "properties": {"author": {"type": s, "description": "Only items by this author."},
                                 "since": {"type": s, "format": "date-time", "description": "Only items changed after this time."},
                                 "tags": {"type": "array", "items": {"type": s}, "description": "Only items with all of these tags."}}},
  }
  body = {
      "title": {"type": s, "description": f"Title or name of the {obj.replace('_', ' ')}."},
      "content": {"type": s, "description": "Main text content; plain text or markdown."},
      "fields": {"type": "object", "description": "Additional fields by name.",
                 "properties": {"owner": {"type": s, "description": "User name of the owner."},
                                "due_date": {"type": s, "format": "date", "description": "Due date, YYYY-MM-DD."},
                                "priority": {"type": s, "enum": ["low", "normal", "high"], "description": "Priority."}}},
      "tags": {"type": "array", "items": {"type": s}, "description": "Tags to attach."},
      "options": {"type": "object", "description": "Behaviour switches.",
                  "properties": {"notify": {"type": "boolean", "description": "Notify the watchers of the change."},
                                 "dry_run": {"type": "boolean", "description": "Validate only; change nothing."}}},
  }
  key = f"{obj}_id"
  if verb in ("list", "search"):
    props = {"query": {"type": s, "description": "Keywords to look for in titles and content."}, **paging}
    required = ["query"] if verb == "search" else []
  elif verb == "get":
    props = {key: ident, "include": {"type": "array", "items": {"type": s, "enum": ["content", "history", "comments", "attachments"]},
                                     "description": "Extra parts to include in the answer."},
             "format": {"type": s, "enum": ["text", "markdown", "html", "json"], "default": "text",
                        "description": "Format of the returned content."},
             "revision": {"type": "integer", "minimum": 1, "description": "Revision number; the latest when omitted."}}
    required = [key]
  elif verb == "create":
    props, required = dict(body), ["title"]
  elif verb in ("update", "rename"):
    props, required = {key: ident, **body}, [key]
  elif verb in ("send", "reply", "forward", "submit"):
    props = {key: ident, "to": {"type": "array", "items": {"type": s}, "description": "Recipient addresses or user names."},
             "cc": {"type": "array", "items": {"type": s}, "description": "Copy recipients."},
             "subject": {"type": s, "description": "Subject line."}, "body": {"type": s, "description": "Plain-text body."},
             "options": body["options"]}
    required = ["to", "subject", "body"] if verb == "send" else [key]
  else:  # delete, export, copy, move
    props = {key: ident, "destination": {"type": s, "description": "Target path or container id."},
             "options": body["options"],
             "confirm": {"type": "boolean", "default": False, "description": "Must be true for destructive operations."}}
    required = [key]
  return {"type": "object", "properties": props, "required": required, "additionalProperties": False,
          "$schema": "http://json-schema.org/draft-07/schema#"}


def big_catalog(n: int = 500) -> list:
  """`n` generated tools named `<app>_<verb>_<object>` over eleven apps, about 1 KB each."""
  combos = list(_EXTRA)
  rounds = max(len(objs) for objs in _APPS.values())
  for i in range(rounds):  # interleave so that every app is present even for a small n
    for verb in _VERBS:
      for app, objs in _APPS.items():
        if i < len(objs):
          combos.append((app, verb, objs[i]))
  out, seen = [], set()
  variant = 1
  while len(out) < n:
    for app, verb, obj in combos:
      plural = obj + "s" if verb in ("list", "search") else obj
      name = f"{app}_{verb}_{plural}" + ("" if variant == 1 else f"_v{variant}")
      if name in seen:
        continue
      seen.add(name)
      desc = _BLURB[verb].format(app=app, obj=obj.replace("_", " "), objs=obj.replace("_", " ") + "s")
      desc += (" Returns a JSON object with the affected ids and a status field. Permissions of the"
               " signed-in project user apply; missing permissions produce an error result.")
      out.append({"name": name, "description": desc, "inputSchema": _big_schema(app, verb, obj),
                  "handler": (lambda args, state, _n=name: f"{_n} ok")})
      if len(out) >= n:
        break
    variant += 1
  return out
