# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""Tests of the prompt layer: pack integrity, the loader, and every composed prompt."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import shutil
from pathlib import Path

import pytest

import fakes  # noqa: F401  (puts the repository root on sys.path)
from harness import prompts
from harness import tooling

ROOT = Path(__file__).resolve().parent.parent
PACK = ROOT / "harness" / "prompts" / "pack"
ROLES_DIR = ROOT / "harness" / "prompts" / "roles"
HINTS_DIR = ROOT / "harness" / "prompts" / "hints"

# sha256 of every stored pack file: the pack is verbatim, so any edit must fail here.
PACK_SHA256 = {
    "master_system.txt": "ba186fc28c847409fc12a4a3ac470651364e2d2937e96fc038af8f12693c8543",
    "master_user.txt": "f5b70f0e385c8a5edbf9b457154d7d9bf0bd8969b809aab3315250790afaa805",
    "stage1_inventory_system.txt": "190e29953758818ba9fd2157f23579d774763cd4cb47ef60af31adb36e230866",
    "stage1_inventory_user.txt": "fb519cd56f9f1777be7b1a7d5f60ec323bac196c4aa5d20ee66d8bea02bc341d",
    "stage2_requirements_system.txt": "081603116f400f7fecefc6ac404ef3373e30b6cb02d319df226ef2bf34df742a",
    "stage2_requirements_user.txt": "0d465c0efffe59358bfb34881559f028277ad108338da7e9ffe5b650e94f1d0d",
    "stage3_planning_system.txt": "058f16d5ad078fea31a12df4e34aba7179df9b6b71ac26aa8cf8cca1635526aa",
    "stage3_planning_user.txt": "7f4ae5539f7841e9dff95f86057bd713215a377b079341a087a6938c815f47a3",
    "stage4_calculation_system.txt": "a9a48c0b4bd811507695288ef79c5cae792246d1d49419819424d40c15001c6d",
    "stage4_calculation_user.txt": "01bc7891f71b1cff70025150695bf4c673522a018180c2221d42f37f485e86ea",
    "stage5_writing_system.txt": "0734423a11fde394eec003d7feb052d6753794532406bddfb600a127e00e5713",
    "stage5_writing_user.txt": "769b8271bb2b063601db8c6d2b38ec25deb820c4acd936dfbb077dedfde22e0c",
    "stage6_review_system.txt": "ec6ac1a76171f947a37e40db28981e1c1d91e6611a68ceee8b7877d743b8df27",
    "stage6_review_user.txt": "dc3c2c189b5690cc36f47f022fcd5d6e9af3f4681f1869c508b5f517f06e0395",
    "stage7_repair_system.txt": "15c497a27b3cb26fb80268de7dac525895d348ad1ac84994d1435d80bed53601",
    "stage7_repair_user.txt": "7578934e006dfd31be56b5e6028a92feb7bcdd50f8f5afb020032bd773d457ec",
    "stage8_failure_log_system.txt": "9b26bb62c5a2af2d1d4e8574c0c5917a6d65d2b7c6c5bed6d1f301b2661ad3f6",
    "stage8_failure_log_user.txt": "edf486f04773779e8af2b3176a0a340f5688b797602ed2fdca71cc0240db5cb6",
}

# The build spec is not in the repository: point PLE_BUILD_SPEC at it to run the pack comparison.
SPEC_ENV = "PLE_BUILD_SPEC"

# Backticked words of the role texts that are not tools: parameters, contract
# keys and the like. A new backticked word must be classified here or be a tool.
NOT_TOOLS = {
    "pages", "sheet", "cells", "query", "content", "spec", "from_local", "template", "layout_from",
    "item", "rows", "path", "layout", "task_type", "discipline", "hard_constraints", "requirements",
    "check", "notes", "source", "ambiguities", "app_actions", "tools", "zip", "name", "refresh",
    "layer", "member", "start", "cached", "force", "id", "computed", "status",
}
# Backticked words that are keys INSIDE a tool argument (contract keys, a field of an xlsx spec), not
# parameters of a tool: the real-registry test does not look for them among the tool parameters.
NESTED_KEYS = {
    "layout", "task_type", "discipline", "hard_constraints", "requirements", "check", "notes", "source",
    "ambiguities", "app_actions", "tools", "zip", "cached",
}

TRAP_TASK = ("Write /app/output/memo.md. Literal text that must survive: {{TASK}} {{LEDGER}} {{WORKDIR}} "
             "{workdir} {{UNKNOWN_THING}} $HOME %s \\1 \\g<0>.")


def _extractor():
  spec = importlib.util.spec_from_file_location("extract_pack", PACK / "extract_pack.py")
  module = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(module)
  return module


def _fill_contract(ctx, discipline="electrical", task_type="calculation"):
  ctx.state.contract.update(
      discipline=discipline, task_type=task_type,
      deliverables=[
          {"id": "D1", "path": "/app/output/feeder_schedule.xlsx", "kind": "file", "format": "xlsx",
           "required_contents": ["Feeder Schedule"], "layout": [], "template": None,
           "grading_surface": "parsed values"},
          {"id": "D2", "path": "/app/output/design_basis.md", "kind": "file", "format": "md",
           "required_contents": [], "layout": [], "template": None, "grading_surface": "judged narrative"},
      ],
      requirements=[{"id": "Q1", "type": "quantitative", "statement": "Voltage drop per feeder", "value": 3,
                     "unit": "%", "source": "criteria.pdf p.4", "hard": True, "check": "vd <= 3"}],
      hard_constraints=[{"id": "H1", "statement": "Ampacity of every feeder at least the design current",
                         "source": "criteria.pdf p.5", "limit": "1.0", "check": "I/ampacity <= 1"}],
      objective={"statement": "Lowest installed cost", "direction": "min", "metric": "USD",
                 "baseline": "one size up everywhere"},
      app_actions=[{"id": "M1", "app": "mail", "action": "reply to the requester", "check": "sent item exists"}],
  )
  ctx.state.plan_md = "1. Read the schedule (D1, Q1). 2. Check H1 per feeder. PLAN-MARKER"
  ctx.state.inventory_md = "INVENTORY-MARKER 42 files; templates: /app/templates/feeder_schedule.xlsx"
  ctx.state.notebook = "## Facts\nNOTEBOOK-MARKER criteria Rev C governs"
  ctx.state.upsert_number({"id": "N1", "name": "F-01 design current", "value": 212.5, "unit": "A",
                           "formula": "kVA*1000/(sqrt3*V)", "source": "schedule.xlsx Sheet1!C4"})
  ctx.state.upsert_constraint({"id": "H1/F-01", "statement": "Ampacity F-01", "computed": 212.5, "limit": 230,
                               "unit": "A", "status": "pass", "hard": True})
  ctx.state.upsert_constraint({"id": "H1/F-02", "statement": "Ampacity F-02 RED-MARKER", "computed": 260,
                               "limit": 230, "unit": "A", "status": "fail", "hard": True})
  return ctx


