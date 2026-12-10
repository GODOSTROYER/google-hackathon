# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""Context management: result clipping, token estimates and compaction.

The model pays for every character in the conversation on every later turn,
so three things keep it small:

* ``clip_result`` bounds a tool result when it is created (the full output
  stays on disk and the marker says where).
* ``compact`` runs when the prompt passes the trigger (``should_compact``). It
  never calls the model. Tier 1 turns OLD tool results into short stubs, in one
  large batch, so the cached prompt prefix is rewritten rarely instead of on
  every turn. Tier 2 replaces everything between the first user message and
  the most recent turns with ONE user message rebuilt from harness state (the
  notebook, the contract, the ledgers, the files written, the plan headline).
* ``shrink_hard`` is the emergency path after a context-overflow error.

Every function keeps the conversation structurally valid: a ``tool`` message
always follows the assistant turn that called it, assistant turns are kept or
removed whole (provider fields such as thought signatures and signed thinking
blocks stay untouched on kept turns), and the system message and the first
user message are never removed.

This module must not import ``harness.model`` (the model client imports it).
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from harness import tooling

# ---- tunables ----
KEEP_RECENT_RESULTS = 12  # the newest tool results are never trimmed by tier 1
TRIM_MIN_CHARS = 800  # tier 1 leaves shorter results alone
STUB_HEAD_CHARS = 200  # characters of a trimmed result kept as a preview
KEEP_RECENT_IMAGES = 2  # newest image messages kept by tier 1
KEEP_TAIL_MESSAGES = 8  # tier 2 keeps about this many recent messages
FORCED_TAIL_MESSAGES = 4  # ... and this many after a context-overflow error
MIN_REPLACED = 4  # tier 2 is not worth it for fewer messages
LOW_WATER = 0.8  # tier 1 alone is enough when it brings the prompt under this share of the trigger
WINDOW_SHARE = 0.6  # compact at this share of the context window (or cfg.compact_at_tokens)
IMAGE_TOKENS = 1200  # flat estimate for one image part
# Images cost few tokens but megabytes of request body, and every later call
# sends them again, so they are bounded on their own (``prune_images``), apart
# from the token trigger. Pruning runs in batches (from HIGH down to LOW image
# messages) so the cached prompt prefix is rewritten rarely.
IMAGE_MESSAGES_HIGH = 6
IMAGE_MESSAGES_LOW = 3
IMAGE_B64_BUDGET = 12_000_000  # base64 characters of images kept in one conversation
# After a compaction, the next one waits until the prompt has grown by this
# share of the trigger (see ``compact_trigger``).
REGROW_SHARE = 0.25
REGROW_MIN_TOKENS = 8000
WINDOW_CEILING = 0.85  # ... but never waits past this share of the context window
CHARS_PER_TOKEN = 4
SUMMARY_MARK = "[harness context summary]"
SUMMARY_MAX_CHARS = 14000
FULL_OUTPUT_RE = re.compile(r"full output saved at (.+?): grep")
# Argument names whose value is a location, not content: safe to show.
PATH_KEY_RE = re.compile(
    r"path|file|dir|folder|root|src|dst|dest|url|sheet|page|server|tool|member|layer|cell|range", re.I)


# ---------------------------------------------------------------------------
# clipping
# ---------------------------------------------------------------------------
def clip_result(cfg: Any, text: str, full_path: str | None = None) -> str:
  """Bounds one tool result per the context policy.

  "digest": head + tail within ``cfg.tool_result_chars``; "raw": up to
  ``cfg.raw_result_chars``. The cut marker names `full_path` when the unclipped
  output was saved, so the model can grep or slice it instead of re-running.
  """
  if text is None:
    return ""
  if not isinstance(text, str):
    text = str(text)
  policy = getattr(cfg, "context_policy", "digest")
  limit = int(getattr(cfg, "raw_result_chars", 40000) if policy == "raw"
              else getattr(cfg, "tool_result_chars", 6000))
  note = f"full output saved at {full_path}: grep or slice it with python_run" if full_path else ""
  return tooling.clip_text(text, limit, note)


