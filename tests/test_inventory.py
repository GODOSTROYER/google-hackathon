# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""Tests for harness/tools/inventory.py: the probe's inventory, as code.

Fake workspaces are built under the temp task dir of `fakes.make_ctx`, so every
absolute path is a real local path and nothing can depend on `/app`.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import sys
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fakes  # noqa: E402  pylint: disable=wrong-import-position
import taskbridge  # noqa: E402  pylint: disable=wrong-import-position

from harness.tools import inventory as inv_mod  # noqa: E402  pylint: disable=wrong-import-position

PDF = b"%PDF-1.4\n" + b"0" * 1500
ZIPHEAD = b"PK\x03\x04"


# ------------------------------------------------------------------ stand-in io


class StandInIO:
  """A minimal TaskIO for when harness/bridge.py is missing (same documented surface)."""

  class Result:
    def __init__(self, exit_code, output, truncated=False, timed_out=False):
      self.exit_code, self.output, self.truncated, self.timed_out = exit_code, output, truncated, timed_out

  def __init__(self, session, cfg, state):
    self.session, self.cfg, self.state = session, cfg, state

  async def sh(self, command, timeout=None):
    try:
      r = await self.session.exec(command, timeout_sec=int(timeout or 120))
    except taskbridge.Cancelled:
      raise
    except taskbridge.TaskError as exc:
      return self.Result(-1, f"error: {exc}")
    return self.Result(r["exit_code"], r["output"], r["truncated"], r["timed_out"])

  async def find(self, root, max_depth=6, limit=5000, prune=()):
    skip = ""
    if prune:
      skip = " \\( " + " -o ".join(f"-name '{n}'" for n in prune) + " \\) -prune"
    res = await self.sh(f"find '{root}' -maxdepth {max_depth} -printf '%y\\t%s\\t%T@\\t%p\\n'{skip}")
    if res.exit_code != 0:
      raise RuntimeError("could not list")
    out = []
    for line in res.output.splitlines():
      kind, size, mtime, path = line.split("\t", 3)
      out.append({"path": path, "size": int(size), "mtime": int(float(mtime)),
                  "type": kind if kind in "fdl" else "o"})
    return out[:limit]

  async def stat(self, path):
    if not os.path.exists(path):
      return None
    return {"size": os.path.getsize(path), "mtime": 0, "is_file": os.path.isfile(path),
            "is_dir": os.path.isdir(path), "is_link": os.path.islink(path)}

  async def read_text(self, path, max_chars=None):
    data = (await self.session.read_file(path)).decode("utf-8", "replace")
    return data if max_chars is None else data[:max_chars]

  async def write_bytes(self, path, data, verify=True):
    await self.session.write_file(path, data)
    return {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}

  async def ensure_task_workdir(self):
    await self.sh(f"mkdir -p '{self.cfg.task_workdir}'")
    self.state.task_workdir = self.cfg.task_workdir
    return self.state.task_workdir


def make_ctx(tmp_path, instruction="Test task.", **kw):
  ctx = fakes.make_ctx(tmp_path, instruction=instruction, **kw)
  if ctx.io is None:
    ctx.io = StandInIO(ctx.session, ctx.cfg, ctx.state)
  return ctx


# ------------------------------------------------------------------ workspaces


def w(path, data=b"x"):
  path = Path(path)
  path.parent.mkdir(parents=True, exist_ok=True)
  path.write_bytes(data if isinstance(data, bytes) else data.encode())
  return path


PACKAGE_BRIEF = (
    "Size the feeder and issue the package. Write `output/constraint_register.xlsx` and "
    "output/design_memo.md using the files in templates/. The vendor data is in vendor_quote.pdf "
    "and the drawing list is project/00_admin/drawing_register.xlsx. Limit is 3 kN/m and/or 2 V/A.")


def build_package(root: Path) -> Path:
  """Wrapped package: task.md, project/NN_ folders, templates/, library/ + SHA256SUMS, output/.keep."""
  w(root / "task.md", PACKAGE_BRIEF)
  w(root / "project/00_admin/Transmittal_T-004_2025-03-02.pdf", PDF)
  w(root / "project/00_admin/drawing_register.xlsx", ZIPHEAD + b"1" * 500)
  w(root / "project/10_drawings/S-101_RevC.pdf", PDF + b"c")
  w(root / "project/10_drawings/S-102_REVB.pdf", PDF + b"b")
  w(root / "project/10_drawings/E-201_RevA.dxf", "0\nSECTION\n")
  w(root / "project/10_drawings/E-201_RevD_SUPERSEDED.dxf", "0\nSECTION\n2")
  w(root / "project/90_archive/S-101_RevA_SUPERSEDED.pdf", PDF + b"a")
  w(root / "project/90_archive/S-102_RevA.pdf", PDF)
  w(root / "project/correspondence/2025-02-11_RFI-007_response.eml",
    "From: Ana <ana@x.test>\r\nTo: Bo <bo@x.test>\r\nDate: Tue, 11 Feb 2025 10:00:00 +0000\r\n"
    "Subject: RFI-007 feeder length\r\n\r\nbody")
  w(root / "project/specs/Spec 26 05 19 Draft.docx", ZIPHEAD + b"3" * 700)
  w(root / "project/specs/broken.xlsx", b"<html>not a workbook</html>")
  w(root / "project/specs/empty_schedule.csv", b"")
  w(root / "templates/constraint_register_template.xlsx", ZIPHEAD + b"4" * 600)
  w(root / "templates/design_memo.md", "# Memo\n")
  w(root / "templates/README.txt", "how to use the templates")
  w(root / "templates/record.schema.json", "{}")
  a = w(root / "library/ASCE7_2016.pdf", PDF + b"lib1")
  w(root / "library/NEC_2023_excerpt.pdf", PDF + b"lib2")
  w(root / "library/SHA256SUMS",
    f"{hashlib.sha256(a.read_bytes()).hexdigest()}  ASCE7_2016.pdf\n{'0' * 64}  NEC_2023_excerpt.pdf\n")
  w(root / "output/.keep", b"")
  return root


def build_shared_drive(root: Path) -> Path:
  """Shared-drive style: Title Case and spaced folders, no task.md, templates or output."""
  w(root / "files/Correspondence/Client/20250105_Owner_Request.eml",
    "From: Owner <o@x.test>\nDate: Sun, 5 Jan 2025 09:00:00 +0000\nSubject: Pump station review\n\nhi")
  w(root / "files/Correspondence/Client/20250212_Reply.eml",
    "From: Eng <e@x.test>\nDate: Wed, 12 Feb 2025 09:00:00 +0000\nSubject: RE: Pump station review\n\nhi")
  w(root / "files/Cost Estimates/Estimate Rev2.xlsx", ZIPHEAD + b"5" * 800)
  w(root / "files/Cost Estimates/Estimate Rev4.xlsx", ZIPHEAD + b"6" * 900)
  w(root / "files/Cost Estimates/Pump Schedule draft.xlsx", ZIPHEAD + b"7" * 400)
  w(root / "files/Design-Drafting/Model.FCStd", ZIPHEAD + b"8" * 300)
  w(root / "files/Design-Drafting/Section 26 05 19.00 10.SEC", "<SEC>text</SEC>")
  w(root / "files/Meeting Notes/2025-01-20 Kickoff Minutes.docx", ZIPHEAD + b"9" * 500)
  w(root / "files/Standards/Pump_Guide_2019_C2.pdf", PDF + b"s1")
  w(root / "files/Standards/Pump_Guide_2019_C4.pdf", PDF + b"s2")
  w(root / "files/Standards/Superseded/Pump_Guide_2012.pdf", PDF + b"s0")
  w(root / "files/Reports-Studies/Hydraulic Study 60pct.pdf", PDF + b"h1")
  w(root / "files/Reports-Studies/Hydraulic Study.pdf", PDF + b"h2")
  return root


def build(ctx, fn):
  fn(Path(ctx.workdir))
  return Path(ctx.workdir)


def run(coro):
  return asyncio.run(coro)


async def inventory_of(ctx):
  await ctx.io.ensure_task_workdir()
  return await inv_mod.build_inventory(ctx)


def rows_by_name(ctx, inv):
  with open(inv["files_path"], encoding="utf-8") as f:
    return {os.path.basename(r["path"]): r for r in json.load(f)}


# ------------------------------------------------------------------ the package layout


