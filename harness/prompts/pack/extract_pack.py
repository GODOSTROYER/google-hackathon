# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""Extracts the prompt pack, byte for byte, from the build spec ("PLE build kit").

The pack files next to this script are the bodies of the fenced blocks of the
spec's section 3 ("The prompt pack"): the master prompt (system + first user
turn) and the eight stage prompts (system + first user turn each). A body is
every byte between the line that opens a fence and the line that closes it, so
each stored file ends with the newline of its last body line.

Nothing at run time imports this file. It exists so the stored pack can be
regenerated and checked against the spec:

  python harness/prompts/pack/extract_pack.py SPEC.md.txt            # check
  python harness/prompts/pack/extract_pack.py SPEC.md.txt --write    # rewrite
"""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path

PACK_DIR = Path(__file__).resolve().parent

SECTION_START = b"## 3. The prompt pack"
MASTER_HEADING = b"### 3.1 The master prompt"
STAGE_NAMES = {
    1: "stage1_inventory",
    2: "stage2_requirements",
    3: "stage3_planning",
    4: "stage4_calculation",
    5: "stage5_writing",
    6: "stage6_review",
    7: "stage7_repair",
    8: "stage8_failure_log",
}
EXPECTED = ["master_system", "master_user"] + [
    f"{STAGE_NAMES[n]}_{part}" for n in sorted(STAGE_NAMES) for part in ("system", "user")
]


def extract(spec: bytes) -> dict:
  """Returns {file stem: body bytes} for the 18 prompt bodies of the spec.

  Raises ValueError when the spec does not have the expected shape (a fence
  left open, a prompt missing or present twice).
  """
  out: dict = {}
  in_section = False
  prefix = None  # "master" or "stageN_<name>" of the heading being read
  role = None  # "system" or "user": which body the next fence holds
  body = None  # list of lines while inside a fence
  for line in spec.splitlines(keepends=True):
    text = line.rstrip(b"\r\n")
    if body is not None:
      if text.strip() == b"```":
        if prefix is None or role is None:
          raise ValueError("fenced block with no prompt heading before it")
        key = f"{prefix}_{role}"
        if key in out:
          raise ValueError(f"{key} appears twice")
        out[key] = b"".join(body)
        body, role = None, None
      else:
        body.append(line)
      continue
    if text.startswith(b"## "):
      if in_section:
        break
      in_section = text.startswith(SECTION_START)
      continue
    if not in_section:
      continue
    if text.startswith(b"```"):
      body = []
      continue
    if text.startswith(MASTER_HEADING):
      prefix, role = "master", None
    elif text.startswith(b"#### ") and text[5:6].isdigit() and text[6:7] == b".":
      prefix, role = STAGE_NAMES.get(int(text[5:6])), None
    elif text.strip(b"#* ").lower() == b"system prompt":
      role = "system"
    elif text.strip(b"#* ").lower() == b"first user turn":
      role = "user"
    elif text.startswith(b"### "):
      prefix, role = None, None
  if body is not None:
    raise ValueError("a fenced block is not closed")
  missing = [k for k in EXPECTED if k not in out]
  extra = [k for k in out if k not in EXPECTED]
  if missing or extra:
    raise ValueError(f"missing {missing}, unexpected {extra}")
  return out


def sha256sums(bodies: dict) -> str:
  """The SHA256SUMS text for a set of bodies (sha256, two spaces, file name)."""
  return "".join(
      f"{hashlib.sha256(bodies[k]).hexdigest()}  {k}.txt\n" for k in EXPECTED)


def main(argv: list) -> int:
  if len(argv) < 2:
    print(__doc__)
    return 2
  bodies = extract(Path(argv[1]).read_bytes())
  write = "--write" in argv[2:]
  bad = 0
  for key in EXPECTED:
    path = PACK_DIR / f"{key}.txt"
    if write:
      path.write_bytes(bodies[key])
    same = path.is_file() and path.read_bytes() == bodies[key]
    bad += 0 if same else 1
    print(f"{'ok  ' if same else 'DIFF'} {key}.txt {len(bodies[key])} bytes")
  if write:
    (PACK_DIR / "SHA256SUMS").write_text(sha256sums(bodies), encoding="utf-8")
  return 1 if bad else 0


if __name__ == "__main__":
  sys.exit(main(sys.argv))