def _ctx(tmp_path, *, filled=False, mcp=False, instruction="Size the feeders. Deliver /app/output/feeder_schedule.xlsx.",
         discipline="electrical", task_type="calculation", **knobs):
  servers = [{"name": "apps", "url": "http://127.0.0.1:8000/mcp/"}] if mcp else None
  ctx = fakes.make_ctx(tmp_path, instruction=instruction, mcp_servers=servers, **knobs)
  ctx.state.task_workdir = ctx.cfg.task_workdir
  if filled:
    _fill_contract(ctx, discipline, task_type)
  return ctx


KW = {
    "contract": {},
    "plan": {},
    "build": {},
    "deliverable_first": {"missing": ["/app/output/feeder_schedule.xlsx"]},
    "self_check": {"lint": "G1 [blocker] /app/output/feeder_schedule.xlsx | the deliverable does not exist"},
    "verify": {"lint": "G1 [major] /app/output/design_basis.md | heading missing LINT-MARKER"},
    "repair": {"fix_list": "G1 [blocker] /app/output/feeder_schedule.xlsx | Sheet1!D7 | value differs | fix: rerun"},
    "wrapup": {"words": 250},
    "freeze": {"missing": ["/app/output/design_basis.md"]},
    "master": {},
    "fallback": {},
}


def _all_prompts(ctx):
  out = {f"system:{role}": prompts.system_for(role, ctx) for role in prompts.ROLES}
  out.update({f"user:{step}": prompts.user_for(step, ctx, **KW[step]) for step in prompts.STEPS})
  return out


def _assert_clean(texts: dict, allow=()):
  for key, text in texts.items():
    assert isinstance(text, str) and text.strip(), key
    left = [m for m in re.findall(r"\{\{[A-Z][A-Z0-9_]*\}\}", text) if m not in allow]
    assert not left, f"{key}: unrendered {sorted(set(left))}"
    assert not re.search(r"^\[(needs|lacks|if|unless):", text, re.M), f"{key}: a gate tag was left in"
    assert "\n\n\n" not in text, f"{key}: blank lines pile up"


@pytest.fixture(autouse=True)
def _fresh_cache():
  prompts.clear_cache()
  yield
  prompts.clear_cache()


# ---------------------------------------------------------------- pack integrity


def test_pack_digests():
  names = sorted(p.name for p in PACK.glob("*.txt"))
  assert names == sorted(PACK_SHA256)
  for name, digest in PACK_SHA256.items():
    assert hashlib.sha256((PACK / name).read_bytes()).hexdigest() == digest, name


