#!/usr/bin/env python3
"""Cell statistics with the uncertainty stated (stdlib only).

    python devlog/stats.py cells                    # every cell: mean, CI over tasks, replicate spread
    python devlog/stats.py pair CELL_A CELL_B       # paired per-task deltas (B minus A), bootstrap CI
    python devlog/stats.py project CELL             # discipline-weighted projection to the hidden-set mix

What the numbers are:
  - A cell's score is the mean over tasks of each task's mean over the cell's runs
    (unmeasured tasks count 0, as in the kit).
  - CIs are percentile bootstrap intervals over TASKS (seeded). They describe how much the
    result depends on which tasks were run; with 8 tasks they are wide, and that is the point.
  - Replicate spread is the spread of whole-run means across the runs of one cell: the
    run-to-run noise a single run cannot show. One run -> no spread is reported.
    Runs whose cell_id differs only in a trailing -r<N> (the stage D replicate files) are
    runs of one cell: name it without the suffix (D-claude-opus-5-5); a name with the suffix
    is accepted and means the same pooled cell.
  - `project` re-weights the per-discipline dev means to the hidden set's discipline mix
    (6/9/18/23 of 56 against the dev set's 4/9/9/7 of 29). It is a PROJECTION from dev tasks,
    not a hidden-set measurement. The dev-to-hidden gap the official reference harnesses show
    is printed separately and is never subtracted unless --apply-discount is given.
"""
from __future__ import annotations

import argparse
import random
import statistics
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from devlib import (DEV_MIX, DISCIPLINES, HIDDEN_MIX, LEADERBOARD_NAME, by_cell, cell_key, disc_key,  # noqa: E402
                    harness_rows, load_jsonl, load_reference, task_means)


def percentile(sorted_vals, q):
    """Linear-interpolated percentile, q in [0, 1]."""
    if not sorted_vals:
        return None
    pos = q * (len(sorted_vals) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(sorted_vals) - 1)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (pos - lo)


def bootstrap_mean_ci(values, n_boot=10000, seed=0, level=0.95):
    """(mean, lo, hi) with a percentile bootstrap over the values. One value -> no interval."""
    values = list(values)
    if not values:
        return None, None, None
    mean = statistics.fmean(values)
    if len(values) < 2:
        return mean, None, None
    rng = random.Random(seed)
    n = len(values)
    means = sorted(statistics.fmean(rng.choices(values, k=n)) for _ in range(n_boot))
    a = (1 - level) / 2
    return mean, percentile(means, a), percentile(means, 1 - a)


def run_means(rows):
    """{run_id: mean score of that run}."""
    acc = defaultdict(list)
    for r in rows:
        if isinstance(r.get("score"), (int, float)):
            acc[r["run_id"]].append(r["score"])
    return {k: statistics.fmean(v) for k, v in acc.items()}


def cell_stats(rows, n_boot=10000, seed=0):
    scores = task_means(rows, "score")
    costs = task_means(rows, "cost_usd")
    mean, lo, hi = bootstrap_mean_ci(scores.values(), n_boot, seed)
    runs = run_means(rows)
    rm = list(runs.values())
    return {
        "n_tasks": len(scores), "n_runs": len(runs), "mean": mean, "ci_lo": lo, "ci_hi": hi,
        "run_means": runs,
        "run_sd": statistics.stdev(rm) if len(rm) > 1 else None,
        "run_min": min(rm) if len(rm) > 1 else None,
        "run_max": max(rm) if len(rm) > 1 else None,
        "unmeasured": sum(1 for r in rows if not r.get("measured")),
        "cost": statistics.fmean(costs.values()) if costs else None,
        "n_costed": len(costs),
    }