# ---------------------------------------------------------------------------
# estimates and the trigger rule
# ---------------------------------------------------------------------------
def _part_chars(part: Any) -> int:
  """Characters one content part costs (an image counts as a flat amount)."""
  if isinstance(part, str):
    return len(part)
  if not isinstance(part, dict):
    return len(str(part))
  kind = part.get("type")
  if kind in ("image_url", "image", "input_image"):
    return IMAGE_TOKENS * CHARS_PER_TOKEN
  if isinstance(part.get("text"), str):
    return len(part["text"])
  return len(json.dumps(part, default=str))


def message_chars(message: dict) -> int:
  """Characters of one message as the model is billed for them (roughly)."""
  total = 16  # role and framing
  content = message.get("content")
  if isinstance(content, str):
    total += len(content)
  elif isinstance(content, list):
    total += sum(_part_chars(p) for p in content)
  for call in message.get("tool_calls") or []:
    if not isinstance(call, dict):
      continue
    fn = call.get("function") or {}
    total += len(str(fn.get("name") or "")) + len(str(fn.get("arguments") or "")) + 24
    for key, value in call.items():
      if key not in ("id", "type", "function", "index"):
        total += len(json.dumps(value, default=str))
  for key, value in message.items():
    if key in ("role", "content", "tool_calls", "tool_call_id", "name"):
      continue
    if isinstance(value, str):
      total += len(value)
    elif value is not None:
      total += len(json.dumps(value, default=str))
  return total


def estimate_tokens(messages: list) -> int:
  """Cheap character-based token estimate of a conversation (4 chars/token).

  Counts text, tool-call names and arguments, reasoning and provider fields;
  an image part counts as a flat ``IMAGE_TOKENS`` whatever its base64 size.
  """
  return sum(message_chars(m) for m in messages if isinstance(m, dict)) // CHARS_PER_TOKEN


def threshold(cfg: Any, model: Any = None) -> int:
  """Prompt size (tokens) above which the conversation is compacted."""
  limit = int(getattr(cfg, "compact_at_tokens", 140_000) or 140_000)
  window = getattr(model, "context_window", 0) or 0
  if window:
    limit = min(limit, int(WINDOW_SHARE * window))
  return max(2000, limit)


def compact_trigger(cfg: Any, model: Any = None, floor: float | None = None) -> float:
  """The prompt size above which to compact, given the size right after the last compaction.

  `floor` is the real prompt size measured on the first call after the last
  compaction. What compaction cannot remove (system prompt, first message,
  tool definitions, the kept tail) may by itself be near or above the plain
  threshold; compacting again at once would rewrite the prompt on every other
  turn for no gain. So the trigger moves to ``floor`` plus a regrow allowance,
  capped at ``WINDOW_CEILING`` of the window.
  """
  limit = float(threshold(cfg, model))
  if not floor or floor <= 0:
    return limit
  regrow = max(REGROW_MIN_TOKENS, REGROW_SHARE * limit)
  window = getattr(model, "context_window", 0) or 0
  ceiling = max(limit, WINDOW_CEILING * window) if window else float("inf")
  return min(max(limit, floor + regrow), ceiling)


def should_compact(cfg: Any, model: Any, prompt_tokens: float | None = None, floor: float | None = None) -> bool:
  """The trigger rule: last prompt > min(cfg.compact_at_tokens, 0.6 * window).

  `prompt_tokens` defaults to ``model.last_prompt_tokens``; the agent loop
  passes the size of ITS conversation, since one client serves several, and
  `floor` (see ``compact_trigger``) once it has compacted.
  """
  if prompt_tokens is None:
    prompt_tokens = getattr(model, "last_prompt_tokens", 0) or 0
  return prompt_tokens > compact_trigger(cfg, model, floor)


