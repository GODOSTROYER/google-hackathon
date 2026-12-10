# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""The plain tools: ``bash``, ``read_file``, ``write_file``.

They are the whole tool surface with ``tool_surface == "bash"`` and the
general-purpose fallback next to the richer tools otherwise. Everything goes
through ``ctx.io``. Handlers never raise for an ordinary failure: they return
``error: ...`` text the model can act on.
"""

from __future__ import annotations

import posixpath
import re
import shlex
import time

import taskbridge

from harness import tooling

DEFAULT_LINES = 400  # lines shown when a long file is read without a slice
MAX_LINES = 5000
WHOLE_CHARS = 60_000  # a file up to this size is returned whole when no slice is asked
LOCAL_READ_MAX = 4_000_000  # larger files are sliced inside the task container
SNIFF_BYTES = 8192
SLICE_CHARS = 400_000  # most text one sliced read brings back
# a command that leaves something running after it returns
_BACKGROUND = re.compile(r"\bnohup\b|\bsetsid\b|\bdisown\b|(?<![&|>])&\s*(?:$|[\n;)])", re.M)
_CLEARED_ENV = re.compile(r"\benv\s+(?:-i\b|--ignore-environment\b|-\s)")
_MAGIC = (
    (b"%PDF", "PDF"), (b"PK\x03\x04", "zip container (xlsx/docx/pptx/zip)"), (b"\xd0\xcf\x11\xe0", "OLE document"),
    (b"\x89PNG", "PNG image"), (b"\xff\xd8\xff", "JPEG image"), (b"GIF8", "GIF image"), (b"\x1f\x8b", "gzip"),
    (b"\x7fELF", "ELF binary"), (b"II*\x00", "TIFF image"), (b"MM\x00*", "TIFF image"), (b"AC10", "DWG drawing"),
    (b"SQLite format 3", "SQLite database"),
)


def job_marker(ctx) -> str:
  """Environment marker carried by background jobs started through `bash`."""
  return "PLE_HARNESS_JOB=" + re.sub(r"[^A-Za-z0-9]", "", str(ctx.state.dir.name))[:24]


def binary_kind(head: bytes) -> str | None:
  """Names the kind of a binary file from its first bytes; None for text."""
  for magic, kind in _MAGIC:
    if head.startswith(magic):
      return kind
  if not head:
    return None
  if head[:2] in (b"\xff\xfe", b"\xfe\xff"):
    return None  # UTF-16 text with a byte-order mark
  if b"\x00" in head:
    return "binary"
  odd = sum(1 for b in head if b < 9 or 13 < b < 32)
  return "binary" if odd > len(head) * 0.10 else None


def _limits(ctx) -> dict:
  limits = getattr(ctx.session, "limits", None)
  return limits if isinstance(limits, dict) else {}


def _scratch(ctx) -> str:
  return ctx.state.task_workdir or getattr(ctx.cfg, "task_workdir", "") or "/tmp"


def _has(ctx, name: str) -> bool:
  try:
    return ctx.tools.get(name) is not None
  except Exception:  # pylint: disable=broad-exception-caught
    return False


def _save_output(ctx, text: str) -> str | None:
  """Keeps a long output in the serve container for python_run to slice."""
  try:
    folder = ctx.state.work / "tool_out"
    folder.mkdir(parents=True, exist_ok=True)
    n = ctx.state.counters.get("shell_outputs", 0) + 1
    ctx.state.counters["shell_outputs"] = n
    if n > 400:  # bounded: /tmp is 1 GB for everything
      return None
    path = folder / f"bash_{n:04d}.txt"
    path.write_text(text, encoding="utf-8", errors="replace")
    return str(path)
  except OSError:
    return None


async def _bash(ctx, args: dict):
  command = args.get("command")
  if not isinstance(command, str) or not command.strip():
    return tooling.ToolResult("error: `command` must be a non-empty string", ok=False)
  if ctx.io is None:
    return tooling.ToolResult("error: the task container is not reachable", ok=False)
  cap = taskbridge.positive_int(_limits(ctx).get("exec_timeout_sec"), 600, taskbridge.MAX_TIMEOUT_SEC)
  default = taskbridge.positive_int(getattr(ctx.cfg, "exec_timeout_sec", 120), 120, cap)
  timeout = taskbridge.positive_int(args.get("timeout_sec"), default, cap)
  notes = []
  sent = command
  if _BACKGROUND.search(command):
    # jobs left running carry a marker, so the close phase can stop them
    sent = f"export {job_marker(ctx)}; {command}"
    ctx.state.meta["background_jobs"] = int(ctx.state.meta.get("background_jobs") or 0) + 1
    if _CLEARED_ENV.search(command):
      notes.append("[a background job started with a cleared environment is not stopped for you: stop it "
                   "yourself before you finish, or it can change files while they are collected]")
  result = await ctx.io.sh(sent, timeout)
  _forget_absent(ctx)
  if result.exit_code == -1 and result.output.startswith("error:"):
    return tooling.ToolResult(result.output, ok=False)
  text = f"exit code {result.exit_code}\n{result.output}"
  if result.timed_out:
    notes.append(f"[stopped at the {timeout} s limit (the most is {cap} s): run a longer job in the background, "
                 f"`nohup <command> > {_scratch(ctx)}/job.log 2>&1 &`, and poll its log]")
  if result.truncated:
    cut = taskbridge.positive_int(_limits(ctx).get("max_output_bytes"), 100_000)
    notes.append(f"[the output was cut to {cut} bytes, head and tail kept: redirect it to a file under "
                 f"{_scratch(ctx)} and read slices of it with read_file (start_line, max_lines) or grep]")
  if notes:
    text = text.rstrip("\n") + "\n" + "\n".join(notes)
  full_path = None
  if len(text) > int(getattr(ctx.cfg, "tool_result_chars", 6000)) and _has(ctx, "python_run"):
    full_path = _save_output(ctx, text)
  return tooling.ToolResult(text, ok=True, full_path=full_path)


def _forget_absent(ctx) -> None:
  """A command may have created a deliverable that an earlier check did not
  find: such "missing" entries go back to "not checked" (the next check, or
  the close phase, looks again), so no message reports a stale MISSING."""
  try:
    status = ctx.state.deliverable_status
    for path in [p for p, info in status.items() if isinstance(info, dict) and info.get("exists") is False]:
      status.pop(path, None)
  except Exception:  # pylint: disable=broad-exception-caught
    pass


def _numbered(lines: list, first: int) -> str:
  return "\n".join(f"{first + i:>6}\t{line}" for i, line in enumerate(lines))


def _binary_error(ctx, path: str, kind: str, size: int) -> tooling.ToolResult:
  how = ("use read_any for it" if _has(ctx, "read_any")
         else "inspect it with shell tools (file, unzip -l, pdftotext, strings) or a script")
  return tooling.ToolResult(f"error: {path} is not a text file ({kind}, {size} bytes): {how}", ok=False)


async def _read_file(ctx, args: dict):
  path = args.get("path")
  if not isinstance(path, str) or not path.strip():
    return tooling.ToolResult("error: `path` must be a non-empty string", ok=False)
  if ctx.io is None:
    return tooling.ToolResult("error: the task container is not reachable", ok=False)
  sliced = args.get("start_line") is not None or args.get("max_lines") is not None
  start = taskbridge.positive_int(args.get("start_line"), 1)
  count = taskbridge.positive_int(args.get("max_lines"), DEFAULT_LINES, MAX_LINES)
  info = await ctx.io.stat(path)
  if info is None:
    return tooling.ToolResult(f"error: {path} does not exist (paths are relative to {ctx.workdir})", ok=False)
  if info.get("is_dir"):
    return tooling.ToolResult(f"error: {path} is a directory: list it with bash (ls -la)", ok=False)
  size = int(info.get("size") or 0)
  try:
    if size > LOCAL_READ_MAX:
      return await _read_large(ctx, path, size, start, count)
    data = await ctx.io.read_bytes(path)
  except taskbridge.Cancelled:
    raise
  except Exception as exc:  # pylint: disable=broad-exception-caught
    return tooling.ToolResult(f"error: {type(exc).__name__}: {exc}", ok=False)
  kind = binary_kind(data[:SNIFF_BYTES])
  if kind:
    return _binary_error(ctx, path, kind, len(data))
  if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
    text = data.decode("utf-16", "replace")
  else:
    text = data.decode("utf-8-sig", "replace")
  if not sliced and len(text) <= WHOLE_CHARS:
    return tooling.ToolResult(text if text else "(the file is empty)")
  lines = text.splitlines()
  total = len(lines)
  if start > total:
    return tooling.ToolResult(f"error: {path} has {total} lines; start_line {start} is past the end", ok=False)
  chunk = lines[start - 1:start - 1 + count]
  last = start + len(chunk) - 1
  head = f"[{path}: lines {start}-{last} of {total}"
  if last < total:
    head += f"; next: start_line={last + 1}"
  return tooling.ToolResult(f"{head}]\n{_numbered(chunk, start)}")


async def _read_large(ctx, path: str, size: int, start: int, count: int) -> tooling.ToolResult:
  """Slices a big file inside the task container instead of fetching it."""
  q = shlex.quote(ctx.io.abspath(path))
  sniff = await ctx.io.sh(f"head -c {SNIFF_BYTES} -- {q} | tr -d '\\000' | wc -c", 60)
  try:
    if int(sniff.output.strip().split()[-1]) < min(SNIFF_BYTES, size):
      return _binary_error(ctx, path, "binary", size)
  except (ValueError, IndexError):
    pass
  last = start + count - 1
  result = await ctx.io.sh(f"sed -n '{start},{last}p;{last}q' -- {q} | head -c {SLICE_CHARS}", 120)
  if result.exit_code != 0:
    return tooling.ToolResult(f"error: could not read {path}: {result.output.strip()[-300:]}", ok=False)
  lines = result.output.splitlines()
  if not lines:
    return tooling.ToolResult(f"error: {path} has no line {start} ({size} bytes in all)", ok=False)
  head = (f"[{path}: lines {start}-{start + len(lines) - 1} ({size} bytes in all); next: "
          f"start_line={start + len(lines)}]")
  return tooling.ToolResult(f"{head}\n{_numbered(lines, start)}")


def _contract_note(ctx, apath: str, size: int, sha256: str | None) -> str:
  """Updates the deliverable status; returns a warning for a near-miss path."""
  paths = ctx.state.deliverable_paths()
  normal = posixpath.normpath(apath)
  for p in paths:
    if posixpath.normpath(ctx.io.abspath(p)) == normal:
      entry = dict(ctx.state.deliverable_status.get(p) or {})
      entry.update({"exists": True, "size": size, "sha256": sha256, "is_file": True, "is_dir": False,
                    "t": round(time.monotonic() - ctx.state.t0, 1)})
      entry.pop("parsed_ok", None)  # the content changed: any earlier parse verdict is stale
      ctx.state.deliverable_status[p] = entry
      return ""
  name = posixpath.basename(normal).lower()
  for p in paths:
    if posixpath.basename(p.rstrip("/")).lower() == name:
      return (f"\nnote: the contract names this deliverable as {p}; the file just written is at {apath}. "
              "Graders read the exact path.")
  return ""


async def _write_file(ctx, args: dict):
  path, content = args.get("path"), args.get("content")
  if not isinstance(path, str) or not path.strip():
    return tooling.ToolResult("error: `path` must be a non-empty string", ok=False)
  if not isinstance(content, str):
    return tooling.ToolResult("error: `content` must be a string (the whole text of the file)", ok=False)
  if ctx.io is None:
    return tooling.ToolResult("error: the task container is not reachable", ok=False)
  data = content.encode("utf-8", "replace")
  apath = ctx.io.abspath(path)
  try:
    done = await ctx.io.write_bytes(apath, data)
  except taskbridge.Cancelled:
    raise
  except Exception as exc:  # pylint: disable=broad-exception-caught
    return tooling.ToolResult(f"error: {type(exc).__name__}: {exc}", ok=False)
  size = int(done.get("size", len(data))) if isinstance(done, dict) else len(data)
  sha = done.get("sha256") if isinstance(done, dict) else None
  note = _contract_note(ctx, apath, size, sha)
  return tooling.ToolResult(f"wrote {size} bytes to {apath}{note}")


def specs(ctx) -> list:
  cap = taskbridge.positive_int(_limits(ctx).get("exec_timeout_sec"), 600, taskbridge.MAX_TIMEOUT_SEC)
  default = taskbridge.positive_int(getattr(ctx.cfg, "exec_timeout_sec", 120), 120, cap)
  return [
      tooling.ToolSpec(
          name="bash",
          description=(
              f"Run a bash command in the task container and return its exit code and output. Each call is a "
              f"fresh shell starting in {ctx.workdir} (no `cd` or variables carry over). Limit {default} s by "
              f"default, at most {cap} s. Output beyond about 100 KB is cut: redirect long output to a file "
              "and read slices of it."),
          parameters=tooling.params(
              ["command"], command="string: the command line (bash -c)",
              timeout_sec=f"integer: seconds before the command is stopped (default {default}, at most {cap})"),
          handler=_bash, access=tooling.READ, exclusive=True),
      tooling.ToolSpec(
          name="read_file",
          description=(
              "Read a text file from the task container. A short file comes back whole; pass start_line and "
              "max_lines to read a numbered slice of a long one. Binary files (PDF, xlsx, docx, images) are "
              "refused."),
          parameters=tooling.params(
              ["path"], path=f"string: file path (relative paths start at {ctx.workdir})",
              start_line="integer: first line to show, from 1",
              max_lines=f"integer: number of lines to show (default {DEFAULT_LINES}, at most {MAX_LINES})"),
          handler=_read_file, access=tooling.READ),
      tooling.ToolSpec(
          name="write_file",
          description=(
              "Create or overwrite a plain-text file in the task container with exactly `content` (UTF-8); "
              "parent folders are created. Reports the bytes written."),
          parameters=tooling.params(
              ["path", "content"], path=f"string: file path (relative paths start at {ctx.workdir})",
              content="string: the whole text of the file"),
          handler=_write_file, access=tooling.WRITE),
  ]