def paired(rows_a, rows_b, field="score", n_boot=10000, seed=0):
    """Paired per-task deltas, B minus A, on the tasks both cells ran."""
    a, b = task_means(rows_a, field), task_means(rows_b, field)
    common = sorted(set(a) & set(b))
    deltas = {t: b[t] - a[t] for t in common}
    mean, lo, hi = bootstrap_mean_ci(deltas.values(), n_boot, seed)
    eps = 1e-9
    return {
        "tasks": common, "deltas": deltas, "mean": mean, "ci_lo": lo, "ci_hi": hi,
        "wins": sum(1 for d in deltas.values() if d > eps),
        "losses": sum(1 for d in deltas.values() if d < -eps),
        "ties": sum(1 for d in deltas.values() if abs(d) <= eps),
        "only_a": sorted(set(a) - set(b)), "only_b": sorted(set(b) - set(a)),
        "mean_a": statistics.fmean(a[t] for t in common) if common else None,
        "mean_b": statistics.fmean(b[t] for t in common) if common else None,
    }


def discipline_means(rows):
    """{discipline: [per-task mean scores]} for one cell."""
    disc_of = {}
    for r in rows:
        d = disc_key(r.get("discipline"))
        if d:
            disc_of[r["task_id"]] = d
    out = defaultdict(list)
    for t, s in task_means(rows, "score").items():
        if t in disc_of:
            out[disc_of[t]].append(s)
    return dict(out)


def weighted(per_disc_mean, mix):
    total = sum(mix.values())
    return sum(per_disc_mean[d] * mix[d] / total for d in DISCIPLINES)


def project(rows, n_boot=10000, seed=0):
    """Hidden-mix projection of a cell's dev scores, with a bootstrap stratified by discipline.

    Returns None when a discipline has no task (the projection would silently drop it).
    """
    per = discipline_means(rows)
    missing = [d for d in DISCIPLINES if not per.get(d)]
    if missing:
        return {"missing": missing, "n": {d: len(per.get(d, [])) for d in DISCIPLINES}}
    means = {d: statistics.fmean(per[d]) for d in DISCIPLINES}
    rng = random.Random(seed)
    boots = []
    for _ in range(n_boot):
        bm = {d: statistics.fmean(rng.choices(per[d], k=len(per[d]))) for d in DISCIPLINES}
        boots.append(weighted(bm, HIDDEN_MIX))
    boots.sort()
    n_tasks = sum(len(v) for v in per.values())
    return {
        "missing": [], "n": {d: len(per[d]) for d in DISCIPLINES}, "means": means,
        "task_mean": sum(sum(v) for v in per.values()) / n_tasks,
        "dev_weighted": weighted(means, DEV_MIX),
        "hidden_weighted": weighted(means, HIDDEN_MIX),
        "ci_lo": percentile(boots, 0.025) if n_tasks > 4 else None,
        "ci_hi": percentile(boots, 0.975) if n_tasks > 4 else None,
    }


def reference_discount(model_name=None, ref_dir=None):
    """What the official reference harnesses lost from dev to hidden, per (model, harness) pair.

    raw      = dev overall - hidden overall
    residual = (dev per-discipline scores re-weighted to the hidden mix) - hidden overall,
               i.e. the part of the gap the discipline mix does NOT explain. This is the
               number comparable to a projection made by `project`.
    Returns {"n", "raw": [...], "residual": [...]} for the pairs of one leaderboard model, or of
    every model when model_name is None; None when the reference CSVs are missing.
    """
    dev, test = load_reference("dev", ref_dir), load_reference("test", ref_dir)
    if not dev or not test:
        return None

    def table(rows):
        t = defaultdict(dict)
        for r in rows:
            if r["score"] is not None and not r["model"].startswith("HARNESS AVERAGE"):
                t[(r["model"], r["harness"])][r["domain"]] = r["score"]
        return t

    dt, tt = table(dev), table(test)
    raw, residual, pairs = [], [], []
    for key in sorted(set(dt) & set(tt)):
        if model_name and key[0] != model_name:
            continue
        d, t = dt[key], tt[key]
        if "overall" not in d or "overall" not in t or any(x not in d for x in DISCIPLINES):
            continue
        raw.append(d["overall"] - t["overall"])
        residual.append(weighted(d, HIDDEN_MIX) - t["overall"])
        pairs.append(key)
    return {"n": len(pairs), "raw": raw, "residual": residual, "pairs": pairs}