def test_package_roles_families_and_flags(tmp_path):
  ctx = make_ctx(tmp_path, instruction=PACKAGE_BRIEF)
  root = build(ctx, build_package)
  inv = run(inventory_of(ctx))
  rows = rows_by_name(ctx, inv)

  assert inv["n_files"] == 21 and not inv["truncated"] and not inv["errors"]
  assert ctx.state.meta["inventory"] is inv and ctx.state.capabilities is inv["capabilities"]
  # roles from names and places
  assert "brief" in rows["task.md"]["roles"]
  assert "readme" in rows["README.txt"]["roles"] and "template" not in rows["README.txt"]["roles"]
  for name in ("constraint_register_template.xlsx", "design_memo.md", "record.schema.json"):
    assert "template" in rows[name]["roles"], name
  assert "placeholder" in rows[".keep"]["roles"]
  assert "library" in rows["ASCE7_2016.pdf"]["roles"]
  assert "checksum" in rows["SHA256SUMS"]["roles"]
  assert "superseded" in rows["S-101_RevA_SUPERSEDED.pdf"]["roles"]
  assert "superseded" in rows["S-102_RevA.pdf"]["roles"]  # by its folder only
  assert "draft" in rows["Spec 26 05 19 Draft.docx"]["roles"]
  assert "correspondence" in rows["2025-02-11_RFI-007_response.eml"]["roles"]
  assert "index" in rows["drawing_register.xlsx"]["roles"]
  assert "empty" in rows["empty_schedule.csv"]["roles"]
  assert "bad_magic" in rows["broken.xlsx"]["roles"]
  # format families
  fam = {n: r["family"] for n, r in rows.items()}
  assert fam["S-101_RevC.pdf"] == "pdf" and fam["drawing_register.xlsx"] == "sheet"
  assert fam["E-201_RevA.dxf"] == "drawing" and fam["task.md"] == "text"
  assert fam["2025-02-11_RFI-007_response.eml"] == "email" and fam["record.schema.json"] == "data"
  assert fam["SHA256SUMS"] == "text"

  # templates and output folders, with exact paths
  tpl = {t["path"]: t for t in inv["templates"]}
  assert set(tpl) == {str(root / "templates" / n) for n in (
      "constraint_register_template.xlsx", "design_memo.md", "record.schema.json")}
  assert tpl[str(root / "templates/constraint_register_template.xlsx")]["matches"] == "output/constraint_register.xlsx"
  out = inv["output_dirs"]
  assert [o["path"] for o in out] == [str(root / "output")]
  assert out[0]["writable"] is True and out[0]["n_real"] == 0

  # revision families
  fams = {f["key"]: f for f in inv["revision_families"]}
  assert set(fams) == {"s_101", "s_102", "e_201"}
  assert fams["s_101"]["latest"] == [str(root / "project/10_drawings/S-101_RevC.pdf")]
  assert fams["s_102"]["latest"] == [str(root / "project/10_drawings/S-102_REVB.pdf")]
  assert not fams["s_101"]["conflict"]
  assert "superseded" in fams["e_201"]["conflict"] and fams["e_201"]["latest"] == []
  assert fams["e_201"]["fallback"] == [str(root / "project/10_drawings/E-201_RevA.dxf")]
  assert "rev_latest" in rows["S-101_RevC.pdf"]["roles"] and "rev_earlier" in rows["S-101_RevA_SUPERSEDED.pdf"]["roles"]
  assert "rev_conflict" in rows["E-201_RevD_SUPERSEDED.dxf"]["roles"]

  # checksums: one listed hash is wrong
  (sums,) = inv["checksums"]
  assert sums["ok"] == 1 and sums["mismatch"] == ["NEC_2023_excerpt.pdf"] and not sums["missing"]

  # mentions: found, missing, never invented
  missing = {m["text"] for m in inv["missing_mentions"]}
  assert missing == {"output/constraint_register.xlsx", "output/design_memo.md", "vendor_quote.pdf"}
  found = {m["text"] for m in inv["mentions"] if m["exists"]}
  assert "project/00_admin/drawing_register.xlsx" in found
  assert inv["brief_notes"] == [{"path": str(root / "task.md"), "same_as_instruction": True,
                                 "chars": len(PACKAGE_BRIEF)}]

  text = " | ".join(inv["conflicts"])
  for needle in ("REVISION CONFLICT \"e_201\"", "CHECKSUM library/SHA256SUMS: hash mismatch: NEC_2023_excerpt.pdf",
                 "UNREADABLE? project/specs/broken.xlsx", "vendor_quote.pdf", "ZERO-BYTE: project/specs/empty_schedule.csv"):
    assert needle in text, needle
  # correspondence carries the mail head (who, when, what about), nothing of the body
  (mail,) = [c for c in inv["correspondence"] if c["path"].endswith(".eml")]
  assert mail["mail"]["subject"] == "RFI-007 feeder length" and "body" not in json.dumps(mail)


def test_package_report_sections_and_size(tmp_path):
  ctx = make_ctx(tmp_path, instruction=PACKAGE_BRIEF)
  root = build(ctx, build_package)
  inv = run(inventory_of(ctx))
  md = inv_mod.render_inventory(inv)
  assert len(md) <= 9000
  for head in ("## Task container", "## Roots and types", "## Tree", "## Templates and starting deliverables",
               "## Revision and status signals", "## Correspondence and logs", "## Possible conflicts and traps",
               "## MCP servers and tool families", "## Open questions"):
    assert head in md, head
  assert f"relative to the workdir {root}" in md
  assert f"- {root}/templates/constraint_register_template.xlsx" in md  # exact absolute template path
  assert f"output folder {root}/output/ (folder name; writable): nothing yet (only .keep)" in md
  assert "do NOT settle precedence" in md
  assert "project/90_archive/ (folder \"90_archive\"): 2 files, 1 also tagged in the name" in md
  assert "RevC LATEST-BY-NAME project/10_drawings/S-101_RevC.pdf" in md
  assert "project/specs/Spec 26 05 19 Draft.docx (\"Draft\")" in md
  assert "read first, brief: task.md (same text as the instruction)" in md
  assert "subject: RFI-007 feeder length" in md
  assert "- S-101_RevC.pdf 1.5K rev C latest-by-name" in md
  assert "kN/m" not in md and "and/or" not in md  # prose with slashes is not a path
  # the harness's own folder never shows up
  assert ctx.state.task_workdir and ctx.state.task_workdir not in md.replace("writable", "")
  # deterministic
  assert inv_mod.render_inventory(inv) == md


def test_brief_file_that_differs_adds_its_mentions(tmp_path):
  ctx = make_ctx(tmp_path, instruction="Do the work described in task.md.")
  root = build(ctx, build_package)
  inv = run(inventory_of(ctx))
  assert inv["brief_notes"][0]["same_as_instruction"] is False
  missing = {m["text"]: m for m in inv["missing_mentions"]}
  assert missing["vendor_quote.pdf"]["source"] == "task.md"
  md = inv_mod.render_inventory(inv)
  assert "task.md (DIFFERS from the instruction)" in md
  assert "BRIEF FILE task.md differs from the instruction text" in md
  assert str(root / "output") in [o["path"] for o in inv["output_dirs"]]


# ------------------------------------------------------------------ caps


def build_huge(root: Path) -> Path:
  build_package(root)
  for d in range(30):
    for i in range(100):
      w(root / f"project/40_scan/batch_{d:02d}/scan_{i:03d}.csv", b"1,2,3\n" * (1 + i % 3))
  return root


def test_huge_tree_respects_caps_and_keeps_templates(tmp_path):
  ctx = make_ctx(tmp_path, instruction=PACKAGE_BRIEF)
  root = build(ctx, build_huge)
  inv = run(inventory_of(ctx))
  assert inv["n_files"] == 3021 and not inv["truncated"]
  assert len(inv["files"]) == inv_mod.STATE_FILE_ROWS and inv["files_more"] == 3021 - inv_mod.STATE_FILE_ROWS
  with open(inv["files_path"], encoding="utf-8") as f:
    assert len(json.load(f)) == 3021  # the full list stays on disk
  kept = {r["path"] for r in inv["files"]}
  assert str(root / "templates/constraint_register_template.xlsx") in kept  # role-bearing rows survive the cap
  json.dumps(inv)  # the state copy must be serialisable
  assert len(json.dumps(inv)) < 600_000
  templates = [t["path"] for t in inv["templates"]]
  for limit in (24000, 9000, 5000, 3500):
    md = inv_mod.render_inventory(inv, limit)
    assert len(md) <= limit, limit
    for path in templates:
      assert path in md, (limit, path)
    assert f"output folder {root}/output/" in md
    assert "REVISION CONFLICT \"e_201\"" in md
  md = inv_mod.render_inventory(inv, 9000)
  assert "project/40_scan/" in md and "subtree: 3000 files in 30 folders" in md
  assert "scan_099.csv" not in md  # collapsed, not listed
  for limit in (1200, 400, 50):
    assert len(inv_mod.render_inventory(inv, limit)) <= max(400, limit)