def test_pack_sha256sums_file_matches():
  lines = (PACK / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
  assert dict(reversed(line.split("  ", 1)) for line in lines) == PACK_SHA256


def test_pack_equals_the_build_spec():
  path = os.environ.get(SPEC_ENV, "")
  if not path or not os.path.isfile(path):
    pytest.skip(f"set {SPEC_ENV} to the build spec file to run this comparison")
  bodies = _extractor().extract(Path(path).read_bytes())
  assert sorted(f"{k}.txt" for k in bodies) == sorted(PACK_SHA256)
  for key, body in bodies.items():
    assert (PACK / f"{key}.txt").read_bytes() == body, key


def test_extractor_on_a_synthetic_spec():
  ex = _extractor()
  parts = ["# kit\n\n```\nnot a prompt\n```\n\n## 3. The prompt pack\n\n### 3.1 The master prompt\n\n"
           "#### System prompt\n\n```text\nMASTER {{WORKDIR}}\n\nline two  \n```\n\n"
           "#### First user turn\n\n```text\nGO {{TASK}}\n```\n\n### 3.2 Placeholders\n\ntext `{{TASK}}`\n\n"
           "### 3.3 The eight stage prompts\n\n"]
  for n in range(1, 9):
    parts.append(f"#### {n}. Stage {n}\n\n*When to use*\n\n**System prompt**\n```\nS{n} sys\n```\n\n"
                 f"**First user turn**\n```\nS{n} user\n\n{{{{TASK}}}}\n```\n\n---\n\n")
  parts.append("## 4. The dev loop\n\n```bash\nnot a prompt either\n```\n")
  bodies = ex.extract("".join(parts).encode())
  assert list(bodies) == ex.EXPECTED or sorted(bodies) == sorted(ex.EXPECTED)
  assert bodies["master_system"] == b"MASTER {{WORKDIR}}\n\nline two  \n"
  assert bodies["master_user"] == b"GO {{TASK}}\n"
  assert bodies["stage8_failure_log_user"] == b"S8 user\n\n{{TASK}}\n"
  with pytest.raises(ValueError):
    ex.extract(b"## 3. The prompt pack\n\n### 3.1 The master prompt\n#### System prompt\n```\nopen\n")
  with pytest.raises(ValueError):
    ex.extract(b"## 3. The prompt pack\n\nno prompts here\n")


def test_load_returns_pack_text_verbatim():
  for name in PACK_SHA256:
    stem = name[:-4]
    assert prompts.load(f"pack/{stem}").encode("utf-8") == (PACK / name).read_bytes()
    assert prompts.load(f"pack/{name}") == prompts.load(f"pack/{stem}")


# ---------------------------------------------------------------- loader


def test_load_caches_and_rejects_bad_names(tmp_path, monkeypatch):
  root = tmp_path / "p"
  (root / "roles").mkdir(parents=True)
  (root / "roles" / "x.md").write_text("first", encoding="utf-8")
  monkeypatch.setattr(prompts, "PROMPT_DIR", root)
  prompts.clear_cache()
  assert prompts.load("roles/x") == "first"
  (root / "roles" / "x.md").write_text("second", encoding="utf-8")
  assert prompts.load("roles/x") == "first"  # read once
  prompts.clear_cache()
  assert prompts.load("roles/x") == "second"
  for bad in ("roles/none", "../roles/x", "roles/../roles/x", "", "/etc/passwd"):
    with pytest.raises(FileNotFoundError):
      prompts.load(bad)
  assert prompts.load_optional("roles/none", "dflt") == "dflt"


def test_render_leaves_unknown_and_never_re_expands():
  text = "a {{ONE}} b {{TWO}} c {{ONE}} {lower} {{lower}} {{ SPACED }}"
  out = prompts.render_text(text, ONE="{{TWO}} {{ONE}} \\1 \\g<0> %s", THREE="unused")
  assert out == "a {{TWO}} {{ONE}} \\1 \\g<0> %s b {{TWO}} c {{TWO}} {{ONE}} \\1 \\g<0> %s {lower} {{lower}} {{ SPACED }}"
  assert prompts.render_text("{{A}}{{B}}", A=None, B=0) == "{{A}}0"


def test_render_by_name():
  out = prompts.render("pack/stage7_repair_user", FIX_LIST="1. gap {{LEDGER}}", LEDGER="/w/req.md", MINUTES_LEFT=12)
  assert out == "Repair these gaps.\n\n1. gap {{LEDGER}}\n\nLedger: /w/req.md. 12 minutes remain.\n"
  assert prompts.render("pack/stage1_inventory_user") == prompts.load("pack/stage1_inventory_user")


# ---------------------------------------------------------------- composition, all roles and steps


@pytest.mark.parametrize("filled", [False, True])
@pytest.mark.parametrize("mcp", [False, True])
@pytest.mark.parametrize("variant", ["router", "staged", "master"])
@pytest.mark.parametrize("surface", ["full", "bash"])
def test_everything_composes(tmp_path, filled, mcp, variant, surface):
  ctx = _ctx(tmp_path, filled=filled, mcp=mcp, prompt_variant=variant, tool_surface=surface)
  texts = _all_prompts(ctx)
  _assert_clean(texts)
  assert not [e for e in _events(ctx) if e.get("kind") == "prompt_error"]
  for key, text in texts.items():
    if key.startswith("system:"):
      assert len(text.split()) < 4500, (key, len(text.split()))
      assert not re.search(r"\b\d+ minutes (remain|are left)", text), f"{key}: a clock reading in a system prompt"


def _events(ctx):
  path = ctx.state.dir / "events.jsonl"
  if not path.is_file():
    return []
  return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_composes_without_any_hint_file(tmp_path, monkeypatch):
  root = tmp_path / "prompts"
  shutil.copytree(PACK, root / "pack")
  shutil.copytree(ROLES_DIR, root / "roles")
  monkeypatch.setattr(prompts, "PROMPT_DIR", root)
  prompts.clear_cache()
  ctx = _ctx(tmp_path, filled=True, mcp=True)
  texts = _all_prompts(ctx)
  _assert_clean(texts)
  assert "METHOD NOTES" not in texts["system:worker"]
  assert "Method notes" not in texts["user:plan"]
  assert not [e for e in _events(ctx) if e.get("kind") == "prompt_error"]


def test_never_raises_and_degrades(tmp_path, monkeypatch):
  ctx = _ctx(tmp_path, filled=True)
  assert prompts.system_for("no-such-role", ctx) == prompts.system_for("fallback", ctx)
  assert ctx.instruction in prompts.user_for("no-such-step", ctx)
  monkeypatch.setattr(prompts, "PROMPT_DIR", tmp_path / "empty")
  prompts.clear_cache()
  for role in prompts.ROLES:
    assert prompts.system_for(role, ctx).strip()
  assert "PASS" in prompts.system_for("verifier", ctx)
  for step in prompts.STEPS:
    assert prompts.user_for(step, ctx, **KW[step]).strip()
  assert ctx.instruction in prompts.user_for("build", ctx)
  assert [e for e in _events(ctx) if e.get("kind") == "prompt_error"]
  # a damaged state must not raise either
  prompts.clear_cache()
  monkeypatch.undo()
  ctx.state.contract = None
  ctx.state.ledger = None
  ctx.state.meta = None
  _assert_clean(_all_prompts(ctx))


def test_task_text_is_inserted_literally(tmp_path):
  ctx = _ctx(tmp_path, filled=True, instruction=TRAP_TASK)
  ctx.state.inventory_md = "inventory with {{TASK}} and {{INVENTORY}} inside"
  allow = ("{{TASK}}", "{{LEDGER}}", "{{WORKDIR}}", "{{UNKNOWN_THING}}", "{{INVENTORY}}")
  for step in ("contract", "build", "verify", "master", "fallback"):
    text = prompts.user_for(step, ctx, **KW[step])
    assert text.count(TRAP_TASK) == 1, step
    _assert_clean({step: text}, allow=allow)
  assert "inventory with {{TASK}} and {{INVENTORY}} inside" in prompts.user_for("contract", ctx)
  fresh_plan = prompts.user_for("plan", ctx, fresh=True)
  assert fresh_plan.count(TRAP_TASK) == 1
  repair = prompts.user_for("repair", ctx, fix_list="1. a gap quoting {{FIX_LIST}} and {{MINUTES_LEFT}}")
  assert "1. a gap quoting {{FIX_LIST}} and {{MINUTES_LEFT}}" in repair


def test_pack_text_is_composed_unedited(tmp_path):
  ctx = _ctx(tmp_path, filled=True)
  values = prompts._system_values(ctx)  # pylint: disable=protected-access

  def stage(name):
    return prompts.render_text(prompts.load(name), **values).strip()

  explorer = prompts.system_for("explorer", ctx)
  assert stage("pack/stage2_requirements_system") in explorer
  assert stage("pack/stage3_planning_system") in explorer
  assert explorer.index("PART 1 OF 2") < explorer.index("PART 2 OF 2") < explorer.index("HARNESS ADDENDUM")
  worker = prompts.system_for("worker", ctx)
  assert stage("pack/stage4_calculation_system") in worker
  assert stage("pack/stage5_writing_system") in worker
  assert worker.index("HARNESS ADDENDUM") < worker.index("===== TOOLS") < worker.index("METHOD NOTES")
  verifier = prompts.system_for("verifier", ctx)
  assert verifier.startswith(stage("pack/stage6_review_system"))
  master = prompts.system_for("master", ctx)
  full = stage("pack/master_system")
  assert master.startswith(full[:full.rindex("\n\nPlaceholders: ")])
  assert "Placeholders:" not in master
  assert f"{ctx.cfg.task_workdir}/requirements.md" in explorer
  assert ctx.workdir in worker
  repair = prompts.user_for("repair", ctx, fix_list="1. x")
  assert stage("pack/stage7_repair_system") in repair
  self_check = prompts.user_for("self_check", ctx)
  assert "Run these checks in order and report each as pass or fail with evidence" in self_check


def test_addenda_open_with_the_precedence_line():
  for role in ("explorer", "worker", "verifier", "master"):
    first = prompts.load(f"roles/{role}_addendum").split("\n", 1)[0]
    assert first.startswith("Where this addendum and the text above differ on mechanics"), role
    assert first.rstrip().endswith("this addendum governs."), role


def test_system_prompt_is_stable_within_a_task(tmp_path, monkeypatch):
  ctx = _ctx(tmp_path, filled=True, mcp=True)
  before = {role: prompts.system_for(role, ctx) for role in prompts.ROLES}
  monkeypatch.setattr(ctx.clock, "minutes_left", lambda: 7)
  monkeypatch.setattr(ctx.clock, "left", lambda: 420.0)
  ctx.state.notebook = "changed"
  ctx.state.plan_md = "changed"
  ctx.state.upsert_number({"id": "N9", "value": 1})
  assert {role: prompts.system_for(role, ctx) for role in prompts.ROLES} == before
  assert "7 minutes remain" in prompts.user_for("build", ctx)


# ---------------------------------------------------------------- budgets


def _words(text):
  return len(text.split())


def test_size_budgets(tmp_path):
  worst = 0
  for discipline in prompts.DISCIPLINES:
    for task_type in ("calculation", "memo", "model", "drawing", "review", "mixed"):
      ctx = _ctx(tmp_path / f"{discipline}-{task_type}", filled=True, mcp=True, discipline=discipline,
                 task_type=task_type)
      for role in prompts.ROLES:
        n = _words(prompts.system_for(role, ctx))
        worst = max(worst, n)
        assert n < 4500, (role, discipline, task_type, n)
  assert worst > 1500  # the hint blocks really are in there
  ctx = _ctx(tmp_path / "plain", filled=True, mcp=True)
  values = prompts._system_values(ctx)  # pylint: disable=protected-access
  for role in ("explorer", "worker", "verifier", "master"):
    tools = prompts.available_tools(role, ctx)
    addendum = prompts._fill(prompts.load(f"roles/{role}_addendum"), values, tools)  # pylint: disable=protected-access
    assert _words(addendum) <= 495, (role, _words(addendum))
    guide = prompts._tool_guide(role, ctx, values, tools)  # pylint: disable=protected-access
    assert _words(guide) <= 710, (role, _words(guide))
  assert 200 <= _words(prompts.system_for("fallback", ctx)) <= 300
  assert _words(prompts.load("hints/general")) <= 300
  bash = _ctx(tmp_path / "bash", filled=True, tool_surface="bash")
  assert _words(prompts._tool_guide("worker", bash, values, prompts.available_tools("worker", bash))) <= 400  # pylint: disable=protected-access


# ---------------------------------------------------------------- tools named in the prompts


def _architecture_tools():
  text = (ROOT / "docs" / "ARCHITECTURE.md").read_text(encoding="utf-8")
  names = set()
  for line in text.splitlines():
    cells = [c.strip() for c in line.split("|")]
    if len(cells) >= 4 and re.fullmatch(r"`[a-z_]+\.py`", cells[1]) and cells[1] != "`__init__.py`":
      names.update(re.findall(r"`([a-z_]+)`", cells[2]))
  return names


def _backticked(text):
  return set(re.findall(r"`([a-z][a-z0-9_]*)`", text))


def test_tool_names_in_the_prompts_exist():
  tools = _architecture_tools()
  assert {"bash", "python_run", "read_any", "write_deliverable", "ledger_constraint", "call_tool"} <= tools
  # check_deliverable (writers.py) is a real tool the architecture table does not list yet
  assert tools | {"check_deliverable"} == set(prompts.TOOL_ACCESS)
  tools = set(prompts.TOOL_ACCESS)
  mentioned = set()
  for path in sorted(ROLES_DIR.glob("*.md")) + [HINTS_DIR / "general.md"]:
    words = _backticked(path.read_text(encoding="utf-8"))
    unknown = words - tools - NOT_TOOLS
    assert not unknown, f"{path.name}: backticked words that are neither tools nor known parameters: {unknown}"
    mentioned |= words & tools
    gated = set()
    for kind, names in re.findall(r"\[(needs|lacks):\s*([a-z0-9_,\s]+)\]", path.read_text(encoding="utf-8")):
      del kind
      gated |= {n.strip() for n in names.split(",") if n.strip()}
    assert gated <= tools, f"{path.name}: gate names an unknown tool {gated - tools}"
  assert mentioned == tools, f"tools never explained: {tools - mentioned}"
  guide = _backticked((ROLES_DIR / "tool_guide.md").read_text(encoding="utf-8")) & tools
  assert tools - guide <= {"submit_contract", "submit_plan"}
  bash_guide = (ROLES_DIR / "tool_guide_bash.md").read_text(encoding="utf-8")
  assert {"bash", "read_file", "write_file"} <= _backticked(bash_guide)


def _real_ctx(tmp_path, **kw):
  from harness import tools as tools_pkg  # pylint: disable=import-outside-toplevel
  ctx = _ctx(tmp_path, **kw)
  ctx.tools = tools_pkg.build_registry(ctx)
  return ctx


def test_prompts_against_the_real_registry(tmp_path):
  """The role texts are checked against the tools the harness really builds:
  every backticked tool exists, every backticked parameter is a parameter of
  some real tool, and every prompt composes cleanly on the real registry."""
  ctx = _real_ctx(tmp_path / "full", filled=True, mcp=True)
  real = set(ctx.tools.names())
  assert real == set(prompts.TOOL_ACCESS), real ^ set(prompts.TOOL_ACCESS)
  for name in real:
    assert ctx.tools.get(name).access == prompts.TOOL_ACCESS[name], name
  parameters = set()
  for name in real:
    parameters |= set((ctx.tools.get(name).parameters or {}).get("properties") or {})
  for path in sorted(ROLES_DIR.glob("*.md")) + [HINTS_DIR / "general.md"]:
    text = path.read_text(encoding="utf-8")
    words = _backticked(text)
    assert not words - real - NOT_TOOLS, (path.name, words - real - NOT_TOOLS)
    loose = (words & NOT_TOOLS) - NESTED_KEYS - parameters
    assert not loose, f"{path.name}: backticked parameters no real tool has: {loose}"
    for call in re.findall(r"`T\.([a-z_]+)", text):
      from harness.runtime import task_io  # pylint: disable=import-outside-toplevel
      assert call == "write_" or hasattr(task_io, call), (path.name, call)
  # what the guide says of single tools, against their schemas
  props = lambda name: set(ctx.tools.get(name).parameters["properties"])  # noqa: E731
  assert {"pages", "sheet", "cells", "layer", "member", "query", "start"} <= props("read_any")
  assert {"content", "spec", "from_local", "template", "force"} <= props("write_deliverable")
  assert {"layout_from"} <= props("make_zip") and {"path"} <= props("inventory")
  assert {"id", "item", "computed", "status", "rows"} <= props("ledger_constraint")
  for surface, mcp in (("full", True), ("full", False), ("bash", True)):
    for variant in ("router", "staged", "master"):
      live = _real_ctx(tmp_path / f"{surface}-{mcp}-{variant}", filled=True, mcp=mcp, tool_surface=surface,
                       prompt_variant=variant)
      _assert_clean(_all_prompts(live))
      for role in prompts.ROLES:
        assert prompts.available_tools(role, live) == {s.name for s in live.tools.for_role(role)}
  worker = prompts.system_for("worker", ctx)
  verifier = prompts.system_for("verifier", ctx)
  assert "`check_deliverable`: reads" in worker and "`check_deliverable`: reads" in verifier
  assert "`write_deliverable` creates" not in verifier and "`notebook`:" not in verifier
  assert _words(worker) < 4500


def test_available_tools_by_role_and_surface(tmp_path):
  ctx = _ctx(tmp_path)
  worker = prompts.available_tools("worker", ctx)
  assert {"python_run", "write_deliverable", "notebook", "view_image"} <= worker
  assert not worker & set(prompts.MCP_TOOLS)
  verifier = prompts.available_tools("verifier", ctx)
  assert "python_run" in verifier and not verifier & {"write_file", "write_deliverable", "make_zip", "notebook"}
  assert "write_deliverable" not in prompts.available_tools("explorer", ctx)
  assert prompts.available_tools("worker", _ctx(tmp_path / "b", tool_surface="bash")) == {"bash", "read_file", "write_file"}
  assert prompts.available_tools("verifier", _ctx(tmp_path / "c", tool_surface="bash")) == {"bash", "read_file"}
  assert "call_tool" in prompts.available_tools("worker", _ctx(tmp_path / "d", mcp=True))
  assert "view_image" not in prompts.available_tools("worker", _ctx(tmp_path / "e", vision=False))

  class NoVision:
    supports_vision = False
  blind = _ctx(tmp_path / "f")
  blind.model = NoVision()
  assert "view_image" not in prompts.available_tools("worker", blind)

  async def handler(ctx, args):
    del ctx, args
    return ""
  real = _ctx(tmp_path / "g", mcp=True)
  for name, access in (("bash", tooling.READ), ("python_run", tooling.COMPUTE), ("read_any", tooling.READ),
                       ("write_deliverable", tooling.WRITE), ("notebook", tooling.MEMORY)):
    real.tools.add(tooling.ToolSpec(name, "d", tooling.params(), handler, access=access))
  assert prompts.available_tools("worker", real) == {"bash", "python_run", "read_any", "write_deliverable", "notebook"}
  assert prompts.available_tools("verifier", real) == {"bash", "python_run", "read_any"}
  guide = prompts.system_for("worker", real)
  assert "`view_image`" not in guide and "`call_tool`" not in guide and "`make_zip` builds" not in guide
  assert "`write_deliverable` creates" in guide


def test_tool_guide_follows_the_role(tmp_path):
  ctx = _ctx(tmp_path, filled=True)
  worker, explorer, verifier = (prompts.system_for(r, ctx) for r in ("worker", "explorer", "verifier"))
  for text in (worker, explorer, verifier):
    assert "`python_run`" in text and "`read_any`" in text and "`find_in_docs`" in text
    assert "Never re-list" in text
    assert "`call_tool`" not in text and "(MCP)" not in text
  assert "`write_deliverable` creates" in worker and "`make_zip` builds" in worker and "`notebook`:" in worker
  assert "`write_deliverable`" not in explorer and "`make_zip`" not in explorer
  assert "`notebook`:" in explorer
  for word in ("`write_deliverable`", "`make_zip`", "`notebook`", "`ledger_number`", "`write_file`", "T.publish(local"):
    assert word not in verifier, word
  assert "T.publish" in worker
  with_apps = _ctx(tmp_path / "apps", filled=True, mcp=True)
  assert "`call_tool`" in prompts.system_for("worker", with_apps)
  assert "THROUGH the application" in prompts.system_for("worker", with_apps)
  assert "THROUGH the application" not in prompts.system_for("verifier", with_apps)
  assert "`view_image`" not in prompts.system_for("worker", _ctx(tmp_path / "nv", vision=False))


def test_bash_surface_uses_the_bash_guide(tmp_path):
  ctx = _ctx(tmp_path, filled=True, tool_surface="bash")
  for role in ("explorer", "worker", "verifier", "master"):
    text = prompts.system_for(role, ctx)
    count = "three" if role in ("worker", "master") else "two"
    assert f"You have {count} tools only" in text, role
    assert "[needs" not in text and "[lacks" not in text, role
    assert "Two machines." not in text, role
  assert "`write_file`: creates" in prompts.system_for("worker", ctx)
  assert "`write_file`: creates" not in prompts.system_for("verifier", ctx)
  contract = prompts.user_for("contract", ctx)
  assert "Reply with the contract and nothing else" in contract and "Call `submit_contract`" not in contract
  assert "replying with the plan as markdown" in prompts.user_for("plan", ctx)
  full = _ctx(tmp_path / "full", filled=True)
  assert "Call `submit_contract`" in prompts.user_for("contract", full)
  assert "calling `submit_plan`" in prompts.user_for("plan", full)


# ---------------------------------------------------------------- hint routing


@pytest.fixture
def marked_hints(tmp_path, monkeypatch):
  """A copy of the prompt tree whose hint files hold one marker word each."""
  root = tmp_path / "prompts"
  shutil.copytree(PACK, root / "pack")
  shutil.copytree(ROLES_DIR, root / "roles")
  (root / "hints").mkdir()
  names = ["general", *prompts.DISCIPLINES, "type_calculation", "type_memo", "type_model", "type_review", "type_world"]
  for name in names:
    (root / "hints" / f"{name}.md").write_text(f"# {name}\nHINT<{name}>\n", encoding="utf-8")
  monkeypatch.setattr(prompts, "PROMPT_DIR", root)
  prompts.clear_cache()
  return names


def _marks(text):
  return sorted(re.findall(r"HINT<([a-z_]+)>", text))


def test_hint_routing(tmp_path, marked_hints):
  del marked_hints
  ctx = _ctx(tmp_path / "a", filled=True, discipline="electrical", task_type="calculation")
  assert _marks(prompts.system_for("worker", ctx)) == ["electrical", "general", "type_calculation"]
  assert _marks(prompts.system_for("verifier", ctx)) == ["electrical"]
  assert _marks(prompts.system_for("explorer", ctx)) == ["general"]
  assert _marks(prompts.system_for("master", ctx)) == ["general"]
  assert _marks(prompts.system_for("fallback", ctx)) == []
  assert _marks(prompts.user_for("plan", ctx)) == ["electrical", "type_calculation"]
  for step in prompts.STEPS:
    if step != "plan":
      assert _marks(prompts.user_for(step, ctx, **KW[step])) == [], step

  world = _ctx(tmp_path / "b", filled=True, mcp=True, discipline="mechanical", task_type="mixed")
  assert _marks(prompts.system_for("worker", world)) == [
      "general", "mechanical", "type_calculation", "type_memo", "type_world"]
  assert _marks(prompts.system_for("explorer", world)) == ["general", "type_world"]
  assert _marks(prompts.system_for("master", world)) == ["general", "type_world"]
  assert _marks(prompts.system_for("verifier", world)) == ["mechanical"]

  for task_type, expected in (("memo", "type_memo"), ("model", "type_model"), ("drawing", "type_model"),
                              ("review", "type_review")):
    c = _ctx(tmp_path / task_type, filled=True, discipline="civil", task_type=task_type)
    assert _marks(prompts.system_for("worker", c)) == sorted(["civil", "general", expected])

  unknown = _ctx(tmp_path / "u", filled=True, discipline="unknown", task_type="unknown")
  assert _marks(prompts.system_for("worker", unknown)) == ["general"]
  assert _marks(prompts.user_for("plan", unknown)) == []
  odd = _ctx(tmp_path / "o", filled=True, discipline="Structural ", task_type="../../etc/passwd")
  assert _marks(prompts.system_for("worker", odd)) == ["general", "structural"]
  empty = _ctx(tmp_path / "e")
  assert _marks(prompts.system_for("worker", empty)) == ["general"]

  staged = _ctx(tmp_path / "s", filled=True, mcp=True, prompt_variant="staged")
  for role in prompts.ROLES:
    assert _marks(prompts.system_for(role, staged)) == [], role
    assert "METHOD NOTES" not in prompts.system_for(role, staged)
  assert _marks(prompts.user_for("plan", staged)) == []


def test_a_runaway_hint_file_is_capped(tmp_path, marked_hints, monkeypatch):
  del marked_hints
  (prompts.PROMPT_DIR / "hints" / "electrical.md").write_text(
      "\n".join(f"line {i} " + "word " * 20 for i in range(2000)), encoding="utf-8")
  prompts.clear_cache()
  ctx = _ctx(tmp_path / "a", filled=True)
  text = prompts.system_for("worker", ctx)
  assert "line 0 " in text and "line 1999 " not in text
  assert _words(text) < 4500


# ---------------------------------------------------------------- user turns


def test_contract_turn(tmp_path):
  ctx = _ctx(tmp_path, filled=False)
  ctx.state.inventory_md = "INVENTORY-MARKER"
  text = prompts.user_for("contract", ctx, budget=17)
  ledger = f"{ctx.cfg.task_workdir}/requirements.md"
  assert text.startswith(f"Extract the requirements for the task below into {ledger}.")
  assert "Inventory report:\nINVENTORY-MARKER" in text and f"Task:\n{ctx.instruction}" in text
  assert "17 minutes" in text and "`submit_contract`" in text
  # the harness files the ledger from the accepted contract: the explorer writes no file, and submits first
  assert f"Do not write {ledger}" in text and "1. Call `submit_contract`" in text
  assert "Write the requirement ledger" not in text
  for key in ('"task_type"', '"deliverables"', '"required_contents"', '"layout"', '"grading_surface"',
              '"requirements"', '"hard_constraints"', '"objective"', '"baseline"', '"ambiguities"',
              '"app_actions"', '"notes"'):
    assert key in text, key
  ctx.state.inventory_md = ""
  assert "no inventory was built" in prompts.user_for("contract", ctx)


def test_plan_turn_continues_or_restarts(tmp_path):
  ctx = _ctx(tmp_path, filled=True)
  ctx.convos["explorer"] = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]
  text = prompts.user_for("plan", ctx)
  assert text.startswith("Plan the execution for the task below.")
  assert ctx.instruction not in text and "first request above" in text
  assert "naive compliant baseline" in text and "objective" in text and "`submit_plan`" in text
  assert "The contract is stored" in text
  assert "replaces the row-by-row format" in text and "about 1500 words" in text
  assert "/app/output/feeder_schedule.xlsx" not in text  # the contract is already in the conversation
  ctx.convos.clear()
  fresh = prompts.user_for("plan", ctx)
  assert ctx.instruction in fresh and "/app/output/feeder_schedule.xlsx" in fresh
  assert prompts.user_for("plan", ctx, fresh=False).count(ctx.instruction) == 0