# ---------------------------------------------------------------------------
# argument digests (for stubs shown to the model and for log lines)
# ---------------------------------------------------------------------------
def args_brief(arguments: Any, for_log: bool = False, limit: int = 120) -> str:
  """One-line digest of a tool call's arguments.

  For the model (`for_log=False`): location-like fields (paths, sheets, pages,
  tool names) are shown, cut to `limit` characters, and other strings when
  they are short. For a log line (`for_log=True`) no argument text is shown at
  all, since file and sheet names are task content too: a location becomes its
  file extension, length and a short hash (the same file gives the same hash,
  so a log can still be followed), every other string its length.
  """
  if isinstance(arguments, str):
    try:
      arguments = json.loads(arguments or "{}")
    except ValueError:
      return f"<{len(arguments)} chars, not JSON>"
  if not isinstance(arguments, dict):
    return f"<{type(arguments).__name__}>"
  parts = []
  for key, value in arguments.items():
    key = str(key)[:40]
    if isinstance(value, bool) or value is None or isinstance(value, (int, float)):
      parts.append(f"{key}={value}")
    elif isinstance(value, str):
      if PATH_KEY_RE.search(key) and for_log:
        ext = re.search(r"\.([A-Za-z0-9]{1,8})$", value)
        mark = hashlib.sha1(value.encode("utf-8", "replace")).hexdigest()[:8]
        parts.append(f"{key}=<{'.' + ext.group(1).lower() + ' ' if ext else ''}{len(value)} chars #{mark}>")
      elif PATH_KEY_RE.search(key):
        shown = value if len(value) <= limit else value[:limit] + "..."
        parts.append(f"{key}={shown!r}")
      elif not for_log and len(value) <= 60 and "\n" not in value:
        parts.append(f"{key}={value!r}")
      else:
        parts.append(f"{key}=<{len(value)} chars>")
    else:
      parts.append(f"{key}=<{type(value).__name__}, {len(json.dumps(value, default=str))} chars>")
  text = ", ".join(parts)
  return text if len(text) <= 400 else text[:400] + "..."


def _call_index(messages: list) -> dict:
  """tool_call_id -> (name, arguments json) over the whole conversation."""
  out = {}
  for m in messages:
    if isinstance(m, dict) and m.get("role") == "assistant":
      for call in m.get("tool_calls") or []:
        if isinstance(call, dict):
          fn = call.get("function") or {}
          out[call.get("id")] = (str(fn.get("name") or "?"), fn.get("arguments") or "{}")
  return out


# ---------------------------------------------------------------------------
# structure checks
# ---------------------------------------------------------------------------
def ensure_valid(messages: list) -> int:
  """Repairs tool-call structure in place; returns the number of fixes.

  A ``tool`` message without a matching call in the assistant turn right
  before its group is dropped; a call without a result gets a short stand-in
  result. Endpoints refuse a conversation that breaks either rule.
  """
  fixes, i = 0, 0
  while i < len(messages):
    m = messages[i]
    role = m.get("role") if isinstance(m, dict) else None
    if role == "tool":
      del messages[i]  # reached only when no assistant turn opened this group
      fixes += 1
      continue
    if role != "assistant" or not m.get("tool_calls"):
      i += 1
      continue
    wanted = [c.get("id") for c in m["tool_calls"] if isinstance(c, dict)]
    j, seen = i + 1, set()
    while j < len(messages) and isinstance(messages[j], dict) and messages[j].get("role") == "tool":
      call_id = messages[j].get("tool_call_id")
      if call_id in wanted and call_id not in seen:
        seen.add(call_id)
        j += 1
      else:
        del messages[j]
        fixes += 1
    for call_id in wanted:
      if call_id not in seen:
        messages.insert(j, {
            "role": "tool", "tool_call_id": call_id,
            "content": "error: the result of this call was lost; run it again if you need it",
        })
        j += 1
        fixes += 1
    i = j
  return fixes


