# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""Tests of the MCP router against the stdlib fake server (tests/fake_mcp.py)."""

from __future__ import annotations

import asyncio
import base64
import json
import socket
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fake_mcp  # noqa: E402  pylint: disable=wrong-import-position
import fakes  # noqa: E402  pylint: disable=wrong-import-position
import taskbridge  # noqa: E402  pylint: disable=wrong-import-position

from harness import tooling  # noqa: E402  pylint: disable=wrong-import-position
from harness.tools import mcp  # noqa: E402  pylint: disable=wrong-import-position


class StubIO:
  """Stand-in for `harness.bridge.TaskIO.http`: the semaphore plus `session.http`."""

  def __init__(self, session, limit):
    self.session = session
    self.sem = asyncio.Semaphore(limit)
    self.timeouts: list = []
    self.truncate_calls = False

  async def http(self, url, method="POST", headers=None, body=b"", timeout_sec=120):
    async with self.sem:
      self.timeouts.append(timeout_sec)
      reply = await self.session.http(url, method, headers, body, timeout_sec=timeout_sec)
      if self.truncate_calls and b'"tools/call"' in body:
        reply = {**reply, "body": reply["body"][: len(reply["body"]) // 2], "truncated": True}
      return reply


def make(tmp_path, servers, stub=False, **kw):
  ctx = fakes.make_ctx(tmp_path, mcp_servers=servers, **kw)
  if stub or ctx.io is None or not hasattr(ctx.io, "http"):
    ctx.io = StubIO(ctx.session, ctx.cfg.max_inflight)
  return ctx


async def started(tmp_path, fake, stub=False, **kw):
  ctx = make(tmp_path, [fake.spec("apps")], stub=stub, **kw)
  router = mcp.McpRouter(ctx)
  ctx.mcp = router
  await router.start()
  return ctx, router


def run(coro):
  return asyncio.run(coro)


def tool_named(specs, name):
  return next(s for s in specs if s.name == name)


def events(ctx, kind):
  path = ctx.state.dir / "events.jsonl"
  if not path.exists():
    return []
  rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
  return [r for r in rows if r["kind"] == kind]


def free_port_url():
  with socket.socket() as s:
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
  return f"http://127.0.0.1:{port}/mcp/"


@pytest.fixture(autouse=True)
def fast_backoff(monkeypatch):
  monkeypatch.setattr(mcp, "START_BACKOFF", (0.01, 0.01))


# ---------------------------------------------------------------------------
# start, transport framing, pagination
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("sse", [False, True])
def test_start_json_and_sse(tmp_path, sse):
  async def go():
    with fake_mcp.FakeMcp(sse=sse, instructions="Office apps.") as fake:
      ctx, router = await started(tmp_path, fake)
      assert [t["name"] for t in router.tools] == [t["name"] for t in fake.tools]
      assert router.status() == [{"name": "apps", "ok": True, "tools": 9, "error": ""}]
      assert fake.count("initialize") == 1
      assert fake.count("notifications/initialized") == 1
      assert fake.count("tools/list") == 1
      # the session id and the negotiated protocol version ride on every later request
      later = [r for r in fake.requests if r["method"] != "initialize"]
      assert later and all(r["session"] and r["protocol"] == "2025-06-18" for r in later)
      # index entries
      e = next(t for t in router.tools if t["name"] == "docs_write")
      assert e["qualified"] == "apps__docs_write" and e["family"] == "docs"
      assert e["required"] == ["document_id", "content"] and e["params"] == ["document_id", "content", "mode"]
      assert e["schema"]["properties"]["mode"]["enum"] == ["replace", "append"]
      # slim index in state, full catalog on disk
      assert len(ctx.state.mcp_index) == 9 and "schema" not in ctx.state.mcp_index[0]
      doc = json.loads((ctx.state.dir / "mcp_catalog.json").read_text())
      assert len(doc["tools"]) == 9 and doc["tools"][1]["inputSchema"]["required"] == ["document_id"]
      assert doc["servers"][0]["instructions"] == "Office apps."
      assert events(ctx, "mcp_start")[0]["tools"] == 9
      # a round trip in this framing
      res = await router.call("docs_write", {"document_id": "memo", "content": "hello"})
      assert res.ok and "Wrote 5 characters" in res.text
      assert fake.state["docs"]["memo"] == "hello"
      res = await router.call("apps__docs_read", {"document_id": "memo"})
      assert res.ok and res.text == "hello"
      # start() is idempotent
      await router.start()
      assert fake.count("initialize") == 1
  run(go())


def test_pagination(tmp_path):
  async def go():
    with fake_mcp.FakeMcp(tools=fake_mcp.big_catalog(40), page_size=7) as fake:
      _, router = await started(tmp_path, fake)
      assert len(router.tools) == 40
      assert fake.count("tools/list") == 6
      assert len({t["qualified"] for t in router.tools}) == 40
  run(go())


def test_start_retries_a_flaky_server(tmp_path):
  async def go():
    with fake_mcp.FakeMcp() as fake:
      fake.fail_next(2, 503)
      _, router = await started(tmp_path, fake)
      assert router.status()[0]["ok"] and len(router.tools) == 9
  run(go())


def test_older_protocol_version_is_negotiated(tmp_path):
  async def go():
    with fake_mcp.FakeMcp(versions=["2025-03-26"]) as fake:
      _, router = await started(tmp_path, fake)
      assert len(router.tools) == 9 and fake.count("initialize") == 2
      assert (await router.call("docs_list", {})).ok
      assert fake.requests[-1]["protocol"] == "2025-03-26"
  run(go())


def test_registry_built_before_start_gets_direct_tools(tmp_path):
  async def go():
    with fake_mcp.FakeMcp() as fake:
      ctx = make(tmp_path, [fake.spec("apps")])
      ctx.tools.extend(mcp.specs(ctx))  # the catalog is not known yet: router tools only
      assert ctx.tools.names() == ["search_tools", "describe_tool", "call_tool"]
      await ctx.mcp.start()
      assert len(ctx.tools.names()) == 12 and ctx.tools.get("apps__mail_send") is not None
  run(go())


def test_redirect_inside_the_allowed_url_is_followed(tmp_path):
  async def go():
    with fake_mcp.FakeMcp(path="/mcp/v1/", redirect_from="/mcp/") as fake:
      assert fake.url.endswith("/mcp/")
      ctx, router = await started(tmp_path, fake)
      assert len(router.tools) == 9 and (await router.call("docs_list", {})).ok
      assert [k for k, _ in ctx.session.calls].count("http") == 5  # one redirect, then straight
  run(go())


def test_stateless_server_without_session(tmp_path):
  async def go():
    with fake_mcp.FakeMcp(require_session=False, sse=True) as fake:
      _, router = await started(tmp_path, fake)
      res = await router.call("docs_list", {})
      assert res.ok and "documents" in res.text
  run(go())


# ---------------------------------------------------------------------------
# the 500-tool catalog: summary, search, nothing dumps it
# ---------------------------------------------------------------------------

def test_big_catalog_summary_search_and_no_dump(tmp_path):
  async def go():
    tools = fake_mcp.big_catalog(500)
    catalog_bytes = len(json.dumps([{k: v for k, v in t.items() if k != "handler"} for t in tools]))
    assert catalog_bytes > 400_000
    with fake_mcp.FakeMcp(tools=tools, sse=True, page_size=128) as fake:
      ctx, router = await started(tmp_path, fake)
      assert len(router.tools) == 500
      assert (ctx.state.dir / "mcp_catalog.json").stat().st_size > 400_000

      text = router.summary()
      assert len(text) <= 1800
      for fam in ("mail", "docs", "sheets", "slides", "calendar", "files", "pdf", "cad", "records", "chat", "wiki"):
        assert f"\n  {fam} (" in text
      assert "500 tools" in text and "search_tools" in text and "call_tool" in text
      assert "mail_send_message" in text  # examples favour the plainest verb of each kind
      for cap in (1200, 700, 300):
        assert len(router.summary(cap)) <= cap
      assert "mail" in router.summary(700)

      def top(query, **kw):
        return router.search(query, **kw).splitlines()[0].split("(")[0]

      assert top("send an email") == "apps__mail_send_message"
      assert top("reply to a message") == "apps__mail_reply_message"
      assert top("update a cell range in a spreadsheet") == "apps__sheets_update_range"
      assert top("read document text") == "apps__docs_get_document"
      assert top("close out the tracking record") == "apps__records_update_record"
      assert top("export CAD drawing") == "apps__cad_export_drawing"
      assert top("create a calendar event") == "apps__calendar_create_event"
      assert top("Deleting wiki pages") == "apps__wiki_delete_page"
      assert top("mail_send_message") == "apps__mail_send_message"
      assert top("find", family="pdf").startswith("apps__pdf_")
      assert top("work package status change") == "apps__records_update_work_package"

      hit = router.search("send an email")
      lines = hit.splitlines()
      assert lines[0].startswith("apps__mail_send_message(to: array of string, subject: string, body: string")
      assert len(lines) == ctx.cfg.mcp_search_limit + 2
      assert "500 tools in total" in lines[-2] and "families: mail 56" in lines[-2]
      assert "describe_tool" in lines[-1]
      assert len(router.search("send an email", limit=3).splitlines()) == 5

      listing = router.search("", family="chat")
      assert listing.startswith("Family chat: 31 tools") and listing.count("apps__chat_") == 31
      assert router.search("", family="chat_*").startswith("Family chat: 31 tools")
      assert "No tool matches" in router.search("zzzqqq") and "500 tools in total" in router.search("zzzqqq")
      assert router.search("").startswith("App tools (MCP): 500 tools")
      assert router.search("x", server="nope").startswith("error: no MCP server named")

      # nothing the model can call returns more than a screenful, and the tool
      # definitions do not grow with the catalog
      specs = mcp.specs(ctx)
      assert [s.name for s in specs] == ["search_tools", "describe_tool", "call_tool"]
      assert len(json.dumps([s.schema() for s in specs])) < 3500
      assert router.direct_specs() == []
      search = tool_named(specs, "search_tools").handler
      describe = tool_named(specs, "describe_tool").handler
      outputs = [router.summary(), listing, router.search("", family="mail")]
      for q in ("", "get", "list search create update delete", "message", "a"):
        outputs.append(await search(ctx, {"query": q}))
        outputs.append(await search(ctx, {"query": q, "limit": 500}))
      outputs.append((await describe(ctx, {"name": "apps__records_update_work_package"})).text)
      assert max(len(o) for o in outputs) < 6500
      assert all("$schema" not in o for o in outputs)
  run(go())


def test_family_of_and_refinement(tmp_path):
  assert mcp.family_of("docs_read") == "docs"
  assert mcp.family_of("excel_v2_read_tab") == "excel"
  assert mcp.family_of("mail.send") == "mail"
  assert mcp.family_of("freecad__create_box") == "freecad"
  assert mcp.family_of("send_mail") == "mail"
  assert mcp.family_of("list_documents") == "document"
  assert mcp.family_of("reply_to_message") == "message"
  assert mcp.family_of("getSheetRange") == "sheet"
  assert mcp.family_of("ping") == "ping"

  async def go():
    # every name carries the same leading word: families come from the next segment
    tools = [dict(t, name="world_" + t["name"]) for t in fake_mcp.big_catalog(60)]
    with fake_mcp.FakeMcp(tools=tools) as fake:
      _, router = await started(tmp_path, fake)
      fams = dict(router.families())
      assert "world" not in fams and {"mail", "docs", "sheets", "cad"} <= set(fams)
  run(go())


# ---------------------------------------------------------------------------
# describe
# ---------------------------------------------------------------------------

def test_describe(tmp_path):
  async def go():
    nested = fake_mcp.tool(
        "records_create", "Create a tracking record. Second sentence.",
        {"title": {"type": "string", "description": "Short title."},
         "priority": {"anyOf": [{"type": "integer"}, {"type": "null"}], "default": 3, "minimum": 1, "maximum": 5},
         "assignee": {"$ref": "#/$defs/User"},
         "links": {"type": "array", "items": {"type": "object", "properties": {
             "target": {"type": "integer"}, "kind": {"type": "string", "enum": ["blocks", "relates"]}},
             "required": ["target"]}}},
        ["title"])
    nested["inputSchema"]["$defs"] = {"User": {"type": "object", "description": "A project user.", "properties": {
        "login": {"type": "string"}, "notify": {"type": "boolean"}}, "required": ["login"]}}
    with fake_mcp.FakeMcp(tools=fake_mcp.office_tools() + [nested]) as a, fake_mcp.FakeMcp() as b:
      ctx = make(tmp_path, [a.spec("apps"), b.spec("archive")])
      router = mcp.McpRouter(ctx)
      await router.start()
      assert len(router.tools) == 19

      text = router.describe("apps__docs_write")
      assert text.splitlines()[0].startswith("apps__docs_write  (server apps, tool docs_write, family docs, write)")
      assert "  document_id: string, required — Id of the document." in text
      assert "  mode: string, optional, one of [replace|append], default \"replace\"" in text
      assert 'call_tool(name="apps__docs_write", arguments={"document_id": …, "content": …})' in text

      text = router.describe("records_create")  # a bare name that only one server has
      assert "  priority: integer | null, optional, default 3, range 1..5" in text
      assert "  assignee: object, optional — A project user." in text
      assert "    login: string, required" in text
      assert "  links: array of object, optional" in text
      assert "    kind: string, optional, one of [blocks|relates]" in text

      assert router.describe("APPS.DOCS_WRITE").startswith("apps__docs_write")
      amb = router.describe("docs_read")  # both servers have it
      assert amb.startswith("error:") and "ambiguous" in amb
      assert "apps__docs_read" in amb and "archive__docs_read" in amb
      miss = router.describe("docs_reed")
      assert miss.startswith("error: no tool named") and "apps__docs_read" in miss

      handler = tool_named(router.specs(), "describe_tool").handler
      res = await handler(ctx, {"name": "apps__docs_read, archive__mail_send"})
      assert res.ok and res.text.count("Parameters:") == 2
      res = await handler(ctx, {"name": "nope_nothing"})
      assert not res.ok
  run(go())


# ---------------------------------------------------------------------------
# call: validation, coercion, results
# ---------------------------------------------------------------------------

def test_call_validation_failure_makes_no_request(tmp_path):
  async def go():
    with fake_mcp.FakeMcp() as fake:
      ctx, router = await started(tmp_path, fake)
      call = tool_named(router.specs(), "call_tool").handler
      before = len(ctx.session.calls)

      res = await call(ctx, {"name": "apps__docs_write", "arguments": {"content": "x"}})
      assert not res.ok
      assert "was NOT called" in res.text and "missing required 'document_id' (string)" in res.text
      assert "docs_write(document_id: string, content: string); optional: mode" in res.text

      res = await call(ctx, {"name": "apps__docs_write",
                             "arguments": {"document_id": {"id": 1}, "content": "x", "mode": "prepend"}})
      assert not res.ok and "'document_id' must be string, got object" in res.text
      assert "'mode' must be one of [\"replace\", \"append\"]" in res.text

      res = await call(ctx, {"name": "apps__records_update", "arguments": {"record_id": "twelve"}})
      assert not res.ok and "'record_id' must be integer, got string" in res.text

      res = await call(ctx, {"name": "apps__docs_write", "arguments": "not json"})
      assert not res.ok and "JSON object" in res.text
      res = await call(ctx, {"name": "apps__no_such_tool", "arguments": {}})
      assert not res.ok and res.text.startswith("error: no tool named")
      res = await call(ctx, {"arguments": {}})
      assert not res.ok

      assert len(ctx.session.calls) == before and fake.calls == []
      cats = [f["category"] for f in ctx.state.failures]
      assert cats.count("mcp_schema_misread") == 3 and "tool_call_error" in cats
      assert all(f["stage"] == "calculation" for f in ctx.state.failures)
      assert [c["sent"] for c in router.calls] == [False, False, False]
      assert router.actions_summary() == ""
  run(go())


def test_call_coerces_obvious_slips(tmp_path):
  async def go():
    with fake_mcp.FakeMcp() as fake:
      ctx, router = await started(tmp_path, fake)
      call = tool_named(router.specs(), "call_tool").handler

      res = await call(ctx, {"name": "records_update", "arguments": {
          "record_id": "42", "fields": '{"owner": "kim"}', "status": "CLOSED"}})
      assert res.ok, res.text
      assert fake.calls[-1]["arguments"] == {"record_id": 42, "fields": {"owner": "kim"}, "status": "closed"}
      assert "arguments adjusted" in res.text and "record_id -> integer" in res.text
      assert fake.state["records"][42] == {"status": "closed", "owner": "kim"}

      # a scalar for an array, null for an optional, the arguments as a JSON string
      res = await call(ctx, {"name": "mail_send", "arguments": json.dumps(
          {"to": "pm@example.com", "cc": None, "subject": "RFI 7", "body": "See attached."})})
      assert res.ok, res.text
      assert fake.calls[-1]["arguments"] == {"to": ["pm@example.com"], "subject": "RFI 7", "body": "See attached."}

      # camelCase key, integral float, number for a string
      res = await call(ctx, {"name": "records_update", "arguments": {"recordId": 7.0}})
      assert res.ok and fake.calls[-1]["arguments"] == {"record_id": 7}
      res = await call(ctx, {"name": "docs_write", "arguments": {"document_id": 12, "content": "x"}})
      assert res.ok and fake.calls[-1]["arguments"]["document_id"] == "12"

      # arguments given at the top level of call_tool
      res = await call(ctx, {"name": "docs_read", "document_id": "12"})
      assert res.ok and res.text == "x"
      # correct arguments are passed through untouched and unannotated
      res = await call(ctx, {"name": "mail_list", "arguments": {"folder": "sent", "limit": 5}})
      assert res.ok and "adjusted" not in res.text
      assert fake.calls[-1]["arguments"] == {"folder": "sent", "limit": 5}
  run(go())


def test_is_error_and_rpc_error(tmp_path):
  async def go():
    def boom(args, state):
      raise fake_mcp.RpcError(-32603, "database is locked")

    tools = fake_mcp.office_tools() + [fake_mcp.tool("records_purge", "Purge.", {}, (), boom)]
    with fake_mcp.FakeMcp(tools=tools, validate=True) as fake:
      ctx, router = await started(tmp_path, fake)
      res = await router.call("docs_read", {"document_id": "ghost"})
      assert not res.ok and res.text.startswith("error: Document 'ghost' not found")
      res = await router.call("records_purge", {})
      assert not res.ok and "JSON-RPC error -32603: database is locked" in res.text
      assert [c["ok"] for c in router.calls] == [False, False]
      assert [f["category"] for f in ctx.state.failures] == ["tool_call_error", "tool_call_error"]

    # a server-side validation error is classed as a schema misread and shows the signature
    loose = fake_mcp.tool("docs_stamp", "Stamp a document.", {"doc": "string"}, [],
                          lambda args, state: fake_mcp.error_result("Input validation error: 'rev' is a required property"))
    with fake_mcp.FakeMcp(tools=[loose]) as fake:
      ctx, router = await started(tmp_path / "b", fake)
      res = await router.call("docs_stamp", {"doc": "A"})
      assert not res.ok and "required property" in res.text and "[signature: docs_stamp()" in res.text
      assert ctx.state.failures[-1]["category"] == "mcp_schema_misread"
  run(go())


def test_long_result_is_saved(tmp_path):
  async def go():
    with fake_mcp.FakeMcp(sse=True) as fake:
      ctx, router = await started(tmp_path, fake)
      body = "\n".join(f"line {i}: " + "x" * 60 for i in range(900))
      fake.state["docs"] = {"spec": body}
      res = await router.call("docs_read", {"document_id": "spec"})
      assert res.ok and res.full_path
      saved = Path(res.full_path)
      assert saved.parent == ctx.state.work / "mcp" and saved.name.endswith("_docs_read.txt")
      assert saved.read_text() == body and res.text == body  # the agent loop clips and names the file
      from harness import context
      clipped = context.clip_result(ctx.cfg, res.text, res.full_path)
      assert len(clipped) < 6500 and res.full_path in clipped
      # a short result is not saved
      fake.state["docs"]["note"] = "short"
      res = await router.call("docs_read", {"document_id": "note"})
      assert res.full_path is None and res.text == "short"
  run(go())


def test_image_block_reaches_tool_result(tmp_path):
  async def go():
    with fake_mcp.FakeMcp() as fake:
      ctx, router = await started(tmp_path, fake)
      res = await router.call("cad_render_preview", {"part_id": "P-1", "width": "320"})
      assert res.ok and isinstance(res, tooling.ToolResult)
      assert res.images == [{"mime": "image/png", "data_b64": base64.b64encode(fake_mcp.PNG_1X1).decode()}]
      assert "Preview of part P-1" in res.text and "[image 1: image/png" in res.text
      assert fake.calls[-1]["arguments"] == {"part_id": "P-1", "width": 320}
      saved = list((ctx.state.work / "mcp").glob("*_cad_render_preview_1.png"))
      assert len(saved) == 1 and saved[0].read_bytes() == fake_mcp.PNG_1X1

      # a model without vision gets the note and the saved file, not the image
      class Blind:
        supports_vision, family, name = False, "gpt-oss", "gpt-oss-120b"

      ctx.model = Blind()
      res = await router.call("cad_render_preview", {"part_id": "P-2"})
      assert res.ok and res.images == [] and "not attached; saved at" in res.text
  run(go())


def test_resource_blocks_and_empty_result(tmp_path):
  async def go():
    def export(args, state):
      return {"content": [
          {"type": "resource", "resource": {"uri": "file:///out/takeoff.csv", "mimeType": "text/csv", "text": "a,b\n1,2"}},
          {"type": "resource", "resource": {"uri": "file:///out/model.step", "mimeType": "model/step",
                                            "blob": base64.b64encode(b"ISO-10303").decode()}},
          {"type": "resource_link", "uri": "file:///out/big.pdf", "name": "big.pdf", "mimeType": "application/pdf"},
          {"type": "audio", "data": "AAAA", "mimeType": "audio/wav"}]}

    tools = [fake_mcp.tool("files_export", "Export files.", {}, (), export),
             fake_mcp.tool("files_touch", "Touch.", {}, (), lambda a, s: {"content": []})]
    with fake_mcp.FakeMcp(tools=tools) as fake:
      ctx, router = await started(tmp_path, fake)
      res = await router.call("files_export", {})
      assert res.ok and "[resource file:///out/takeoff.csv text/csv]\na,b\n1,2" in res.text
      assert "model/step, 9 bytes; saved at" in res.text and '"name": "big.pdf"' in res.text
      assert "[audio content not shown]" in res.text and res.images == []
      assert (ctx.state.work / "mcp" / "001_files_export_res1.step").read_bytes() == b"ISO-10303"
      res = await router.call("files_touch", {})
      assert res.ok and res.text == "(no content)"
  run(go())


def test_state_changes_read_back_and_actions_summary(tmp_path):
  async def go():
    with fake_mcp.FakeMcp() as fake:
      ctx, router = await started(tmp_path, fake)
      res = await router.call("sheets_set_range", {"sheet": "Loads", "range": "A1:B2", "values": [[1, 2.5], ["x", None]]})
      assert res.ok and "Updated 4 cells" in res.text
      res = await router.call("sheets_get_range", {"sheet": "Loads", "range": "A1:B2"})
      assert res.ok  # structuredContent only: rendered as compact JSON
      assert json.loads(res.text) == {"sheet": "Loads", "range": "A1:B2", "values": [[1, 2.5], ["x", None]]}
      assert ", " not in res.text
      secret = "Confidential findings paragraph"
      res = await router.call("mail_send", {"to": ["qa@example.com"], "subject": "Closeout", "body": secret})
      assert res.ok and fake.state["sent"][0]["body"] == secret
      await router.call("docs_read", {"document_id": "missing"})

      assert [(c["name"], c["ok"], c["mutating"]) for c in router.calls] == [
          ("sheets_set_range", True, True), ("sheets_get_range", True, False),
          ("mail_send", True, True), ("docs_read", False, False)]
      text = router.actions_summary()
      assert text.splitlines()[0] == "App actions via MCP: 4 calls (2 state-changing, 2 read-only, 1 failed)."
      assert '- apps__mail_send x1: 1 ok (last: to=["qa@example.com"], subject=Closeout' in text
      assert "- apps__sheets_set_range x1: 1 ok" in text
      assert "Read-only: apps__sheets_get_range x1, apps__docs_read x1" in text

      # the event log carries digests and sizes, never argument or result text
      rows = events(ctx, "mcp")
      assert [r["tool"] for r in rows] == [c["tool"] for c in router.calls]
      assert all(set(r) >= {"tool", "args", "bytes", "ok", "dur"} and len(r["args"]) == 12 for r in rows)
      log_text = (ctx.state.dir / "events.jsonl").read_text()
      assert secret not in log_text and "qa@example.com" not in log_text and "Closeout" not in log_text
  run(go())


# ---------------------------------------------------------------------------
# sessions, failures, deadlines
# ---------------------------------------------------------------------------

def test_session_expiry_recovers_once(tmp_path):
  async def go():
    with fake_mcp.FakeMcp() as fake:
      ctx, router = await started(tmp_path, fake)
      first = fake.requests[-1]["session"]
      fake.expire_session()
      res = await router.call("docs_write", {"document_id": "a", "content": "one"})
      assert res.ok and fake.state["docs"]["a"] == "one"
      assert fake.count("initialize") == 2 and fake.count("notifications/initialized") == 2
      assert len(fake.calls) == 1  # the rejected attempt never reached the tool
      assert fake.calls[0]["session"] != first
      assert events(ctx, "mcp_reinit")
      # concurrent calls after another expiry share a single re-initialisation
      fake.expire_session()
      results = await asyncio.gather(*(router.call("docs_list", {}) for _ in range(5)))
      assert all(r.ok for r in results) and fake.count("initialize") == 3
      # a missing session id (HTTP 400) is recovered the same way
      router._servers[0].session_id = None
      res = await router.call("docs_read", {"document_id": "a"})
      assert res.ok and res.text == "one" and fake.count("initialize") == 4
  run(go())


def test_dead_server_is_not_fatal(tmp_path):
  async def go():
    with fake_mcp.FakeMcp() as fake:
      ctx = make(tmp_path, [{"name": "ghost", "url": free_port_url(), "transport": "streamable-http"},
                            fake.spec("apps"), {"name": "nourl"}])
      router = mcp.McpRouter(ctx)
      await router.start()
      status = {s["name"]: s for s in router.status()}
      assert set(status) == {"ghost", "apps"}
      assert status["apps"]["ok"] and not status["ghost"]["ok"] and status["ghost"]["error"]
      assert len(router.tools) == 9 and all(t["server"] == "apps" for t in router.tools)
      rows = [f for f in ctx.state.failures if f["category"] == "missing_tool"]
      assert len(rows) == 1 and rows[0]["stage"] == "inventory" and "1 of 2" in rows[0]["note"]
      assert "Unavailable right now: ghost" in router.summary()
      assert (await router.call("docs_list", {})).ok
  run(go())


def test_all_servers_down_then_lazy_recovery(tmp_path, monkeypatch):
  async def go():
    with fake_mcp.FakeMcp() as fake:
      fake.fail_next(1, 503)  # a start under a tool call makes one short attempt
      ctx = make(tmp_path, [fake.spec("apps")])
      specs = mcp.specs(ctx)  # creates an unstarted router; the tools start it on first use
      assert [s.name for s in specs] == ["search_tools", "describe_tool", "call_tool"]
      router = ctx.mcp
      text = await tool_named(specs, "search_tools").handler(ctx, {"query": "mail"})
      assert router.started and router.tools == []
      assert "No app tools are available" in text and "apps (http_503)" in text
      assert router.summary().startswith("App tools (MCP): none available yet")
      res = await tool_named(specs, "call_tool").handler(ctx, {"name": "docs_list", "arguments": {}})
      assert not res.ok and "no app tools are available" in res.text
      # the server comes back: the next tool call reconnects (spaced out in production)
      monkeypatch.setattr(mcp, "RESTART_INTERVAL_SEC", 0.0)
      text = await tool_named(specs, "search_tools").handler(ctx, {"query": "send mail"})
      assert text.startswith("apps__mail_send(") and len(router.tools) == 9
      assert len(ctx.state.mcp_index) == 9 and events(ctx, "mcp_recovered")
  run(go())


def test_start_cut_short_keeps_progress_and_resumes(tmp_path):
  async def go():
    with fake_mcp.FakeMcp() as fast, fake_mcp.FakeMcp(tools=fake_mcp.big_catalog(30)) as slow:
      slow.delays = {"initialize": 1.0}
      ctx = make(tmp_path, [fast.spec("apps"), slow.spec("records")])
      ctx.tools.extend(mcp.specs(ctx))
      router = ctx.mcp
      with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(router.start(), 0.4)  # the probe's time box
      assert not router.started and len(router.tools) == 9  # the fast server is already usable
      assert router.search("send mail").startswith("apps__mail_send(")
      slow.delays = {}
      await asyncio.sleep(1.0)  # let the abandoned request drain
      text = await ctx.tools.get("search_tools").handler(ctx, {"query": "", "server": "records"})
      assert router.started and len(router.tools) == 39 and "records__" in text
      assert fast.count("initialize") == 1  # the connected server is not started again
      assert (ctx.state.dir / "mcp_catalog.json").exists() and len(ctx.state.mcp_index) == 39
  run(go())


def test_state_changing_call_is_not_retried_blindly(tmp_path):
  async def go():
    with fake_mcp.FakeMcp() as fake:
      ctx, router = await started(tmp_path, fake)
      posts = len(ctx.session.calls)
      fake.fail_next(1, 503)
      res = await router.call("mail_send", {"to": ["a@example.com"], "subject": "s", "body": "b"})
      assert not res.ok and "HTTP 503" in res.text and "may or may not have been applied" in res.text
      assert len(ctx.session.calls) == posts + 1  # one attempt only
      assert fake.calls == [] and "sent" not in fake.state
      assert ctx.state.failures[-1]["category"] == "tool_call_error"
  run(go())


def test_truncated_reply_is_reported(tmp_path):
  async def go():
    with fake_mcp.FakeMcp() as fake:
      ctx, router = await started(tmp_path, fake, stub=True)
      fake.state["docs"] = {"big": "y" * 5000}
      ctx.io.truncate_calls = True
      res = await router.call("docs_read", {"document_id": "big"})
      assert not res.ok and "larger than the 10 MB" in res.text and "Ask for less" in res.text
      # a request body over the cap is refused locally
      ctx.io.truncate_calls = False
      posts = len(ctx.session.calls)
      res = await router.call("docs_write", {"document_id": "big", "content": "z" * 10_000_001})
      assert not res.ok and "over the 10 MB" in res.text and len(ctx.session.calls) == posts
  run(go())


def test_call_timeout_respects_config_and_deadline(tmp_path):
  async def go():
    with fake_mcp.FakeMcp() as fake:
      ctx, router = await started(tmp_path, fake, stub=True, timeout_sec=3600.0, mcp_timeout_sec=77)
      await router.call("docs_list", {})
      assert ctx.io.timeouts[-1] == 77
      router.until = ctx.clock.left() - 30  # the step must wrap up 30 s from now
      await router.call("docs_list", {})
      assert 20 <= ctx.io.timeouts[-1] <= 28
      router.until = ctx.clock.left() + 5  # already past the step deadline
      n = len(fake.calls)
      res = await router.call("docs_list", {})
      assert not res.ok and "no time is left" in res.text and len(fake.calls) == n
    with fake_mcp.FakeMcp() as fake:
      ctx, router = await started(tmp_path / "short", fake, stub=True, timeout_sec=100.0)
      await router.call("docs_list", {})
      assert ctx.io.timeouts[-1] <= 100 - ctx.clock.hard_stop_sec
  run(go())


def test_requests_share_the_inflight_limit_and_writes_keep_order(tmp_path):
  async def go():
    with fake_mcp.FakeMcp() as fake:
      ctx, router = await started(tmp_path, fake, max_inflight=3)
      fake.delay = 0.05
      results = await asyncio.gather(*(router.call("docs_list", {}) for _ in range(12)))
      assert all(r.ok for r in results)
      assert ctx.session.max_inflight <= 3
      # one turn: write, read back, append, read back; each read sees the writes issued before it
      a, b, c, d = await asyncio.gather(
          router.call("docs_write", {"document_id": "d", "content": "one"}),
          router.call("docs_read", {"document_id": "d"}),
          router.call("docs_write", {"document_id": "d", "content": "+two", "mode": "append"}),
          router.call("docs_read", {"document_id": "d"}))
      assert a.ok and c.ok and b.text == "one" and d.text == "one+two"
      # the same through the tool handlers, with reads that overlap each other
      call = tool_named(router.specs(), "call_tool").handler
      fake.state["docs"]["d"] = "v0"
      fake.delay = 0.03
      out = await asyncio.gather(
          call(ctx, {"name": "docs_read", "arguments": {"document_id": "d"}}),
          call(ctx, {"name": "docs_read", "arguments": {"document_id": "d"}}),
          call(ctx, {"name": "docs_write", "arguments": {"document_id": "d", "content": "v1"}}),
          call(ctx, {"name": "docs_read", "arguments": {"document_id": "d"}}),
          call(ctx, {"name": "docs_write", "arguments": {"document_id": "d", "content": "v2"}}),
          call(ctx, {"name": "docs_write", "arguments": {"document_id": "d", "content": "+", "mode": "append"}}),
          call(ctx, {"name": "docs_read", "arguments": {"document_id": "d"}}))
      assert [r.text for r in (out[0], out[1], out[3], out[6])] == ["v0", "v0", "v1", "v2+"]
      # a failed or cancelled call releases the calls queued behind it
      fake.delay = 0.5
      slow = asyncio.ensure_future(router.call("docs_write", {"document_id": "d", "content": "slow"}))
      await asyncio.sleep(0.05)
      queued = asyncio.ensure_future(router.call("docs_read", {"document_id": "d"}))
      await asyncio.sleep(0.05)
      slow.cancel()
      fake.delay = 0.0
      res = await asyncio.wait_for(queued, 5)
      assert res.ok
  run(go())


def test_cancelled_propagates(tmp_path):
  async def go():
    with fake_mcp.FakeMcp() as fake:
      # cancelled before start
      ctx = make(tmp_path / "a", [fake.spec("apps")])
      ctx.session.cancelled.set()
      with pytest.raises(taskbridge.Cancelled):
        await mcp.McpRouter(ctx).start()
      # cancelled between start and a call: every tool handler lets it through
      ctx, router = await started(tmp_path / "b", fake)
      ctx.session.cancelled.set()
      specs = router.specs()
      with pytest.raises(taskbridge.Cancelled):
        await tool_named(specs, "call_tool").handler(ctx, {"name": "docs_list", "arguments": {}})
      with pytest.raises(taskbridge.Cancelled):
        await tool_named(specs, "apps__docs_list").handler(ctx, {})
      # a lazy start under a tool call propagates too
      ctx = make(tmp_path / "c", [fake.spec("apps")])
      ctx.session.cancelled.set()
      with pytest.raises(taskbridge.Cancelled):
        await tool_named(mcp.specs(ctx), "search_tools").handler(ctx, {"query": "mail"})
      # asyncio cancellation of a call in flight
      ctx, router = await started(tmp_path / "d", fake)
      fake.delay = 1.0
      task = asyncio.ensure_future(router.call("docs_list", {}))
      await asyncio.sleep(0.2)
      task.cancel()
      with pytest.raises(asyncio.CancelledError):
        await task
  run(go())


# ---------------------------------------------------------------------------
# tool surface
# ---------------------------------------------------------------------------

def test_no_servers_means_no_tools(tmp_path):
  ctx = make(tmp_path, [])
  assert mcp.specs(ctx) == []
  router = mcp.McpRouter(ctx)
  run(router.start())
  assert router.tools == [] and router.summary() == "" and router.specs() == []
  assert router.actions_summary() == "" and ctx.state.failures == []


def test_small_catalog_summary_and_direct_exposure(tmp_path):
  async def go():
    with fake_mcp.FakeMcp() as fake:
      ctx, router = await started(tmp_path, fake)
      text = router.summary()
      assert len(text) <= 1800 and text.startswith("App tools (MCP): 9 tools on apps.")
      assert "- apps__docs_read(document_id: string) — Read the full text of a document." in text
      assert "- apps__mail_send(to: array of string, subject: string, body: string; +1 optional)" in text
      assert text.count("\n- ") == 9
      assert len(router.summary(500)) <= 500 and router.summary(500).count("\n- ") == 9

      specs = mcp.specs(ctx)
      names = [s.name for s in specs]
      assert names[:3] == ["search_tools", "describe_tool", "call_tool"]
      assert names[3:] == [t["qualified"] for t in router.tools] and len(names) == 12
      assert [s.access for s in specs[:3]] == [tooling.MCP_READ, tooling.MCP_READ, tooling.MCP_CALL]
      assert all(s.access == tooling.MCP_CALL for s in specs[3:])
      registry = tooling.ToolRegistry()
      registry.extend(specs)
      assert len(registry.for_role("worker")) == 12 and registry.for_role("wrapup") == []

      # sanitised definitions: only keywords every provider takes
      blob = json.dumps([s.schema() for s in specs])
      for word in ("$schema", "additionalProperties", '"default"', '"minimum"', '"format"', '"title"'):
        assert word not in blob
      write = tool_named(specs, "apps__docs_write").schema()["function"]
      assert write["parameters"]["type"] == "object" and write["parameters"]["required"] == ["document_id", "content"]
      mode = write["parameters"]["properties"]["mode"]
      assert mode["enum"] == ["replace", "append"] and 'default "replace"' in mode["description"]
      values = tool_named(specs, "apps__sheets_set_range").schema()["function"]["parameters"]["properties"]["values"]
      assert values["items"] == {"type": "array", "items": {}}

      # a direct call takes the same path as call_tool: validation, coercion, logging
      res = await tool_named(specs, "apps__records_update").handler(ctx, {"record_id": "9", "status": "closed"})
      assert res.ok and fake.state["records"][9]["status"] == "closed"
      res = await tool_named(specs, "apps__docs_read").handler(ctx, {})
      assert not res.ok and "missing required 'document_id'" in res.text and len(fake.calls) == 1
      assert [c["tool"] for c in router.calls] == ["apps__records_update", "apps__docs_read"]

      # a provider that needs a type everywhere gets the router only (one schema has untyped cells)
      assert router.direct_specs(strict=True) == []

      class Model:
        family, name = "gemini", "gemini-x"

      ctx.model = Model()
      assert [s.name for s in router.specs()] == ["search_tools", "describe_tool", "call_tool"]
      assert "Run one with call_tool(name, arguments)" in router.summary()
    # more than 24 tools: router only
    with fake_mcp.FakeMcp(tools=fake_mcp.big_catalog(25)) as fake:
      _, router = await started(tmp_path / "b", fake)
      assert len(router.specs()) == 3 and len(router.summary()) <= 1800
  run(go())


def test_sanitise_schema():
  schema = {
      "$schema": "http://json-schema.org/draft-07/schema#", "title": "Args", "type": "object",
      "additionalProperties": False,
      "$defs": {"Point": {"type": "object", "title": "Point", "properties": {
          "x": {"type": "number", "minimum": 0}, "y": {"type": "number"}}, "required": ["x", "y", "z"]}},
      "properties": {
          "origin": {"$ref": "#/$defs/Point"},
          "name": {"anyOf": [{"type": "string", "maxLength": 80}, {"type": "null"}], "default": None, "title": "Name"},
          "target": {"oneOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}]},
          "unit": {"const": "mm"},
          "level": {"type": "integer", "enum": [1, 2, 3]},
          "kind": {"type": ["string", "null"], "format": "uuid", "pattern": "^x"},
          "points": {"type": "array", "items": {"$ref": "#/$defs/Point"}, "minItems": 1},
          "pair": {"type": "array", "prefixItems": [{"type": "number"}, {"type": "number"}]},
          "extra": {"allOf": [{"type": "object", "properties": {"a": {"type": "boolean"}}}, {"required": ["a"]}]},
      },
      "required": ["origin", "missing"],
  }
  out = mcp.sanitise_schema(schema)
  text = json.dumps(out)
  for word in ("$schema", "$ref", "$defs", "anyOf", "oneOf", "allOf", "const", "title", "default", "format",
               "pattern", "minimum", "maxLength", "minItems", "prefixItems", "additionalProperties"):
    assert f'"{word}"' not in text
  props = out["properties"]
  assert out["type"] == "object" and out["required"] == ["origin"]
  # dropped constraints are named in the description instead of vanishing
  assert props["origin"] == {"type": "object", "required": ["x", "y"], "properties": {
      "x": {"type": "number", "description": "(range 0..)"}, "y": {"type": "number"}}}
  assert props["name"] == {"type": "string"}
  assert props["target"]["type"] == "string" and "also accepts: array of string" in props["target"]["description"]
  assert props["unit"] == {"type": "string", "enum": ["mm"]}
  assert props["level"]["type"] == "integer" and "enum" not in props["level"] and "one of 1, 2, 3" in props["level"]["description"]
  assert props["kind"]["type"] == "string" and "format uuid" in props["kind"]["description"]
  assert props["points"]["items"]["properties"]["x"] == {"type": "number", "description": "(range 0..)"}
  assert props["pair"] == {"type": "array", "items": {"type": "number"}}
  assert props["extra"] == {"type": "object", "properties": {"a": {"type": "boolean"}}, "required": ["a"]}
  assert mcp.sanitise_schema(schema, strict=True) == out  # everything here has a type
  # odd inputs never raise in the default mode
  assert mcp.sanitise_schema(None) == {"type": "object", "properties": {}, "required": []}
  assert mcp.sanitise_schema({"properties": {"v": {}}})["properties"]["v"] == {"description": "(any JSON value)"}
  with pytest.raises(ValueError):
    mcp.sanitise_schema({"properties": {"v": {}}}, strict=True)
  loop = {"type": "object", "properties": {"child": {"$ref": "#"}}}
  assert mcp.sanitise_schema(loop)["type"] == "object"


def test_parse_messages_framings():
  one = {"jsonrpc": "2.0", "id": 1, "result": {"ok": True}}
  assert mcp.parse_messages(json.dumps(one)) == [one]
  assert mcp.parse_messages(json.dumps([one, one])) == [one, one]
  assert mcp.parse_messages(f"event: message\ndata: {json.dumps(one)}\n\n") == [one]
  assert mcp.parse_messages(f": ping\r\n\r\nevent: message\r\nid: 7\r\ndata:{json.dumps(one)}\r\n\r\n") == [one]
  split = json.dumps(one, indent=1).splitlines()
  assert mcp.parse_messages("data: " + "\ndata: ".join(split) + "\n\n") == [one]
  assert mcp.parse_messages("") == [] and mcp.parse_messages("<html>502</html>") == []
  assert mcp.parse_messages('data: {"cut": tru') == []


def test_long_and_clashing_names_stay_unique_and_callable(tmp_path):
  async def go():
    long_a = "records." + "very_long_segment_" * 4 + "alpha"
    long_b = "records." + "very_long_segment_" * 4 + "beta"
    tools = [fake_mcp.tool(n, f"Tool {i}.", {}, (), (lambda a, s, _i=i: f"ran {_i}"))
             for i, n in enumerate([long_a, long_b, "docs read", "docs.read", "docs_read"])]
    with fake_mcp.FakeMcp(tools=tools) as fake:
      _, router = await started(tmp_path, fake)
      names = [t["qualified"] for t in router.tools]
      assert len(set(names)) == 5 and all(len(n) <= 64 for n in names)
      import re
      assert all(re.fullmatch(r"[A-Za-z0-9_-]+", n) for n in names)
      for i, n in enumerate(names):
        res = await router.call(n, {})
        assert res.ok and res.text == f"ran {i}"
      assert fake.calls[0]["name"] == long_a and fake.calls[3]["name"] == "docs.read"
      assert len(router.direct_specs()) == 5
  run(go())


# ---------------------------------------------------------------------------
# regressions from the independent review
# ---------------------------------------------------------------------------

class ScriptedIO:
  """`ctx.io.http` stand-in: `fn(url, headers, message)` returns the reply dict (or raises)."""

  def __init__(self, fn):
    self.fn = fn
    self.log: list = []

  async def http(self, url, method="POST", headers=None, body=b"", timeout_sec=120):
    message = json.loads(body)
    self.log.append((url, message.get("method")))
    out = self.fn(url, headers or {}, message)
    if asyncio.iscoroutine(out):
      out = await out
    return out


SCRIPT_TOOLS = [
    {"name": "mail_send", "description": "Send", "inputSchema": {
        "type": "object", "properties": {"to": {"type": "string"}}, "required": ["to"]}},
    {"name": "docs_read", "description": "Read", "inputSchema": {"type": "object", "properties": {}}},
]


def scripted_reply(message, result, status=200):
  return {"status": status, "headers": {"mcp-session-id": "S"}, "truncated": False,
          "body": json.dumps({"jsonrpc": "2.0", "id": message.get("id"), "result": result}).encode()}


def scripted_base(message):
  method = message.get("method")
  if method == "initialize":
    return scripted_reply(message, {"protocolVersion": "2025-06-18", "capabilities": {}})
  if "id" not in message:
    return {"status": 202, "headers": {}, "body": b"", "truncated": False}
  if method == "tools/list":
    return scripted_reply(message, {"tools": SCRIPT_TOOLS})
  return scripted_reply(message, {"content": [{"type": "text", "text": "ok"}]})


async def scripted(tmp_path, fn):
  ctx = make(tmp_path, [{"name": "apps", "url": "http://127.0.0.1:8000/mcp/", "transport": "streamable-http"}])
  ctx.io = ScriptedIO(fn)
  router = mcp.McpRouter(ctx)
  ctx.mcp = router
  await router.start()
  return ctx, router


def test_unknown_type_names_never_block_a_call(tmp_path):
  async def go():
    props = {"count": {"type": "int"}, "ratio": {"type": "float"}, "anything": {"type": "any"},
             "label": {"type": "str"}, "flag": {"type": "bool"}, "upper": {"type": "STRING"},
             "mixed": {"type": ["string", "long"]}, "n": {"type": "integer"}}
    tools = [fake_mcp.tool("set_value", "Set a value.", props, ["count"])]
    with fake_mcp.FakeMcp(tools=tools, validate=False) as fake:
      _, router = await started(tmp_path, fake)
      args = {"count": 3, "ratio": 0.5, "anything": {"a": 1}, "label": "x", "flag": True, "upper": "y", "mixed": 7}
      res = await router.call("set_value", args)
      assert res.ok, res.text
      assert fake.calls[-1]["arguments"] == args  # sent as given, nothing coerced
      # standard type names are still checked
      res = await router.call("set_value", {"count": 1, "n": "many"})
      assert not res.ok and "was NOT called" in res.text and len(fake.calls) == 1
  run(go())


def test_rpc_error_wording_never_repeats_a_tool_call(tmp_path):
  async def go():
    def boom(args, state):
      state["runs"] = state.get("runs", 0) + 1
      raise fake_mcp.RpcError(-32603, "Internal error: SMTP session closed")

    def no_session(args, state):
      state["runs"] = state.get("runs", 0) + 1
      raise fake_mcp.RpcError(-32001, "Session not found")

    tools = [fake_mcp.tool("mail_send", "Send.", {"to": {"type": "string"}}, ["to"], handler=boom),
             fake_mcp.tool("book_slot", "Book.", {}, [], handler=no_session)]
    with fake_mcp.FakeMcp(tools=tools) as fake:
      _, router = await started(tmp_path, fake)
      for name, args in (("mail_send", {"to": "a"}), ("book_slot", {})):
        fake.state.clear()
        res = await router.call(name, args)
        assert not res.ok and "JSON-RPC error" in res.text
        assert fake.state["runs"] == 1 and fake.count("initialize") == 1
  run(go())


def test_down_server_is_retried_without_a_cap_and_without_blocking(tmp_path, monkeypatch):
  async def go():
    up = {"on": False, "hang": 0.0}

    async def fn(url, headers, message):
      if not up["on"]:
        if up["hang"]:
          await asyncio.sleep(up["hang"])
        raise taskbridge.TaskError("URLError: connection refused")
      return scripted_base(message)

    ctx, router = await scripted(tmp_path, fn)
    server = router._servers[0]
    assert not server.ok
    note = router.summary()
    assert "tries to connect again (at most every 20 s per server)" in note
    # spaced out: nothing is tried again within the interval
    before = server.attempts
    await router._h_search(ctx, {"query": "mail"})
    assert server.attempts == before
    monkeypatch.setattr(mcp, "RESTART_INTERVAL_SEC", 0.0)
    for _ in range(12):  # far more than the old cap of six attempts
      await router._h_search(ctx, {"query": "mail"})
    assert server.attempts >= 12 and not server.ok
    up["on"] = True
    text = await router._h_search(ctx, {"query": "send mail"})
    assert server.ok and text.startswith("apps__mail_send(")
    assert events(ctx, "mcp_recovered")
  run(go())


def test_reconnecting_one_server_does_not_hold_up_a_healthy_one(tmp_path, monkeypatch):
  async def go():
    with fake_mcp.FakeMcp() as fake:
      dead = "http://127.0.0.1:9/mcp/"
      ctx = make(tmp_path, [fake.spec("apps"), {"name": "slow", "url": dead, "transport": "streamable-http"}])
      real = ctx.io.http
      gate = asyncio.Event()

      async def http(url, method="POST", headers=None, body=b"", timeout_sec=120):
        if url == dead:
          await gate.wait()  # a server that hangs
          raise taskbridge.TaskError("URLError: timed out")
        return await real(url, method, headers, body, timeout_sec=timeout_sec)

      gate.set()
      ctx.io = type("IO", (), {"http": staticmethod(http)})()
      router = mcp.McpRouter(ctx)
      ctx.mcp = router
      await router.start()
      assert [s["ok"] for s in router.status()] == [True, False]
      gate.clear()
      monkeypatch.setattr(mcp, "RESTART_INTERVAL_SEC", 0.0)
      retry = asyncio.ensure_future(router._h_search(ctx, {"query": "docs"}))  # starts the reconnection
      await asyncio.sleep(0.05)
      assert router._servers[1].retrying and not retry.done()
      assert not router._start_lock.locked()
      # calls and searches for the healthy server go on meanwhile
      res = await asyncio.wait_for(router.call("docs_list", {}), 5)
      assert res.ok
      text = await asyncio.wait_for(router._h_search(ctx, {"query": "docs"}), 5)
      assert "apps__docs_list" in text
      gate.set()
      await asyncio.wait_for(retry, 5)
      assert not router._servers[1].retrying
  run(go())


def test_hanging_server_backs_off():
  s = mcp._Server("a", {"url": "http://127.0.0.1:1/mcp/"})
  s.attempts, s.last_cost = 3, 0.1
  assert mcp.McpRouter._retry_interval(s) == mcp.RESTART_INTERVAL_SEC  # refused at once: cheap to retry
  s.last_cost = 30.0
  assert mcp.RESTART_INTERVAL_SEC < mcp.McpRouter._retry_interval(s) <= mcp.RESTART_INTERVAL_MAX_SEC
  s.attempts = 50
  assert mcp.McpRouter._retry_interval(s) == mcp.RESTART_INTERVAL_MAX_SEC


@pytest.mark.parametrize("status,body", [(200, b""), (202, b""), (200, b"<html>busy</html>")])
def test_unusable_answer_to_a_write_carries_the_caution(tmp_path, status, body):
  async def go():
    posts = []

    def fn(url, headers, message):
      if message.get("method") == "tools/call":
        posts.append(message)
        return {"status": status, "headers": {}, "body": body, "truncated": False}
      return scripted_base(message)

    _, router = await scripted(tmp_path, fn)
    res = await router.call("mail_send", {"to": "a"})
    assert not res.ok and "may or may not have been applied" in res.text and len(posts) == 1
    assert router.calls[-1]["outcome"] == "unconfirmed"
    res = await router.call("docs_read", {})  # a read needs no such caution
    assert not res.ok and "may or may not" not in res.text and router.calls[-1]["outcome"] == "failed"
  run(go())


def test_a_cancelled_write_stays_in_the_record(tmp_path):
  async def go():
    with fake_mcp.FakeMcp() as fake:
      _, router = await started(tmp_path, fake)
      fake.delay = 0.4
      with pytest.raises(asyncio.TimeoutError):  # what the agent loop does at a step's end
        await asyncio.wait_for(
            router.call("mail_send", {"to": ["a@example.com"], "subject": "s", "body": "b"}), 0.1)
      for _ in range(100):
        if fake.state.get("sent"):
          break
        await asyncio.sleep(0.02)
      assert len(fake.state["sent"]) == 1  # the server did apply it
      assert [(c["name"], c["sent"], c["outcome"]) for c in router.calls] == [("mail_send", True, "unconfirmed")]
      text = router.actions_summary()
      assert "1 unconfirmed" in text and "- apps__mail_send x1: 0 ok, 1 unconfirmed (may have been applied)" in text
      # a call cancelled while still queued behind another one was never sent: no record
      fake.delay = 0.3
      first = asyncio.ensure_future(router.call("docs_write", {"document_id": "d", "content": "x"}))
      await asyncio.sleep(0.05)
      queued = asyncio.ensure_future(router.call("docs_write", {"document_id": "e", "content": "y"}))
      await asyncio.sleep(0.05)
      queued.cancel()
      await first
      assert [c["name"] for c in router.calls] == ["mail_send", "docs_write"]
  run(go())


def test_actions_summary_tells_unconfirmed_from_failed(tmp_path):
  async def go():
    mode = {"m": "timeout"}

    def fn(url, headers, message):
      if message.get("method") == "tools/call":
        if mode["m"] == "timeout":
          raise taskbridge.TaskError("TimeoutError: timed out")
        if mode["m"] == "refused":
          return {"status": 200, "headers": {}, "truncated": False, "body": json.dumps({
              "jsonrpc": "2.0", "id": message["id"],
              "result": {"content": [{"type": "text", "text": "no such recipient"}], "isError": True}}).encode()}
      return scripted_base(message)

    _, router = await scripted(tmp_path, fn)
    await router.call("mail_send", {"to": "a"})
    mode["m"] = "refused"
    await router.call("mail_send", {"to": "b"})
    mode["m"] = "ok"
    await router.call("mail_send", {"to": "c"})
    text = router.actions_summary()
    head = text.splitlines()[0]
    assert "3 calls (3 state-changing, 1 failed, 1 unconfirmed" in head and "may have been applied" in head
    assert "- apps__mail_send x3: 1 ok, 1 failed, 1 unconfirmed (may have been applied) (last: to=c)" in text
  run(go())


def test_kind_follows_the_leading_verb():
  kinds = {n: mcp._kind(n, None) for n in (
      "get_comment", "get_log", "get_schedule", "get_new_messages", "mail_get_draft", "list_open_issues",
      "listComments", "docs__read_format", "open_ticket", "check_in_item", "load_template",
      "search_and_replace", "find_and_delete_rows", "send_email", "updateTicketStatus", "records_export_record",
      "render_drawing", "secret_word")}
  assert {n for n, k in kinds.items() if k == "read"} == {
      "get_comment", "get_log", "get_schedule", "get_new_messages", "mail_get_draft", "list_open_issues",
      "listComments", "docs__read_format"}
  assert {n for n, k in kinds.items() if k == "write"} == {
      "search_and_replace", "find_and_delete_rows", "send_email", "updateTicketStatus", "records_export_record"}
  # verbs that do not tell, and names without a verb, are treated as possibly state-changing
  assert {n for n, k in kinds.items() if k == "other"} == {
      "open_ticket", "check_in_item", "load_template", "render_drawing", "secret_word"}
  # an explicit annotation always wins
  assert mcp._kind("open_ticket", {"readOnlyHint": True}) == "read"
  assert mcp._kind("get_comment", {"readOnlyHint": False}) == "write"


def test_sanitise_keeps_the_meaning_of_maps_and_constraints(tmp_path):
  schema = {"type": "object", "properties": {
      "fields": {"type": "object", "additionalProperties": {"type": "number"}, "description": "Values by name."},
      "when": {"type": "string", "format": "date", "pattern": "^\\d{4}"},
      "count": {"type": "integer", "minimum": 1, "maximum": 50},
      "order": {"type": "string", "enum": ["", "asc", "desc"]},
  }}
  out = mcp.sanitise_schema(schema)["properties"]
  assert "properties" not in out["fields"] and out["fields"]["type"] == "object"
  assert "free-form object: any keys" in out["fields"]["description"]
  assert "format date" in out["when"]["description"] and "pattern" in out["when"]["description"]
  assert "range 1..50" in out["count"]["description"]
  assert "enum" not in out["order"] and "asc" in out["order"]["description"]  # an empty enum value is refused by some providers
  with pytest.raises(ValueError):  # a provider that emits only declared properties cannot fill a map
    mcp.sanitise_schema(schema, strict=True)
  assert mcp.sanitise_schema({"type": "object", "properties": {}}, strict=True)["properties"] == {}  # top level is fine

  async def go():
    tools = [fake_mcp.tool("records_update", "Update a record.", schema["properties"], [])]
    with fake_mcp.FakeMcp(tools=tools, validate=False) as fake:
      _, router = await started(tmp_path, fake)
      assert [s.name for s in router.direct_specs(strict=False)] == ["apps__records_update"]
      assert router.direct_specs(strict=True) == []  # falls back to call_tool
      res = await router.call("records_update", {"fields": {"load": 2.5}})
      assert res.ok and fake.calls[-1]["arguments"] == {"fields": {"load": 2.5}}
  run(go())


def test_search_verb_affinity_on_the_big_catalog(tmp_path):
  async def go():
    with fake_mcp.FakeMcp(tools=fake_mcp.big_catalog(500)) as fake:
      _, router = await started(tmp_path, fake)

      def top(query, n=8):
        lines = router.search(query).splitlines()
        return [line.split("(")[0].replace("apps__", "") for line in lines if "(" in line and line[:1] != "["][:n]

      assert "mail_search_messages" in top("find emails from supplier")
      assert "mail_list_messages" in top("inbox")
      assert top("schedule a meeting")[0] == "calendar_create_event"
      assert top("edit the word document")[0] == "docs_update_document"
      # what already worked still does
      for query, first in (("send email", "mail_send_message"), ("read spreadsheet range", "sheets_get_range"),
                           ("create calendar event", "calendar_create_event"), ("delete file", "files_delete_file"),
                           ("reply to message", "mail_reply_message"), ("list documents", "docs_list_documents"),
                           ("export drawing to pdf", "cad_export_drawing"), ("update record", "records_update_record")):
        assert top(query)[0] == first, query
  run(go())


def test_redirects_reach_the_router_and_stay_inside_the_declared_urls(tmp_path):
  async def go():
    # the test double, like the evaluator, never follows a redirect itself
    with fake_mcp.FakeMcp(redirect_from="/mcp/", path="/mcp/v1/", redirect_status=302) as fake:
      ctx = make(tmp_path / "a", [fake.spec("apps")])
      reply = await ctx.session.http(fake.url, "POST", {"Content-Type": "application/json"}, b"{}")
      assert reply["status"] == 302 and reply["headers"]["Location"] == "/mcp/v1/"
      router = mcp.McpRouter(ctx)
      await router.start()
      assert router.status()[0]["ok"] and len(router.tools) == 9  # the router followed it
    for location in ("http://evil.example/mcp/", "//evil.example/mcp/", "/mcp", "/other/",
                     "http://127.0.0.1:8000/mcp/../admin/"):
      def fn(url, headers, message, location=location):
        if url == "http://127.0.0.1:8000/mcp/":
          return {"status": 307, "headers": {"Location": location}, "body": b"", "truncated": False}
        return scripted_base(message)

      ctx, router = await scripted(tmp_path / str(abs(hash(location))), fn)
      assert {url for url, _ in ctx.io.log} == {"http://127.0.0.1:8000/mcp/"}, location
      assert not router.status()[0]["ok"]
  run(go())


def test_requests_need_the_io_layer(tmp_path):
  async def go():
    with fake_mcp.FakeMcp() as fake:
      ctx = make(tmp_path, [fake.spec("apps")])
      ctx.io = None  # never falls back to the bare session: that would skip the in-flight limit
      router = mcp.McpRouter(ctx)
      await router.start()
      assert not router.status()[0]["ok"] and ctx.session.calls == []
  run(go())