def test_listing_cut_is_recorded(tmp_path, monkeypatch):
  monkeypatch.setattr(inv_mod, "FIND_LIMIT", 300)
  ctx = make_ctx(tmp_path, instruction=PACKAGE_BRIEF)
  build(ctx, build_huge)
  inv = run(inventory_of(ctx))
  assert inv["truncated"] and inv["roots"][0]["truncated"]
  md = inv_mod.render_inventory(inv)
  assert "[LISTING CUT]" in md and "LISTING CUT:" in md and len(md) <= 9000
  assert any("listing was cut" in q for q in inv["open_questions"])
  # shallow files (templates, task.md) survive a cut that keeps the shallowest entries
  if hasattr(ctx.io, "peak_inflight"):
    assert any(t["path"].endswith("constraint_register_template.xlsx") for t in inv["templates"])


# ------------------------------------------------------------------ the shared-drive layout


def test_shared_drive_layout_without_templates(tmp_path):
  ctx = make_ctx(tmp_path)
  root = build(ctx, build_shared_drive)
  memo = f"{root}/files/Correspondence/Client/2025-03-01_Review_Memo.docx"
  ctx.session.instruction = f"Review the estimate and save your memo to {memo}."
  inv = run(inventory_of(ctx))
  rows = rows_by_name(ctx, inv)
  assert inv["n_files"] == 13 and inv["templates"] == []
  # mixed-case and multi-dot names
  assert rows["Model.FCStd"]["family"] == "model"
  assert rows["Section 26 05 19.00 10.SEC"]["family"] == "text"
  assert "superseded" in rows["Pump_Guide_2012.pdf"]["roles"] and "library" in rows["Pump_Guide_2012.pdf"]["roles"]
  assert "correspondence" in rows["2025-01-20 Kickoff Minutes.docx"]["roles"]
  assert "draft" in rows["Pump Schedule draft.xlsx"]["roles"]
  fams = {f["key"]: f for f in inv["revision_families"]}
  assert fams["estimate"]["basis"] == "rev"
  assert fams["estimate"]["latest"] == [str(root / "files/Cost Estimates/Estimate Rev4.xlsx")]
  assert fams["pump_guide"]["basis"] == "change"
  assert fams["pump_guide"]["latest"] == [str(root / "files/Standards/Pump_Guide_2019_C4.pdf")]
  assert fams["hydraulic_study"]["basis"] == "stage"
  assert fams["hydraulic_study"]["latest"] == [str(root / "files/Reports-Studies/Hydraulic Study.pdf")]
  # the folder that will hold the named deliverable counts as an output folder
  (out,) = inv["output_dirs"]
  assert out["path"] == str(root / "files/Correspondence/Client") and out["writable"] is True
  assert [m["text"] for m in inv["missing_mentions"]] == [memo]
  md = inv_mod.render_inventory(inv)
  assert "templates: none found by name or folder" in md
  assert f"output folder {root}/files/Correspondence/Client/" in md and "ALREADY HOLDS: 20250105_Owner_Request.eml" in md
  assert "files/Cost Estimates/ 3 files" in md
  assert "files/Standards/Superseded/ (folder \"Superseded\"): 1 file" in md
  assert "subject: Pump station review" in md
  # correspondence is sorted by the date in the name
  order = [os.path.basename(c["path"]) for c in inv["correspondence"]]
  assert order.index("20250105_Owner_Request.eml") < order.index("2025-01-20 Kickoff Minutes.docx") < order.index("20250212_Reply.eml")


def test_workspace_named_only_by_absolute_path(tmp_path):
  elsewhere = tmp_path / "elsewhere" / "proj"
  w(elsewhere / "brief.md", "the brief")
  w(elsewhere / "data/loads RevB.xlsx", ZIPHEAD + b"1" * 100)
  w(elsewhere / "templates/calc_TEMPLATE.xlsx", ZIPHEAD + b"2" * 100)
  ctx = make_ctx(tmp_path, instruction=(
      f"The project is in {elsewhere}/data and the brief is {elsewhere}/brief.md. "
      f"Write the result to {elsewhere}/out/result.json (not /nonexistent_root_zz/x.json)."))
  inv = run(inventory_of(ctx))
  roots = {r["path"]: r for r in inv["roots"]}
  assert inv["roots"][0]["path"] == ctx.workdir and inv["roots"][0]["why"] == "workdir"
  assert str(elsewhere) in roots and str(elsewhere / "data") not in roots  # the nested root is folded in
  assert roots[str(elsewhere)]["files"] == 3
  assert [t["path"] for t in inv["templates"]] == [str(elsewhere / "templates/calc_TEMPLATE.xlsx")]
  missing = {m["text"]: m for m in inv["missing_mentions"]}
  assert missing[f"{elsewhere}/out/result.json"]["nearest"] == str(elsewhere)
  md = inv_mod.render_inventory(inv)
  assert f"{elsewhere}/ (" in md and f"{elsewhere}/data/ 1 file" in md  # outside the workdir: absolute
  assert f"- {elsewhere}/templates/calc_TEMPLATE.xlsx" in md
  # system folders are never roots
  assert not any(r["path"] in ("/", "/tmp", "/usr", "/etc") for r in inv["roots"])


# ------------------------------------------------------------------ capabilities


def test_capabilities_with_python(tmp_path):
  ctx = make_ctx(tmp_path)
  build(ctx, build_package)
  inv = run(inventory_of(ctx))
  caps = inv["capabilities"]
  assert caps["ok"] and caps["uname"].startswith("Linux") and caps["uid"] == os.getuid()
  assert caps["cpus"] >= 1 and caps["mem_total_mb"] > 0
  assert caps["writable"][ctx.workdir] is True and caps["disk"][ctx.workdir]["free_mb"] >= 0
  for tool in ("sed", "tar"):
    assert tool in caps["tools"], tool
  if shutil.which("python3"):
    assert caps["python"]["version"].count(".") >= 1 and caps["python"]["exe"]
    seen = set(caps["python_modules"]) | set(caps["python_missing"])
    assert seen == set(inv_mod.PY_MODULES)
    assert "python 3" in inv_mod.render_inventory(inv)


class PathIO:
  """Runs every `sh` command with PATH cut down to a folder of chosen tools."""

  def __init__(self, inner, bindir):
    self._inner, self._bindir = inner, bindir

  def __getattr__(self, name):
    return getattr(self._inner, name)

  async def sh(self, command, timeout=None):
    return await self._inner.sh(f"PATH={self._bindir}; export PATH\n{command}", timeout=timeout)


def test_capabilities_without_python(tmp_path):
  bindir = tmp_path / "bin"
  bindir.mkdir()
  for tool in ("uname", "id", "cat", "head", "tail", "grep", "sed", "df", "wc", "tr", "dirname", "ls",
               "readlink", "nproc", "getconf", "sha256sum", "od", "unzip", "tar"):
    real = shutil.which(tool)
    if real:
      os.symlink(real, bindir / tool)
  ctx = make_ctx(tmp_path, instruction=PACKAGE_BRIEF)
  build(ctx, build_package)
  run(ctx.io.ensure_task_workdir())
  ctx.io = PathIO(ctx.io, bindir)
  inv = run(inv_mod.build_inventory(ctx))
  caps = inv["capabilities"]
  assert caps["ok"] and caps["python"] is False
  assert "python3" not in caps["tools"] and "python3" in caps["missing_tools"]
  assert caps["python_modules"] == {} and "node" in caps["missing_tools"]
  assert caps["tools"]["sed"] == str(bindir / "sed")
  md = inv_mod.render_inventory(inv)
  assert "python: NONE in the task container" in md
  # the rest of the inventory does not need python
  assert inv["n_files"] == 21 and inv["checksums"][0]["mismatch"] == ["NEC_2023_excerpt.pdf"]