def test_build_turn(tmp_path):
  ctx = _ctx(tmp_path, filled=True)
  text = prompts.user_for("build", ctx, until=ctx.clock.left() - 1800)
  assert text.count(ctx.instruction) == 1
  for marker in ("/app/output/feeder_schedule.xlsx", "/app/output/design_basis.md", "H1", "PLAN-MARKER",
                 "INVENTORY-MARKER", "NOTEBOOK-MARKER", "minutes remain", "Deliverable first.",
                 f"{ctx.cfg.task_workdir}/requirements.md"):
    assert marker in text, marker
  assert re.search(r"budget is (29|30) minutes", text)
  assert "Off-limits" not in text
  ctx.state.meta["infra_dirs"] = ["/app/tools", "/srv/apps_data"]
  assert "Off-limits folders" in prompts.user_for("build", ctx)
  assert "/app/tools, /srv/apps_data" in prompts.user_for("build", ctx)
  for step in ("master", "fallback", "verify"):
    assert "/app/tools, /srv/apps_data" in prompts.user_for(step, ctx, **KW[step]), step
  off = _ctx(tmp_path / "off", filled=True, deliverable_first=False)
  assert "Deliverable first." not in prompts.user_for("build", off)
  # the clock is the last line, after the stable brief, contract, plan and inventory (prompt cache)
  assert text.rstrip().splitlines()[-1].startswith(prompts._minutes_left(ctx) + " minutes remain")  # pylint: disable=protected-access
  # mode="repair": the same context, without the instructions to build
  reopened = prompts.user_for("build", ctx, mode="repair")
  for marker in (ctx.instruction, "/app/output/feeder_schedule.xlsx", "PLAN-MARKER", "do not rebuild them"):
    assert marker in reopened, marker
  for marker in ("Run the calculation blocks", "Deliverable first.", "optimisation pass is done", "minutes remain"):
    assert marker not in reopened, marker
  _assert_clean({"reopened": reopened})
  bare = _ctx(tmp_path / "bare")
  text = prompts.user_for("build", bare)
  assert "none was stored" in text and "NOTEBOOK" not in text and "no inventory was built" in text


