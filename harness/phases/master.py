# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""The single-conversation variant (``prompt_variant == "master"``): one
conversation driven by the master prompt with the full registry, from the probe
to the freeze threshold. The orchestrator then lints and closes as usual.
"""

from __future__ import annotations

from harness.phases import build
from harness.phases.common import PhaseResult


async def run(ctx, until: float) -> PhaseResult:
  return await build.work(ctx, until, role="master", system_role="master", step="master")
