# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""Code that runs INSIDE python_run subprocesses, not in the harness process.

This directory is put on the subprocess's PYTHONPATH, so model-written scripts
can `import task_io`. Everything here is standard library only.

The harness itself only needs two things from this package: where the
directory is, and the reference text of the helper for the tool guide.
"""

from __future__ import annotations

import ast
from pathlib import Path

RUNTIME_DIR = Path(__file__).resolve().parent


def task_io_reference() -> str:
  """The module docstring of `task_io.py`: the API reference shown to the model.

  Read from the source without importing it (the module is meant for the
  subprocess and reads its bridge address from the environment).
  """
  try:
    source = (RUNTIME_DIR / "task_io.py").read_text(encoding="utf-8")
    return ast.get_docstring(ast.parse(source)) or ""
  except (OSError, SyntaxError, ValueError):
    return ""
