# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""task_io: reach the TASK container from a python_run script.  `import task_io as T`

Your script runs in the harness sandbox (real libraries, no network). The project
files and the deliverables live in the task container; this module is the door.
Remote paths are absolute task-container paths (a relative one resolves against
T.TASKDIR, the task's working directory). Local paths are ordinary files.

  T.WORK, T.OUT          Path: the sandbox working dir (the cwd, kept between calls) and WORK/out
  T.out(name) -> str     local path under OUT (folders created) for a file you will publish
  T.local(path) -> str   download a task file (cached; 400 MB at most); returns a local path, a
                         read-only file: save an edited version under OUT and publish that
  T.read_bytes(path), T.read_text(path)     content of a task file
  T.exists(path) -> bool
  T.stat(path) -> {"size","mtime","is_file","is_dir","is_link"} or None
  T.ls(path) -> [str]    direct children as full paths; folders end with "/"
  T.find(root, pattern=None, max_depth=6) -> [str]    files under root; pattern is a glob on the file name
  T.sh(command, timeout=120) -> (exit_code, output)   bash in the TASK container (few tools, no network);
                         output over 100 kB is cut in the middle (a note is printed): use T.local for file content
  T.publish(local_path, remote_path) -> {"path","size","sha256"}    upload (300 MB at most), verify, print a receipt
  T.write_text(remote_path, text), T.write_bytes(remote_path, data)  the same, from memory
  T.publish_dir(local_dir, remote_dir) -> [receipts]  upload a whole folder, keeping its layout

Errors: OSError subclasses where they fit (FileNotFoundError for a missing task file or local file,
IsADirectoryError, NotADirectoryError, PermissionError in a review step, which may only read: no
T.sh, no uploads), ValueError for a bad argument, T.TaskIOError (a RuntimeError) for everything else.
A file is in the task container only once publish / write_* has printed its receipt.

Example:
  import task_io as T, openpyxl
  src = T.find(T.TASKDIR, "*.xlsx")[0]
  wb = openpyxl.load_workbook(T.local(src), data_only=True)
  kw = [r[1] for r in wb.active.iter_rows(min_row=2, values_only=True) if isinstance(r[1], (int, float))]
  print(f"connected load = {sum(kw):.1f} kW ({len(kw)} rows of {src})")
  res = openpyxl.Workbook(); ws = res.active; ws.title = "Summary"
  ws.append(["Quantity", "Value", "Unit"]); ws.append(["Connected load", round(sum(kw), 1), "kW"])
  res.save(T.out("load_summary.xlsx"))
  T.publish(T.out("load_summary.xlsx"), T.TASKDIR + "/output/load_summary.xlsx")
"""

from __future__ import annotations

import fnmatch
import http.client
import json
import os
import posixpath
import sys
import tempfile
import time
import urllib.parse
from pathlib import Path

__all__ = [
    "WORK", "OUT", "TASKDIR", "TaskIOError", "out", "local", "read_bytes", "read_text",
    "exists", "stat", "ls", "find", "sh", "publish", "write_text", "write_bytes", "publish_dir",
]

WORK = Path(os.environ.get("PLE_WORK") or os.getcwd())
OUT = WORK / "out"
TASKDIR = os.environ.get("PLE_TASK_WORKDIR", "")

# One bridge request may move a large file between the containers.
_LONG = 1800.0

try:
  OUT.mkdir(parents=True, exist_ok=True)
except OSError:
  pass


class TaskIOError(RuntimeError):
  """A request to the task container failed (the message says why)."""


# ---------------------------------------------------------------- transport


def _endpoint():
  url, token = os.environ.get("PLE_BRIDGE_URL"), os.environ.get("PLE_BRIDGE_TOKEN")
  if not url or not token:
    raise TaskIOError("task_io works only inside python_run: no bridge to the task container here")
  parts = urllib.parse.urlsplit(url)
  return parts.hostname or "127.0.0.1", parts.port or 80, token


def _post(op, payload, timeout):
  """One HTTP round trip. Returns (status, body, sent): `sent` says the request left."""
  host, port, token = _endpoint()
  body = json.dumps(payload).encode("utf-8")
  conn = http.client.HTTPConnection(host, port, timeout=timeout)
  sent = False
  try:
    conn.request("POST", "/v1/" + op, body=body, headers={
        "Authorization": "Bearer " + token, "Content-Type": "application/json", "Connection": "close"})
    sent = True
    resp = conn.getresponse()
    return resp.status, resp.read(), sent
  except Exception as exc:
    exc.request_sent = sent  # read by _call to decide whether a retry is safe
    raise
  finally:
    conn.close()


def _call(op, payload, timeout=_LONG, idempotent=True):
  """Calls the bridge; retries once on a transient failure when that is safe."""
  payload = dict(payload)
  payload["run"] = os.environ.get("PLE_RUN_ID", "")
  last = ""
  for attempt in (0, 1):
    try:
      status, raw, _ = _post(op, payload, timeout)
    except TimeoutError:
      raise TaskIOError(f"{op}: no answer from the task bridge within {int(timeout)} s") from None
    except (OSError, http.client.HTTPException) as exc:
      last = f"{type(exc).__name__}: {exc}"
      if attempt == 0 and (idempotent or not getattr(exc, "request_sent", True)):
        time.sleep(0.5)
        continue
      raise TaskIOError(f"{op}: the task bridge did not answer ({last})") from None
    if status == 503 and attempt == 0:
      time.sleep(0.5)
      continue
    try:
      reply = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
      reply = None
    if not isinstance(reply, dict):
      raise TaskIOError(f"{op}: unreadable answer from the task bridge (HTTP {status})")
    if reply.get("ok"):
      return reply
    message = str(reply.get("error") or f"HTTP {status}")
    kind = reply.get("kind")
    if kind == "not_found":
      raise FileNotFoundError(message)
    if kind == "is_dir":
      raise IsADirectoryError(message)
    if kind == "read_only":
      raise PermissionError(message)
    raise TaskIOError(message)
  raise TaskIOError(f"{op}: the task bridge did not answer ({last})")


def _remote(path, what="path"):
  """Normalises a task-container path; refuses sandbox-local paths."""
  try:
    p = os.fspath(path)
  except TypeError:
    raise ValueError(f"{what} must be a path string, not {type(path).__name__}") from None
  if not isinstance(p, str) or not p.strip():
    raise ValueError(f"{what} must be a non-empty path string")
  p = p.strip()
  for local_root in (str(WORK), os.environ.get("PLE_MIRROR") or ""):
    if local_root and (p == local_root or p.startswith(local_root.rstrip("/") + "/")):
      raise ValueError(
          f"{p} is a sandbox-local path, not a task-container path: open it directly with open()")
  if not p.startswith("/"):
    p = posixpath.join(TASKDIR or "/", p)
  return posixpath.normpath(p)


# ---------------------------------------------------------------- reading


def out(name):
  """Local path `OUT/name` (parent folders created) for a file to publish."""
  p = OUT / str(name).lstrip("/")
  p.parent.mkdir(parents=True, exist_ok=True)
  return str(p)


def local(path, refresh=False):
  """Downloads a task-container file into the local cache; returns the local path.

  The copy is shared and read-only by convention: save modified versions under OUT.
  `refresh=True` forces a new download. Raises FileNotFoundError when it is missing.
  """
  reply = _call("local", {"path": _remote(path), "refresh": bool(refresh)})
  return str(reply["local"])


def read_bytes(path):
  """Content of a task-container file, as bytes."""
  with open(local(path), "rb") as f:
    return f.read()


def read_text(path, encoding="utf-8", errors="replace"):
  """Content of a task-container file, as text."""
  return read_bytes(path).decode(encoding, errors)


def stat(path):
  """{"size", "mtime", "is_file", "is_dir", "is_link"} of a task-container path, or None."""
  return _call("stat", {"path": _remote(path)}).get("stat")


def exists(path):
  """Whether the path exists in the task container."""
  return stat(path) is not None


def _entries(root, max_depth):
  reply = _call("find", {"root": root, "max_depth": int(max_depth)})
  rows = [e for e in reply.get("entries") or [] if isinstance(e, dict) and e.get("path")]
  if reply.get("truncated"):
    print(f"note: the listing of {root} is cut at {len(rows)} entries: list a subfolder or lower max_depth",
          file=sys.stderr, flush=True)
  return rows


def ls(path):
  """Direct children of a task-container folder: full paths, folders end with "/"."""
  root = _remote(path)
  rows = [e for e in _entries(root, 1) if posixpath.normpath(e["path"]) != root]
  if not rows:
    info = stat(root)
    if info is None:
      raise FileNotFoundError(f"{root}: no such folder in the task container")
    if not info.get("is_dir"):
      raise NotADirectoryError(f"{root} is a file, not a folder")
  return sorted(e["path"].rstrip("/") + ("/" if e.get("type") == "d" else "") for e in rows)


def find(root, pattern=None, max_depth=6, details=False):
  """Files under a task-container folder, sorted.

  `pattern` is a case-insensitive glob on the file name ("*.xlsx"), or on the whole
  path when it contains "/". `details=True` returns {"path","size","mtime","type"} rows.
  """
  base = _remote(root, "root")
  rows = [e for e in _entries(base, max_depth) if e.get("type") in ("f", "l")]
  if not rows and stat(base) is None:
    raise FileNotFoundError(f"{base}: no such folder in the task container")
  if pattern:
    pat = str(pattern).lower()
    rows = [e for e in rows if fnmatch.fnmatchcase(
        (e["path"] if "/" in pat else posixpath.basename(e["path"])).lower(), pat)]
  rows.sort(key=lambda e: e["path"])
  return rows if details else [e["path"] for e in rows]


def sh(command, timeout=120):
  """Runs `bash -c command` in the TASK container; returns (exit_code, output).

  Output is stdout and stderr together. A command that timed out returns exit code 124.
  Output over the task container's limit (100 kB) comes back with its middle cut out; a
  note on stderr says so. Raises PermissionError in a step that may only read.
  """
  if not isinstance(command, str) or not command.strip():
    raise ValueError("command must be a non-empty string")
  timeout = max(1, min(600, int(timeout or 120)))
  reply = _call("sh", {"command": command, "timeout": timeout}, timeout=timeout + 60, idempotent=False)
  output = str(reply.get("output") or "")
  if reply.get("truncated"):
    print(f"note: the output of this T.sh command was cut to {len(output.encode('utf-8', 'replace')):,} bytes "
          "(head and tail kept, the middle is missing): read file content with T.local(path) or "
          "T.read_text(path), or redirect the output to a file and fetch that", file=sys.stderr, flush=True)
  if reply.get("timed_out"):
    return 124, output + f"\n[timed out after {timeout} s]"
  return int(reply.get("exit_code", -1)), output


# ---------------------------------------------------------------- writing


def _publish(local_path, remote_path, quiet=False):
  src = os.path.abspath(os.fspath(local_path))
  if not os.path.isfile(src):
    hint = ""
    try:
      if os.path.isfile(os.fspath(remote_path)):
        hint = " (the arguments look swapped: publish(local_path, remote_path))"
    except (TypeError, ValueError):
      pass
    raise FileNotFoundError(f"publish: no local file {src}{hint}")
  dest = _remote(remote_path, "remote_path")
  size = os.path.getsize(src)
  reply = _call("publish", {"local": src, "remote": dest})
  receipt = {"path": str(reply.get("path") or dest), "size": int(reply.get("size", -1)),
             "sha256": str(reply.get("sha256") or "")}
  if receipt["size"] != size:
    raise TaskIOError(
        f"publish: {dest} holds {receipt['size']} bytes after the upload, the local file has {size}")
  if not quiet:
    print(f"published {receipt['path']} ({size:,} bytes, sha256 {receipt['sha256'][:12]})", flush=True)
  return receipt


def publish(local_path, remote_path):
  """Uploads a local file to the task container, verifies it, prints a one-line receipt.

  Returns {"path", "size", "sha256"}. Parent folders are created. Overwrites.
  """
  return _publish(local_path, remote_path)


def write_bytes(remote_path, data):
  """Writes bytes to a task-container file (verified); returns the receipt."""
  if isinstance(data, str):
    data = data.encode("utf-8")
  if not isinstance(data, (bytes, bytearray, memoryview)):
    raise ValueError(f"data must be bytes, not {type(data).__name__}")
  scratch = WORK / "tmp"
  scratch.mkdir(parents=True, exist_ok=True)
  fd, tmp = tempfile.mkstemp(prefix="write_", dir=str(scratch))
  try:
    with os.fdopen(fd, "wb") as f:
      f.write(data)
    return _publish(tmp, remote_path)
  finally:
    try:
      os.unlink(tmp)
    except OSError:
      pass


def write_text(remote_path, text, encoding="utf-8"):
  """Writes text to a task-container file (verified); returns the receipt."""
  if not isinstance(text, str):
    raise ValueError(f"text must be a string, not {type(text).__name__}")
  return write_bytes(remote_path, text.encode(encoding))


def publish_dir(local_dir, remote_dir):
  """Uploads every file under a local folder, keeping the layout; returns the receipts."""
  base = os.path.abspath(os.fspath(local_dir))
  if not os.path.isdir(base):
    raise NotADirectoryError(f"publish_dir: no local folder {base}")
  dest = _remote(remote_dir, "remote_dir")
  receipts = []
  for folder, dirs, files in os.walk(base):
    dirs.sort()
    for name in sorted(files):
      src = os.path.join(folder, name)
      rel = os.path.relpath(src, base).replace(os.sep, "/")
      receipts.append(_publish(src, posixpath.join(dest, rel), quiet=True))
  total = sum(r["size"] for r in receipts)
  print(f"published {len(receipts)} files to {dest}/ ({total:,} bytes)", flush=True)
  return receipts