def test_parse_capabilities_from_text():
  sys_out = "\n".join([
      "noise", "@@\tuname\tLinux box 6.1.0 #1 SMP x86_64 GNU/Linux", "@@\tid\tuid=1000(user) gid=1000(user) groups=1000(user)",
      "@@\thome\t/home/user", "@@\tcoreutils\tBusyBox v1.36.1 (2023) multi-call binary.",
      "@@\ttool\tawk\t/usr/bin/awk", "@@\ttool\tsoffice\t/usr/bin/soffice", "@@\tver\tnode\tv20.11.1",
      "@@\tnproc\t2", "@@\tmem_total_kb\t4046236", "@@\tmem_limit\t2147483648", "@@\tcpu_limit\t150000 100000",
      "@@\tdf\t/app\toverlay 61255492 1000 20511744 75% /", "@@\tw\t/app\t1", "@@\tw\t/tmp\t0",
      "@@\tpath\td\t/app/project", "@@\tpath\t-\t/app/out/x.csv\t/app", "@@\tend\t1"])
  py_out = "@@\tpyexe\t/usr/bin/python3\t3.11.2\n@@\tpymod\tnumpy\t1\t1.26.4\n@@\tpymod\tezdxf\t0\tModuleNotFoundError\n@@\tpyend\t1"
  caps, paths = inv_mod.parse_capabilities(sys_out, py_out)
  assert caps["ok"] and caps["uid"] == 1000 and caps["cpus"] == 2 and caps["cpu_limit"] == 1.5
  assert caps["mem_total_mb"] == 3951 and caps["mem_limit_mb"] == 2048
  assert caps["disk"]["/app"]["free_mb"] == 20031 and caps["writable"] == {"/app": True, "/tmp": False}
  assert caps["versions"]["node"] == "20.11.1"
  assert "libreoffice" not in caps["missing_tools"] and "python3" in caps["missing_tools"]
  assert caps["python"] == {"exe": "/usr/bin/python3", "version": "3.11.2"}
  assert caps["python_modules"] == {"numpy": "1.26.4"} and caps["python_missing"] == {"ezdxf": "ModuleNotFoundError"}
  assert paths == {"/app/project": ("d", ""), "/app/out/x.csv": ("-", "/app")}
  # nothing came back at all
  caps, paths = inv_mod.parse_capabilities("", "")
  assert caps["ok"] is False and caps["python"] is None and paths == {}
  # no python: said so, not guessed
  caps, _ = inv_mod.parse_capabilities("@@\tend\t1", "@@\tnopython\t1\n@@\tpyend\t1")
  assert caps["python"] is False


# ------------------------------------------------------------------ infrastructure filter


def build_world_app(root: Path) -> Path:
  build_shared_drive(root)
  tools = root / "tools"
  w(tools / "mcp.json", "{}")
  w(tools / "start.sh", "#!/bin/sh\n")
  w(tools / "uv.lock", "lock")
  w(tools / "pyproject.toml", "[project]")
  w(tools / "required_secrets.txt", "\n")
  w(tools / "mcp_servers/mail/server.py", "print(1)")
  w(tools / "mcp_servers/word_v2/schemas/seed/sample.docx", ZIPHEAD + b"s" * 50)
  w(tools / "runner/score_run.py", "print(2)")
  w(tools / "helpers/util.py", "print(3)")
  w(tools / ".apps_data/mail/Message.csv", "a,b\n")
  w(tools / "files/scenario-one-ab12cd34/.rls_task_layer", b"")
  w(tools / "files/scenario-one-ab12cd34/Review_Memo_TEMPLATE_v2.docx", ZIPHEAD + b"t" * 200)
  w(tools / "files/scenario-one-ab12cd34/loader.py", "print(4)")
  w(root / "Dockerfile", "FROM x")
  w(root / "docker-compose.yml", "services: {}")
  w(root / ".env.template", "A=1")
  w(root / "network_policy.json", "{}")
  w(root / "tests/test_outputs.py", "assert True")
  w(root / "grading/rubric.json", "{}")
  w(root / "node_modules/pkg/index.js", "x")
  w(root / "files/.venv/pyvenv.cfg", "home = /usr")
  w(root / "files/.venv/lib/site.py", "x")
  return root


def test_infrastructure_is_never_listed(tmp_path):
  ctx = make_ctx(tmp_path, instruction="Review the pump estimate.")
  root = build(ctx, build_world_app)
  inv = run(inventory_of(ctx))
  with open(inv["files_path"], encoding="utf-8") as f:
    paths = [r["path"] for r in json.load(f)]
  # 13 shared-drive documents + the one overlay document under <infra>/files/
  overlay = str(root / "tools/files/scenario-one-ab12cd34/Review_Memo_TEMPLATE_v2.docx")
  assert len(paths) == 14 and overlay in paths
  assert [t["path"] for t in inv["templates"]] == [overlay]
  md = inv_mod.render_inventory(inv)
  blob = md + json.dumps(inv["files"]) + json.dumps(inv["folders"]) + json.dumps(inv["conflicts"])
  for banned in ("mcp_servers", "runner", "helpers", ".apps_data", "score_run", "test_outputs", "rubric",
                 "node_modules", "uv.lock", "pyproject", "Dockerfile", "docker-compose", ".env", "network_policy",
                 "required_secrets", "loader.py", "sample.docx", "pyvenv", "start.sh", "mcp.json", ".rls_task_layer"):
    assert banned not in blob, banned
  assert md.count(f"application infrastructure (not project files; use the MCP apps): {root}/tools/") == 1
  infra = set(ctx.state.meta["infra_dirs"])
  assert infra == set(inv["infra_dirs"])
  for d in ("tools/mcp_servers", "tools/runner", "tools/helpers", "tools/.apps_data", "tests", "grading"):
    assert str(root / d) in infra, d
  assert str(root / "tools") not in infra and str(root / "tools/files") not in infra  # overlays stay readable
  assert inv["app_dirs"] == [str(root / "tools")]
  # evaluation tooling is guarded against reads; MCP app data and overlays are not
  guard = set(ctx.state.meta["infra_guard_dirs"])
  assert guard == set(inv["infra_guard_dirs"]) == {
      str(root / d) for d in ("tools/runner", "tools/helpers", "tests", "grading")}
  # the tool refuses to list it, too
  tool = inv_mod.specs(ctx)[0]
  res = run(tool.handler(ctx, {"path": "tools/runner"}))
  assert "infrastructure" in res.text and "score_run" not in res.text
  res = run(tool.handler(ctx, {"path": "tools/files/scenario-one-ab12cd34"}))
  assert "Review_Memo_TEMPLATE_v2.docx" in res.text and "loader.py" not in res.text


def test_filter_entries_unit():
  def e(path, kind="f", size=10):
    return {"path": path, "size": size, "mtime": 1, "type": kind}
  entries = [
      e("/w", "d"), e("/w/a.pdf"), e("/w/.hidden"), e("/w/out/.keep", size=0), e("/w/.git", "d"),
      e("/w/.git/config"), e("/w/tests", "d"), e("/w/sub/verifier/check.py"), e("/w/sub/verifier", "d"),
      e("/w/app/start.sh"), e("/w/app/webapps.json"), e("/w/app/data.csv"), e("/w/app/files/x/doc.pdf"),
      e("/w/app/files/x/run.sh"), e("/w/ple/contract.json"), e("/w/venv2/pyvenv.cfg"), e("/w/venv2/bin/python"),
      e("/w/d1/d2/d3/d4/d5/d6", "d"), e("relative.txt"), e("/elsewhere/x.pdf"),
      e("/w/app/runner", "d"), e("/w/app/runner/grade.py"), e("/w/app/files", "d"),
  ]
  part = inv_mod.filter_entries(entries, "/w", "/w/ple")
  # "verifier" below a plain folder is a project folder: a name alone never hides a folder
  assert sorted(f["path"] for f in part["files"]) == [
      "/w/a.pdf", "/w/app/files/x/doc.pdf", "/w/out/.keep", "/w/relative.txt", "/w/sub/verifier/check.py"]
  assert part["apps"] == ["/w/app"] and part["infra"] == ["/w/app/runner", "/w/tests"]
  assert part["guard"] == ["/w/app/runner", "/w/tests"]
  assert part["deep"] == ["/w/d1/d2/d3/d4/d5/d6"]


# ------------------------------------------------------------------ a drive stored twice


def test_duplicated_drive_is_reported_once(tmp_path):
  ctx = make_ctx(tmp_path, instruction="Review the estimate.")
  root = Path(ctx.workdir)
  build_shared_drive(root / "filesystem")
  shutil.copytree(root / "filesystem/files", root / "filesystem/filesystem/files")
  inv = run(inventory_of(ctx))
  assert inv["duplicate_trees"] == [
      {"copy": str(root / "filesystem/filesystem"), "of": str(root / "filesystem"), "n": 13}]
  assert inv["n_files"] == 13  # counted once
  assert all("/filesystem/filesystem/" not in r["path"] for r in inv["files"])
  assert len(inv["revision_families"]) == 3  # not doubled by the copy
  md = inv_mod.render_inventory(inv)
  assert "DUPLICATED TREE: filesystem/filesystem/ repeats filesystem/ (13 files" in md
  assert "filesystem/filesystem/files" not in md
  assert "Write deliverables at the path the brief names" in md