def test_long_inputs_are_clipped(tmp_path):
  ctx = _ctx(tmp_path, filled=True)
  ctx.state.inventory_md = "\n".join(f"/app/project/file_{i}.pdf 12 pages" for i in range(4000))
  ctx.state.plan_md = "step " * 20000
  assert len(prompts.user_for("build", ctx)) < 40000
  assert len(prompts.user_for("contract", ctx)) < 40000
  assert "call the inventory tool" in prompts.user_for("build", ctx)


def test_reminder_turns(tmp_path):
  ctx = _ctx(tmp_path, filled=True)
  text = prompts.user_for("deliverable_first", ctx, missing=["/app/output/a.xlsx", "/app/output/b.md"])
  assert "- /app/output/a.xlsx\n- /app/output/b.md" in text and "do not exist yet" in text
  assert ctx.instruction not in text and len(text.split()) < 160
  none = prompts.user_for("deliverable_first", ctx)
  assert "do not exist yet" not in none and "exists at its exact path" in none
  freeze = prompts.user_for("freeze", ctx, missing=["/app/output/b.md"], words=180)
  assert "Freeze the scope" in freeze and "- /app/output/b.md" in freeze and "180 words" in freeze
  assert "Not on disk yet" not in prompts.user_for("freeze", ctx)
  check = prompts.user_for("self_check", ctx, lint="LINT-MARKER", fresh=False)
  assert "LINT-MARKER" in check and "RED-MARKER" in check and "PASS" in check
  assert "deliverable | location | problem | fix" in check and ctx.instruction not in check
  assert ctx.instruction in prompts.user_for("self_check", ctx, fresh=True)