def is_valid(messages: list) -> bool:
  """True when every tool result follows its call and every call has a result."""
  open_ids: list = []
  answered: set = set()
  for m in messages:
    role = m.get("role") if isinstance(m, dict) else None
    if role == "tool":
      call_id = m.get("tool_call_id")
      if call_id not in open_ids or call_id in answered:
        return False
      answered.add(call_id)
      continue
    if set(open_ids) - answered:
      return False
    open_ids, answered = [], set()
    if role == "assistant" and m.get("tool_calls"):
      open_ids = [c.get("id") for c in m["tool_calls"] if isinstance(c, dict)]
  return not (set(open_ids) - answered)


def _unread_start(messages: list) -> int:
  """Index after the last assistant turn: tool results from there are unread."""
  for i in range(len(messages) - 1, -1, -1):
    if isinstance(messages[i], dict) and messages[i].get("role") == "assistant":
      return i + 1
  return 0


def _has_images(message: dict) -> bool:
  content = message.get("content")
  return isinstance(content, list) and any(
      isinstance(p, dict) and p.get("type") in ("image_url", "image", "input_image") for p in content)


def _image_b64_chars(message: dict) -> int:
  """Base64 characters of the images of one message (what they add to the request body)."""
  total = 0
  for part in message.get("content") or []:
    if not isinstance(part, dict) or part.get("type") == "text":
      continue
    holder = part.get("image_url")
    url = holder.get("url") if isinstance(holder, dict) else holder
    if isinstance(url, str):
      total += len(url)
    source = part.get("source")
    if isinstance(source, dict) and isinstance(source.get("data"), str):
      total += len(source["data"])
  return total


def _without_images(message: dict, note: str) -> dict:
  parts = message["content"]
  texts = [p.get("text", "") for p in parts if isinstance(p, dict) and p.get("type") == "text"]
  count = sum(1 for p in parts if isinstance(p, dict) and p.get("type") != "text")
  return {**message, "content": ("\n".join(t for t in texts if t) + f"\n[{count} {note}]").strip()}


def prune_images(messages: list, high: int = IMAGE_MESSAGES_HIGH, low: int = IMAGE_MESSAGES_LOW,
                 budget: int = IMAGE_B64_BUDGET) -> int:
  """Bounds the images a conversation carries, in place; returns the messages changed.

  Nothing happens while at most `high` user messages hold images and their
  base64 stays within `budget`. Past either limit, all but the newest `low`
  image messages (fewer when those alone are over `budget`; the newest one
  always stays) lose their images and keep their text, with a note.
  """
  holders = [i for i, m in enumerate(messages)
             if isinstance(m, dict) and m.get("role") == "user" and _has_images(m)]
  sizes = {i: _image_b64_chars(messages[i]) for i in holders}
  if len(holders) <= high and sum(sizes.values()) <= budget:
    return 0
  keep, used = [], 0
  for i in reversed(holders):
    if keep and (len(keep) >= low or used + sizes[i] > budget):
      break
    keep.append(i)
    used += sizes[i]
  changed = 0
  for i in holders:
    if i not in keep:
      messages[i] = _without_images(messages[i], "image(s) removed to save context; view them again if needed")
      changed += 1
  return changed


# ---------------------------------------------------------------------------
# tier 1: old tool results become stubs (one large batch)
# ---------------------------------------------------------------------------
def _stub(content: str, name: str, arguments: Any) -> str:
  saved = FULL_OUTPUT_RE.search(content)
  where = f" The full output is saved at {saved.group(1)}: grep or slice it with python_run." if saved else ""
  head = content[:STUB_HEAD_CHARS].rstrip()
  return (
      f"{head}\n[... result of {name}({args_brief(arguments)}) trimmed to save context: "
      f"{len(content) - len(head)} characters removed.{where} Re-run the tool if needed ...]")


