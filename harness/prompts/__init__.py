# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""The prompt layer: the verbatim prompt pack, the harness role text and the loader.

Layout (all plain text, read once and cached):

  pack/*.txt    the prompt pack, byte for byte as the build spec gives it
                (master + eight stages, system and first user turn each)
  roles/*.md    harness text: role headers, role addenda, the tool guides and
                the user-turn templates that bind the pack to this harness's tools
  hints/*.md    method knowledge: general.md, one block per discipline, and
                task-type blocks (type_*.md); any of them may be absent

Public API (docs/ARCHITECTURE.md, "Prompts"):

  load(name) -> str                      raw file text, e.g. load("pack/stage6_review_system")
  render(name, **placeholders) -> str    {{NAME}} placeholders; unknown ones stay as they are
  render_text(text, **placeholders)      the same for a string
  system_for(role, ctx) -> str           explorer | worker | verifier | master | fallback
  user_for(step, ctx, **kw) -> str       contract | plan | build | deliverable_first | self_check |
                                         verify | repair | wrapup | freeze | master | fallback

Rules the rest of the harness can rely on:

* Placeholder values are inserted literally in one pass: text that looks like
  a placeholder inside a value (a task brief containing ``{{TASK}}``) is never
  expanded again.
* ``system_for`` is a pure function of the role, the knobs, the contract and
  the tool registry: it contains no clock reading, so calling it twice in one
  conversation gives the same text (a system prompt must never change).
* ``system_for`` and ``user_for`` never raise: a missing file degrades to a
  short built-in prompt and a ``prompt_error`` event.
* A line of a roles/ file may start with a gate: ``[needs: tool_a, tool_b]``
  (kept when the role has at least one of the tools), ``[lacks: tool_a]`` (kept
  when it has none of them), ``[if: NAME]`` / ``[unless: NAME]`` (kept when the
  placeholder NAME has / has no value). One text so serves every tool surface.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from harness import tooling

PROMPT_DIR = Path(__file__).resolve().parent

ROLES = ("explorer", "worker", "verifier", "master", "fallback")
STEPS = ("contract", "plan", "build", "deliverable_first", "self_check", "verify",
         "repair", "wrapup", "freeze", "master", "fallback")

DISCIPLINES = ("electrical", "mechanical", "civil", "structural")
# contract task_type -> task-type hint files (hints/<name>.md)
TYPE_HINTS = {
    "calculation": ("type_calculation",),
    "memo": ("type_memo",),
    "model": ("type_model",),
    "drawing": ("type_model",),
    "review": ("type_review",),
    "mixed": ("type_calculation", "type_memo"),
}
WORLD_HINT = "type_world"  # added whenever the task has MCP servers

# Tool -> access class, as in the tool table of docs/ARCHITECTURE.md. Used only
# while the registry is still empty (unit tests, prompts built before the tools).
TOOL_ACCESS = {
    "bash": tooling.READ, "read_file": tooling.READ, "write_file": tooling.WRITE,
    "python_run": tooling.COMPUTE,
    "inventory": tooling.READ,
    "read_any": tooling.READ, "find_in_docs": tooling.READ, "view_image": tooling.READ,
    "write_deliverable": tooling.WRITE, "make_zip": tooling.WRITE, "check_deliverable": tooling.READ,
    "lint": tooling.READ,
    "notebook": tooling.MEMORY, "ledger_number": tooling.MEMORY, "ledger_constraint": tooling.MEMORY,
    "ledger_show": tooling.MEMORY, "submit_contract": tooling.MEMORY, "submit_plan": tooling.MEMORY,
    "search_tools": tooling.MCP_READ, "describe_tool": tooling.MCP_READ, "call_tool": tooling.MCP_CALL,
}
BASH_SURFACE = ("bash", "read_file", "write_file")
MCP_TOOLS = ("search_tools", "describe_tool", "call_tool")

# The role whose tools a user turn is written for.
STEP_ROLE = {
    "contract": "explorer", "plan": "explorer",
    "build": "worker", "deliverable_first": "worker", "self_check": "worker",
    "repair": "worker", "wrapup": "worker", "freeze": "worker",
    "verify": "verifier", "master": "master", "fallback": "fallback",
}
# The clock phase whose wrap-up threshold gives a step its default budget.
STEP_PHASE = {
    "contract": "contract", "plan": "plan", "build": "build", "deliverable_first": "build",
    "self_check": "verify", "verify": "verify", "repair": "close", "master": "close", "fallback": "close",
}

# Size guards (characters) for the variable parts of a user turn.
INVENTORY_FULL_CHARS = 24000
INVENTORY_DIGEST_CHARS = 6000
CONTRACT_CHARS = 20000
LEDGER_CHARS = 8000
PLAN_CHARS = 12000
NOTEBOOK_CHARS = 4500
LINT_CHARS = 8000
HINT_BLOCK_WORDS = 1400

_PLACEHOLDER = re.compile(r"\{\{([A-Z][A-Z0-9_]*)\}\}")
_GATE = re.compile(r"^\[(needs|lacks|if|unless):\s*([A-Za-z0-9_,\s]+)\]\s?")
_MISSING = object()
_cache: dict = {}

_EMERGENCY_WORKER = (
    "You are an engineering agent working in a Linux container with no internet. A grader reads the files at "
    "the exact paths the task brief names, and a judge also reads your final message. Read the brief, write "
    "every file it asks for at its exact path, compute every number with code, check each safety or code limit "
    "and state pass or fail, read each file back from disk, then reply without a tool call: each file with its "
    "absolute path, the key results with units, the limits verified and the assumptions made. Never ask a "
    "question and never stop without the files in place.")
_EMERGENCY_SYSTEM = {
    "explorer": (
        "You are the exploration and planning stage of an engineering agent working in a Linux container with "
        "no internet. Read the task brief and the project files; change no project file. Decide which document "
        "governs each input (superseded revisions and conflicting values are common) and record, for every "
        "deliverable, requirement and hard constraint, the exact path or the source file, page, sheet, cell or "
        "clause. Never ask a question: adopt a stated assumption."),
    "verifier": (
        "You are the review stage. You did not write this work. Read the task brief and open every deliverable "
        "yourself; create, change or delete nothing. Check exact paths and formats, every part the brief names, "
        "the key numbers recomputed by another route, and every hard constraint. Reply with the single word "
        "PASS, or with a numbered list of gaps ordered by score impact, one line each: "
        "deliverable | location | problem | fix."),
}


# ---------------------------------------------------------------- files


def _resolve(name) -> Path | None:
  rel = str(name or "").replace("\\", "/").strip().strip("/")
  parts = rel.split("/")
  if not rel or any(p in ("", ".", "..") for p in parts):
    return None
  base = PROMPT_DIR.joinpath(*parts)
  candidates = [base] if base.suffix in (".txt", ".md") else [
      base.with_name(base.name + ".txt"), base.with_name(base.name + ".md")]
  for path in candidates:
    if path.is_file():
      return path
  return None


def _read(name):
  """File text or None; both outcomes are cached."""
  key = str(name)
  hit = _cache.get(key, _MISSING)
  if hit is not _MISSING:
    return hit
  text = None
  path = _resolve(name)
  if path is not None:
    try:
      text = path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError):
      text = None
  _cache[key] = text
  return text


def clear_cache() -> None:
  """Forgets every cached file (tests; nothing at run time needs it)."""
  _cache.clear()


def load(name) -> str:
  """Raw text of a prompt file, e.g. ``load("pack/stage6_review_system")``.

  `name` is relative to this package; the extension (.txt for the pack, .md
  elsewhere) may be left out. Raises FileNotFoundError for an unknown name.
  """
  text = _read(name)
  if text is None:
    raise FileNotFoundError(f"no prompt file named {name!r}")
  return text


def load_optional(name, default: str = "") -> str:
  """Like `load`, but a missing file gives `default`."""
  text = _read(name)
  return default if text is None else text


def render_text(text: str, **placeholders) -> str:
  """Replaces ``{{NAME}}`` in one pass. Unknown names (and None values) stay as
  they are; values are inserted literally and never scanned again."""
  def sub(match):
    value = placeholders.get(match.group(1))
    return match.group(0) if value is None else str(value)
  return _PLACEHOLDER.sub(sub, text or "")


def render(name, **placeholders) -> str:
  """`load(name)` with its ``{{NAME}}`` placeholders replaced."""
  return render_text(load(name), **placeholders)


# ---------------------------------------------------------------- context facts


def _has_mcp(ctx) -> bool:
  return bool(getattr(getattr(ctx, "session", None), "mcp_servers", None))


def _vision(ctx) -> bool:
  if not getattr(ctx.cfg, "vision", True):
    return False
  model = getattr(ctx, "model", None)
  return True if model is None else bool(getattr(model, "supports_vision", True))


def available_tools(role: str, ctx) -> set:
  """Names of the tools `role` can call: from the registry when it is built,
  otherwise from the architecture's tool table, the knobs and the task frame."""
  try:
    names = {spec.name for spec in ctx.tools.for_role(role)}
  except Exception:  # pylint: disable=broad-exception-caught
    names = set()
  if names:
    return names
  access = tooling.ROLE_ACCESS.get(role, set())
  names = {name for name, cls in TOOL_ACCESS.items() if cls in access}
  if getattr(ctx.cfg, "tool_surface", "full") == "bash":
    names &= set(BASH_SURFACE)
  if not _has_mcp(ctx):
    names -= set(MCP_TOOLS)
  if not _vision(ctx):
    names.discard("view_image")
  return names


def _task_workdir(ctx) -> str:
  path = getattr(ctx.state, "task_workdir", "") or getattr(ctx.cfg, "task_workdir", "") or "/tmp/ple"
  return str(path).rstrip("/") or "/tmp/ple"


def _minutes_left(ctx) -> str:
  try:
    minutes = ctx.clock.minutes_left()
  except Exception:  # pylint: disable=broad-exception-caught
    minutes = None
  return "unlimited" if minutes is None else str(minutes)


def _budget(ctx, step: str, kw: dict) -> str:
  """The step's budget as text: kw `budget` (minutes or text), kw `until`
  (seconds-left threshold), else the step's phase window on the clock."""
  given = kw.get("budget")
  if isinstance(given, (int, float)) and not isinstance(given, bool):
    return f"{max(0, int(given))} minutes"
  if isinstance(given, str) and given.strip():
    return given.strip()
  try:
    left = ctx.clock.left()
    if left is None:
      return "not limited"
    until = kw.get("until")
    if not isinstance(until, (int, float)) or isinstance(until, bool):
      until = ctx.clock.phase_until(STEP_PHASE.get(step, "close"))
    return f"{max(1, int((left - until) // 60))} minutes"
  except Exception:  # pylint: disable=broad-exception-caught
    return "not limited"


def _clip(text, limit: int, note: str = "") -> str:
  return tooling.clip_text(str(text or ""), limit, note)


def _contract_empty(contract) -> bool:
  c = contract if isinstance(contract, dict) else {}
  return not (c.get("deliverables") or c.get("requirements") or c.get("hard_constraints"))


def _ledger_module():
  try:
    from harness.tools import ledger  # pylint: disable=import-outside-toplevel
    return ledger
  except Exception:  # pylint: disable=broad-exception-caught
    return None


def _contract_text(ctx, max_chars: int = CONTRACT_CHARS) -> str:
  """The contract for a prompt: the ledger module's renderer, else plain JSON."""
  contract = getattr(ctx.state, "contract", None)
  if _contract_empty(contract):
    return ""
  fn = getattr(_ledger_module(), "render_contract", None)
  if fn is not None:
    try:
      text = fn(contract, max_chars)
      if isinstance(text, str) and text.strip():
        return text.strip()
    except Exception:  # pylint: disable=broad-exception-caught
      pass
  try:
    return _clip(json.dumps(contract, indent=1, ensure_ascii=False, default=str), max_chars,
                 "the full contract is contract.json in the harness working folder")
  except (TypeError, ValueError):
    return ""


def _ledger_text(ctx, max_chars: int = LEDGER_CHARS) -> str:
  ledger = getattr(ctx.state, "ledger", None)
  ledger = ledger if isinstance(ledger, dict) else {}
  if not (ledger.get("numbers") or ledger.get("constraints")):
    return ""
  fn = getattr(_ledger_module(), "render_ledger", None)
  if fn is not None:
    try:
      text = fn(ledger, max_chars)
      if isinstance(text, str) and text.strip():
        return text.strip()
    except Exception:  # pylint: disable=broad-exception-caught
      pass
  try:
    return _clip(json.dumps(ledger, indent=1, ensure_ascii=False, default=str), max_chars, "ledger cut")
  except (TypeError, ValueError):
    return ""


def _one_line(value, limit: int = 400) -> str:
  text = " ".join(str(value if value is not None else "").split())
  return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _fix_list_text(value) -> str:
  """A numbered gap list from text, or from issue dicts (`state.issues`)."""
  if isinstance(value, str):
    return value.strip()
  rows = []
  for n, item in enumerate(value or [], 1):
    if isinstance(item, dict):
      head = f"{_one_line(item.get('id') or n, 20)}."
      if item.get("severity"):
        head += f" [{_one_line(item['severity'], 12)}]"
      parts = [_one_line(item[k], 300) for k in ("deliverable", "location") if item.get(k)]
      parts.append(_one_line(item.get("problem") or "(problem not stated)", 700))
      if item.get("fix"):
        parts.append(f"fix: {_one_line(item['fix'], 500)}")
      rows.append(f"{head} " + " | ".join(parts))
    elif str(item).strip():
      rows.append(f"{n}. {_one_line(item, 1200)}")
  return "\n".join(rows)


def _deliverables_text(ctx, value=None) -> str:
  """One line per deliverable path, with what is known about it on disk."""
  if isinstance(value, str):
    return value.strip()
  status = getattr(ctx.state, "deliverable_status", None) or {}
  entries = []
  if isinstance(value, dict):
    entries = [(str(p), s if isinstance(s, dict) else {"note": s}) for p, s in value.items()]
  elif value:
    for item in value:
      if isinstance(item, dict):
        entries.append((str(item.get("path") or item.get("id") or "?"), item))
      else:
        entries.append((str(item), status.get(str(item)) or {}))
  else:
    try:
      entries = [(p, status.get(p) or {}) for p in ctx.state.deliverable_paths()]
    except Exception:  # pylint: disable=broad-exception-caught
      entries = []
  lines = []
  for path, info in entries:
    note = ""
    if isinstance(info, dict):
      if info.get("exists") is False:
        note = "MISSING"
      elif info.get("exists") is True:
        note = "present"
        if info.get("is_link"):
          note = "a symbolic link, NOT a regular file"
        elif isinstance(info.get("size"), (int, float)) and not isinstance(info.get("size"), bool):
          note = f"present, {int(info['size'])} bytes" if info["size"] > 0 or info.get("is_dir") else "EMPTY, 0 bytes"
        if info.get("parsed_ok") is False:
          note += ", DOES NOT OPEN"
      elif info.get("note"):
        note = _one_line(info["note"], 80)
    lines.append(f"- {path}" + (f" ({note})" if note else ""))
  return "\n".join(lines)


def _red_rows_text(ctx, value=None) -> str:
  rows = value
  if isinstance(rows, str):
    return rows.strip()
  if rows is None:
    try:
      rows = ctx.state.red_rows()
    except Exception:  # pylint: disable=broad-exception-caught
      rows = []
  lines = []
  for row in rows or []:
    if isinstance(row, dict):
      line = f"- {row.get('id', '?')}: {_one_line(row.get('statement'), 240)}"
      if row.get("item"):
        line += f" [item {_one_line(row['item'], 40)}]"
      if row.get("computed") not in (None, "") or row.get("limit") not in (None, ""):
        line += f" (computed {row.get('computed', '?')} vs limit {row.get('limit', '?')} {row.get('unit') or ''}".rstrip() + ")"
      line += f" — {row.get('status', 'unknown')}"
      lines.append(line)
    elif str(row).strip():
      lines.append(f"- {_one_line(row, 300)}")
  return "\n".join(lines)


def _infra_text(ctx) -> str:
  meta = getattr(ctx.state, "meta", None)
  dirs = meta.get("infra_dirs") if isinstance(meta, dict) else None
  if isinstance(dirs, str):
    dirs = [dirs]
  if not isinstance(dirs, (list, tuple, set)):
    return ""
  return ", ".join(sorted({str(d).strip() for d in dirs if str(d).strip()}))


def _path_list(value) -> str:
  if isinstance(value, str):
    return value.strip()
  return "\n".join(f"- {p}" for p in (value or []) if str(p).strip())


# ---------------------------------------------------------------- hint blocks


def _hints_on(ctx) -> bool:
  return getattr(ctx.cfg, "prompt_variant", "router") != "staged"


def _discipline_hint(ctx) -> list:
  contract = getattr(ctx.state, "contract", None) or {}
  name = str(contract.get("discipline") or "").strip().lower()
  return [name] if name in DISCIPLINES else []


def _type_hints(ctx) -> list:
  contract = getattr(ctx.state, "contract", None) or {}
  words = re.findall(r"[a-z]+", str(contract.get("task_type") or "").lower())
  out = []
  for word in words:
    for name in TYPE_HINTS.get(word, ()):
      if name not in out:
        out.append(name)
  return out[:2]


def _hint_block(name: str) -> str:
  text = load_optional(f"hints/{name}").strip()
  if not text:
    return ""
  words = text.split()
  if len(words) > HINT_BLOCK_WORDS:  # a runaway file must not blow the prompt budget
    kept, count = [], 0
    for line in text.split("\n"):
      count += len(line.split())
      if count > HINT_BLOCK_WORDS:
        break
      kept.append(line)
    text = "\n".join(kept).rstrip()
  return text


def _hints(ctx, names) -> str:
  """The named hint blocks as one text ('' when hints are off or files are missing)."""
  if not _hints_on(ctx):
    return ""
  seen, blocks = set(), []
  for name in names:
    if name and name not in seen:
      seen.add(name)
      block = _hint_block(name)
      if block:
        blocks.append(block)
  return "\n\n".join(blocks)


def _world(ctx, available=None) -> list:
  """The project-application notes: only when the role can call the applications."""
  if not _has_mcp(ctx) or (available is not None and "call_tool" not in available):
    return []
  return [WORLD_HINT]


# ---------------------------------------------------------------- composition


def _gate(text: str, values: dict, available: set) -> str:
  """Applies the line gates: ``[needs: ...]`` / ``[lacks: ...]`` test the role's
  tools, ``[if: ...]`` / ``[unless: ...]`` test whether a placeholder has a value.
  A line may carry several gates; it is kept when all of them hold."""
  out = []
  for line in text.split("\n"):
    keep = True
    match = _GATE.match(line)
    while match:
      kind = match.group(1)
      names = {t.strip() for t in match.group(2).split(",") if t.strip()}
      if kind in ("needs", "lacks"):
        have = bool(names & available)
      else:
        have = any(str(values.get(n) or "").strip() for n in names)
      keep = keep and ((kind in ("needs", "if")) == have)
      line = line[match.end():]
      match = _GATE.match(line)
    if keep:
      out.append(line)
  return "\n".join(out)


def _fill(text: str, values: dict, available: set) -> str:
  """Gates, tidies and renders a roles/ template.

  A line holding nothing but a placeholder whose value is empty is dropped
  with its blank line. All tidying happens on the template BEFORE values are
  inserted, so the values themselves are never altered.
  """
  text = _gate(text, values, available)
  lines = []
  for line in text.split("\n"):
    match = _PLACEHOLDER.fullmatch(line.strip())
    if match and match.group(1) in values and not str(values[match.group(1)] or "").strip():
      continue
    lines.append(line)
  text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
  return render_text(text, **values)


def _system_values(ctx) -> dict:
  """Placeholder values for a system prompt: nothing here changes during a task."""
  workdir = str(getattr(ctx, "workdir", "") or "")
  notes = _task_workdir(ctx)
  return {
      "WORKDIR": workdir,
      "LEDGER": f"{notes}/requirements.md",
      "WORK_NOTES_DIR": notes,
      "MINUTES_LEFT": "the remaining task",
      "BUDGET": "the stage budget stated in the request",
      "TASK": "(the task brief is in the first request)",
      "FIX_LIST": "(the gap list is in the request)",
      "INVENTORY": "(the inventory is in the first request)",
  }


def _section(title: str, body: str) -> str:
  body = (body or "").strip()
  return f"===== {title} =====\n{body}" if body else ""


def _join(parts) -> str:
  return "\n\n".join(p.strip() for p in parts if p and p.strip())


def _pack_system(name: str, values: dict) -> str:
  return render_text(load(name), **values).strip()


def _master_pack_system(values: dict) -> str:
  """The master system text without its closing glossary of placeholders: once
  the placeholders are rendered there is nothing left for it to explain."""
  text = load("pack/master_system")
  cut = text.rfind("\n\nPlaceholders: ")
  if cut > 0:
    text = text[:cut]
  return render_text(text, **values).strip()


def _tool_guide(role: str, ctx, values: dict, available: set) -> str:
  name = "roles/tool_guide_bash" if getattr(ctx.cfg, "tool_surface", "full") == "bash" else "roles/tool_guide"
  return _fill(load(name), values, available)


def _role_text(name: str, values: dict, available: set) -> str:
  return _fill(load(name), values, available)


def _compose_system(role: str, ctx) -> str:
  values = _system_values(ctx)
  available = available_tools(role, ctx)
  guide = _section("TOOLS", _tool_guide(role, ctx, values, available))
  if role == "explorer":
    return _join([
        _role_text("roles/explorer_header", values, available),
        _section("PART 1 OF 2: REQUIREMENTS (your first request)", _pack_system("pack/stage2_requirements_system", values)),
        _section("PART 2 OF 2: PLANNING (your second request)", _pack_system("pack/stage3_planning_system", values)),
        _section("HARNESS ADDENDUM", _role_text("roles/explorer_addendum", values, available)),
        guide,
        _section("METHOD NOTES", _hints(ctx, ["general"] + _world(ctx, available))),
    ])
  if role == "worker":
    return _join([
        _role_text("roles/worker_header", values, available),
        _section("PART 1 OF 2: CALCULATION", _pack_system("pack/stage4_calculation_system", values)),
        _section("PART 2 OF 2: WRITING THE DELIVERABLES", _pack_system("pack/stage5_writing_system", values)),
        _section("HARNESS ADDENDUM", _role_text("roles/worker_addendum", values, available)),
        guide,
        _section("METHOD NOTES", _hints(ctx, ["general"] + _discipline_hint(ctx) + _type_hints(ctx) + _world(ctx, available))),
    ])
  if role == "verifier":
    return _join([
        _pack_system("pack/stage6_review_system", values),
        _section("HARNESS ADDENDUM", _role_text("roles/verifier_addendum", values, available)),
        guide,
        _section("METHOD NOTES", _hints(ctx, _discipline_hint(ctx))),
    ])
  if role == "master":
    return _join([
        _master_pack_system(values),
        _section("HARNESS ADDENDUM", _role_text("roles/master_addendum", values, available)),
        guide,
        _section("METHOD NOTES", _hints(ctx, ["general"] + _world(ctx, available))),
    ])
  if role == "fallback":
    return _role_text("roles/fallback_system", values, available)
  raise ValueError(f"unknown role {role!r}")


def _note_error(ctx, what: str, exc: Exception) -> None:
  try:
    ctx.state.event("prompt_error", what=what, error=type(exc).__name__)
  except Exception:  # pylint: disable=broad-exception-caught
    pass


def system_for(role: str, ctx) -> str:
  """The system prompt of a role: explorer | worker | verifier | master | fallback.

  An unknown role gets the fallback prompt. Never raises.
  """
  role = role if role in ROLES else "fallback"
  try:
    text = _compose_system(role, ctx)
    if text.strip():
      return text
  except Exception as exc:  # pylint: disable=broad-exception-caught
    _note_error(ctx, f"system:{role}", exc)
  return _EMERGENCY_SYSTEM.get(role, _EMERGENCY_WORKER)


# ---------------------------------------------------------------- user turns


def _user_values(step: str, ctx, kw: dict) -> dict:
  """Placeholder values shared by every user turn."""
  values = _system_values(ctx)
  inventory = str(getattr(ctx.state, "inventory_md", "") or "").strip()
  words = kw.get("words")
  if not isinstance(words, (int, float)) or isinstance(words, bool) or words <= 0:
    words = getattr(ctx.cfg, "final_message_words", 300)
  contract = _contract_text(ctx)
  values.update({
      "TASK": str(getattr(ctx, "instruction", "") or ""),
      "MINUTES_LEFT": _minutes_left(ctx),
      "BUDGET": _budget(ctx, step, kw),
      "INVENTORY": _clip(inventory, INVENTORY_FULL_CHARS, "call the inventory tool for the rest")
                   or "(no inventory was built: list the workspace yourself, once)",
      "INVENTORY_DIGEST": _inventory_digest(ctx, inventory)
                          or "(no inventory was built: list the workspace yourself, once)",
      "CONTRACT": contract or ("none was stored. Take the deliverable paths, the requirements and the hard "
                               "constraints straight from the brief, and treat every file the brief names as a "
                               "deliverable at exactly that path."),
      "PLAN": _clip(str(getattr(ctx.state, "plan_md", "") or "").strip(), PLAN_CHARS, "plan cut")
              or ("none was stored. Order the work yourself: a first version of every deliverable early, a "
                  "compliant baseline, one optimisation pass, then re-verification."),
      "NOTEBOOK": _clip(str(getattr(ctx.state, "notebook", "") or "").strip(), NOTEBOOK_CHARS, "notebook cut"),
      "LEDGER_TABLE": _ledger_text(ctx) or "(the author recorded no ledger rows)",
      "LINT": _clip(str(kw.get("lint") or "").strip(), LINT_CHARS, "lint output cut"),
      "WORDS": str(int(words)),
      "FIX_LIST": _fix_list_text(kw["fix_list"] if kw.get("fix_list") is not None
                                 else getattr(ctx.state, "issues", None)) or "(no gaps were listed)",
      "DELIVERABLES": _deliverables_text(ctx, kw.get("deliverables")),
      "MISSING": _path_list(kw.get("missing")),
      "RED_ROWS": _red_rows_text(ctx, kw.get("red_rows")),
      "INFRA": _infra_text(ctx),
      "HINTS": "",
      "CONTEXT": "",
  })
  return values


def _inventory_digest(ctx, inventory_md: str) -> str:
  """The short inventory: rendered to size from the probe's data when it is
  there (so nothing is cut blindly), else the stored report clipped."""
  meta = getattr(ctx.state, "meta", None)
  inv = meta.get("inventory") if isinstance(meta, dict) else None
  if isinstance(inv, dict) and inv:
    try:
      from harness.tools import inventory as inventory_mod  # pylint: disable=import-outside-toplevel
      text = inventory_mod.render_inventory(inv, INVENTORY_DIGEST_CHARS)
      if isinstance(text, str) and text.strip():
        return text.strip()
    except Exception:  # pylint: disable=broad-exception-caught
      pass
  return _clip(inventory_md, INVENTORY_DIGEST_CHARS, "call the inventory tool for the full register")


def _fresh(ctx, kw: dict, convo: str) -> bool:
  """Whether the turn opens a new conversation (so it must carry the brief)."""
  if isinstance(kw.get("fresh"), bool):
    return kw["fresh"]
  convos = getattr(ctx, "convos", None)
  return not (isinstance(convos, dict) and convos.get(convo))


def _context_block(values: dict) -> str:
  """The brief and the contract, for a turn that opens a new conversation."""
  return (f"Task brief (verbatim):\n{values['TASK']}\n\nContract:\n{values['CONTRACT']}")


def _compose_user(step: str, ctx, kw: dict) -> str:
  values = _user_values(step, ctx, kw)
  available = available_tools(STEP_ROLE[step], ctx)
  template = load(f"roles/user_{step}")

  if step == "contract":
    values["PACK_USER"] = render_text(load("pack/stage2_requirements_user"), **values).strip()
    values["CONTRACT_SHAPE"] = load("roles/contract_shape").strip()
  elif step == "plan":
    fresh = _fresh(ctx, kw, "explorer")
    pack_values = dict(values)
    if not fresh:
      pack_values["TASK"] = "(The task brief is in your first request above; it has not changed.)"
    values["PACK_USER"] = render_text(load("pack/stage3_planning_user"), **pack_values).strip()
    values["CONTEXT"] = f"Contract:\n{values['CONTRACT']}" if fresh else ""
    values["HINTS"] = _hints(ctx, _discipline_hint(ctx) + _type_hints(ctx))
  elif step == "build":
    values["DELIVERABLE_FIRST"] = "on" if getattr(ctx.cfg, "deliverable_first", True) else ""
    values["REPAIR_MODE"] = "on" if kw.get("mode") == "repair" else ""
  elif step == "self_check":
    values["REVIEW_CHECKLIST"] = render_text(load("pack/stage6_review_system"), **values).strip()
    values["CONTEXT"] = _context_block(values) if _fresh(ctx, kw, "worker") else ""
  elif step == "verify":
    # the brief opens the turn (it is the same in every review round); the request points back at it
    pack_values = dict(values, TASK="(The task brief and the contract are above.)")
    values["PACK_USER"] = render_text(load("pack/stage6_review_user"), **pack_values).strip()
  elif step == "repair":
    values["REPAIR_RULES"] = render_text(load("pack/stage7_repair_system"), **values).strip()
    values["PACK_USER"] = render_text(load("pack/stage7_repair_user"), **values).strip()
    values["CONTEXT"] = _context_block(values) if _fresh(ctx, kw, "worker") else ""
  elif step == "master":
    values["PACK_USER"] = render_text(load("pack/master_user"), **values).strip()
  return _fill(template, values, available)


def _emergency_user(step: str, ctx) -> str:
  task = str(getattr(ctx, "instruction", "") or "")
  if step in ("wrapup", "freeze"):
    return ("Stop working now and answer with your final summary: every deliverable with its absolute path, "
            "the key results with units, the limits verified and the assumptions made.")
  if step in ("deliverable_first", "self_check", "repair"):
    return ("Make sure every file the brief asks for exists at its exact path and opens, fix what is wrong, "
            "then report in a few lines.")
  return f"{_minutes_left(ctx)} minutes remain. Do the task below.\n\n{task}"


def user_for(step: str, ctx, **kw) -> str:
  """A user turn for one step of the loop.

  step: contract | plan | build | deliverable_first | self_check | verify |
        repair | wrapup | freeze | master | fallback.
  Keyword arguments (all optional):
    budget      minutes allotted to the step (number or text); or
    until       the step's wrap-up threshold in seconds left (budget = left - until)
    missing     deliverable_first / freeze: paths that do not exist yet
    lint        verify / self_check: the linters' output as text
    fix_list    repair: numbered gaps as text, or a list of issue dicts (default: state.issues)
    words       wrapup / freeze: word limit of the closing summary (default cfg.final_message_words)
    red_rows    wrapup: failing hard-constraint rows (default: state.red_rows())
    deliverables  verify / wrapup / freeze / fallback: paths, or path -> status (default: the contract's paths)
    mode        build: "repair" when the turn only re-opens the worker conversation for a repair
                round (the build instructions are left out; the repair turn follows it)
    fresh       plan / self_check / repair: True when the turn opens a new conversation
                (default: True when ctx.convos has no live conversation for the role)
  Never raises.
  """
  try:
    if step not in STEPS:
      raise ValueError(f"unknown step {step!r}")
    text = _compose_user(step, ctx, kw)
    if text.strip():
      return text
  except Exception as exc:  # pylint: disable=broad-exception-caught
    _note_error(ctx, f"user:{step}", exc)
  return _emergency_user(step, ctx)
