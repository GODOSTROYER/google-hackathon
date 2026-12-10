# Copyright 2026 The ple-ledger-harness authors
# SPDX-License-Identifier: Apache-2.0
"""Task clock: one place that knows how much time is left and what it is for.

All thresholds are expressed the way the kit's ``plan-verify`` sample does it:
as "seconds of task time LEFT at which a step must wrap up". A phase with
wrap-up threshold ``until`` may work while ``time_left() > until``.

The effective budget is the task's own limit (``limits.agent_timeout_sec``),
or the smaller ``time_budget_min`` knob. Phase windows are consecutive shares
of the effective budget; they are caps, so a phase that finishes early hands
its remaining time to the next one. The two watchdog thresholds (freeze and
hard stop) always refer to the REAL task limit.
"""

from __future__ import annotations

import time
from typing import Callable

PHASES = ("probe", "contract", "plan", "build", "verify", "close")


class Clock:
  """Deadline arithmetic for one task.

  Args:
    time_left: callable returning the task's remaining seconds, or None when
      the task is untimed (``Session.time_left``).
    shares: phase name -> share of the effective budget (need not sum to 1).
    time_budget_min: optional soft budget in minutes (0 = task limit).
    freeze_sec / hard_stop_sec: watchdog thresholds in seconds left.
  """

  def __init__(
      self,
      time_left: Callable[[], float | None],
      shares: dict,
      time_budget_min: float = 0.0,
      freeze_sec: float = 1200.0,
      hard_stop_sec: float = 300.0,
  ):
    self._time_left = time_left
    self.started = time.monotonic()
    first = time_left()
    self.task_total: float | None = first  # None: untimed task
    budget = time_budget_min * 60.0 if time_budget_min and time_budget_min > 0 else None
    if first is None:
      self.total = budget  # may stay None: fully untimed
    else:
      self.total = min(first, budget) if budget else first
    # A short task (kit check's smoke task, tests) cannot afford 20 minutes of
    # freeze: scale the watchdog thresholds down to a share of the task.
    if first is not None:
      self.freeze_sec = min(freeze_sec, first * 0.15)
      self.hard_stop_sec = min(hard_stop_sec, first * 0.05)
    else:
      self.freeze_sec, self.hard_stop_sec = freeze_sec, hard_stop_sec
    total_share = sum(max(0.0, s) for s in shares.values()) or 1.0
    self._cum: dict = {}
    acc = 0.0
    for name in PHASES:
      acc += max(0.0, shares.get(name, 0.0)) / total_share
      self._cum[name] = min(1.0, acc)

  # ---- raw time ----
  def elapsed(self) -> float:
    return time.monotonic() - self.started

  def left(self) -> float | None:
    """Seconds left on the REAL task clock (None when untimed)."""
    return self._time_left()

  def budget_left(self) -> float | None:
    """Seconds left on the effective (possibly soft) budget."""
    if self.total is None:
      return None
    return self.total - self.elapsed()

  def minutes_left(self) -> int | None:
    left = self.left()
    return None if left is None else max(0, int(left // 60))

  # ---- thresholds ----
  def soft_floor(self) -> float:
    """Seconds left on the real clock at which the soft budget is exhausted."""
    if self.total is None or self.task_total is None:
      return 0.0
    return max(0.0, self.task_total - self.total)

  def phase_until(self, phase: str) -> float:
    """Seconds-left threshold at which `phase` must wrap up.

    Never below the freeze threshold for working phases, so the watchdog's
    reserve is not eaten by an over-running phase.
    """
    if self.total is None or self.task_total is None:
      return 0.0
    used_at_end = self.total * self._cum.get(phase, 1.0)
    until = self.task_total - used_at_end
    if phase != "close":
      until = max(until, self.freeze_sec + self.soft_floor())
    return max(until, self.hard_stop_sec)

  def can_start(self, until: float, min_step_sec: float) -> bool:
    """Whether a step that wraps up at `until` has at least `min_step_sec`."""
    left = self.left()
    return left is None or left - until >= min_step_sec

  def frozen(self) -> bool:
    """True from T-freeze on (or once the soft budget is gone)."""
    left = self.left()
    return left is not None and left <= self.freeze_sec + self.soft_floor()

  def must_stop(self) -> bool:
    left = self.left()
    return left is not None and left <= self.hard_stop_sec

  def short_scale(self) -> float:
    """1.0 for tasks of an hour or more (and untimed ones); the task's share
    of an hour for shorter ones. Fixed allowances (the wrap-up call, the grace
    of a call in flight at the freeze) are multiplied by it, so that they fit
    between the freeze and the hard stop of a short task."""
    if self.task_total is None:
      return 1.0
    return max(0.0, min(1.0, float(self.task_total) / 3600.0))

  def scaled(self, seconds: float, floor: float) -> float:
    """`seconds` scaled for a short task, never below `floor` (nor above `seconds`)."""
    return min(float(seconds), max(float(floor), float(seconds) * self.short_scale()))

  def share_used(self) -> float:
    if not self.total:
      return 0.0
    return min(1.0, self.elapsed() / self.total)

  def stamp(self) -> dict:
    """Clock fields for an event-log record."""
    left = self.left()
    return {
        "t": round(self.elapsed(), 1),
        "min_left": None if left is None else round(left / 60.0, 1),
    }