def _trim_plan(messages: list, keep_recent: int = KEEP_RECENT_RESULTS) -> tuple[list, int]:
  """Messages tier 1 would rewrite: [(index, new_content)], and characters saved."""
  unread = _unread_start(messages)
  calls = _call_index(messages)
  results = [i for i, m in enumerate(messages) if isinstance(m, dict) and m.get("role") == "tool"]
  plan, saved = [], 0
  old = results[:-keep_recent] if keep_recent > 0 else results
  for i in old:
    content = messages[i].get("content")
    if i >= unread or not isinstance(content, str) or len(content) <= TRIM_MIN_CHARS:
      continue
    if "trimmed to save context" in content[-400:]:
      continue
    name, arguments = calls.get(messages[i].get("tool_call_id"), ("tool", "{}"))
    new = _stub(content, name, arguments)
    if len(new) < len(content):
      plan.append((i, new))
      saved += len(content) - len(new)
  images = [i for i, m in enumerate(messages)
            if isinstance(m, dict) and m.get("role") == "user" and _has_images(m)]
  for i in images[:-KEEP_RECENT_IMAGES] if KEEP_RECENT_IMAGES > 0 else images:
    parts = messages[i]["content"]
    texts = [p.get("text", "") for p in parts if isinstance(p, dict) and p.get("type") == "text"]
    count = sum(1 for p in parts if isinstance(p, dict) and p.get("type") != "text")
    new = ("\n".join(t for t in texts if t)
           + f"\n[{count} image(s) removed to save context; view them again if needed]").strip()
    plan.append((i, new))
    saved += count * IMAGE_TOKENS * CHARS_PER_TOKEN
  return plan, saved


# ---------------------------------------------------------------------------
# tier 2: the middle of the conversation becomes one state summary
# ---------------------------------------------------------------------------
def _short(value: Any, limit: int) -> str:
  text = value if isinstance(value, str) else ("" if value is None else str(value))
  text = " ".join(text.split())
  return text if len(text) <= limit else text[: limit - 3] + "..."


def render_contract(contract: dict, max_chars: int = 3500) -> str:
  """Compact rendering of the contract: deliverable paths, hard constraints, objective."""
  if not isinstance(contract, dict):
    return ""
  lines = []
  kind = f"{contract.get('discipline') or 'unknown'} / {contract.get('task_type') or 'unknown'}"
  if kind != "unknown / unknown":
    lines.append(f"Task: {kind}")
  for d in (contract.get("deliverables") or [])[:30]:
    if not isinstance(d, dict):
      continue
    line = f"- {d.get('id') or 'D?'} {d.get('path') or '(no path)'} [{d.get('format') or d.get('kind') or '?'}]"
    needs = [_short(x, 60) for x in (d.get("required_contents") or [])[:12]]
    if needs:
      line += " must contain: " + "; ".join(needs)
    if d.get("template"):
      line += f" (template {d['template']})"
    lines.append(line)
  hard = [h for h in (contract.get("hard_constraints") or []) if isinstance(h, dict)]
  if hard:
    lines.append("Hard constraints:")
    for h in hard[:40]:
      limit = f" (limit {_short(h.get('limit'), 60)})" if h.get("limit") else ""
      lines.append(f"- {h.get('id') or 'H?'} {_short(h.get('statement'), 160)}{limit}")
  objective = contract.get("objective") or {}
  if isinstance(objective, dict) and objective.get("statement"):
    lines.append(
        f"Objective ({objective.get('direction') or 'none'}): {_short(objective.get('statement'), 200)}")
  reqs = [r for r in (contract.get("requirements") or []) if isinstance(r, dict)]
  if reqs:
    lines.append(f"Requirements recorded: {len(reqs)} (ids {_short(', '.join(str(r.get('id')) for r in reqs), 200)})")
  text = "\n".join(lines)
  return text if len(text) <= max_chars else text[:max_chars] + "\n[contract rendering cut]"