def reference_run_sd(ref_dir=None):
    """Run-to-run std (3 runs, 29 dev tasks) of the official reference pairs: the noise scale a
    single run of ours cannot show. None when the reference CSV is missing."""
    sds = [r["std"] for r in load_reference("dev", ref_dir)
           if r["domain"] == "overall" and r["std"] is not None and not r["model"].startswith("HARNESS AVERAGE")]
    return summarize(sds) if sds else None


def summarize(values):
    s = sorted(values)
    return {"median": statistics.median(s), "q25": percentile(s, 0.25), "q75": percentile(s, 0.75),
            "min": s[0], "max": s[-1]}


def f3(v, signed=False):
    if v is None:
        return "-"
    return f"{v:+.3f}" if signed else f"{v:.3f}"


def ci(lo, hi, signed=False):
    return "-" if lo is None else f"[{f3(lo, signed)}, {f3(hi, signed)}]"


# ---------------------------------------------------------------- commands

def cmd_cells(args, rows):
    print("| cell | tasks | runs | score | 95% CI over tasks | run-to-run sd | run range | unmeas | $/task |")
    print("|---|---|---|---|---|---|---|---|---|")
    cells = by_cell(rows)
    for name in sorted(cells, key=lambda n: -(cell_stats(cells[n], 200, args.seed)["mean"] or 0)):
        s = cell_stats(cells[name], args.boot, args.seed)
        rng = "-" if s["run_min"] is None else f"{f3(s['run_min'])} to {f3(s['run_max'])}"
        cost = "-" if s["cost"] is None else f"${s['cost']:.2f}"
        print(f"| {name} | {s['n_tasks']} | {s['n_runs']} | {f3(s['mean'])} | {ci(s['ci_lo'], s['ci_hi'])} | "
              f"{f3(s['run_sd'])} | {rng} | {s['unmeasured']} | {cost} |")
    print(f"\nCI: percentile bootstrap over tasks, {args.boot} resamples, seed {args.seed}. "
          "Run-to-run sd needs at least two runs of the same cell; '-' means it was not measured, not that it is zero.")
    return 0


def context_line(name, rows):
    def uniq(field):
        return ", ".join(sorted({str(r.get(field)) for r in rows}))
    return (f"{name}: model {uniq('model_key')}; runs {len({r['run_id'] for r in rows})}; "
            f"judge {uniq('judge_model')}; dataset {uniq('tasks_revision')[:12]}; harness commit "
            + ", ".join(sorted({str(r.get('harness_commit'))[:10] for r in rows})) + "; harness tree "
            + ", ".join(sorted({str(r.get('harness_tree'))[:12] for r in rows})))