def test_duplicate_tree_needs_an_identical_set():
  def f(path, size=5):
    return {"path": path, "size": size}
  same = [f(f"/r/x/{n}") for n in "abc"] + [f(f"/r/x/x/{n}") for n in "abc"]
  assert inv_mod.find_duplicate_trees(same) == [{"copy": "/r/x/x", "of": "/r/x", "n": 3}]
  differs = same[:-1] + [f("/r/x/x/c", size=6)]
  assert inv_mod.find_duplicate_trees(differs) == []
  extra = same + [f("/r/x/d")]
  assert inv_mod.find_duplicate_trees(extra) == []


def test_duplicate_files_are_hashed(tmp_path):
  ctx = make_ctx(tmp_path)
  root = Path(ctx.workdir)
  w(root / "a/spec.pdf", PDF + b"same")
  w(root / "b/spec.pdf", PDF + b"same")
  w(root / "a/calc.xlsx", ZIPHEAD + b"1" * 64)
  w(root / "b/calc.xlsx", ZIPHEAD + b"2" * 64)  # same name and size, other content
  w(root / "c/only.txt", "x")
  inv = run(inventory_of(ctx))
  by = {os.path.basename(g["paths"][0]): g for g in inv["duplicates"]}
  assert by["spec.pdf"]["by"] == "sha256" and by["calc.xlsx"]["by"].startswith("name+size only")
  md = inv_mod.render_inventory(inv)
  assert "duplicate: a/spec.pdf == b/spec.pdf (sha256)" in md
  assert "SAME NAME AND SIZE, DIFFERENT CONTENT: a/calc.xlsx vs b/calc.xlsx" in md


# ------------------------------------------------------------------ name logic, as units


def classify(names):
  rows = []
  for n in names:
    row = {"path": "/w/" + n, "size": 100, "mtime": 0, "type": "f"}
    inv_mod.classify_file(row, "/w")
    rows.append(row)
  return rows


def families(names):
  fams, dated = inv_mod.revision_families(classify(names))
  return {f["key"]: f for f in fams}, dated


def test_revision_tokens_and_ranking():
  fams, _ = families(["P-1_RevA.pdf", "P-1_REV_C.pdf", "P-1 rev B.pdf"])
  assert fams["p_1"]["latest"] == ["/w/P-1_REV_C.pdf"] and [m["label"] for m in fams["p_1"]["members"]][0] == "REV_C"
  fams, _ = families(["Calc_Rev0.xlsx", "Calc_Rev2.xlsx", "Calc_Rev10.xlsx"])
  assert fams["calc"]["latest"] == ["/w/Calc_Rev10.xlsx"]  # numbers compare as numbers, jumps allowed
  fams, _ = families(["M-2_RevB.pdf", "M-2_Rev1.pdf"])
  assert fams["m_2"]["latest"] == [] and "mixed" in fams["m_2"]["conflict"]
  fams, _ = families(["Spec_v1.docx", "Spec_v2.docx", "Spec_TEMPLATE_v3.docx"])
  assert fams["spec"]["latest"] == ["/w/Spec_v2.docx"]  # the template is another stem
  fams, _ = families(["Plan.pdf", "Plan_RevB.pdf"])
  assert fams["plan"]["latest"] == ["/w/Plan_RevB.pdf"] and "no revision token" in fams["plan"]["note"]
  fams, _ = families(["List_R1.xlsx", "List_R3.xlsx"])
  assert fams["list"]["latest"] == ["/w/List_R3.xlsx"]
  fams, _ = families(["Std_2019_C2.pdf", "Std_2019_Change4.pdf"])
  assert fams["std"]["basis"] == "change" and fams["std"]["latest"] == ["/w/Std_2019_Change4.pdf"]
  fams, _ = families(["Report_draft.docx", "Report.docx"])
  assert fams["report"]["basis"] == "status" and fams["report"]["latest"] == ["/w/Report.docx"]
  fams, _ = families(["Set_90pct.pdf", "Set_60pct.pdf"])
  assert fams["set"]["latest"] == ["/w/Set_90pct.pdf"] and "draft" in fams["set"]["conflict"]
  fams, _ = families(["archive/Plot.pdf", "Plot.pdf"])
  assert fams["plot"]["latest"] == ["/w/Plot.pdf"]
  fams, _ = families(["old/Sheet_RevD.pdf", "Sheet_RevB.pdf"])
  assert "superseded" in fams["sheet"]["conflict"] and fams["sheet"]["fallback"] == ["/w/Sheet_RevB.pdf"]


def test_names_that_are_not_revisions():
  fams, dated = families([
      "S-101_RevA.pdf", "S-102_RevA.pdf",  # two sheets, not two revisions
      "site_plan.dxf", "site_plan.pdf",  # two formats of one thing
      "R1_Zoning.pdf", "R2_Zoning.pdf",  # a leading R number is a name, not a revision
      "C1_Grading.pdf", "C2_Grading.pdf",  # sheet numbers, not change counters
      "Review_Notes.docx", "Revised_Scope.docx", "Reverse_Osmosis.pdf",
  ])
  assert fams == {} and dated == []
  # yearly data is a dated set, never "earlier revisions"
  fams, dated = families(["rain_2019.csv", "rain_2020.csv", "rain_2021.csv"])
  assert fams == {} and dated[0]["n"] == 3 and dated[0]["first"] == "2019" and dated[0]["last"] == "2021"
  rows = classify(["Review_Notes.docx", "Avoid_Clash.pdf", "Platform_Details.pdf", "Bold_Text.md"])
  assert all(not ({"superseded", "superseded?", "draft", "form"} & set(r["roles"])) for r in rows)
  assert all("rev" not in r for r in rows)


def test_status_and_role_tokens():
  rows = {r["name"]: r for r in classify([
      "UFC_3-501_CANCELLED.pdf", "SUPERSEDED_Notes.pdf", "Panel_VOID.pdf", "old_layout.dxf", "Calc_checkprint.pdf",
      "Plan_NOT_FOR_CONSTRUCTION.pdf", "Plan_IFC.pdf", "model_IFC.ifc", "Spec_Amd0002.pdf", "Addendum_1.pdf",
      "Std_OTHER_SCOPE.pdf", "Bid Form.xlsx", "Memo_Template_Client.docx", "example_schedule.csv",
      "out/result.csv", "submission/model.ifc", "Lab Results/test.csv", "superseded/x.pdf", "_superseded/y.pdf",
      "pkg_current/z.pdf", "x_archive/q.pdf", "Standards/Superseded/s.pdf", "meeting minutes 2025-01-03.docx",
      "log.solver_20250102.txt", "Scope_of_Work.pdf", "deep/a/b/Scope_notes.md", "data.schema.json", "letter.dotx",
  ])}
  sig = {n: {(k, t) for k, t, _ in r["signals"]} for n, r in rows.items()}
  assert "superseded" in rows["UFC_3-501_CANCELLED.pdf"]["roles"] and "superseded" in rows["SUPERSEDED_Notes.pdf"]["roles"]
  assert "superseded" in rows["Panel_VOID.pdf"]["roles"] and "superseded?" in rows["old_layout.dxf"]["roles"]
  assert "draft" in rows["Calc_checkprint.pdf"]["roles"] and "draft" in rows["Plan_NOT_FOR_CONSTRUCTION.pdf"]["roles"]
  assert ("issued", "IFC") in sig["Plan_IFC.pdf"] and not sig["model_IFC.ifc"]
  assert not any(k == "issued" for k, _ in sig["Plan_NOT_FOR_CONSTRUCTION.pdf"])
  assert rows["Spec_Amd0002.pdf"]["change"] == 2 and ("addendum", "Addendum") in sig["Addendum_1.pdf"]
  assert ("scope", "OTHER_SCOPE") in sig["Std_OTHER_SCOPE.pdf"]
  assert "form" in rows["Bid Form.xlsx"]["roles"] and "template" in rows["Memo_Template_Client.docx"]["roles"]
  assert "example" in rows["example_schedule.csv"]["roles"]
  # output folders are decided by place and by the brief (build_inventory), never by the name alone
  assert not any("starter_deliverable" in r["roles"] for r in rows.values())
  for n in ("x.pdf", "y.pdf", "q.pdf", "s.pdf"):
    assert "superseded" in rows[n]["roles"], n
  assert ("issued", "pkg_current") in sig["z.pdf"]
  assert "correspondence" in rows["meeting minutes 2025-01-03.docx"]["roles"]
  assert rows["meeting minutes 2025-01-03.docx"]["date"] == "2025-01-03"
  assert "log" in rows["log.solver_20250102.txt"]["roles"] and rows["log.solver_20250102.txt"]["date"] == "2025-01-02"
  assert "brief" in rows["Scope_of_Work.pdf"]["roles"] and "brief" not in rows["Scope_notes.md"]["roles"]
  assert "template" in rows["data.schema.json"]["roles"] and "template" in rows["letter.dotx"]["roles"]