def render_ledger(ledger: dict, max_rows: int = 25) -> str:
  """Constraint-ledger status: counts, then the rows that are not passing."""
  if not isinstance(ledger, dict):
    return ""
  rows = [r for r in (ledger.get("constraints") or []) if isinstance(r, dict)]
  numbers = ledger.get("numbers") or []
  lines = []
  if rows:
    counts: dict = {}
    for r in rows:
      counts[r.get("status") or "unknown"] = counts.get(r.get("status") or "unknown", 0) + 1
    lines.append("Constraint rows: " + ", ".join(f"{n} {s}" for s, n in sorted(counts.items())))
    shown = [r for r in rows if r.get("status") != "pass"][:max_rows]
    for r in shown:
      value = ""
      if r.get("computed") is not None or r.get("limit") is not None:
        value = f" computed {_short(r.get('computed'), 30)} vs limit {_short(r.get('limit'), 30)} {_short(r.get('unit'), 12)}"
      hard = "hard" if r.get("hard", True) else "soft"
      lines.append(f"- {r.get('id')} [{r.get('status')}, {hard}] {_short(r.get('statement'), 140)}{value}".rstrip())
    passing = [str(r.get("id")) for r in rows if r.get("status") == "pass"]
    if passing:
      lines.append("Passing: " + _short(", ".join(passing), 300))
  if numbers:
    lines.append(f"Numbers ledger: {len(numbers)} entries (ledger_show lists them).")
  return "\n".join(lines)


def _files_written(state: Any) -> list:
  out, seen = [], set()
  meta = getattr(state, "meta", None)
  status = getattr(state, "deliverable_status", None) or {}
  for path, info in status.items():
    if not isinstance(path, str) or path in seen:
      continue
    seen.add(path)
    note = ""
    if isinstance(info, dict):
      if info.get("exists") is False:
        note = " (not written yet)"
      else:
        bits = []
        if info.get("size") is not None:
          bits.append(f"{info['size']} bytes")
        if info.get("parsed_ok") is False:
          bits.append("does NOT parse")
        note = f" ({', '.join(bits)})" if bits else ""
    out.append(f"- {path}{note}")
  for path in (meta.get("files_written") if isinstance(meta, dict) else None) or []:
    if isinstance(path, str) and path not in seen:
      seen.add(path)
      out.append(f"- {path}")
  return out[:80]


def _plan_headline(plan_md: str, max_lines: int = 12, max_chars: int = 900) -> str:
  lines = [ln.rstrip() for ln in (plan_md or "").splitlines() if ln.strip()]
  if not lines:
    return ""
  heads = [ln for ln in lines if ln.lstrip().startswith("#")]
  picked = [lines[0]] + [h for h in heads if h != lines[0]][: max_lines - 1] if len(heads) >= 3 else lines[:max_lines]
  text = "\n".join(_short(ln, 160) for ln in picked)
  return text if len(text) <= max_chars else text[:max_chars] + "..."


def _removed_digest(removed: list) -> tuple[list, list]:
  """Lines describing the removed turns: tool calls made, and the last few notes."""
  made, notes = [], []
  for m in removed:
    if not isinstance(m, dict) or m.get("role") != "assistant":
      continue
    for call in m.get("tool_calls") or []:
      if isinstance(call, dict):
        fn = call.get("function") or {}
        made.append(f"- {fn.get('name') or '?'}({args_brief(fn.get('arguments') or '{}')})")
    content = m.get("content")
    if isinstance(content, str) and content.strip():
      text = re.sub(r"<think>.*?(</think>|$)", "", content, flags=re.S).strip()
      if text:
        notes.append(_short(text, 400))
  return made[-40:], notes[-3:]