def cmd_pair(args, rows):
    cells = by_cell(rows)
    args.a, args.b = cell_key(args.a), cell_key(args.b)
    if args.a == args.b:
        print(f"{args.a!r} twice: replicates (-r1, -r2) are runs of one cell; their spread is in `stats.py cells`",
              file=sys.stderr)
        return 2
    for c in (args.a, args.b):
        if c not in cells:
            print(f"no rows for cell {c!r}. Cells: {', '.join(sorted(cells))}", file=sys.stderr)
            return 2
    ra, rb = cells[args.a], cells[args.b]
    p = paired(ra, rb, "score", args.boot, args.seed)
    if not p["tasks"]:
        print("the two cells share no task", file=sys.stderr)
        return 2
    print(f"### {args.b} minus {args.a}, paired by task\n")
    print(context_line("A " + args.a, ra))
    print(context_line("B " + args.b, rb))
    for field, what in (("judge_model", "judges"), ("tasks_revision", "dataset revisions")):
        va, vb = {r.get(field) for r in ra}, {r.get(field) for r in rb}
        if va != vb:
            print(f"WARNING: the cells used different {what}: the delta mixes that difference in.")
    ca, cb = {r.get("harness_commit") for r in ra}, {r.get("harness_commit") for r in rb}
    if ca != cb:      # the tree digest always differs between cells (it covers the cell's config)
        print("WARNING: the cells ran at different harness commits: the delta can be a code change, not the knob.")
    print(f"\ntasks in common: {len(p['tasks'])}"
          + (f" (only in A: {len(p['only_a'])}, only in B: {len(p['only_b'])}; those are ignored)"
             if p["only_a"] or p["only_b"] else ""))
    print(f"mean score  A {f3(p['mean_a'])}  B {f3(p['mean_b'])}")
    print(f"mean delta  {f3(p['mean'], True)}  95% CI over tasks {ci(p['ci_lo'], p['ci_hi'], True)}")
    print(f"per task    B better on {p['wins']}, worse on {p['losses']}, equal on {p['ties']}")
    if p["ci_lo"] is None:
        print("verdict     one common task: no interval, no conclusion")
    elif p["ci_lo"] <= 0 <= p["ci_hi"]:
        print("verdict     the interval includes 0: at this number of tasks the difference is not distinguishable from task-to-task variation")
    else:
        print("verdict     the interval excludes 0 (over tasks; it does not include run-to-run noise, see below)")
    sa, sb = cell_stats(ra, 200, args.seed), cell_stats(rb, 200, args.seed)
    sds = [s["run_sd"] for s in (sa, sb) if s["run_sd"] is not None]
    if sds:
        print(f"run-to-run  sd of whole-run means: A {f3(sa['run_sd'])} ({sa['n_runs']} runs), "
              f"B {f3(sb['run_sd'])} ({sb['n_runs']} runs)")
    else:
        ref = reference_run_sd()
        print("run-to-run  not measured (one run per cell)."
              + (f" For scale: the official leaderboard's dev-set pairs show a run-to-run std of {ref['min']:.3f} to "
                 f"{ref['max']:.3f} (median {ref['median']:.3f}) on all 29 tasks; a delta of that size from single "
                 "runs, or any delta on fewer tasks, is not evidence." if ref else ""))
    c = paired(ra, rb, "cost_usd", args.boot, args.seed)
    if c["tasks"]:
        cci = "-" if c["ci_lo"] is None else "[{:+.2f}, {:+.2f}]".format(c["ci_lo"], c["ci_hi"])
        print(f"cost/task   A ${c['mean_a']:.2f}  B ${c['mean_b']:.2f}  delta {c['mean']:+.2f} "
              f"95% CI {cci} ({len(c['tasks'])} tasks with a cost in both)")
    if args.tasks:
        print("\n| task | A | B | delta |\n|---|---|---|---|")
        a, b = task_means(ra), task_means(rb)
        for t in sorted(p["tasks"], key=lambda t: p["deltas"][t]):
            print(f"| {t} | {f3(a[t])} | {f3(b[t])} | {f3(p['deltas'][t], True)} |")
    return 0