def test_split_ext_and_family():
  assert inv_mod.split_ext("NN 05 19.00 10.pdf") == ("NN 05 19.00 10", ".pdf")
  assert inv_mod.split_ext("Model.FCStd") == ("Model", ".fcstd")
  assert inv_mod.split_ext(".keep") == (".keep", "") and inv_mod.split_ext("SHA256SUMS") == ("SHA256SUMS", "")
  assert inv_mod.split_ext("rec.schema.json") == ("rec", ".schema.json")
  fam = inv_mod.family_of
  assert [fam(n) for n in ("a.PDF", "b.XLSX", "c.csv", "d.dxf", "e.ifc", "f.docx", "g.md", "h.json", "i.png",
                           "j.eml", "k.zip", "l.py", "m.ply", "README", "controlDict", "n.unknownext")] == [
      "pdf", "sheet", "sheet", "drawing", "model", "doc", "text", "data", "image", "email", "archive", "code",
      "pointcloud", "text", "text", "other"]


def test_extract_mentions():
  text = ("Save to /app/output/report.docx. See `templates/reg_template.xlsx` and Load Schedule Rev C.xlsx, "
          "(/data/in) and/or 3 kN/m; \"/app/Cost Estimates/e.xlsx\"; mail a@b.com or http://x.org/f.pdf. "
          "Check 'criteria/' and the owner's note in `specs/`.")
  got = {(m["kind"], m["text"]) for m in inv_mod.extract_mentions(text)}
  assert got == {
      ("abs", "/app/output/report.docx"), ("rel", "templates/reg_template.xlsx"), ("name", "C.xlsx"),
      ("abs", "/data/in"), ("abs", "/app/Cost Estimates/e.xlsx"), ("dir", "specs"), ("dir", "criteria")}
  assert inv_mod.extract_mentions("") == [] and inv_mod.extract_mentions(None) == []


def test_mention_of_a_spaced_name_is_not_reported_missing(tmp_path):
  ctx = make_ctx(tmp_path)
  root = Path(ctx.workdir)
  w(root / "Cost Estimates/Load Schedule Rev C.xlsx", ZIPHEAD + b"1" * 30)
  ctx.session.instruction = (f"Use Load Schedule Rev C.xlsx from {root}/Cost Estimates/Load Schedule Rev C.xlsx "
                             "and produce summary.md.")
  inv = run(inventory_of(ctx))
  assert [m["text"] for m in inv["missing_mentions"]] == ["summary.md"]


def test_choose_roots_rules():
  mentions = [{"text": t, "kind": "abs", "pos": 0} for t in
              ("/app/project", "/srv/job/in/data.csv", "/usr/share/x", "/tmp/out/r.json", "/w/a/b/c/d/e/f")]
  info = {"/app/project": ("d", ""), "/srv/job/in/data.csv": ("f", ""), "/usr/share/x": ("d", ""),
          "/tmp/out/r.json": ("-", "/tmp"), "/w/a/b/c/d/e/f": ("d", ""), "/data": ("d", ""), "/home/u": ("d", ""),
          "/workspace": ("-", "/")}
  roots = inv_mod.choose_roots("/w", mentions, info, "/home/u", "/tmp/ple")
  paths = [r["path"] for r in roots]
  assert paths[0] == "/w"
  # a named folder brings its parent, which then covers it; deep ones are listed on their own
  assert set(paths) == {"/w", "/app", "/srv/job/in", "/w/a/b/c/d/e/f", "/w/a/b/c/d/e", "/data", "/home/u"}
  # the workdir stays a root even inside $HOME
  roots = inv_mod.choose_roots("/home/u/job", [], {"/home/u": ("d", "")}, "/home/u", "")
  assert [r["path"] for r in roots] == ["/home/u/job", "/home/u"]


# ------------------------------------------------------------------ starting deliverables


def test_starting_deliverables_and_zip_members(tmp_path):
  ctx = make_ctx(tmp_path, instruction="Overwrite submission/model.ifc and rebuild submission/bundle.zip.")
  root = Path(ctx.workdir)
  w(root / "Task.md", "see instruction")
  w(root / "docs/contract.md", "x")
  w(root / "submission/model.ifc", "ISO-10303-21;\nHEADER;")
  with zipfile.ZipFile(root / "submission/bundle.zip", "w") as z:
    z.writestr("calc/book.xlsx", "x")
    z.writestr("README.txt", "y")
  inv = run(inventory_of(ctx))
  (out,) = inv["output_dirs"]
  assert out["path"] == str(root / "submission") and out["n_real"] == 2
  assert {s["path"] for s in inv["starters"]} == {str(root / "submission/model.ifc"), str(root / "submission/bundle.zip")}
  assert inv["briefs"][0]["path"] == str(root / "Task.md")
  md = inv_mod.render_inventory(inv)
  assert "ALREADY HOLDS: bundle.zip" in md and "model.ifc" in md
  if shutil.which("unzip"):
    assert [m["name"] for m in inv["zips"][0]["members"]] == ["calc/book.xlsx", "README.txt"]
    assert f"zip {root}/submission/bundle.zip: calc/book.xlsx, README.txt" in md
  assert not inv["missing_mentions"]


# ------------------------------------------------------------------ the tool


def test_inventory_tool_cache_subtree_refresh(tmp_path):
  ctx = make_ctx(tmp_path, instruction=PACKAGE_BRIEF)
  root = build(ctx, build_package)
  (tool,) = inv_mod.specs(ctx)
  assert tool.name == "inventory" and tool.access == "read" and tool.clip is False
  assert set(tool.schema()["function"]["parameters"]["properties"]) == {"path", "refresh", "detail"}

  async def scenario():
    await ctx.io.ensure_task_workdir()
    first = await tool.handler(ctx, {})  # builds on first use
    assert first.ok and first.text == ctx.state.inventory_md and len(first.text) <= 9000
    calls = len(ctx.session.calls)
    again = await tool.handler(ctx, {})
    assert again.text == first.text and len(ctx.session.calls) == calls  # cached: no new request
    sub = await tool.handler(ctx, {"path": "project/10_drawings"})
    assert len(ctx.session.calls) == calls
    assert sub.text.startswith(f"# Inventory of {root}/project/10_drawings/: 4 files")
    assert "- S-101_RevC.pdf 1.5K rev C latest-by-name 20" in sub.text and "task.md" not in sub.text
    w(root / "output/design_memo.md", "# Memo\nresult")
    stale = await tool.handler(ctx, {})
    assert "ALREADY HOLDS" not in stale.text
    fresh = await tool.handler(ctx, {"refresh": "true"})
    assert "ALREADY HOLDS: design_memo.md" in fresh.text and ctx.state.inventory_md == fresh.text
    assert "output/design_memo.md" not in " ".join(m["text"] for m in ctx.state.meta["inventory"]["missing_mentions"])
    full = await tool.handler(ctx, {"detail": "full"})
    assert len(full.text) <= inv_mod.FULL_MAX_CHARS
    nowhere = await tool.handler(ctx, {"path": str(tmp_path / "does_not_exist")})
    assert "no files listed" in nowhere.text or nowhere.text.startswith("error:")
    outside = tmp_path / "outside"
    w(outside / "x_RevA.pdf", PDF)
    listed = await tool.handler(ctx, {"path": str(outside)})
    assert "x_RevA.pdf" in listed.text and "listed now" in listed.text

  run(scenario())


def _folder(path, n, depth):
  return {"path": path, "root": "/w", "depth": depth, "n": n, "bytes": n * 10, "families": {"pdf": n}, "roles": []}