def build_summary(ctx: Any, removed: list) -> str:
  """The one user message that replaces the removed turns (no model call)."""
  state, cfg = ctx.state, ctx.cfg
  parts = [f"{SUMMARY_MARK} The harness removed {len(removed)} earlier messages to save context. "
           "This is the saved state of the work so far."]
  notebook = (getattr(state, "notebook", "") or "").strip()
  if notebook:
    parts.append("## Notebook (your working memory)\n" + notebook[: int(getattr(cfg, "notebook_max_chars", 4000)) + 200])
  else:
    parts.append("## Notebook\n(empty: record key facts, decisions and numbers with the notebook tool)")
  contract = render_contract(getattr(state, "contract", None) or {})
  if contract:
    parts.append("## Contract\n" + contract)
  ledger = render_ledger(getattr(state, "ledger", None) or {})
  if ledger:
    parts.append("## Ledger status\n" + ledger)
  files = _files_written(state)
  if files:
    parts.append("## Files written so far\n" + "\n".join(files))
  plan = _plan_headline(getattr(state, "plan_md", "") or "")
  if plan:
    parts.append("## Plan (headline)\n" + plan)
  made, notes = _removed_digest(removed)
  if made:
    parts.append("## Tool calls in the removed turns (most recent last)\n" + "\n".join(made))
  if notes:
    parts.append("## Your last notes before the cut\n" + "\n".join(f"- {n}" for n in notes))
  where = [str(p) for p in (getattr(state, "extracts", None), getattr(state, "work", None)) if p]
  saved = (f" Full tool outputs and document extracts are saved under {' and '.join(where)}:"
           " grep or slice them with python_run instead of reading whole files again.") if where else ""
  task_dir = getattr(state, "task_workdir", "") or ""
  copies = f" Saved copies of the plan and contract, when present, are in {task_dir} in the task container." if task_dir else ""
  parts.append(
      "The earlier turns were compacted: their tool results are gone from this conversation."
      f"{saved}{copies} Continue from this state; do not start over, and re-run a tool only when you need its"
      " result again.")
  text = "\n\n".join(parts)
  if len(text) > SUMMARY_MAX_CHARS:
    text = text[:SUMMARY_MAX_CHARS] + "\n[summary cut at the size limit]"
  return text


def _first_user(messages: list) -> int:
  """Index of the first user message (or of the last leading system message)."""
  for i, m in enumerate(messages):
    if isinstance(m, dict) and m.get("role") == "user":
      return i
  i = 0
  while i < len(messages) and isinstance(messages[i], dict) and messages[i].get("role") == "system":
    i += 1
  return i - 1


def _tail_start(messages: list, head_end: int, keep: int, keep_tokens: float, scale: float) -> int:
  """Index where the kept tail starts: a turn boundary, never a ``tool`` message."""
  n = len(messages)

  def boundary(i: int) -> bool:
    return not (isinstance(messages[i], dict) and messages[i].get("role") == "tool")

  cut = max(head_end, n - keep)
  while cut > head_end and not boundary(cut):
    cut -= 1
  # A tail far over the keep budget is shortened, but the newest assistant
  # turn and its results always stay whole.
  last_turn = max((i for i in range(n) if isinstance(messages[i], dict) and messages[i].get("role") == "assistant"),
                  default=n - 1)

  def tail_tokens(i: int) -> float:
    return estimate_tokens(messages[i:]) * scale

  while keep_tokens > 0 and tail_tokens(cut) > keep_tokens:
    nxt = next((i for i in range(cut + 1, min(last_turn, n - 1) + 1) if boundary(i)), None)
    if nxt is None:
      break
    cut = nxt
  return cut


def _summarise(ctx: Any, messages: list, force: bool, scale: float) -> int:
  """Tier 2, in place. Returns the number of messages replaced (0: nothing done)."""
  head_end = _first_user(messages) + 1
  keep = FORCED_TAIL_MESSAGES if force else KEEP_TAIL_MESSAGES
  keep_tokens = float(getattr(ctx.cfg, "compact_keep_tokens", 40_000) or 0)
  cut = _tail_start(messages, head_end, keep, keep_tokens, scale)
  removed = messages[head_end:cut]
  minimum = 1 if force else MIN_REPLACED
  if len(removed) < minimum:
    return 0
  first = removed[0].get("content") if isinstance(removed[0], dict) else None
  if len(removed) == 1 and isinstance(first, str) and first.startswith(SUMMARY_MARK):
    return 0  # only the previous summary is left to replace
  summary = {"role": "user", "content": build_summary(ctx, removed)}
  if message_chars(summary) >= sum(message_chars(m) for m in removed):
    return 0  # the summary would not be smaller than what it replaces
  messages[head_end:cut] = [summary]
  return len(removed)


