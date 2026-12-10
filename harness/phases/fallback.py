# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""The emergency single-loop worker: the kit's plan-verify WORKER in one
conversation. Used when the staged loop dies before any deliverable exists, so
the task still gets an attempt with whatever time is left.
"""

from __future__ import annotations

from harness.phases import build
from harness.phases.common import PhaseResult


async def run(ctx, until: float) -> PhaseResult:
  return await build.work(ctx, until, role="fallback", system_role="fallback", step="fallback")