def test_verify_turn_has_no_author_reasoning(tmp_path):
  ctx = _ctx(tmp_path, filled=True)
  ctx.state.meta["worker_summary"] = "SUMMARY-MARKER"
  text = prompts.user_for("verify", ctx, lint="G1 [major] LINT-MARKER", deliverables=["/app/output/x.csv"])
  # the stable brief and contract open the turn (prompt cache); the verbatim request follows them
  assert text.startswith("===== TASK BRIEF (verbatim) =====\n" + ctx.instruction + "\n\n===== CONTRACT =====")
  assert f"Review the deliverables for the task below against {ctx.cfg.task_workdir}/requirements.md." in text
  assert text.index("minutes remain") > text.index("===== CONTRACT =====")
  assert text.count(ctx.instruction) == 1
  for marker in ("LINT-MARKER", "- /app/output/x.csv", "H1/F-02", "RED-MARKER", "F-01 design current", "H1"):
    assert marker in text, marker
  for marker in ("NOTEBOOK-MARKER", "PLAN-MARKER", "SUMMARY-MARKER"):
    assert marker not in text, marker
  default = prompts.user_for("verify", ctx)
  assert "- /app/output/feeder_schedule.xlsx" in default and "- /app/output/design_basis.md" in default
  assert "The programmatic checks reported nothing." in default
  bare = prompts.user_for("verify", _ctx(tmp_path / "bare"))
  assert "take the deliverable paths from the brief" in bare and "recorded no ledger rows" in bare


