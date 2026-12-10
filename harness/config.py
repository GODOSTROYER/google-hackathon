# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""Harness configuration: every tunable knob in one flat, JSON-loadable object.

The knobs live in ``harness_config.json`` at the repository root (next to
``serve.py``). ``devlog/run_cell.sh`` overwrites that file with an experiment
cell, so the file is flat: unknown keys (``cell_id``, ``model_api``,
``replicate`` ...) are ignored here and kept only for the dev log.

Environment variables named ``PLE_<KNOB>`` override the file (used by tests).
Nothing here may depend on a task's identity: knobs are global to a run.
"""

from __future__ import annotations

import dataclasses
import json
import os
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = REPO_ROOT / "harness_config.json"

EFFORT_LEVELS = ("low", "medium", "high", "max")
# The role names used across the harness. Every model call names one.
ROLES = ("explorer", "worker", "verifier", "repair", "wrapup", "master", "fallback")


@dataclasses.dataclass
class Config:
  # ---- experiment knobs (section 4 "The knobs" of the dev-loop document) ----
  # "auto": per-role levels from the `effort_<role>` knobs below; or one of
  # EFFORT_LEVELS for every call.
  effort: str = "auto"
  # Model calls allowed per task, all roles together. Stage C's x-axis.
  max_turns: int = 160
  # "digest": tool output clipped to `tool_result_chars`, full extracts kept on
  # disk and grepped; "raw": tool output passed through up to `raw_result_chars`.
  context_policy: str = "digest"
  # "plan-then-verify": linters + fresh-context verifier + repair rounds.
  # "self-check": linters + one self-review turn by the worker, no verifier.
  # "none": path linter only.
  verify_loop: str = "plan-then-verify"
  # Write a valid minimal version of every deliverable early, then improve.
  deliverable_first: bool = True
  # Explicit cache_control breakpoints for Claude (others cache implicitly).
  cache: bool = True
  # "full": python_run + read_any + write_deliverable + MCP router + ledger.
  # "bash": bash / read_file / write_file only (the plan-verify surface).
  tool_surface: str = "full"
  # "router": staged loop + discipline and task-type hint blocks.
  # "staged": staged loop, no hint blocks. "master": one conversation driven
  # by the master prompt.
  prompt_variant: str = "router"

  # ---- budgets ----
  # Total tokens (input + output, as reported by the provider) allowed per
  # task; reaching it forces wrap-up. 0 disables the cap.
  max_total_tokens: int = 30_000_000
  # Optional soft wall-clock budget in minutes, smaller than the task limit.
  # 0 means "use the task's own limit".
  time_budget_min: float = 0.0
  # Phase shares of the effective budget (probe, contract, plan, build,
  # verify, repair+close). They are caps, not targets.
  share_probe: float = 0.05
  share_contract: float = 0.08
  share_plan: float = 0.07
  share_build: float = 0.40
  share_verify: float = 0.20
  share_close: float = 0.20
  # Watchdog thresholds, in seconds of task time left.
  freeze_sec: float = 1200.0  # T-20 min: freeze scope, verify, write summary
  hard_stop_sec: float = 300.0  # T-5 min: send done regardless
  max_repair_rounds: int = 2
  # A phase starts only with at least this long before its own wrap-up.
  min_step_sec: float = 120.0
  # One wrap-up model call may take this long.
  wrap_up_sec: float = 240.0

  # ---- model call ----
  max_output_tokens: int = 32000
  effort_explorer: str = "high"
  effort_worker: str = "medium"
  effort_verifier: str = "high"
  effort_repair: str = "medium"
  effort_wrapup: str = "low"
  effort_master: str = "high"
  effort_fallback: str = "medium"
  # Seconds between retries once quick retries are exhausted.
  retry_waits: tuple = (5, 15, 30, 60, 120)
  stream: bool = True
  # Send page images to models that accept them (Claude, Gemini).
  vision: bool = True

  # ---- context ----
  tool_result_chars: int = 6000  # digest policy: head + tail kept in context
  raw_result_chars: int = 40000  # raw policy
  # Compaction starts when the last prompt exceeded this many tokens.
  compact_at_tokens: int = 140_000
  # After compaction the conversation keeps roughly this many recent tokens.
  compact_keep_tokens: int = 40_000
  notebook_max_chars: int = 4000

  # ---- tool layer ----
  max_inflight: int = 6  # evaluator allows 8; keep headroom for done/log
  exec_timeout_sec: int = 120
  python_timeout_sec: int = 300
  python_max_timeout_sec: int = 900
  python_memory_mb: int = 2500
  mirror_cap_mb: int = 400  # local cache of task files in the serve container
  mcp_timeout_sec: int = 300
  mcp_search_limit: int = 8
  # Tool calls of one turn: "safe" runs read-only calls concurrently and every
  # changing call alone; "all" runs every call concurrently; "off" one at a time.
  parallel_tools: str = "safe"
  # Characters of the file inventory shown to the model in a prompt.
  inventory_chars: int = 9000

  # ---- close ----
  final_message_words: int = 300
  # Directory in the TASK container for the harness's own working files
  # (contract, plan, ledger). Must stay outside every deliverable folder.
  task_workdir: str = "/tmp/ple"
  # Directory in the SERVE container for run state.
  run_root: str = "/tmp/run"
  export_trajectory: bool = True
  log_level: str = "info"

  # Keys present in the file that are not knobs (cell bookkeeping).
  extra: dict = dataclasses.field(default_factory=dict)

  def effort_for(self, role: str) -> str:
    """Reasoning effort for one model call of `role`."""
    if self.effort in EFFORT_LEVELS:
      return self.effort
    return getattr(self, f"effort_{role}", "high")

  def shares(self) -> dict:
    return {
        "probe": self.share_probe,
        "contract": self.share_contract,
        "plan": self.share_plan,
        "build": self.share_build,
        "verify": self.share_verify,
        "close": self.share_close,
    }

  def knobs(self) -> dict:
    """The experiment knobs, for the dev log and the failure log."""
    return {
        k: getattr(self, k)
        for k in (
            "effort", "max_turns", "context_policy", "verify_loop",
            "deliverable_first", "cache", "tool_surface", "prompt_variant",
            "max_total_tokens", "time_budget_min",
        )
    }


def _coerce(default: Any, value: Any) -> Any:
  """Casts `value` to the type of `default`; raises ValueError when it cannot."""
  if isinstance(default, bool):
    if isinstance(value, bool):
      return value
    if isinstance(value, str):
      if value.strip().lower() in ("1", "true", "yes", "on"):
        return True
      if value.strip().lower() in ("0", "false", "no", "off", ""):
        return False
    if isinstance(value, (int, float)):
      return bool(value)
    raise ValueError(f"not a boolean: {value!r}")
  if isinstance(default, int):
    return int(float(value))
  if isinstance(default, float):
    return float(value)
  if isinstance(default, tuple):
    if isinstance(value, str):
      value = [v for v in value.replace(",", " ").split() if v]
    return tuple(float(v) for v in value)
  if isinstance(default, str):
    return str(value)
  return value


def load(path: str | os.PathLike | None = None, env: dict | None = None) -> Config:
  """Loads the config file (if any) and applies ``PLE_<KNOB>`` overrides.

  A missing or unreadable file, or a value of the wrong type, never raises:
  the default stays, so a bad experiment cell cannot stop a task from running.
  """
  cfg = Config()
  fields = {f.name: f for f in dataclasses.fields(Config) if f.name != "extra"}
  data: dict = {}
  p = Path(path) if path else CONFIG_PATH
  try:
    loaded = json.loads(p.read_text(encoding="utf-8"))
    if isinstance(loaded, dict):
      data = loaded
  except (OSError, ValueError):
    data = {}
  # tolerate one level of nesting, e.g. {"knobs": {...}}
  flat = {}
  for k, v in data.items():
    if isinstance(v, dict) and k in ("knobs", "harness", "config"):
      flat.update(v)
    else:
      flat[k] = v
  for k, v in flat.items():
    if k in fields:
      try:
        setattr(cfg, k, _coerce(getattr(cfg, k), v))
      except (TypeError, ValueError):
        pass
    else:
      cfg.extra[k] = v
  env = os.environ if env is None else env
  for name in fields:
    raw = env.get(f"PLE_{name.upper()}")
    if raw is not None:
      try:
        setattr(cfg, name, _coerce(getattr(cfg, name), raw))
      except (TypeError, ValueError):
        pass
  if env.get("REASONING_EFFORT") in EFFORT_LEVELS and "effort" not in flat:
    cfg.effort = env["REASONING_EFFORT"]
  if env.get("MAX_OUTPUT_TOKENS") and "max_output_tokens" not in flat:
    try:
      cfg.max_output_tokens = int(env["MAX_OUTPUT_TOKENS"])
    except ValueError:
      pass
  # sanity clamps: a bad knob must degrade, never crash
  if cfg.effort not in EFFORT_LEVELS + ("auto",):
    cfg.effort = "auto"
  if cfg.context_policy not in ("digest", "raw"):
    cfg.context_policy = "digest"
  if cfg.verify_loop not in ("plan-then-verify", "self-check", "none"):
    cfg.verify_loop = "plan-then-verify"
  if cfg.tool_surface not in ("full", "bash"):
    cfg.tool_surface = "full"
  if cfg.prompt_variant not in ("router", "staged", "master"):
    cfg.prompt_variant = "router"
  if str(cfg.parallel_tools).lower() not in ("safe", "all", "off"):
    cfg.parallel_tools = "safe"
  cfg.parallel_tools = str(cfg.parallel_tools).lower()
  cfg.inventory_chars = max(1000, int(cfg.inventory_chars))
  cfg.max_turns = max(4, cfg.max_turns)
  cfg.max_inflight = min(7, max(1, cfg.max_inflight))
  cfg.max_repair_rounds = min(4, max(0, cfg.max_repair_rounds))
  return cfg
