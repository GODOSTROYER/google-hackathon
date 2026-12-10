#!/usr/bin/env python3
"""Aggregate devlog/attempts.jsonl into the tables the writeup needs.

    python devlog/report.py                       # per-cell table + frontier
    python devlog/report.py --by model            # collapse cells by model
    python devlog/report.py --csv devlog/points.csv

Prints markdown so it can be pasted straight into the writeup, and writes a CSV
of (cost, score) points for the score-vs-cost figure.
"""
from __future__ import annotations

import argparse
import json
import statistics
from collections import Counter, defaultdict
from pathlib import Path

SOLVED = 0.5
STRONG = 0.8
FLOOR = 0.138  # stage-2 eligibility floor reported by the contest brief


def load(path):
    rows = []
    for line in Path(path).read_text().splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows


def agg(rows):
    scores = [r["score"] for r in rows if r["score"] is not None]
    costs = [r["cost_usd"] for r in rows if r["cost_usd"] is not None]
    secs = [r["seconds"] for r in rows if isinstance(r.get("seconds"), (int, float))]
    solved = sum(1 for s in scores if s >= SOLVED)
    strong = sum(1 for s in scores if s >= STRONG)
    total_cost = sum(costs) if costs else None
    return {
        "n": len(scores),
        "score": statistics.fmean(scores) if scores else None,
        "sd": statistics.pstdev(scores) if len(scores) > 1 else None,
        "cost": statistics.fmean(costs) if costs else None,
        "total_cost": total_cost,
        "solved": solved,
        "strong": strong,
        "cost_per_solved": (total_cost / solved) if (total_cost and solved) else None,
        "cost_per_strong": (total_cost / strong) if (total_cost and strong) else None,
        "minutes": statistics.fmean(secs) / 60.0 if secs else None,
    }


def fmt(v, nd=3, pre="", suf=""):
    if v is None:
        return "-"
    return f"{pre}{v:.{nd}f}{suf}"


def table(title, groups):
    lines = [f"### {title}", "",
             "| cell | n | score | sd | $/task | $/solved | $/strong | solve@0.5 | min |",
             "|---|---|---|---|---|---|---|---|---|"]
    for name, rows in sorted(groups.items(), key=lambda kv: -(agg(kv[1])["score"] or 0)):
        a = agg(rows)
        rate = f"{a['solved']}/{a['n']}" if a["n"] else "-"
        lines.append(
            f"| {name} | {a['n']} | {fmt(a['score'])} | {fmt(a['sd'])} | {fmt(a['cost'], 2, '$')} | "
            f"{fmt(a['cost_per_solved'], 2, '$')} | {fmt(a['cost_per_strong'], 2, '$')} | {rate} | {fmt(a['minutes'], 0)} |"
        )
    return "\n".join(lines)


def frontier(points):
    """Pareto-optimal points: no other point is both cheaper and higher scoring."""
    pts = [p for p in points if p[0] is not None and p[1] is not None]
    pts.sort(key=lambda p: (p[0], -p[1]))
    keep, best = [], -1.0
    for cost, score, name in pts:
        if score > best:
            keep.append((cost, score, name))
            best = score
    return keep


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--attempts", default="devlog/attempts.jsonl")
    ap.add_argument("--by", default="cell", choices=["cell", "model"])
    ap.add_argument("--csv", default="devlog/points.csv")
    args = ap.parse_args()

    rows = load(args.attempts)
    groups = defaultdict(list)
    for r in rows:
        key = r["cell_id"] if args.by == "cell" else r.get("model_key") or r["model_api"]
        groups[key].append(r)

    print(table("Score and cost by " + args.by, groups))
    pts = [(agg(rows_)["cost"], agg(rows_)["score"], name) for name, rows_ in groups.items()]
    fr = frontier(pts)
    print("\n### Pareto frontier (cost asc, score asc; dominated cells excluded)\n")
    print("| cell | $/task | score |")
    print("|---|---|---|")
    for cost, score, name in fr:
        print(f"| {name} | ${cost:.2f} | {score:.3f} |")
    print(f"\nfloor {FLOOR}: " + ", ".join(f"{n} {'PASS' if s >= FLOOR else 'BELOW'}" for c, s, n in fr))

    codes = Counter(r.get("failure_code") for r in rows if r.get("failure_code"))
    if codes:
        print("\n### Failure codes\n")
        for code, n in codes.most_common():
            print(f"- {code}: {n}")

    Path(args.csv).write_text("cell,cost_usd_per_task,mean_score,n\n" + "\n".join(
        f"{n},{c:.4f},{s:.4f},{agg(groups[n])['n']}" for c, s, n in pts if c is not None and s is not None) + "\n")
    print(f"\nwrote {args.csv}")


if __name__ == "__main__":
    main()