def cmd_project(args, rows):
    cells = by_cell(rows)
    args.cell = cell_key(args.cell)
    if args.cell not in cells:
        print(f"no rows for cell {args.cell!r}. Cells: {', '.join(sorted(cells))}", file=sys.stderr)
        return 2
    cr = cells[args.cell]
    p = project(cr, args.boot, args.seed)
    if p["missing"]:
        print(f"cannot project {args.cell}: no task in {', '.join(p['missing'])} "
              f"(tasks per discipline: {p['n']}). A projection that drops a discipline would be a different number.",
              file=sys.stderr)
        return 2
    print(f"### {args.cell}: PROJECTION of dev scores to the hidden-set discipline mix (not a hidden-set result)\n")
    print("| discipline | dev tasks run | of dev | dev mean | dev weight | hidden weight |")
    print("|---|---|---|---|---|---|")
    for d in DISCIPLINES:
        print(f"| {d} | {p['n'][d]} | {DEV_MIX[d]} | {f3(p['means'][d])} | {DEV_MIX[d] / 29:.3f} | {HIDDEN_MIX[d] / 56:.3f} |")
    print(f"\nmean over the tasks run:                      {f3(p['task_mean'])}")
    print(f"weighted to the dev mix (4/9/9/7):            {f3(p['dev_weighted'])}")
    print(f"weighted to the hidden mix (6/9/18/23):       {f3(p['hidden_weighted'])}  "
          f"95% CI {ci(p['ci_lo'], p['ci_hi'])} (bootstrap over tasks within each discipline)")
    thin = [d for d in DISCIPLINES if p["n"][d] < 3]
    if thin:
        print(f"CAUTION: fewer than 3 tasks in {', '.join(thin)}; a discipline mean from one or two tasks carries "
              "that task's luck into 11-41% of the projection.")
    print("\nThis re-weighting corrects ONLY the discipline mix. Hidden tasks also differ in grader mix and "
          "difficulty, which dev scores cannot show.")

    model_keys = sorted({r.get("model_key") for r in cr if r.get("model_key")})
    name = LEADERBOARD_NAME.get(model_keys[0]) if len(model_keys) == 1 else None
    print("\n### Dev-to-hidden gap of the official reference harnesses (reported separately, NOT applied above)\n")
    shown = None
    for label, who in ((f"same model ({name})", name), ("all models on the leaderboard", None)):
        if label.startswith("same") and not name:
            continue
        ref = reference_discount(who, args.ref_dir)
        if ref is None:
            print("reference CSVs not found under devlog/reference/: no gap to report")
            break
        if not ref["n"]:
            print(f"{label}: no (model, harness) pair present in both reference tables")
            continue
        raw, res = summarize(ref["raw"]), summarize(ref["residual"])
        print(f"{label}, {ref['n']} (model, harness) pairs:")
        print(f"  dev minus hidden, as published:           median {f3(raw['median'], True)}  "
              f"IQR [{f3(raw['q25'], True)}, {f3(raw['q75'], True)}]  range [{f3(raw['min'], True)}, {f3(raw['max'], True)}]")
        print(f"  after re-weighting dev to the hidden mix: median {f3(res['median'], True)}  "
              f"IQR [{f3(res['q25'], True)}, {f3(res['q75'], True)}]  range [{f3(res['min'], True)}, {f3(res['max'], True)}]")
        if shown is None:
            shown = (label, res)
    print("Source: devlog/reference/leaderboard_set_{dev,test}.csv (ple-bench.com/leaderboard, see devlog/reference/README.md). "
          "Other harnesses' gaps are context; this harness's own gap is unknown until it is run on hidden tasks.")
    if args.apply_discount and shown:
        label, res = shown
        print(f"\n--apply-discount (ILLUSTRATION, assumes this harness loses what the reference pairs for {label} lost):")
        print(f"  {f3(p['hidden_weighted'])} - median residual {f3(res['median'])} = {f3(p['hidden_weighted'] - res['median'])}; "
              f"with the residual IQR: {f3(p['hidden_weighted'] - res['q75'])} to {f3(p['hidden_weighted'] - res['q25'])}")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--attempts", default="devlog/attempts.jsonl")
    ap.add_argument("--boot", type=int, default=10000, help="bootstrap resamples")
    ap.add_argument("--seed", type=int, default=0)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("cells").set_defaults(fn=cmd_cells)
    p = sub.add_parser("pair")
    p.add_argument("a")
    p.add_argument("b")
    p.add_argument("--tasks", action="store_true", help="also print the per-task deltas")
    p.set_defaults(fn=cmd_pair)
    p = sub.add_parser("project")
    p.add_argument("cell")
    p.add_argument("--ref-dir", default=None)
    p.add_argument("--apply-discount", action="store_true",
                   help="also print the projection minus the reference residual, labelled as an illustration")
    p.set_defaults(fn=cmd_project)
    args = ap.parse_args(argv)
    rows = harness_rows(load_jsonl(args.attempts))
    if not rows:
        print(f"no attempt rows in {args.attempts}: run devlog/collect.py first", file=sys.stderr)
        return 2
    return args.fn(args, rows)


if __name__ == "__main__":
    raise SystemExit(main())
