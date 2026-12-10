#!/usr/bin/env python3
"""Aggregate devlog/attempts.jsonl into the tables the writeup needs.

    python devlog/report.py                       # per-cell table + frontier
    python devlog/report.py --by model            # one row per model: its stage A cell
    python devlog/report.py --by model --stage D  # ... or its cells of another stage
    python devlog/report.py --by model --cells 'D-*'   # ... or exactly the cells matching a glob
    python devlog/report.py --csv devlog/points.csv

Prints markdown so it can be pasted straight into the writeup, and writes a CSV
of (cost, score) points for the score-vs-cost figure.

Started from the build spec's source (devlog/spec/orig/report.py); every
deviation is marked `# fix:` here and listed in devlog/CHANGES.md.
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import re
import statistics
import sys
from collections import Counter, defaultdict
from pathlib import Path

SOLVED = 0.5
STRONG = 0.8
# fix: the floor is UNCONFIRMED. It comes from a third-party summary (aicontest.info), not from an
# official page, and it would apply to hidden-set scores, not dev scores (CHANGES #22)
FLOOR = 0.138
FLOOR_NOTE = "unconfirmed (third-party); a hidden-set threshold, shown against dev scores"


def load(path):
    rows = []
    for line in Path(path).read_text().splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows


# fix: replicates of a cell are named <cell>-r1, -r2, ... (the stage D cell files): they are runs
# of one cell and are pooled (CHANGES #36). Same rule as devlib.cell_key.
REPLICATE_SUFFIX = re.compile(r"-r\d+$")


def cell_key(cell_id):
    return REPLICATE_SUFFIX.sub("", str(cell_id))


def per_task(rows, field):
    """{task_id: mean of `field` over the rows that have it}."""
    acc = defaultdict(list)
    for r in rows:
        v = r.get(field)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            acc[r["task_id"]].append(float(v))
    return {t: statistics.fmean(v) for t, v in acc.items()}


def agg(rows):
    # fix: every number is computed from PER-TASK means (a task's mean over the runs pooled in
    # the row), so a task that ran twice (replicates, a re-run) weighs as much as one that ran
    # once, and `n` counts tasks, not attempt rows. With one run per task nothing changes
    # (CHANGES #36)
    task_scores, task_costs = per_task(rows, "score"), per_task(rows, "cost_usd")
    scores = list(task_scores.values())
    costs = list(task_costs.values())
    secs = list(per_task(rows, "seconds").values())
    solved = sum(1 for s in scores if s >= SOLVED)
    strong = sum(1 for s in scores if s >= STRONG)
    total_cost = sum(costs) if costs else None      # cost of ONE pass over the tasks
    return {
        "runs": len({r.get("run_id") for r in rows}),
        # fix: $/solved and $/strong divide the cost of the costed tasks by counts over all
        # tasks; when a task has no cost they are too low and get the same * as $/task (CHANGES #37)
        "partial_cost": bool(costs) and len(costs) < len(scores),
        # fix: the denominators are shown. An unmeasured task (evaluator fault) scores 0 in the
        # mean, as in the kit; a task with no token record has no cost and is left out of $/task
        # (CHANGES #23)
        "unmeasured": sum(1 for r in rows if not r.get("measured")),
        "n_cost": len(costs),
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


def table(title, groups, incomplete=None):
    lines = [f"### {title}", "",
             "| cell | n | unmeas | score | sd | $/task | $/solved | $/strong | solve@0.5 | min |",
             "|---|---|---|---|---|---|---|---|---|---|"]
    partial = pooled = False
    for name, rows in sorted(groups.items(), key=lambda kv: -(agg(kv[1])["score"] or 0)):
        a = agg(rows)
        rate = f"{a['solved']}/{a['n']}" if a["n"] else "-"
        star = "*" if a["partial_cost"] else ""
        partial = partial or bool(star)
        pooled = pooled or a["runs"] > 1
        # fix: a run that was interrupted has tasks that never ran; they are not in the mean (CHANGES #38)
        dagger = "†" if incomplete and incomplete.get(name) else ""
        s_star = star if a["cost_per_solved"] is not None else ""
        g_star = star if a["cost_per_strong"] is not None else ""
        lines.append(
            f"| {name} | {a['n']}{dagger} | {a['unmeasured']} | {fmt(a['score'])} | {fmt(a['sd'])} | {fmt(a['cost'], 2, '$')}{star} | "
            f"{fmt(a['cost_per_solved'], 2, '$')}{s_star} | {fmt(a['cost_per_strong'], 2, '$')}{g_star} | {rate} | {fmt(a['minutes'], 0)} |"
        )
    lines += ["", "score = mean over tasks, unmeasured tasks count 0; sd = spread across tasks, not run-to-run noise."]
    if pooled:
        lines.append("A row that pools several runs (replicates) takes each task's mean over its runs first; "
                     "n counts tasks, unmeas counts attempts.")
    if partial:
        lines.append("\\* $/task averages only the tasks that have a token record; $/solved and $/strong then "
                     "leave those tasks' cost out and are too low.")
    for name in sorted(incomplete or {}):
        if name in groups and incomplete[name]:
            lines.append(f"† {name}: INCOMPLETE, {incomplete[name]} task(s) never ran (interrupted run); "
                         "the row covers the finished tasks only. Re-run before comparing.")
    return "\n".join(lines)


def mixing_warnings(rows):
    """fix: scores from different judges, dataset revisions, price tables or harness versions
    must not be read as one comparison (spec, "Reproducibility rules"); say so when they are
    mixed (CHANGES #24)."""
    out = []
    for field, what in (("judge_model", "judges"), ("tasks_revision", "dataset revisions"),
                        ("prices_version", "price tables"), ("cost_rule", "cost rules")):
        seen = sorted({str(r.get(field)) for r in rows if r.get(field) not in (None, "no_tokens", "no_price")})
        if len(seen) > 1:
            out.append(f"WARNING: rows mix {len(seen)} {what} ({', '.join(seen)}): not comparable in one table.")
    # the harness digest covers submission.yaml and harness_config.json, so it differs between
    # cells by design; inside ONE cell a second digest means the code changed between its runs
    trees = defaultdict(set)
    for r in rows:
        if r.get("harness_tree"):
            trees[cell_key(r["cell_id"])].add(r["harness_tree"])
    pooled = sorted(c for c, t in trees.items() if len(t) > 1)
    if pooled:
        out.append(f"WARNING: {len(pooled)} cell(s) pool runs of more than one harness version "
                   f"({', '.join(pooled)}): their means mix code changes with run-to-run noise.")
    commits = sorted({str(r["harness_commit"])[:10] for r in rows if r.get("harness_commit")})
    if len(commits) > 1:
        out.append(f"NOTE: rows come from {len(commits)} harness commits ({', '.join(commits)}): a difference "
                   "between two cells can be a code change, not the model or the knob.")
    n_null = sum(1 for r in rows if r.get("cost_rule") == "no_price")
    if n_null:
        out.append(f"WARNING: {n_null} rows have no price entry for their model: their cost is missing, not zero.")
    return out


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


def main(argv=None):   # fix: callable with an argument list (tests) (CHANGES #25)
    ap = argparse.ArgumentParser()
    ap.add_argument("--attempts", default="devlog/attempts.jsonl")
    ap.add_argument("--by", default="cell", choices=["cell", "model"])
    ap.add_argument("--csv", default="devlog/points.csv")
    ap.add_argument("--stage", default="A", help="--by model: the stage whose cells stand for each model (default A)")
    ap.add_argument("--cells", help="glob on cell_id: report only these cells (with --by model it replaces --stage)")
    args = ap.parse_args(argv)

    # fix: no data is said plainly instead of a traceback or an empty table (CHANGES #25)
    if not Path(args.attempts).exists():
        print(f"{args.attempts} not found: run devlog/collect.py first", file=sys.stderr)
        return 2
    rows = load(args.attempts)
    if not rows:
        print(f"{args.attempts} has no rows: nothing to report", file=sys.stderr)
        return 2
    # fix: an offline regrade (eval/run.py --artifacts, stage F) grades committed files and runs no
    # harness: it has no tokens and must not be averaged into a cell or a model (CHANGES #24)
    regrades = [r for r in rows if r.get("run_kind") == "artifacts"]
    rows = [r for r in rows if r.get("run_kind") != "artifacts"]
    if not rows:
        print(f"{args.attempts} holds only offline regrade rows: no harness run to report", file=sys.stderr)
        return 2
    all_rows = rows
    # fix: --by model used to average EVERY attempt row of a model: smoke runs, stage B knob
    # variants, stage C rungs and full-dev runs together, a configuration that never ran. It now
    # takes one stage (default A, without CELL_SUFFIX runs) or the cells named by --cells, and
    # says which cells each row pools (CHANGES #35)
    if args.cells:
        rows = [r for r in rows if fnmatch.fnmatchcase(str(r["cell_id"]), args.cells)
                or fnmatch.fnmatchcase(cell_key(r["cell_id"]), args.cells)]
        chosen = f"cells matching {args.cells!r}"
    elif args.by == "model":
        rows = [r for r in rows if r.get("stage") == args.stage and not r.get("cell_suffix")]
        chosen = f"stage {args.stage} cells (runs with a CELL_SUFFIX left out)"
    else:
        chosen = None
    if not rows:
        have = sorted({str(r.get("stage")) for r in all_rows})
        print(f"no attempt rows for {chosen} (stages present: {', '.join(have)}; cells: "
              f"{', '.join(sorted({cell_key(r['cell_id']) for r in all_rows}))}). Pass --stage or --cells.",
              file=sys.stderr)
        return 2
    groups, pooled_cells = defaultdict(list), defaultdict(set)
    for r in rows:
        key = cell_key(r["cell_id"]) if args.by == "cell" else r.get("model_key") or r["model_api"]
        groups[key].append(r)
        pooled_cells[key].add(cell_key(r["cell_id"]))
    # runs.jsonl (next to attempts.jsonl) knows how many tasks of a run never ran
    not_run = {}
    runs_path = Path(args.attempts).parent / "runs.jsonl"
    if runs_path.exists():
        for rr in load(runs_path):
            if rr.get("n_not_run"):
                not_run[rr.get("run_id")] = rr["n_not_run"]
    incomplete = {name: sum(not_run.get(run, 0) for run in {r["run_id"] for r in rs}) for name, rs in groups.items()}

    print(table("Score and cost by " + args.by, groups, incomplete))
    if args.by == "model":
        print(f"\nEach model row = its {chosen}:")
        for name in sorted(groups):
            cells = sorted(pooled_cells[name])
            warn = "" if len(cells) == 1 else "  <- MORE THAN ONE CELL: the row averages different configurations"
            print(f"- {name}: {', '.join(cells)} ({len({r['run_id'] for r in groups[name]})} run(s)){warn}")
    if regrades:
        by_run = defaultdict(list)
        for r in regrades:
            by_run[r["run_id"]].append(r)
        print("\n### Offline regrades of committed artifacts (no harness run, no cost; kept out of the table above)\n")
        for run_id, rr in sorted(by_run.items()):
            a = agg(rr)
            score = "-" if a["score"] is None else f"{a['score']:.3f}"
            print(f"- {run_id}: score {score} over {a['n']} tasks, {a['unmeasured']} unmeasured")
    for w in mixing_warnings(rows):
        print("\n" + w)
    pts = [(agg(rows_)["cost"], agg(rows_)["score"], name) for name, rows_ in groups.items()]
    fr = frontier(pts)
    print("\n### Pareto frontier (cost asc, score asc; dominated cells excluded)\n")
    print("| cell | $/task | score |")
    print("|---|---|---|")
    for cost, score, name in fr:
        print(f"| {name} | ${cost:.2f} | {score:.3f} |")
    print(f"\nfloor {FLOOR} [{FLOOR_NOTE}]: " + ", ".join(f"{n} {'PASS' if s >= FLOOR else 'BELOW'}" for c, s, n in fr))

    codes = Counter(r.get("failure_code") for r in rows if r.get("failure_code"))
    if codes:
        print("\n### Failure codes\n")
        for code, n in codes.most_common():
            print(f"- {code}: {n}")

    Path(args.csv).write_text("cell,cost_usd_per_task,mean_score,n\n" + "\n".join(
        f"{n},{c:.4f},{s:.4f},{agg(groups[n])['n']}" for c, s, n in pts if c is not None and s is not None) + "\n")
    print(f"\nwrote {args.csv}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
