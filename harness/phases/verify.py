# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""Phase 4, verify: programmatic linters, then a review per ``cfg.verify_loop``.

* ``plan-then-verify``: a FRESH conversation for the verifier role (read-only
  tools), which sees the brief, the contract and the lint output but not the
  worker's reasoning. Its reply is ``PASS`` or a numbered gap list.
* ``self-check``: one review turn in the worker conversation instead.
* ``none``: the path-level lint only.

The gaps are merged with the lint issues (lint blockers first), de-duplicated,
capped at 15, numbered ``G1..`` and stored in ``state.issues``.
"""

from __future__ import annotations

import posixpath
import re

import taskbridge

from harness.phases import common
from harness.phases.common import PhaseResult

# "1. ...", "2) ...", "**3.** ...", "Gap 4: ...", "G5 ..." open a gap; "2.5 kN" inside a sentence does not
_ITEM = re.compile(
    r"^\s{0,6}(?:[-*]\s*)?(?:\*\*|__)?(?:"
    r"(?:(?:gap|issue|finding)\s*)?#?(\d{1,3})(?:\*\*|__)?\s*[.):\]](?:\*\*|__)?(?:\s+|$)"
    r"|[Gg](\d{1,3})(?:\*\*|__)?\s*[.):\]-]?(?:\*\*|__)?\s+)(.*)$",
    re.I)
_BULLET = re.compile(r"^\s{0,3}[-*•]\s+(.*)$")
_SEVERITY = re.compile(r"^\s*[\[(]?\s*\**\s*(blocker|critical|major|minor)\s*\**\s*[\])]?\s*[:|—–-]?\s*", re.I)
_SEVERITY_FIELD = re.compile(r"\bseverity\s*[:=]\s*\**\s*(blocker|critical|major|minor)\b", re.I)
_LABEL = re.compile(
    r"(?:^|[|;\n])\s*\**\s*(deliverable|file|path|location|where|problem|issue|what is wrong|gap|fix|"
    r"specific fix|remedy|severity)\s*\**\s*:\s*", re.I)
_LABEL_NAME = {
    "file": "deliverable", "path": "deliverable", "where": "location", "issue": "problem",
    "what is wrong": "problem", "gap": "problem", "specific fix": "fix", "remedy": "fix",
}
_CATEGORY = (
    (r"does not exist|not found|no such file|missing file|wrong (path|folder|directory|file ?name|extension)|"
     r"misnamed|renamed|symlink", "deliverable_path_wrong"),
    (r"cannot be (opened|parsed|read)|will not open|corrupt|unparse?able|invalid (json|xml|zip|xlsx|docx|pdf|ifc|dxf)|"
     r"malformed|not valid|empty file|zero bytes", "deliverable_unparseable"),
    (r"\bunits?\b|dimension(al)? (error|inconsisten)|conversion", "unit_error"),
    (r"hard constraint|exceed|breach|violat|over the limit|above the (limit|maximum)|below the (limit|minimum)|"
     r"clash|unserved|infeasible|does not comply|non-?complian", "hard_constraint_breach"),
    (r"constraint|limit not checked|not verified|unchecked", "constraint_missed"),
    (r"objective|baseline|sub-?optimal|cheaper|not optimi[sz]ed|over-?design", "objective_suboptimal"),
    (r"superseded|revision|conflict|outdated|wrong (source|document)|governing", "source_conflict"),
    (r"mismatch|recomput|arithmetic|does not (sum|add up|match|reconcile)|total|incorrect value|wrong value|"
     r"rounding", "arithmetic_error"),
    (r"input .*(missing|not found)|no data for", "missing_input"),
    (r"missing|omit|absent|not included|lacks?|no section|not addressed|incomplete", "requirement_omitted"),
)
_BLOCKER_WORDS = re.compile(
    r"does not exist|no such file|missing file|cannot be (opened|parsed)|corrupt|hard constraint|breach|violat|"
    r"clash|unserved|infeasible|empty file|zero bytes|wrong path", re.I)
_MINOR_WORDS = re.compile(r"\b(minor|cosmetic|typo|formatting|wording|style|nit)\b", re.I)


def is_pass(text: str) -> bool:
  """True when the reply is PASS alone (any case, Markdown and a full stop aside)."""
  stripped = (text or "").strip()
  if not stripped:
    return False
  first = next((ln.strip() for ln in stripped.splitlines() if ln.strip()), "")
  return first.strip("*_#`. :!\t").upper() == "PASS"


def _category(text: str) -> str:
  for pattern, category in _CATEGORY:
    if re.search(pattern, text, re.I):
      return category
  return "requirement_omitted"


def _match_deliverable(text: str, paths: list) -> str:
  low = text.lower()
  for p in paths:
    if p.lower() in low:
      return p
  for p in paths:
    name = posixpath.basename(p.rstrip("/")).lower()
    if name and re.search(r"(?<![\w.-])" + re.escape(name) + r"(?![\w-])", low):
      return p
  return ""


def _split_items(text: str) -> list:
  """The reply cut into gap texts: numbered items, else bullets, else the lot."""
  lines = (text or "").replace("\r\n", "\n").split("\n")
  items, current = [], None
  for line in lines:
    match = _ITEM.match(line)
    if match:
      current = [match.group(3).strip()]
      items.append(current)
    elif current is not None and line.strip():
      current.append(line.strip())
  if not items:
    current = None
    for line in lines:
      match = _BULLET.match(line)
      if match:
        current = [match.group(1).strip()]
        items.append(current)
      elif current is not None and line.strip() and line.startswith((" ", "\t")):
        current.append(line.strip())
  out = ["\n".join(part for part in item if part).strip() for item in items]
  out = [item for item in out if item]
  if not out and (text or "").strip():
    out = [(text or "").strip()]  # never drop a finding that could not be itemised
  return out


def parse_item(body: str, paths: list, source: str) -> dict:
  severity = ""
  match = _SEVERITY.match(body)
  if match:
    severity, body = match.group(1).lower(), body[match.end():]
  fields = {"deliverable": "", "location": "", "problem": "", "fix": ""}
  marks = list(_LABEL.finditer(body))
  if marks:
    lead = body[:marks[0].start()].strip(" |;—–-\n")
    for i, mark in enumerate(marks):
      end = marks[i + 1].start() if i + 1 < len(marks) else len(body)
      key = _LABEL_NAME.get(mark.group(1).lower(), mark.group(1).lower())
      value = " ".join(body[mark.end():end].split()).strip(" |;")
      if key == "severity":
        severity = severity or value.lower().strip("*[]() .")
      elif value and not fields[key]:
        fields[key] = value
    if lead:
      if not fields["problem"]:
        fields["problem"] = " ".join(lead.split())
      elif not fields["deliverable"]:
        fields["deliverable"] = " ".join(lead.split())
  else:
    parts = [" ".join(p.split()) for p in body.split("|")]
    parts = [p for p in parts if p]
    if len(parts) >= 4:
      fields.update(deliverable=parts[0], location=parts[1], problem=" | ".join(parts[2:-1]), fix=parts[-1])
    elif len(parts) == 3:
      fields.update(deliverable=parts[0], location=parts[1], problem=parts[2])
    else:
      fields["problem"] = " ".join(body.split())
  whole = " ".join(body.split())
  if not fields["problem"]:
    fields["problem"] = whole
  fields["fix"] = re.sub(r"^(?:specific\s+)?fix\s*:\s*", "", fields["fix"], flags=re.I)
  if not severity:
    found = _SEVERITY_FIELD.search(whole)
    severity = found.group(1).lower() if found else ""
  if severity == "critical":
    severity = "blocker"
  if severity not in common.SEVERITIES:
    severity = ("blocker" if _BLOCKER_WORDS.search(whole) else "minor" if _MINOR_WORDS.search(whole) else "major")
  named = _match_deliverable(fields["deliverable"] or "", paths) or _match_deliverable(whole, paths)
  return common.make_issue(
      fields["problem"], severity=severity, deliverable=named or fields["deliverable"][:200],
      location=fields["location"], fix=fields["fix"], source=source, category=_category(whole))


# "Structure: pass. All tabs present." is a check that held, not a gap
_CHECK_PASSED = re.compile(r"^\W{0,6}[^:|\n]{0,60}[:—–-]\s*\**\s*(?:pass(?:ed|es)?|ok|n/?a|not applicable)\b(?!\s*/)", re.I)
_CHECK_FAILED = re.compile(r"\b(?:fail(?:s|ed|ure)?|but|except|however|missing|wrong|mismatch|breach)\b", re.I)
_CLOCK_LINE = re.compile(r"^\W{0,6}clock\s*[:—–-]", re.I)
_PASS_WORD = re.compile(r"^(?:(?:overall|final|review|verdict|result|outcome)\W{0,4}(?:verdict|result)?\W{0,4})?PASS$", re.I)


def _passed_check(body: str) -> bool:
  """True for an item that only reports a check that passed (or the clock)."""
  first = (body or "").strip().split("\n", 1)[0]
  if _CLOCK_LINE.match(first):
    return True
  if not _CHECK_PASSED.match(first):
    return False
  plain = re.sub(r"\b(?:no|not|none|nothing|without|zero|0)\s+(?:\w+\s+){0,2}?"
                 r"(?:fail\w*|missing|wrong|mismatch\w*|breach\w*)", " ", body, flags=re.I)
  return not _CHECK_FAILED.search(plain)


# "PASS - all deliverables verified." / "PASS. The memo states ...": PASS, then a sentence
_PASS_LED = re.compile(r"^\W{0,6}PASS(?![A-Za-z])\W*(.*)$", re.I | re.S)
_NEGATED = re.compile(
    r"\b(?:no|not|none|nothing|without|zero|0)\s+(?:\w+\s+){0,2}?"
    r"(?:fail\w*|missing|wrong|mismatch\w*|breach\w*|gaps?|issues?|problems?|defects?|findings?|errors?|"
    r"omissions?|discrepanc\w+|deviations?|violations?)", re.I)
_NO_GAPS = re.compile(
    r"\b(?:no|zero|0)\s+(?:\w+\s+){0,2}?(?:gaps?|issues?|problems?|defects?|findings?|discrepanc\w+)\b"
    r"|\ball\s+(?:\w+\s+){0,3}?(?:pass(?:ed|es)?|verified|met|satisfied|hold|held)\b", re.I)
# words a sentence that reports something wrong can hardly do without
_PROBLEM_WORD = re.compile(
    r"\b(?:fail\w*|but|except\w*|however|missing|wrong\w*|mismatch\w*|breach\w*|not|no|never|none|cannot|"
    r"should|must|needs?|errors?|incorrect\w*|inconsisten\w+|invalid|differs?|different|lacks?|lacking|without|"
    r"instead|exceed\w*|gaps?|issues?|problems?|defects?|reservations?|caveats?|partial\w*|partly|mostly|only|"
    r"omit\w*|absent|incomplete|empty|corrupt\w*|violat\w*|unverified|unchecked|unclear|"
    r"rather|although|though|outdated|superseded|conflict\w*|typo\w*|"
    r"minor|major|blocker|critical|replace|recompute|rename)\b", re.I)


def _clean_sentence(text: str) -> bool:
  """True when `text` reports nothing wrong: no problem word is left once
  phrases such as "no gaps" or "nothing missing" are taken out."""
  return not _PROBLEM_WORD.search(_NEGATED.sub(" ", text or ""))


def _verdict_lines(text: str) -> tuple:
  """`(passed, body)`: PASS on the first or the last non-empty line is the
  verdict, standing alone or followed by a sentence that reports nothing
  wrong ("PASS - all deliverables verified"; "PASS with gaps" is not one);
  `body` is the reply without that line."""
  lines = text.splitlines()
  filled = [i for i, ln in enumerate(lines) if ln.strip()]
  for i in (filled[0], filled[-1]) if filled else ():
    line = lines[i].strip()
    if _PASS_WORD.match(line.strip("*_#`. :!\t")):
      return True, "\n".join(lines[:i] + lines[i + 1:])
    led = _PASS_LED.match(line.strip("*_#` \t"))
    if led and not _ITEM.match(lines[i]) and _clean_sentence(led.group(1)):
      return True, "\n".join(lines[:i] + lines[i + 1:])
  return False, text


def parse_review(text: str, paths: list, source: str = "verifier") -> tuple:
  """`(passed, issues)` from a reviewer's reply. An empty reply names no gaps.

  A check reported as passed ("3. Values: pass ...") is not a gap. PASS on
  the first or the last line (alone, or leading a sentence that reports
  nothing wrong) is the verdict; numbered gaps beside it still count and make
  the review fail. Unitemised prose is one finding, unless it reports nothing
  wrong: then it is a pass ("No gaps found.") or no verdict at all.
  """
  text = (text or "").strip()
  if not text:
    return False, []
  passed, body = _verdict_lines(text)
  if passed and not any(_ITEM.match(line) for line in body.splitlines()):
    return True, []
  found = _split_items(body)
  if found == [body.strip()] and not passed:
    # prose that could not be itemised: "No gaps found." is a pass; a sentence
    # that reports nothing wrong at all ("Let me open the file first.") is no
    # verdict; anything else is kept whole as one finding
    if _clean_sentence(body):
      return bool(_NO_GAPS.search(body)), []
  items = [item for item in found if not _passed_check(item)]
  issues = [parse_item(item, paths, source) for item in items]
  if not issues and len(found) > 1:
    passed = True  # every check was reported, and reported as passed
  return (passed and not issues), issues


# ---------------------------------------------------------------------------
# lint
# ---------------------------------------------------------------------------
async def existence_issues(ctx) -> list:
  """The built-in path check: every contracted path exists, is regular, non-empty."""
  issues = []
  status = await common.stat_deliverables(ctx)
  kinds = {d["path"]: str(d.get("kind") or "file") for d in common.deliverable_rows(ctx)}
  for path, info in status.items():
    if common.state_of(info) == "unknown":
      continue  # the container gave no answer: not checked, which is not "missing"
    if not info.get("exists"):
      issues.append(common.make_issue(
          "the deliverable does not exist at its contracted path", severity="blocker", deliverable=path,
          fix="write the file at exactly this path", category="deliverable_path_wrong"))
    elif info.get("is_link"):
      issues.append(common.make_issue(
          "the deliverable is a symbolic link; graders collect regular files only", severity="blocker",
          deliverable=path, fix="replace the link with a regular file", category="deliverable_path_wrong"))
    elif kinds.get(path) != "dir" and info.get("is_dir"):
      issues.append(common.make_issue(
          "a folder sits where the contract names a file", severity="blocker", deliverable=path,
          fix="write the file itself at this path", category="deliverable_path_wrong"))
    elif kinds.get(path) != "dir" and not info.get("size"):
      issues.append(common.make_issue(
          "the deliverable is an empty file", severity="blocker", deliverable=path,
          fix="write its content", category="deliverable_unparseable"))
  return issues


_TIMED_OUT = object()


async def lint(ctx, quick: bool = False, path_only: bool = False, until: float | None = None) -> list:
  """Lint issues from the linters module, or the built-in existence check.

  Time-boxed twice: the linters get a clock-derived `budget_sec` of their own,
  and the whole call is given up a little after it, so a container request
  that is never answered cannot hold the phase until the hard stop."""
  budget = min(lint_budget(ctx, until, quick=True), 30.0) if path_only else lint_budget(ctx, until, quick=quick)
  linters = common.optional("tools.linters")
  if linters is not None:
    try:
      if path_only and hasattr(linters, "path_check"):
        call = linters.path_check(ctx, budget_sec=budget)
      else:
        call = linters.run_linters(ctx, quick=quick, budget_sec=budget)
      raw = await common.bounded(ctx, call, budget + 15.0, _TIMED_OUT)
      if raw is _TIMED_OUT:
        return []  # nothing could be checked: not the same as "nothing is wrong", and not a gap either
      return common.clean_issues(raw, "lint")
    except taskbridge.Cancelled:
      raise
    except Exception as exc:  # pylint: disable=broad-exception-caught
      common.record_failure(ctx, "review", "tool_call_error", detected_by="tool_error", tool="linters",
                            note=f"linters raised {type(exc).__name__} at {common.where(exc)}")
  try:
    return await common.bounded(ctx, existence_issues(ctx), min(budget, 60.0), []) or []
  except taskbridge.Cancelled:
    raise
  except Exception:  # pylint: disable=broad-exception-caught
    return []


# ---------------------------------------------------------------------------
# reviews
# ---------------------------------------------------------------------------
# how a review step may end and still have given a verdict: "answer" is the
# reviewer's own reply, the others are its reply to "stop and answer"
_VERDICT_STOPS = ("answer", "wrap_up", "frozen", "turn_cap", "budget")


def _verdict(ctx, result, source: str) -> tuple:
  """`(stop, passed, issues)` of a review step.

  A step that ended in an error has no verdict: its `text` is whatever the
  reviewer last said while it was still working ("Let me open the memo
  first."), not a gap list. A step that was cut short (time, turns, budget)
  counts only when its closing reply itemises gaps or says PASS."""
  stop = str(getattr(result, "stop", "") or "")
  text = getattr(result, "text", "") or ""
  if stop not in _VERDICT_STOPS:
    return stop, False, []
  passed, issues = parse_review(text, ctx.state.deliverable_paths(), source)
  if stop != "answer" and issues and not passed:
    itemised = any(_ITEM.match(line) or _BULLET.match(line) for line in text.splitlines())
    if not itemised:
      return stop, False, []
  return stop, passed, issues


def lint_budget(ctx, until: float | None = None, quick: bool = False) -> float:
  """Seconds the linters may take now: a share of the time to `until` (to the
  freeze threshold when no `until` is given), within 20..300 s (10..60 s for
  a quick run) and never past the hard stop."""
  low, high = (10.0, 60.0) if quick else (20.0, 300.0)
  now = common.left(ctx)
  if now is None:
    return high
  clock = ctx.clock
  if until is None:
    try:
      until = float(clock.phase_until("repair"))
    except Exception:  # pylint: disable=broad-exception-caught
      until = 0.0
  window = max(0.0, now - float(until))
  budget = min(high, max(low, 0.25 * window))
  hard = float(getattr(clock, "hard_stop_sec", 0.0) or 0.0)
  return max(2.0, min(budget, now - hard - 2.0))


async def review_fresh(ctx, until: float, lint_issues: list) -> tuple:
  """Runs the fresh-context verifier; returns (stop, passed, issues)."""
  messages = common.conversation(
      common.system_for("verifier", ctx),
      common.user_for("verify", ctx, lint=common.render_issues(lint_issues), until=until))
  ctx.convos["verifier"] = messages  # kept for the trajectory only; every review starts fresh
  pyrun = common.optional("tools.pyrun") if ctx.tools.get("python_run") is not None else None
  if pyrun is not None:
    try:
      pyrun.set_read_only(ctx, True)  # the reviewer may compute but not change the task container
    except Exception:  # pylint: disable=broad-exception-caught
      pyrun = None
  try:
    result = await common.run_agent(
        ctx, role="verifier", messages=messages, tools=ctx.tools.for_role("verifier"), until=until)
  finally:
    if pyrun is not None:
      try:
        pyrun.set_read_only(ctx, False)
      except Exception:  # pylint: disable=broad-exception-caught
        pass
  return _verdict(ctx, result, "verifier")


async def review_self(ctx, until: float, lint_issues: list) -> tuple:
  """One self-review turn in the worker conversation; (stop, passed, issues)."""
  messages = ctx.convos.get("worker")
  if not messages:
    return "skipped", False, []
  messages.append({"role": "user", "content": common.user_for(
      "self_check", ctx, lint=common.render_issues(lint_issues), until=until, fresh=False)})
  result = await common.run_agent(
      ctx, role="worker", messages=messages, tools=ctx.tools.for_role("worker"), until=until)
  return _verdict(ctx, result, "self")


async def run(ctx, until: float, lint_only: bool = False) -> PhaseResult:
  mode = getattr(ctx.cfg, "verify_loop", "plan-then-verify")
  lint_issues: list = []
  review_issues: list = []
  stop, note, passed = "", "", False
  try:
    lint_issues = await lint(ctx, path_only=(mode == "none"), until=until)
    can_review = (not lint_only and mode != "none" and common.budget_ok(ctx) and not common.frozen(ctx)
                  and common.can_start(ctx, until))
    if can_review:
      if mode == "self-check":
        stop, passed, review_issues = await review_self(ctx, until, lint_issues)
      else:
        stop, passed, review_issues = await review_fresh(ctx, until, lint_issues)
      if not passed and not review_issues:
        note = "the review gave no verdict"
    else:
      stop = "lint_only"
      note = "lint only" if (lint_only or mode == "none") else "no time or budget for a review: lint only"
  except taskbridge.Cancelled:
    raise
  except Exception as exc:  # pylint: disable=broad-exception-caught
    common.record_failure(ctx, "review", "protocol_error", detected_by="tool_error",
                          note=f"verify phase raised {type(exc).__name__} at {common.where(exc)}")
    stop, note = "error", type(exc).__name__
  issues = common.merge_issues(lint_issues, review_issues)
  ctx.state.issues = issues
  ctx.state.meta["verify"] = {
      "mode": mode, "lint": len(lint_issues), "review": len(review_issues), "passed": bool(passed),
      "stop": stop, "rounds": int((ctx.state.meta.get("verify") or {}).get("rounds", 0)) + 1}
  ctx.state.save()
  await ctx.log_json(
      "verify_phase", mode=mode, stop=stop, issues=len(issues), by_severity=common.tally(issues, "severity"),
      by_category=common.tally(issues, "category"), by_source=common.tally(issues, "source"))
  return PhaseResult(ok=not issues, stop=stop, text=common.render_issues(issues), note=note)