def test_named_folders_keep_their_lines_and_numbered_series_fold():
  named = [_folder("/w", 1, 0), _folder("/w/project", 0, 1)]
  named += [_folder(f"/w/project/{i:02d}_{name}", 30, 2) for i, name in enumerate(
      ("admin", "civil", "structural", "mechanical", "electrical", "controls", "geotech", "survey", "vendor",
       "procurement", "permits", "schedule", "cost", "closeout"))]
  # room for one line per folder: nothing is folded
  out = inv_mod._fold_bulk(named, room=4000, workdir="/w")
  assert len(out) == len(named) and not any(f["folded"] for f in out)
  # no room: the bulk subtree becomes one line carrying the totals
  out = inv_mod._fold_bulk(named, room=200, workdir="/w")
  project = [f for f in out if f["path"] == "/w/project"][0]
  assert len(out) == 2 and project["folded"] and project["n"] == 14 * 30 and project["folders"] == 14
  # a numbered series is noise whatever the room
  series = [_folder("/w", 1, 0), _folder("/w/scan", 0, 1)] + [_folder(f"/w/scan/batch_{i:03d}", 20, 2) for i in range(15)]
  out = inv_mod._fold_bulk(series, room=100000, workdir="/w")
  assert [f["path"] for f in out] == ["/w", "/w/scan"] and out[1]["folded"] and out[1]["n"] == 300
  # a template or output folder is never folded away
  keep = series + [{**_folder("/w/scan/batch_000/templates", 2, 3), "roles": ["template"]}]
  out = inv_mod._fold_bulk([f for f in keep if f["path"] != "/w/scan"]
                           + [{**_folder("/w/scan", 0, 1), "roles": ["template"]}], room=10, workdir="/w")
  assert len(out) == len(keep)


def test_render_subtree_caps():
  rows = [{"path": f"/w/d/f{i:04d}.csv", "size": 10, "mtime": 0, "family": "sheet", "roles": []} for i in range(2000)]
  text = inv_mod.render_subtree(rows, "/w/d", 3000)
  assert len(text) <= 3000 and "more files (sheet" in text and text.startswith("# Inventory of /w/d/: 2000 files")


# ------------------------------------------------------------------ failures


def test_build_survives_a_dead_container(tmp_path):
  ctx = make_ctx(tmp_path, instruction=PACKAGE_BRIEF)
  build(ctx, build_package)
  run(ctx.io.ensure_task_workdir())
  ctx.session.fail_next = {"exec": 10_000, "read_file": 10_000}
  inv = run(inv_mod.build_inventory(ctx))
  assert inv["n_files"] == 0 and inv["errors"] and inv["capabilities"]["ok"] is False
  assert inv["roots"][0]["error"]
  md = inv_mod.render_inventory(inv)
  assert len(md) <= 9000 and "capability probe failed" in md and "LISTING FAILED" in md


def test_build_survives_partial_failures(tmp_path):
  ctx = make_ctx(tmp_path, instruction=PACKAGE_BRIEF)
  build(ctx, build_package)
  run(ctx.io.ensure_task_workdir())
  ctx.session.fail_next = {"exec": 2}  # the two capability probes
  inv = run(inv_mod.build_inventory(ctx))
  assert inv["capabilities"]["ok"] is False and inv["n_files"] == 21
  assert {e["stage"] for e in inv["errors"]} == {"capabilities", "python_probe"}
  assert "capability probe failed" in inv_mod.render_inventory(inv)


def test_build_survives_an_io_that_raises(tmp_path):
  ctx = make_ctx(tmp_path, instruction=PACKAGE_BRIEF)
  build(ctx, build_package)

  class Broken:
    async def sh(self, command, timeout=None):
      raise RuntimeError("boom")

    async def find(self, root, max_depth=6, limit=5000):
      raise OSError("no listing")

    async def stat(self, path):
      raise ValueError("no stat")

    async def read_text(self, path, max_chars=None):
      raise RuntimeError("no read")

  ctx.io = Broken()
  inv = run(inv_mod.build_inventory(ctx))
  assert inv["n_files"] == 0 and len(inv["errors"]) >= 3
  assert len(inv_mod.render_inventory(inv)) <= 9000
  res = run(inv_mod.specs(ctx)[0].handler(ctx, {"path": "/somewhere"}))
  assert res.text.startswith("error:") and res.ok is False


def test_cancel_propagates(tmp_path):
  ctx = make_ctx(tmp_path)
  build(ctx, build_package)
  ctx.session.cancelled.set()
  with pytest.raises(taskbridge.Cancelled):
    run(inv_mod.build_inventory(ctx))
  with pytest.raises(taskbridge.Cancelled):
    run(inv_mod.specs(ctx)[0].handler(ctx, {"refresh": True}))


def test_render_tolerates_odd_input():
  assert len(inv_mod.render_inventory({}, 500)) <= 500
  assert len(inv_mod.render_inventory(None)) <= 9000
  minimal = {"minimal": True, "workdir": "/w", "ls": "total 0\n" + "-rw-r--r-- 1 u u 5 f.txt\n" * 500, "errors": []}
  text = inv_mod.render_inventory(minimal, 2000)
  assert len(text) <= 2000 and "f.txt" in text and "minimal" in text


def test_mcp_summary_is_included(tmp_path):
  ctx = make_ctx(tmp_path)
  build(ctx, build_package)

  class Router:
    tools = [1, 2, 3]

    def summary(self):
      return "App tools (MCP): 3 tools on apps. mail_send, mail_list, calendar_add."

  ctx.mcp = Router()
  inv = run(inventory_of(ctx))
  assert inv["mcp"]["n_tools"] == 3
  assert "mail_send, mail_list, calendar_add" in inv_mod.render_inventory(inv)

  class Bad:
    def summary(self):
      raise RuntimeError("down")

  ctx.mcp = Bad()
  inv_mod.attach_mcp(ctx, inv)
  assert inv["mcp"]["summary"] == "" and "RuntimeError" in inv["mcp"]["error"]
  assert "## MCP servers and tool families" in inv_mod.render_inventory(inv)


# ------------------------------------------------------------------ review fixes (inventory/probe)


def test_project_folders_named_like_infrastructure_are_listed(tmp_path):
  ctx = make_ctx(tmp_path, instruction="Review the shoring design.")
  root = build(ctx, build_world_app)
  proj = root / "files/Projects/1234_Pump"
  names = ["Tests/Proctor_Test_Report.pdf", "Grading/Grading Plan C-301 RevB.pdf", "Runner/turbine runner.pdf",
           "Verifier/third_party_verifier_letter.pdf", "Grader/motor grader spec.pdf", "Helpers/site notes.docx"]
  for n in names:
    w(proj / n, PDF + n.encode())
  w(root / "Grading/Site Grading Plan.pdf", PDF + b"g")  # directly in the root, but holds documents
  inv = run(inventory_of(ctx))
  paths = {r["path"] for r in json.load(open(inv["files_path"], encoding="utf-8"))}
  for n in names:
    assert str(proj / n) in paths, n
  assert str(root / "Grading/Site Grading Plan.pdf") in paths
  for d in inv["infra_dirs"] + inv["infra_guard_dirs"]:
    assert not d.startswith(str(root / "files")) and d != str(root / "Grading")
  assert str(root / "tests") in inv["infra_guard_dirs"]  # document-free, directly in the root


def test_a_root_is_never_an_app_dir(tmp_path):
  ctx = make_ctx(tmp_path, instruction="Check the guide.")
  root = Path(ctx.workdir)
  w(root / "mcp.json", "{}")
  w(root / "start.sh", "#!/bin/sh\n")
  w(root / "runner/grade.py", "x")
  w(root / "files/Standards/Guide_2019.pdf", PDF)
  inv = run(inventory_of(ctx))
  assert inv["app_dirs"] == [] and inv["n_files"] == 1
  assert inv["infra_guard_dirs"] == [str(root / "runner")]
  res = run(inv_mod.specs(ctx)[0].handler(ctx, {"path": "files/Standards"}))
  assert "Guide_2019.pdf" in res.text


