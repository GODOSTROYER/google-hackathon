# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""Phase 1, contract: the explorer reads the brief and the files and submits the
task contract (deliverable paths exactly as written, requirements, hard
constraints, objective).

Success is a contract with at least one deliverable. When the model never
calls ``submit_contract`` the phase falls back, in order, to (1) a JSON
contract found in the reply text, (2) one short follow-up turn asking only for
the contract, (3) a heuristic contract built from the paths the brief names.
Whatever happens, a structurally valid contract is left in ``state.contract``
and ``session.final_message`` gets a provisional line naming the deliverable
paths, so a crash later still tells the grader where the files are.
"""

from __future__ import annotations

import json
import posixpath
import re

import taskbridge

from harness import state as state_mod
from harness.phases import common
from harness.phases.common import PhaseResult

KINDS = ("file", "zip", "dir", "app_record")
# folder names that usually hold what a task asks to be produced
OUTPUT_FOLDERS = ("output", "outputs", "out", "deliverable", "deliverables", "submission", "submissions",
                  "result", "results", "answer", "answers")
_OUTPUT_VERBS = re.compile(
    r"\b(creat|writ|sav|produc|deliver|submit|generat|output|export|issu|provid|prepar|plac|put|stor|updat|"
    r"revis|amend|fill|complet|populat|append|edit|modif|draft|compil|return)\w*", re.I)
_SENTENCE_BREAK = re.compile(r"(?<=[.!?;:])\s+|\n+")
# extensions a bare `name.ext` in backticks must carry to be read as a file (a
# dotted identifier such as a function name is not one)
FILE_EXTENSIONS = frozenset((
    "txt md rst csv tsv json jsonl yaml yml xml html htm pdf doc docx odt rtf xls xlsx xlsm ods ppt pptx tex bib "
    "log dat ini toml cfg conf sql db sqlite parquet h5 hdf5 npy npz mat pkl zip tar gz tgz 7z png jpg jpeg gif "
    "bmp tif tiff svg webp dxf dwg ifc step stp iges igs stl obj 3mf brep fcstd scad glb gltf ply las e57 shp "
    "gpkg geojson kml kmz gcode nc inp out net cir sp sch brd kicad_sch kicad_pcb gbr drl bom py ipynb m r jl sh "
    "js ts c h cpp hpp java rs go f f90 mp4 wav").split())
_ABS_PATH = re.compile(r"(?<![\w.:/~-])(/(?:[\w.+@%~-]+/)*[\w.+@%~-]+/?)")
_TICKED = re.compile(r"`([^`\n]{1,200})`")
_FILE_NAME = re.compile(r"^[\w.+@%~-]+(?:/[\w.+@%~-]+)*\.[A-Za-z0-9]{1,8}$")
MAX_CANDIDATES = 16


def has_deliverables(ctx) -> bool:
  return bool(ctx.state.deliverable_paths())


# ---------------------------------------------------------------------------
# adopting a contract object that did not come through submit_contract
# ---------------------------------------------------------------------------
def find_json(text: str):
  """A JSON object found in model text (the ledger module's parser when present)."""
  ledger = common.optional("tools.ledger")
  if ledger is not None:
    try:
      return ledger.extract_json(text)
    except Exception:  # pylint: disable=broad-exception-caught
      pass
  text = str(text or "")
  candidates = [m.group(1) for m in re.finditer(r"```[A-Za-z0-9_+-]*\s*\n(.*?)```", text, re.S)]
  first, last = text.find("{"), text.rfind("}")
  if 0 <= first < last:
    candidates.append(text[first:last + 1])
  candidates.append(text)
  for cand in sorted(candidates, key=len, reverse=True):
    try:
      obj = json.loads(cand)
    except (TypeError, ValueError):
      continue
    if isinstance(obj, (dict, list)):
      return obj
  return None


def _format_of(path: str) -> str:
  name = posixpath.basename(path.rstrip("/"))
  return name.rsplit(".", 1)[1].lower() if "." in name[1:] else ""


def _kind_of(path: str, declared: str = "") -> str:
  declared = str(declared or "").lower()
  if declared in KINDS:
    return declared
  if path.endswith("/") or not _format_of(path):
    return "dir"
  return "zip" if _format_of(path) == "zip" else "file"


def normalise(obj, workdir: str) -> dict:
  """Built-in contract normaliser, used when the ledger module is not there."""
  contract = state_mod.empty_contract()
  if isinstance(obj, list):
    obj = {"deliverables": obj}
  if not isinstance(obj, dict):
    return contract
  for wrapper in ("contract", "requirement_ledger", "ledger"):
    if isinstance(obj.get(wrapper), dict):
      obj = obj[wrapper]
      break
  for key in ("task_type", "discipline", "notes"):
    if isinstance(obj.get(key), str) and obj[key].strip():
      contract[key] = obj[key].strip()[:400]
  seen = set()
  for item in obj.get("deliverables") or []:
    if isinstance(item, str):
      item = {"path": item}
    if not isinstance(item, dict):
      continue
    path = str(item.get("path") or item.get("file") or "").strip().strip("`'\"")
    kind = str(item.get("kind") or "").lower()
    if not path and kind != "app_record":
      continue
    if path and not path.startswith("/"):
      path = posixpath.join(workdir or "/", path)
    if path in seen:
      continue
    seen.add(path)
    contents = item.get("required_contents")
    contract["deliverables"].append({
        "id": str(item.get("id") or f"D{len(contract['deliverables']) + 1}"), "path": path,
        "kind": _kind_of(path, kind) if path else "app_record",
        "format": str(item.get("format") or _format_of(path)).lower().lstrip("."),
        "required_contents": [str(c)[:300] for c in contents][:60] if isinstance(contents, list) else [],
        "layout": item.get("layout") if isinstance(item.get("layout"), list) else [],
        "template": item.get("template") if isinstance(item.get("template"), str) and item.get("template") else None,
        "grading_surface": str(item.get("grading_surface") or "")[:200],
    })
  for key, prefix, fields in (
      ("requirements", "Q", ("type", "statement", "value", "unit", "source", "hard", "check")),
      ("hard_constraints", "H", ("statement", "source", "limit", "check")),
      ("ambiguities", "A", ("issue", "adopted", "why")),
      ("app_actions", "M", ("app", "action", "check"))):
    for item in obj.get(key) or []:
      if isinstance(item, str):
        item = {fields[0] if key != "requirements" else "statement": item}
      if not isinstance(item, dict):
        continue
      row = {"id": str(item.get("id") or f"{prefix}{len(contract[key]) + 1}")}
      for field in fields:
        value = item.get(field)
        if field == "hard":
          row[field] = bool(value) if isinstance(value, bool) else str(value).lower() in ("true", "yes", "1")
        elif field == "value":
          row[field] = value if isinstance(value, (int, float, str)) and not isinstance(value, bool) else None
        else:
          row[field] = str(value or "")[:600]
      contract[key].append(row)
  objective = obj.get("objective")
  if isinstance(objective, str):
    objective = {"statement": objective}
  if isinstance(objective, dict):
    direction = str(objective.get("direction") or "none").lower()
    contract["objective"] = {
        "statement": str(objective.get("statement") or "")[:600],
        "direction": direction if direction in ("min", "max", "none") else "none",
        "metric": str(objective.get("metric") or "")[:200], "baseline": str(objective.get("baseline") or "")[:400],
    }
  return contract


def seed_constraints(ctx) -> None:
  """One `unknown` ledger row per hard constraint that has none yet."""
  rows = ctx.state.ledger.get("constraints") or []
  have = {str(r.get("id")) for r in rows} | {str(r.get("ref")) for r in rows if r.get("ref")}
  for h in (ctx.state.contract or {}).get("hard_constraints") or []:
    if not isinstance(h, dict) or not h.get("id") or str(h["id"]) in have:
      continue
    ctx.state.upsert_constraint({
        "id": str(h["id"]), "statement": str(h.get("statement") or ""), "source": str(h.get("source") or ""),
        "computed": None, "limit": h.get("limit") or None, "unit": str(h.get("unit") or ""), "utilisation": None,
        "status": "unknown", "hard": True, "seed": True, "ref": str(h["id"]),
        "note": "not checked yet (seeded from the contract)"})


async def adopt(ctx, obj, origin: str) -> bool:
  """Stores a contract object found outside the tool; True when it names a deliverable."""
  if not isinstance(obj, (dict, list)):
    return False
  tool = None
  try:
    tool = ctx.tools.get("submit_contract")
  except Exception:  # pylint: disable=broad-exception-caught
    tool = None
  if tool is not None:  # the ledger's own door: validates, seeds the ledger, keeps a copy in the task container
    try:
      await tool.handler(ctx, {"contract": obj})
    except taskbridge.Cancelled:
      raise
    except Exception as exc:  # pylint: disable=broad-exception-caught
      ctx.state.event("contract_adopt_failed", origin=origin, error=type(exc).__name__)
    if has_deliverables(ctx):
      return True
  contract = None
  ledger = common.optional("tools.ledger")
  if ledger is not None:
    try:
      contract, _ = ledger.validate_contract(obj, ctx.workdir)
    except Exception:  # pylint: disable=broad-exception-caught
      contract = None
  if not isinstance(contract, dict) or not contract.get("deliverables"):
    contract = normalise(obj, ctx.workdir)
  if not any(isinstance(d, dict) and d.get("path") for d in contract.get("deliverables") or []):
    return False
  ctx.state.contract = contract
  seed_constraints(ctx)
  await _stash(ctx)
  return True


async def _stash(ctx) -> None:
  """Keeps a copy of the contract in the harness folder of the task container."""
  workdir = (ctx.state.task_workdir or "").rstrip("/")
  if not workdir or ctx.io is None:
    return
  for p in ctx.state.deliverable_paths():  # hard rule 8: never inside a deliverable folder
    folder = p.rstrip("/") + "/"
    if folder.startswith(workdir + "/") or (workdir + "/").startswith(folder):
      return
  try:
    text = json.dumps(ctx.state.contract, indent=1, ensure_ascii=False, default=str)
    await common.bounded(ctx, ctx.io.write_bytes(f"{workdir}/contract.json", text.encode("utf-8"), verify=False), 30)
  except taskbridge.Cancelled:
    raise
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  try:  # the requirement ledger file the prompts name: rendered here, never written by the model
    table = common.contract_text(ctx, 60000) if hasattr(common, "contract_text") else ""
    if table.strip():
      await common.bounded(ctx, ctx.io.write_bytes(
          f"{workdir}/requirements.md", (table.strip() + "\n").encode("utf-8"), verify=False), 30)
  except taskbridge.Cancelled:
    raise
  except Exception:  # pylint: disable=broad-exception-caught
    pass


# ---------------------------------------------------------------------------
# the heuristic contract
# ---------------------------------------------------------------------------
def _clean(token: str) -> str:
  return token.strip().strip("`'\"()[]<>").rstrip(".,;:!?)")


def _asks_for_output(instruction: str, position: int) -> bool:
  """True when the sentence around `position` uses a verb of producing
  something. The paths in the sentence are left out of the search (a folder
  called `outputs` is not a verb)."""
  start, end = 0, len(instruction)
  for brk in _SENTENCE_BREAK.finditer(instruction):
    if brk.end() <= position:
      start = brk.end()
    elif brk.start() > position:  # a path holds no white space, so this break is after the mention
      end = brk.start()
      break
  sentence = _TICKED.sub(" ", _ABS_PATH.sub(" ", instruction[start:end]))
  return bool(_OUTPUT_VERBS.search(sentence))


def candidate_paths(instruction: str, workdir: str) -> list:
  """Paths the brief names, as (absolute path, near an output verb, was absolute)."""
  out, seen = [], set()

  def add(path: str, position: int, absolute: bool) -> None:
    path = _clean(path)
    if not path or path in ("/", workdir, workdir.rstrip("/") + "/") or len(path) > 300:
      return
    if not absolute:
      path = posixpath.join(workdir or "/", path)
    if path.rstrip("/") == workdir.rstrip("/"):
      return
    if path in seen:
      return
    seen.add(path)
    out.append((path, _asks_for_output(instruction, position), absolute))

  for match in _ABS_PATH.finditer(instruction or ""):
    token = match.group(1)
    if "/" in token.strip("/") or "." in posixpath.basename(token.rstrip("/")):
      add(token, match.start(), True)
  for match in _TICKED.finditer(instruction or ""):
    token = _clean(match.group(1))
    if token.startswith("/"):
      add(token, match.start(), True)
    elif _FILE_NAME.match(token) and ("/" in token or _format_of(token) in FILE_EXTENSIONS):
      add(token, match.start(), False)
  return out[:MAX_CANDIDATES * 2]


def _named_elsewhere(ctx, path: str) -> bool:
  """True when the probe's inventory lists a file of this name somewhere
  other than `path`: a bare `loads.csv` in the brief that really is
  `data/loads.csv` is an input, and guessing it as a deliverable would have
  the repair round create a stray file."""
  name = posixpath.basename(path.rstrip("/"))
  inventory = ctx.state.inventory_md or ""
  if not name or not inventory:
    return False
  for match in re.finditer(r"(?<![\w.+@%~-])((?:[\w.+@%~-]+/|/)*)" + re.escape(name) + r"(?![\w.+@%~-])", inventory):
    found = match.group(0)
    if found == name:
      continue  # the inventory shows the bare name: where it is cannot be told
    full = found if found.startswith("/") else posixpath.join(ctx.workdir or "/", found)
    if posixpath.normpath(full) != posixpath.normpath(path):
      return True
  return False


def _inventory_folders(ctx) -> list:
  """Absolute output-like folders the probe's inventory mentions."""
  found = []
  for match in _ABS_PATH.finditer(ctx.state.inventory_md or ""):
    path = match.group(1).rstrip("/")
    if posixpath.basename(path).lower() in OUTPUT_FOLDERS and path not in found:
      found.append(path)
  return found[:3]


async def heuristic(ctx) -> dict:
  """A contract guessed from the brief: paths that read like outputs.

  A named file that does not exist yet is taken as something to produce; a
  file that already exists counts only when it sits in an output-like folder
  or the sentence naming it asks for it to be written.
  """
  workdir = ctx.workdir or "/"
  candidates = candidate_paths(ctx.instruction or "", workdir)
  chosen = []
  status = {}
  if ctx.io is not None and candidates:
    status = await common.stat_deliverables(
        ctx, [c[0] for c in candidates[:MAX_CANDIDATES]], timeout=30)
    for path in list(status):  # these are candidates, not deliverables yet
      ctx.state.deliverable_status.pop(path, None)
  for path, verb, absolute in candidates:
    info = status.get(path) or {}
    exists = bool(info.get("exists"))
    if not exists and not absolute and _named_elsewhere(ctx, path):
      continue  # an input the brief names without its folder, not a file to create
    in_output = any(part.lower() in OUTPUT_FOLDERS for part in path.strip("/").split("/")[:-1])
    is_dir = bool(info.get("is_dir")) or path.endswith("/") or not _format_of(path)
    if is_dir:
      if posixpath.basename(path.rstrip("/")).lower() in OUTPUT_FOLDERS and verb:
        chosen.append((path, "dir"))
      continue
    if (not exists and (verb or in_output or not status)) or (exists and in_output and verb):
      chosen.append((path, _kind_of(path)))
  if not chosen:  # nothing read like an output: any named file that does not exist yet
    chosen = [(p, _kind_of(p)) for p, _, absolute in candidates
              if _format_of(p) and status and not (status.get(p) or {}).get("exists")
              and (absolute or not _named_elsewhere(ctx, p))]
  if not chosen:
    chosen = [(p, "dir") for p in _inventory_folders(ctx)]
  contract = state_mod.empty_contract()
  # keep what an earlier, partial contract already had (requirements, constraints)
  for key in ("task_type", "discipline", "requirements", "hard_constraints", "objective", "ambiguities",
              "app_actions"):
    old = (ctx.state.contract or {}).get(key)
    if old:
      contract[key] = old
  for n, (path, kind) in enumerate(chosen[:MAX_CANDIDATES], 1):
    contract["deliverables"].append({
        "id": f"D{n}", "path": path, "kind": kind, "format": "" if kind == "dir" else _format_of(path),
        "required_contents": [], "layout": [], "template": None, "grading_surface": ""})
  contract["notes"] = "heuristic contract"
  return contract


# ---------------------------------------------------------------------------
# the phase
# ---------------------------------------------------------------------------
class _NoModel(Exception):
  """The explorer conversation is not to be run: go straight to the heuristic."""


async def run(ctx, until: float, use_model: bool = True) -> PhaseResult:
  """`use_model=False` (no time, no budget): only the heuristic contract."""
  session = ctx.session
  note = ""
  stop = "" if use_model else "skipped"
  try:
    if not use_model:
      raise _NoModel()
    messages = common.conversation(
        common.system_for("explorer", ctx), common.user_for("contract", ctx, until=until))
    ctx.convos["explorer"] = messages
    tools = ctx.tools.for_role("explorer")
    result = await common.run_agent(ctx, role="explorer", messages=messages, tools=tools, until=until)
    stop = result.stop
    if not has_deliverables(ctx):
      # (1) a contract written as JSON in the reply
      if await adopt(ctx, find_json(result.text or common.last_text(messages)), "reply"):
        note = "contract parsed from the reply text"
    if not has_deliverables(ctx) and stop not in ("budget", "error") and common.budget_ok(ctx):
      # (2) one short follow-up turn that asks only for the contract
      messages.append({"role": "user", "content": common.user_for("contract_followup", ctx)})
      left = common.left(ctx)
      follow_until = until if left is None else min(until, max(0.0, left - float(ctx.cfg.wrap_up_sec)))
      follow = await common.run_agent(
          ctx, role="explorer", messages=messages, tools=tools, until=follow_until, max_turns=2)
      stop = follow.stop or stop
      if not has_deliverables(ctx) and await adopt(ctx, find_json(follow.text), "follow-up"):
        note = "contract parsed from the follow-up reply"
      elif has_deliverables(ctx):
        note = "contract submitted on the follow-up turn"
  except taskbridge.Cancelled:
    raise
  except _NoModel:
    pass
  except Exception as exc:  # pylint: disable=broad-exception-caught
    common.record_failure(ctx, "requirements", "protocol_error", detected_by="tool_error",
                          note=f"contract phase raised {type(exc).__name__} at {common.where(exc)}")
    stop = "error"
  heuristic_used = False
  if not has_deliverables(ctx):
    # (3) guess the deliverables from the paths the brief names
    try:
      ctx.state.contract = await heuristic(ctx)
      seed_constraints(ctx)
      await _stash(ctx)
    except taskbridge.Cancelled:
      raise
    except Exception as exc:  # pylint: disable=broad-exception-caught
      common.record_failure(ctx, "requirements", "protocol_error", detected_by="tool_error",
                            note=f"heuristic contract raised {type(exc).__name__} at {common.where(exc)}")
      if not isinstance(ctx.state.contract, dict):
        ctx.state.contract = state_mod.empty_contract()
      ctx.state.contract["notes"] = "heuristic contract"
    heuristic_used = True
    note = "heuristic contract"
    common.record_failure(ctx, "requirements", "requirement_omitted", detected_by="self_check",
                          recovered=has_deliverables(ctx),
                          note="the model submitted no contract; deliverable paths were guessed from the brief")
  else:
    seed_constraints(ctx)
  contract = ctx.state.contract
  for key, value in state_mod.empty_contract().items():  # a usable shape, whatever stored it
    if key not in contract or not isinstance(contract[key], type(value)):
      contract[key] = value
  ctx.state.save()
  session.final_message = common.provisional_message(ctx)
  await ctx.log_json(
      "contract_phase", deliverables=len(ctx.state.deliverable_paths()),
      hard=len(contract.get("hard_constraints") or []), requirements=len(contract.get("requirements") or []),
      heuristic=heuristic_used, stop=stop)
  return PhaseResult(ok=has_deliverables(ctx) and not heuristic_used, stop=stop, note=note,
                     text="\n".join(ctx.state.deliverable_paths()))