def test_repair_turn(tmp_path):
  ctx = _ctx(tmp_path, filled=True)
  ctx.convos["worker"] = [{"role": "system", "content": "s"}]
  text = prompts.user_for("repair", ctx, fix_list="G1 [blocker] /app/output/a.xlsx | B2 | wrong | fix: rerun")
  assert "Repair these gaps.\n\nG1 [blocker] /app/output/a.xlsx | B2 | wrong | fix: rerun\n\nLedger: " in text
  assert "Recompute rather than adjust" in text and "minutes remain" in text
  assert text.index("Recompute rather than adjust") < text.index("Repair these gaps.")
  assert ctx.instruction not in text
  issues = [
      {"id": "G1", "severity": "blocker", "deliverable": "/app/output/a.xlsx", "location": "Sheet1!B2",
       "problem": "value 12 differs from recomputed 14", "fix": "rerun the script", "source": "verifier"},
      {"id": "G2", "severity": "minor", "deliverable": "", "location": "", "problem": "heading missing", "fix": ""},
      "a plain text gap",
  ]
  listed = prompts.user_for("repair", ctx, fix_list=issues)
  assert "G1. [blocker] /app/output/a.xlsx | Sheet1!B2 | value 12 differs from recomputed 14 | fix: rerun the script" in listed
  assert "G2. [minor] heading missing" in listed and "3. a plain text gap" in listed
  ctx.state.issues = issues[:1]
  assert "value 12 differs" in prompts.user_for("repair", ctx)
  ctx.state.issues = []
  assert "(no gaps were listed)" in prompts.user_for("repair", ctx)
  ctx.convos.clear()
  assert ctx.instruction in prompts.user_for("repair", ctx, fix_list="1. x")