def test_name_tokens_after_review():
  rows = {r["name"]: r for r in classify([
      "Vessel V-101.pdf", "Vessel V-102.pdf", "Reactor R1.pdf", "Reactor R2.pdf", "Panel_LP-R1.xlsx",
      "Panel_LP-R2.xlsx", "S-101_RevC_supersedes_RevB.pdf", "Memo supersedes prior guidance.pdf",
      "Uncancelled orders.xlsx", "Old Mill Road Survey.pdf", "Copy Center Layout.pdf", "Backup Generator Sizing.xlsx",
      "Final Grade Elevations.xlsx", "IFC Model Notes.txt", "Partial Factor Table.csv", "Contemplated Change Notice 3.pdf",
      "Spec_old.pdf", "Copy of Plan.pdf", "Report - Copy.pdf", "Plan_IFC.pdf", "Form Loads.xlsx",
  ])}
  assert all("ver" not in rows[n] and "rev" not in rows[n] for n in (
      "Vessel V-101.pdf", "Reactor R1.pdf", "Panel_LP-R1.xlsx"))
  assert rows["S-101_RevC_supersedes_RevB.pdf"]["rev"] == "C"
  for n in ("S-101_RevC_supersedes_RevB.pdf", "Memo supersedes prior guidance.pdf", "Uncancelled orders.xlsx",
            "Old Mill Road Survey.pdf", "Copy Center Layout.pdf", "Backup Generator Sizing.xlsx",
            "Partial Factor Table.csv", "Form Loads.xlsx"):
    assert not {"superseded", "superseded?", "draft", "form"} & set(rows[n]["roles"]), n
  for n in ("Final Grade Elevations.xlsx", "IFC Model Notes.txt"):
    assert "status_word" not in rows[n], n
  assert "template" not in rows["Contemplated Change Notice 3.pdf"]["roles"]
  for n in ("Spec_old.pdf", "Copy of Plan.pdf", "Report - Copy.pdf"):
    assert "superseded?" in rows[n]["roles"], n
  assert rows["Plan_IFC.pdf"]["status_word"] == "ifc"
  fams, _ = families(["Vessel V-101.pdf", "Vessel V-102.pdf", "Reactor R1.pdf", "Reactor R2.pdf"])
  assert fams == {}


def test_revision_codes_two_letters_p_codes_dotted():
  fams, _ = families(["A-101_RevAA.pdf", "A-101_RevZ.pdf", "M-201_P01.pdf", "M-201_P02.pdf",
                      "M-301 Rev 1.1.pdf", "M-301 Rev 1.2.pdf", "C-100_R10.pdf", "C-100_R9.pdf"])
  assert fams["a_101"]["latest"] == ["/w/A-101_RevAA.pdf"]
  assert fams["m_201"]["latest"] == ["/w/M-201_P02.pdf"]
  assert fams["m_301"]["latest"] == ["/w/M-301 Rev 1.2.pdf"]
  assert fams["c_100"]["latest"] == ["/w/C-100_R10.pdf"]


def test_amendments_are_a_cumulative_series():
  fams, _ = families(["Contract.pdf", "Contract_Amd0002.pdf", "Contract_Mod5.pdf"])
  f = fams["contract"]
  assert f["basis"] == "series" and f["latest"] == [] and not f["conflict"] and "cumulative" in f["note"]
  rows = classify(["Std_2019_C2.pdf"])
  assert rows[0]["change"] == 2 and not rows[0].get("amendment")


def test_output_folders_by_place_and_brief(tmp_path):
  ctx = make_ctx(tmp_path, instruction="Write output/report.md.")
  root = Path(ctx.workdir)
  w(root / "task.md", "Write output/report.md.")
  w(root / "output/.keep", b"")
  w(root / "Studies/Results/run1.csv", "a,b\n")
  w(root / "Vendor/Submission/pump.pdf", PDF)
  w(root / "Site/Out/x.pdf", PDF + b"x")
  w(root / "a/b/output/deep.csv", "x")
  inv = run(inventory_of(ctx))
  assert [o["path"] for o in inv["output_dirs"]] == [str(root / "output")]
  rows = rows_by_name(ctx, inv)
  for n in ("run1.csv", "pump.pdf", "x.pdf", "deep.csv"):
    assert "starter_deliverable" not in rows[n]["roles"], n


def test_output_folder_named_in_the_brief_and_brief_at_depth_two(tmp_path):
  ctx = make_ctx(tmp_path, instruction="x")
  root = Path(ctx.workdir)
  pk = root / "files/pkg_one"
  ctx.session.instruction = ctx.session.task["instruction"] = f"Read {pk}/Task.md; write {pk}/submission/model.ifc."
  w(pk / "Task.md", "Deliver submission/model.ifc per docs/contract.md")
  w(pk / "docs/contract.md", "c")
  w(pk / "submission/model.ifc", "ISO-10303-21; stub")
  inv = run(inventory_of(ctx))
  assert [b["path"] for b in inv["briefs"]] == [str(pk / "Task.md")]
  assert [(o["path"], o["why"]) for o in inv["output_dirs"]] == [(str(pk / "submission"), "named in the brief")]
  assert "starter_deliverable" in rows_by_name(ctx, inv)["model.ifc"]["roles"]


def test_duplicated_drive_beyond_the_listing_depth(tmp_path, monkeypatch):
  ctx = make_ctx(tmp_path, instruction="Produce output/submission.zip.")
  fs = Path(tmp_path) / "filesystem"
  monkeypatch.setattr(inv_mod, "WELL_KNOWN_ROOTS", (str(fs),))

  def pkg(base):
    b = base / "struct__x__blind"
    w(b / "task.md", "Produce output/submission.zip.")
    w(b / "output/.keep", b"")
    w(b / "project/10_drawings/structural/S-101_RevC.pdf", PDF + b"c")
    w(b / "project/90_archive/S-101_RevA_SUPERSEDED.pdf", PDF + b"aa")
    w(b / "project/10_criteria/federal/usace/EM_1110.pdf", PDF + b"aaa")  # level 6: level 7 in the copy
  pkg(fs)
  pkg(fs / "filesystem")
  inv = run(inventory_of(ctx))
  assert [(t["copy"], t["n"]) for t in inv["duplicate_trees"]] == [(str(fs / "filesystem"), 5)]
  assert not any("DEPTH:" in c for c in inv["conflicts"])
  assert len(inv["output_dirs"]) == 1


def test_nothing_is_dropped_silently(tmp_path):
  ctx = make_ctx(tmp_path, instruction="Write output/a.xlsx")
  root = Path(ctx.workdir)
  w(root / "output/.keep", b"")
  for d in ("00_admin", "10_criteria/federal", "20_drawings/arch", "30_geotech", "standards", "vendor_data"):
    for j in range(10):
      w(root / d / f"{d.split('/')[-1].upper()}-{j:03d}_Some_Long_Descriptive_Document_Title_Rev{'ABC'[j % 3]}.pdf",
        PDF + bytes(j))
  inv = run(inventory_of(ctx))
  md = inv_mod.render_inventory(inv, 3000)
  assert "inventory(path=" in md
  md = inv_mod.render_inventory(inv, 4000)
  if "## Tree (" in md:
    assert "without a line of their own: inventory(path=<folder>)" in md
  inv["folders_more"], inv["folders_more_files"] = 5, 12
  md = inv_mod.render_inventory(inv, 9000)
  assert "+5 more folders (12 files) not in this report: inventory(path=<folder>)" in md


def test_unreadable_folder_checksums_and_brief_likeness(tmp_path):
  instruction = "Size the feeder for the pump station and write output/memo.md with the results of the check."
  ctx = make_ctx(tmp_path, instruction=instruction)
  root = build(ctx, build_package)
  w(root / "task.md", instruction.replace("pump station", "pump house"))
  (root / "project/locked").mkdir()
  sh = ctx.io.sh

  async def fake_sh(command, timeout=None):  # the probe runs as root here: pretend one folder is unreadable
    res = await sh(command, timeout=timeout)
    for line in command.splitlines():
      if line.startswith("u ") and line.endswith(str(root / "project/locked")):
        res.output = (res.output or "") + f"\n@@\tu\t{line.split()[1]}\t1\n"
    return res
  ctx.io.sh = fake_sh
  inv = run(inventory_of(ctx))
  assert inv["unreadable_dirs"] == [str(root / "project/locked")]
  md = inv_mod.render_inventory(inv)
  assert "UNREADABLE FOLDER: project/locked/" in md
  assert "checksums library/SHA256SUMS: 1 OK, 1 MISMATCH" in md
  assert "NEARLY the same text as the instruction" in md


def test_empty_workdir_points_to_the_files(tmp_path, monkeypatch):
  ctx = make_ctx(tmp_path, instruction="Review the drawings.")
  fs = Path(tmp_path) / "filesystem"
  monkeypatch.setattr(inv_mod, "WELL_KNOWN_ROOTS", (str(fs),))
  w(fs / "Drawings/S-101.pdf", PDF)
  inv = run(inventory_of(ctx))
  md = inv_mod.render_inventory(inv)
  assert f"the workdir holds no project files; they are under: {fs}/" in md
