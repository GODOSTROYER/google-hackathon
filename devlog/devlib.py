"""Shared helpers for label.py, stats.py and figures.py (stdlib only).

collect.py and report.py do not import this file: they stay close to the build
spec's sources and run on their own.
"""
from __future__ import annotations

import csv
import fnmatch
import json
import os
import re
import statistics
from collections import defaultdict
from pathlib import Path

DEVKIT = Path(__file__).resolve().parent.parent
REFERENCE_DIR = Path(__file__).resolve().parent / "reference"

DISCIPLINES = ("structural", "civil", "electrical", "mechanical")
# Task counts per discipline. Official: ple-bench.com/tasks and the kit's eval/dev_set.yaml.
DEV_MIX = {"structural": 4, "civil": 9, "electrical": 9, "mechanical": 7}       # 29 dev tasks
HIDDEN_MIX = {"structural": 6, "civil": 9, "electrical": 18, "mechanical": 23}  # 56 hidden tasks

# Stage-2 floor. UNCONFIRMED: reported only by a third-party summary (aicontest.info); no
# official page states it. It would apply to hidden-set scores.
FLOOR = 0.138
FLOOR_LABEL = "0.138 floor: unconfirmed (third-party)"

# model_key (submission.yaml id) -> model name on the official leaderboard.
LEADERBOARD_NAME = {
    "gemini-4-argon": "Gemini 4 Argon",
    "gemini-4-carbon": "Gemini 4 Carbon",
    "gemini-4-neon": "Gemini 4 Neon",
    "gemini-4-hydrogen": "Gemini 4 Hydrogen",
    "gemini-3.8-flash": "Gemini 3.8 Flash",
    "gemini-3.1-pro-preview": "Gemini 3.1 Pro",
    "claude-opus-5-5": "Claude Opus 5.5",
    "gpt-oss-120b": "gpt-oss 120B",
    "glm-5.2": "GLM 5.2",
    "gemma-4-26b": "Gemma 4 26B",
    "llama-4-maverick": "Llama 4 Maverick",
}

FAILURE_CODES = {
    "F1": "misread the drawing, schedule or spec",
    "F2": "wrong code clause or design criterion",
    "F3": "arithmetic or unit error",
    "F4": "deliverable missing, wrong path/format, unparseable",
    "F5": "deliverable incomplete vs the requirement list",
    "F6": "timeout, context overflow or turn cap before done",
    "F7": "tool or MCP misuse",
    "F8": "geometry or clash violation in CAD/IFC output",
    "F9": "never verified its own output",
    "F10": "stopped early, asked a question, declared impossible",
}


def load_jsonl(path):
    p = Path(path)
    if not p.exists():
        return []
    return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]


def write_jsonl(path, rows):
    """Atomic rewrite (attempts.jsonl holds human labels)."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, sort_keys=True) + "\n")
    os.replace(tmp, p)


def disc_key(domain):
    """'Mechanical engineering' -> 'mechanical'; None when it is not one of the four."""
    if not isinstance(domain, str):
        return None
    word = domain.strip().lower().split(" ")[0] if domain.strip() else ""
    return word if word in DISCIPLINES else None


def harness_rows(rows):
    """Attempt rows of real harness runs (drops offline --artifacts regrades)."""
    return [r for r in rows if r.get("run_kind") != "artifacts"]


def task_means(rows, field="score"):
    """{task_id: mean of `field` over the runs that have it} for one cell's rows."""
    acc = defaultdict(list)
    for r in rows:
        v = r.get(field)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            acc[r["task_id"]].append(float(v))
    return {t: statistics.fmean(v) for t, v in acc.items()}


REPLICATE_SUFFIX = re.compile(r"-r\d+$")


def cell_key(cell_id):
    """The cell a run belongs to: its cell_id without a trailing replicate suffix (-r1, -r2, ...).

    The stage D cell files are named <cell>-r1 / -r2 so each replicate has its own file and run
    dir; they are runs of ONE cell and are pooled as its replicates.
    """
    return REPLICATE_SUFFIX.sub("", str(cell_id))


def by_cell(rows):
    groups = defaultdict(list)
    for r in rows:
        groups[cell_key(r["cell_id"])].append(r)
    return dict(groups)


def model_rows(rows, stage="A", cells=None):
    """The rows that stand for each model in a per-model table or figure.

    A model has many cells (smoke runs, stage B knob variants, stage C rungs); averaging all of
    them describes a configuration that never ran. So: one stage (default A, the cross-model
    baseline), without runs that carry a CELL_SUFFIX; or exactly the cells matching the glob
    `cells` (matched against the cell_id with and without its replicate suffix).
    Returns ({model_key: rows}, {model_key: sorted cell names pooled}).
    """
    groups, pooled = defaultdict(list), defaultdict(set)
    for r in rows:
        cid = str(r.get("cell_id"))
        if cells:
            if not (fnmatch.fnmatchcase(cid, cells) or fnmatch.fnmatchcase(cell_key(cid), cells)):
                continue
        elif r.get("stage") != stage or r.get("cell_suffix"):
            continue
        model = r.get("model_key") or r.get("model_api")
        groups[model].append(r)
        pooled[model].add(cell_key(cid))
    return dict(groups), {m: sorted(c) for m, c in pooled.items()}


def cell_point(rows):
    """(mean $/task, mean score, n tasks) for one cell: per-task means first, so replicates
    of a task do not weigh more than a task that ran once."""
    s, c = task_means(rows, "score"), task_means(rows, "cost_usd")
    return (statistics.fmean(c.values()) if c else None,
            statistics.fmean(s.values()) if s else None, len(s))


def pareto(points):
    """Points not dominated on (cost down, score up). points: (cost, score, name)."""
    pts = sorted((p for p in points if p[0] is not None and p[1] is not None), key=lambda p: (p[0], -p[1]))
    keep, best = [], float("-inf")
    for p in pts:
        if p[1] > best:
            keep.append(p)
            best = p[1]
    return keep


def load_reference(set_name, ref_dir=None):
    """Rows of devlog/reference/leaderboard_set_<set>.csv with numbers parsed.

    cost is None where the leaderboard shows no cost ("–"). Returns [] when the file is absent.
    """
    path = Path(ref_dir or REFERENCE_DIR) / f"leaderboard_set_{set_name}.csv"
    if not path.exists():
        return []
    out = []
    with path.open(encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f):
            def num(key):
                try:
                    return float(r[key])
                except (TypeError, ValueError, KeyError):
                    return None
            out.append({
                "set": r.get("set"), "domain": r.get("domain"), "model": r.get("model"),
                "harness": r.get("harness"), "score": num("score"), "std": num("std"),
                "cost": num("cost_usd_per_task"), "cost_flags": r.get("cost_flags") or "",
                "top_for_model": (r.get("top_for_model") or "") == "yes",
            })
    return out