def test_wrapup_turn(tmp_path):
  ctx = _ctx(tmp_path, filled=True)
  ctx.state.deliverable_status = {
      "/app/output/feeder_schedule.xlsx": {"exists": True, "size": 8123, "parsed_ok": True},
      "/app/output/design_basis.md": {"exists": False},
  }
  text = prompts.user_for("wrapup", ctx, words=220)
  assert "220 words" in text and "final message" in text and "judge" in text
  assert "- /app/output/feeder_schedule.xlsx (present, 8123 bytes)" in text
  assert "- /app/output/design_basis.md (MISSING)" in text
  assert "H1/F-02" in text and "RED-MARKER" in text and "H1/F-01" not in text
  assert "no more tool calls" in text
  default = prompts.user_for("wrapup", ctx)
  assert f"{ctx.cfg.final_message_words} words" in default
  given = prompts.user_for("wrapup", ctx, deliverables="- /x/y.pdf (present)", red_rows="- H9 open ROW-MARKER")
  assert "- /x/y.pdf (present)" in given and "ROW-MARKER" in given and "RED-MARKER" not in given
  listed = prompts.user_for("wrapup", ctx, deliverables={"/x/z.csv": {"exists": True, "size": 5}}, red_rows=[])
  assert "- /x/z.csv (present, 5 bytes)" in listed and "not passing" not in listed
  bare = prompts.user_for("wrapup", _ctx(tmp_path / "bare"))
  assert "Deliverables as last checked" not in bare and "not passing" not in bare


def test_master_and_fallback_turns(tmp_path):
  ctx = _ctx(tmp_path, filled=True)
  master = prompts.user_for("master", ctx, budget="300 minutes")
  assert master.startswith("Run the full loop on the task below")
  assert "This stage's budget is 300 minutes." in master and f"Write the ledger to {ctx.cfg.task_workdir}/requirements.md." in master
  assert master.count(ctx.instruction) == 1 and "INVENTORY-MARKER" in master
  system = prompts.system_for("master", ctx)
  assert "There is no done tool" in system and "Phase 7 is done by the harness" in system
  fallback = prompts.user_for("fallback", ctx)
  assert fallback.count(ctx.instruction) == 1 and "/app/output/feeder_schedule.xlsx" in fallback
  assert "minutes remain" in fallback
  system = prompts.system_for("fallback", ctx)
  assert "exact path" in system and "Reply without a tool call" in system and ctx.cfg.task_workdir in system


def test_untimed_task(tmp_path):
  ctx = fakes.make_ctx(tmp_path, timeout_sec=None)
  assert "unlimited minutes remain" in prompts.user_for("build", ctx)
  assert "budget is not limited" in prompts.user_for("build", ctx)
  _assert_clean(_all_prompts(ctx))


def test_ledger_path_follows_the_task_workdir(tmp_path):
  ctx = fakes.make_ctx(tmp_path)
  ctx.state.task_workdir = "/var/tmp/harness-notes/"
  assert "/var/tmp/harness-notes/requirements.md" in prompts.user_for("contract", ctx)
  assert "under /var/tmp/harness-notes in the task container" in prompts.system_for("worker", ctx)
  ctx.state.task_workdir = ""
  assert f"{ctx.cfg.task_workdir}/requirements.md" in prompts.user_for("contract", ctx)


def test_real_ledger_renderers_are_used_when_present(tmp_path):
  ledger = pytest.importorskip("harness.tools.ledger")
  if not hasattr(ledger, "render_contract"):
    pytest.skip("ledger.render_contract has not landed")
  ctx = _ctx(tmp_path, filled=True)
  text = prompts.user_for("build", ctx)
  assert ledger.render_contract(ctx.state.contract, prompts.CONTRACT_CHARS).strip() in text
  assert ledger.render_ledger(ctx.state.ledger, prompts.LEDGER_CHARS).strip() in prompts.user_for("verify", ctx)


def test_json_fallback_when_the_ledger_module_is_absent(tmp_path, monkeypatch):
  monkeypatch.setattr(prompts, "_ledger_module", lambda: None)
  ctx = _ctx(tmp_path, filled=True)
  build = prompts.user_for("build", ctx)
  assert '"path": "/app/output/feeder_schedule.xlsx"' in build
  assert '"id": "H1/F-02"' in prompts.user_for("verify", ctx)

  class Broken:
    @staticmethod
    def render_contract(*args, **kw):
      raise RuntimeError("boom")
    render_ledger = render_contract
  monkeypatch.setattr(prompts, "_ledger_module", lambda: Broken)
  assert '"path": "/app/output/feeder_schedule.xlsx"' in prompts.user_for("build", ctx)


def test_inventory_digest_is_rendered_to_size_from_the_probe_data(tmp_path, monkeypatch):
  from harness.tools import inventory  # pylint: disable=import-outside-toplevel
  ctx = _ctx(tmp_path, filled=True)
  ctx.state.inventory_md = "STORED-REPORT " * 2000
  clipped = prompts.user_for("build", ctx)
  assert "STORED-REPORT" in clipped and "characters cut" in clipped  # no probe data: the stored report, clipped
  calls = []

  def fake(inv, max_chars):
    calls.append((inv, max_chars))
    return "RENDERED-DIGEST"
  monkeypatch.setattr(inventory, "render_inventory", fake)
  ctx.state.meta["inventory"] = {"workdir": "/app", "n_files": 3}
  text = prompts.user_for("build", ctx)
  assert "RENDERED-DIGEST" in text and "STORED-REPORT" not in text
  assert calls[-1] == (ctx.state.meta["inventory"], prompts.INVENTORY_DIGEST_CHARS)
  assert "RENDERED-DIGEST" in prompts.user_for("fallback", ctx)

  def broken(inv, max_chars):
    raise RuntimeError("boom")
  monkeypatch.setattr(inventory, "render_inventory", broken)
  assert "STORED-REPORT" in prompts.user_for("build", ctx)  # degrades to the clipped report


def test_world_notes_need_the_application_tools(tmp_path):
  with_apps = _ctx(tmp_path / "a", filled=True, mcp=True)
  assert "Project-application" in prompts.system_for("worker", with_apps)
  bash = _ctx(tmp_path / "b", filled=True, mcp=True, tool_surface="bash")
  for role in ("explorer", "worker", "master"):
    assert "Project-application" not in prompts.system_for(role, bash), role


def test_review_replies_are_told_not_to_list_the_checks(tmp_path):
  ctx = _ctx(tmp_path, filled=True)
  verifier = prompts.system_for("verifier", ctx)
  assert "do not report them one by one" in verifier and "the single word PASS and nothing else" in verifier
  assert '"The ledger" in the text above is the CONTRACT' in verifier
  ctx.convos["worker"] = [{"role": "system", "content": "s"}]
  assert "Do not report the checks one by one" in prompts.user_for("self_check", ctx)
  worker = prompts.system_for("worker", ctx)
  assert "the length limit stated in that request is the one that counts" in worker