# ---------------------------------------------------------------------------
# public entry points
# ---------------------------------------------------------------------------
async def compact(ctx: Any, messages: list, role: str, *, force: bool = False, scale: float = 1.0) -> bool:
  """Compacts `messages` in place without a model call. Returns whether it changed.

  Tier 1 (old tool results -> stubs, old images dropped) is applied alone when
  it brings the prompt under ``LOW_WATER`` of the trigger: one large rewrite
  that then leaves the prefix stable for many turns. Otherwise tier 2 replaces
  the middle of the conversation with one state summary. `force` (after a
  context-overflow error) always goes for tier 2 and keeps a shorter tail.
  `scale` corrects the character-based estimate with the ratio observed
  between real prompt tokens and the estimate.
  """
  if not isinstance(messages, list) or len(messages) < 3:
    return False
  scale = min(4.0, max(0.5, float(scale or 1.0)))
  limit = threshold(ctx.cfg, getattr(ctx, "model", None))
  before = estimate_tokens(messages) * scale
  plan, saved_chars = _trim_plan(messages)
  tier, trimmed, replaced = 0, 0, 0
  enough = before - (saved_chars / CHARS_PER_TOKEN) * scale <= LOW_WATER * limit
  if plan and enough and not force:
    tier = 1
  else:
    replaced = _summarise(ctx, messages, force, scale)
    if replaced:
      tier = 2
    elif plan:
      tier = 1  # nothing to summarise: trimming is still better than nothing
  if tier == 1:
    for index, new in plan:
      messages[index] = {**messages[index], "content": new}
    trimmed = len(plan)
  if not tier:
    return False
  fixes = ensure_valid(messages)
  after = estimate_tokens(messages) * scale
  state = ctx.state
  try:
    state.counters["compactions"] = state.counters.get("compactions", 0) + 1
    state.event("compaction", role=role, tier=tier, forced=bool(force), trimmed=trimmed, replaced=replaced,
                tokens_before=int(before), tokens_after=int(after), messages=len(messages), fixes=fixes)
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  await ctx.log(
      f"context: tier {tier} compaction ({role}): {trimmed} results trimmed, {replaced} messages replaced, "
      f"~{int(before)} -> ~{int(after)} tokens")
  return True


def shrink_hard(messages: list, keep_chars: int, target_tokens: int | None = None) -> int:
  """Emergency cut after a context-overflow error; returns how many messages changed.

  Every tool result longer than `keep_chars` keeps only its head and tail,
  oldest first, so the newest results are cut last (and not at all once the
  estimate is under `target_tokens`, when one is given). All images but the
  newest message's are dropped, and an over-long text message other than the
  first two is cut to four times `keep_chars`.
  """
  keep_chars = max(200, int(keep_chars))
  changed = 0
  images = [i for i, m in enumerate(messages)
            if isinstance(m, dict) and m.get("role") == "user" and _has_images(m)]
  for i in images[:-1]:
    parts = messages[i]["content"]
    texts = [p.get("text", "") for p in parts if isinstance(p, dict) and p.get("type") == "text"]
    messages[i] = {**messages[i], "content": ("\n".join(t for t in texts if t) + "\n[images removed to save context]").strip()}
    changed += 1
  for i, m in enumerate(messages):
    if target_tokens is not None and estimate_tokens(messages) <= target_tokens:
      break
    if not isinstance(m, dict):
      continue
    content = m.get("content")
    if not isinstance(content, str):
      continue
    if m.get("role") == "tool" and len(content) > keep_chars:
      messages[i] = {**m, "content": tooling.clip_text(content, keep_chars, "cut to fit the context window")}
      changed += 1
    elif m.get("role") == "user" and i > 1 and len(content) > 4 * keep_chars and not content.startswith(SUMMARY_MARK):
      messages[i] = {**m, "content": tooling.clip_text(content, 4 * keep_chars, "cut to fit the context window")}
      changed += 1
  return changed
