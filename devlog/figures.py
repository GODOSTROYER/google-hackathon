#!/usr/bin/env python3
"""The three data figures of the writeup, drawn from devlog/attempts.jsonl.

    python devlog/figures.py score-cost [--by cell|model] [--ref-set dev|test] [--ref-models submittable|all]
    python devlog/figures.py failures
    python devlog/figures.py budget [--model <model_key>]
    python devlog/figures.py all

Each figure is written as SVG and PNG into writeup/figures/, with a CSV of the plotted numbers
(the table view) and a .caption.txt. A figure with no data behind it is not drawn: the script
says what is missing and exits with status 2. Nothing here invents a point.

  score-cost  dev score against cost per task for each cell, the Pareto frontier of those
              cells, the official leaderboard's reference pairs in grey, and the 0.138 floor
              marked as unconfirmed (third-party).
  failures    failure codes of attempts scoring < 0.5, stacked per model and per discipline.
  budget      stage C: score against $/task for the max_turns rungs, plateau marked.

Plateau rule (budget): rungs are ordered by max_turns. The gain per doubling of a rung is
(score - previous rung's score) / log2(max_turns / previous max_turns). The plateau is the
FIRST rung whose gain per doubling is below 0.01 absolute score. No such rung: no plateau
within the tested range.

Needs matplotlib (the only non-stdlib dependency in the devkit).
"""
from __future__ import annotations

import argparse
import csv
import math
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from devlib import (DEVKIT, DISCIPLINES, FAILURE_CODES, FLOOR, FLOOR_LABEL, LEADERBOARD_NAME,  # noqa: E402
                    by_cell, cell_point, disc_key, harness_rows, load_jsonl, load_reference, model_rows,
                    pareto, task_means)
from stats import bootstrap_mean_ci  # noqa: E402

PLATEAU_GAIN = 0.01
REFERENCE_CAPTURED = "2026-12-10"       # see devlog/reference/README.md

# Chart chrome and palette (one validated categorical order; text never wears a series colour).
SURFACE, INK, INK2, GRID, AXIS = "#ffffff", "#191919", "#666666", "#e7e7e7", "#c2c2c2"
BLUE, REF_GREY = "#257de0", "#b0b0b0"
# Fixed colour per failure code, so a code keeps its colour in every figure. F1-F8 take the
# eight categorical slots in their validated order; F9, F10 and "unlabelled" are neutrals.
CODE_COLOR = {"F1": "#257de0", "F2": "#f47230", "F3": "#00b894", "F4": "#f2a600", "F5": "#ee7fac",
              "F6": "#008a17", "F7": "#6a4ce2", "F8": "#ec4647", "F9": "#666666", "F10": "#a6a6a6",
              "unlabelled": "#e7e7e7"}
DARK_TEXT_ON = ("F4", "F10", "unlabelled")      # light fills take near-black labels


class NoData(Exception):
    pass


def _plt():
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ModuleNotFoundError:
        raise SystemExit("figures.py needs matplotlib (e.g. run it with the harness venv's python)")
    plt.rcParams.update({
        "font.family": "sans-serif", "font.size": 9, "svg.fonttype": "none",
        "axes.edgecolor": AXIS, "axes.linewidth": 0.8, "axes.labelcolor": INK2,
        "xtick.color": INK2, "ytick.color": INK2, "text.color": INK,
        "axes.spines.top": False, "axes.spines.right": False,
        "figure.facecolor": SURFACE, "axes.facecolor": SURFACE, "savefig.facecolor": SURFACE,
    })
    return plt


def _style(ax):
    ax.grid(True, color=GRID, linewidth=0.8, linestyle="-")
    ax.set_axisbelow(True)
    ax.tick_params(length=0)


def _save(fig, out_dir, name, caption, table_header, table_rows):
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_dir / f"{name}.svg")
    fig.savefig(out_dir / f"{name}.png", dpi=200)
    (out_dir / f"{name}.caption.txt").write_text(caption.strip() + "\n", encoding="utf-8")
    with (out_dir / f"{name}.csv").open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(table_header)
        w.writerows(table_rows)
    print(f"wrote {out_dir / name}.svg, .png, .csv, .caption.txt")


def _titles(fig, title, subtitle):
    fig.text(0.02, 0.97, title, fontsize=11.5, fontweight="bold", color=INK, va="top", ha="left")
    fig.text(0.02, 0.925, subtitle, fontsize=8.5, color=INK2, va="top", ha="left")


def _place_labels(fig, ax, labelled, all_points):
    """Direct labels that do not sit on each other or on a marker: each label tries four
    positions around its point and takes the first free one; a label with no free position is
    left out (its value stays in the CSV table)."""
    fig.canvas.draw()
    renderer = fig.canvas.get_renderer()
    taken = []
    for c, s in all_points:                              # keep clear of every marker of ours
        x, y = ax.transData.transform((c, s))
        taken.append((x - 9, y - 9, x + 9, y + 9))
    leg = ax.get_legend()
    if leg is not None:
        b = leg.get_window_extent(renderer)
        taken.append((b.x0, b.y0, b.x1, b.y1))
    axb = ax.get_window_extent(renderer)
    for c, s, name in sorted(labelled, key=lambda p: -p[1]):
        for dx, dy, ha, va in ((-8, 7, "right", "bottom"), (8, -8, "left", "top"),
                               (8, 7, "left", "bottom"), (-8, -8, "right", "top")):
            t = ax.annotate(name, (c, s), xytext=(dx, dy), textcoords="offset points", ha=ha, va=va,
                            fontsize=8, color=INK, zorder=6)
            b = t.get_window_extent(renderer)
            box = (b.x0 - 2, b.y0 - 2, b.x1 + 2, b.y1 + 2)
            inside = box[0] >= axb.x0 and box[2] <= axb.x1 and box[1] >= axb.y0 and box[3] <= axb.y1
            if inside and not any(box[0] < o[2] and o[0] < box[2] and box[1] < o[3] and o[1] < box[3] for o in taken):
                taken.append(box)
                break
            t.remove()


def _dollars(v, _pos=None):
    return f"${v:,.2f}" if v < 1 else f"${v:,.0f}"


# ---------------------------------------------------------------- (a) score vs cost

def score_cost_data(rows, by="cell", stage="A", cells=None):
    """[(cost, score, name, n_tasks)] for groups with both a score and a cost.

    by="cell": one point per cell, replicates (-r1, -r2) pooled. by="model": one point per model
    from its stage-`stage` cells, or from the cells matching the glob `cells` (devlib.model_rows);
    never from every cell of the model.
    """
    if by == "cell":
        groups = by_cell(rows)
    else:
        groups, _ = model_rows(rows, stage, cells)
    pts = []
    for name, rs in groups.items():
        cost, score, n = cell_point(rs)
        if cost is not None and score is not None and cost > 0:
            pts.append((cost, score, name, n))
    return sorted(pts)


def reference_points(set_name, models="submittable", ref_dir=None):
    names = set(LEADERBOARD_NAME.values())
    out = []
    for r in load_reference(set_name, ref_dir):
        if r["domain"] != "overall" or r["score"] is None or r["cost"] is None or r["cost"] <= 0:
            continue
        if r["model"].startswith("HARNESS AVERAGE"):
            continue
        if models == "submittable" and r["model"] not in names:
            continue
        out.append(r)
    return out


def fig_score_cost(rows, out_dir, by="cell", ref_set="dev", ref_models="submittable", ref_dir=None,
                   stage="A", cells=None):
    pts = score_cost_data(rows, by, stage, cells)
    if not pts:
        raise NoData("score-cost: no cell has both a score and a cost"
                     + (f" among {'cells matching ' + repr(cells) if cells else 'the stage ' + stage + ' cells'}"
                        " (see --stage / --cells)" if by == "model" else "")
                     + ". Run collect.py on at least one run (and add prices for the model if cost_usd is null).")
    plt = _plt()
    from matplotlib.ticker import FuncFormatter
    front = pareto([(c, s, n) for c, s, n, _ in pts])
    front_names = {n for _, _, n in front}
    refs = reference_points(ref_set, ref_models, ref_dir)

    fig, ax = plt.subplots(figsize=(8, 5.2))
    fig.subplots_adjust(left=0.08, right=0.97, top=0.84, bottom=0.2)
    _style(ax)
    ax.set_xscale("log")
    if refs:
        ax.scatter([r["cost"] for r in refs], [r["score"] for r in refs], s=22, color=REF_GREY,
                   edgecolors=SURFACE, linewidths=0.8, zorder=2,
                   label=f"official reference harness x model pairs, {ref_set} set ({len(refs)})")
    # frontier as a staircase: the best score available at or below each cost
    fx = [c for c, _, _ in front]
    fy = [s for _, s, _ in front]
    xmax = max([c for c, _, _, _ in pts] + [r["cost"] for r in refs]) * 1.25
    ax.step(fx + [xmax], fy + [fy[-1]], where="post", color=BLUE, linewidth=2, zorder=3,
            solid_joinstyle="round", label="Pareto frontier of our cells")
    dom = [p for p in pts if p[2] not in front_names]
    if dom:
        ax.scatter([p[0] for p in dom], [p[1] for p in dom], s=64, facecolors=SURFACE, edgecolors=BLUE,
                   linewidths=1.6, zorder=4, label=f"our {by}s, dominated ({len(dom)})")
    ax.scatter(fx, fy, s=72, color=BLUE, edgecolors=SURFACE, linewidths=1.6, zorder=5,
               label=f"our {by}s on the frontier ({len(front)})")
    label_points = front[-6:]                            # selective direct labels: the frontier only
    ax.axhline(FLOOR, color=INK2, linewidth=1, linestyle=(0, (4, 3)), zorder=1)
    ax.annotate(FLOOR_LABEL, (1, FLOOR), xycoords=("axes fraction", "data"), xytext=(-4, 4),
                textcoords="offset points", ha="right", fontsize=8, color=INK2)
    ax.set_xlim(right=xmax)
    ymax = max([p[1] for p in pts] + [r["score"] for r in refs] + [FLOOR])
    ax.set_ylim(0, min(1.0, ymax * 1.15 + 0.02))
    ax.xaxis.set_major_formatter(FuncFormatter(_dollars))
    ax.set_xlabel("cost per task, USD at list prices incl. cached reads (log scale)")
    ax.set_ylabel("mean score on dev tasks (0 to 1)")
    ax.legend(loc="upper left", frameon=False, fontsize=8, handlelength=1.6)
    _place_labels(fig, ax, label_points, [(c, s) for c, s, _, _ in pts])
    n_tasks = sorted({p[3] for p in pts})
    _titles(fig, "Dev score against cost per task",
            f"{len(pts)} {by}s of this harness, each the mean over its tasks "
            f"({'-'.join(str(n) for n in (n_tasks[0], n_tasks[-1])) if len(n_tasks) > 1 else n_tasks[0]} tasks per {by}).")
    note = (f"Grey: ple-bench.com/leaderboard, {ref_set} set, captured {REFERENCE_CAPTURED} "
            f"({'all 29 dev tasks' if ref_set == 'dev' else '56 hidden tasks'}, 3 runs each).\n"
            "A cell that ran a subset of the tasks is not like-for-like with the grey points.\n"
            "The 0.138 floor comes from a third-party summary, is not confirmed by an official page, "
            "and would apply to hidden-set scores.")
    fig.text(0.02, 0.02, note, fontsize=7.5, color=INK2, va="bottom", ha="left")
    caption = (f"Dev score against cost per task. Blue: this harness, one point per {by} (mean over tasks; "
               f"cost = tokens at list prices including cached reads). Line: Pareto frontier of those points. "
               f"Grey: official reference harness-model pairs on the {ref_set} set (ple-bench.com/leaderboard, "
               f"captured {REFERENCE_CAPTURED}). Dashed: the 0.138 stage-2 floor, unconfirmed (third-party) and "
               "defined on hidden-set scores.")
    table = [("ours", n, f"{c:.4f}", f"{s:.4f}", k, "yes" if n in front_names else "no") for c, s, n, k in pts]
    table += [("reference", f"{r['model']} / {r['harness']}", f"{r['cost']:.4f}", f"{r['score']:.4f}", "", "")
              for r in refs]
    _save(fig, out_dir, "score_vs_cost", caption,
          ["series", "name", "cost_usd_per_task", "mean_score", "n_tasks", "on_our_frontier"], table)
    plt.close(fig)
    return front


# ---------------------------------------------------------------- (b) failure codes

def failure_counts(rows, threshold=0.5):
    """({model: Counter}, {discipline: Counter}, n_failed, n_by) over failed, measured attempts."""
    failed = [r for r in rows if r.get("measured") and isinstance(r.get("score"), (int, float))
              and r["score"] < threshold]
    per_model, per_disc = defaultdict(Counter), defaultdict(Counter)
    who = Counter()
    for r in failed:
        code = r.get("failure_code") if r.get("failure_code") in FAILURE_CODES else "unlabelled"
        per_model[r.get("model_key") or "unknown"][code] += 1
        per_disc[disc_key(r.get("discipline")) or "unknown"][code] += 1
        who["unlabelled" if code == "unlabelled" else
            "rule" if r.get("failure_proposed_by") == "rule" else "human"] += 1
    return dict(per_model), dict(per_disc), len(failed), who


def _stack(ax, groups, order, codes):
    names = [n for n in order if n in groups] + sorted(n for n in groups if n not in order)
    names = names[::-1]                                    # first group on top
    total_max = max(sum(groups[n].values()) for n in names)
    for i, name in enumerate(names):
        left = 0
        for code in codes:
            v = groups[name][code]
            if not v:
                continue
            ax.barh(i, v, left=left, height=0.52, color=CODE_COLOR[code], edgecolor=SURFACE, linewidth=2)
            if v / total_max >= 0.07:                      # label only where it fits inside the segment
                ax.text(left + v / 2, i, f"{code} {v}" if code != "unlabelled" else f"? {v}", ha="center",
                        va="center", fontsize=7.5, color="#0b0b0b" if code in DARK_TEXT_ON else "#ffffff")
            left += v
        ax.text(left + total_max * 0.015, i, str(left), va="center", ha="left", fontsize=8, color=INK)
    ax.set_yticks(range(len(names)))
    ax.set_yticklabels(names, color=INK)
    ax.set_xlim(0, total_max * 1.1)
    ax.xaxis.get_major_locator().set_params(integer=True)
    ax.grid(True, axis="x", color=GRID, linewidth=0.8)
    ax.grid(False, axis="y")
    ax.set_axisbelow(True)
    ax.tick_params(length=0)
    ax.spines["left"].set_visible(False)


def fig_failures(rows, out_dir, threshold=0.5):
    per_model, per_disc, n_failed, who = failure_counts(rows, threshold)
    if not n_failed:
        raise NoData(f"failures: no measured attempt scores below {threshold}; nothing to chart.")
    if not (who["rule"] + who["human"]):
        raise NoData("failures: none of the failed attempts has a failure code yet. "
                     "Run `python devlog/label.py propose` (and the human re-read) first.")
    plt = _plt()
    from matplotlib.patches import Patch
    codes = [c for c in list(FAILURE_CODES) + ["unlabelled"]
             if any(g[c] for g in list(per_model.values()) + list(per_disc.values()))]
    # layout in inches, top to bottom: titles, per-model bars, per-discipline bars, x label, legend
    row, top, gap, xlab, bottom = 0.34, 1.2, 0.62, 0.55, 0.15
    h1, h2, leg = row * len(per_model), row * len(per_disc), 0.21 * len(codes) + 0.1
    h = top + h1 + gap + h2 + xlab + leg + bottom
    fig = plt.figure(figsize=(8, h))
    a1 = fig.add_axes([0.2, (h - top - h1) / h, 0.76, h1 / h])
    a2 = fig.add_axes([0.2, (bottom + leg + xlab) / h, 0.76, h2 / h])
    _stack(a1, per_model, sorted(per_model, key=lambda m: -sum(per_model[m].values())), codes)
    _stack(a2, per_disc, list(DISCIPLINES), codes)
    a1.set_title("per model", loc="left", fontsize=9, color=INK2, pad=4)
    a2.set_title("per discipline", loc="left", fontsize=9, color=INK2, pad=4)
    a2.set_xlabel("failed attempts (count)")
    handles = [Patch(facecolor=CODE_COLOR[c], edgecolor=AXIS if c == "unlabelled" else SURFACE,
                     label=f"{c}  {FAILURE_CODES[c]}" if c in FAILURE_CODES else "?  unlabelled (no rule matched, not yet read)")
               for c in codes]
    fig.legend(handles=handles, loc="lower left", bbox_to_anchor=(0.02, bottom / h), frameon=False, fontsize=8,
               ncol=1, handlelength=1.2, handleheight=0.9, borderaxespad=0)
    fig.text(0.02, 1 - 0.12 / h, f"Failure codes of attempts scoring below {threshold}", fontsize=11.5,
             fontweight="bold", color=INK, va="top", ha="left")
    fig.text(0.02, 1 - 0.42 / h,
             f"{n_failed} failed attempts, one primary code each: {who['human']} labelled by a person, "
             f"{who['rule']} by rule only (mechanical evidence),\n{who['unlabelled']} unlabelled.",
             fontsize=8.5, color=INK2, va="top", ha="left", linespacing=1.35)
    caption = (f"Primary failure code of each measured attempt scoring below {threshold} (n = {n_failed}), per model "
               f"and per discipline. {who['human']} labels were assigned or confirmed by a person, {who['rule']} "
               f"are rule proposals from mechanical evidence only, {who['unlabelled']} are unlabelled. "
               "Rules never assign F1, F2 or F9. Unmeasured attempts (evaluator faults) are excluded.")
    table = [("model", n, c, g[c]) for n, g in sorted(per_model.items()) for c in codes if g[c]]
    table += [("discipline", n, c, g[c]) for n, g in sorted(per_disc.items()) for c in codes if g[c]]
    _save(fig, out_dir, "failure_codes", caption, ["group_by", "group", "failure_code", "attempts"], table)
    plt.close(fig)
    return per_model, per_disc


# ---------------------------------------------------------------- (c) budget curve

def budget_rungs(rows, model=None, n_boot=4000, seed=0):
    """Stage C rungs, ordered by max_turns: dicts with turns, cost, score, ci, n, cell."""
    c_rows = [r for r in rows if r.get("stage") == "C" or str(r.get("cell_id", "")).startswith("C-")]
    models = sorted({r.get("model_key") for r in c_rows})
    if model:
        c_rows = [r for r in c_rows if r.get("model_key") == model]
    elif len(models) > 1:
        raise NoData(f"budget: stage C rows cover several models ({', '.join(map(str, models))}): pass --model.")
    rungs = []
    for cell, rs in by_cell(c_rows).items():
        turns = {(r.get("knobs") or {}).get("max_turns") for r in rs}
        if len(turns) != 1 or not isinstance(next(iter(turns)), int):
            raise NoData(f"budget: cell {cell} has no single integer max_turns in its knobs ({turns}).")
        cost, score, n = cell_point(rs)
        if cost is None or score is None:
            continue
        _, lo, hi = bootstrap_mean_ci(task_means(rs).values(), n_boot, seed)
        rungs.append({"turns": turns.pop(), "cost": cost, "score": score, "lo": lo, "hi": hi, "n": n,
                      "cell": cell, "runs": len({r["run_id"] for r in rs})})
    rungs.sort(key=lambda r: r["turns"])
    if len({r["turns"] for r in rungs}) != len(rungs):
        raise NoData("budget: two stage C cells share a max_turns value; give each rung one cell_id.")
    return rungs


def plateau(rungs, threshold=PLATEAU_GAIN):
    """(index of the plateau rung or None, [gain per doubling of rung i over rung i-1])."""
    gains = [None]
    for prev, cur in zip(rungs, rungs[1:]):
        gains.append((cur["score"] - prev["score"]) / math.log2(cur["turns"] / prev["turns"]))
    idx = next((i for i, g in enumerate(gains) if g is not None and g < threshold), None)
    return idx, gains


def fig_budget(rows, out_dir, model=None):
    rungs = budget_rungs(rows, model)
    if len(rungs) < 2:
        raise NoData(f"budget: {len(rungs)} stage C rung(s) with a score and a cost; the curve needs at least two "
                     "(run the devlog/cells/C-turns-*.toml cells and collect them).")
    plt = _plt()
    from matplotlib.ticker import FuncFormatter
    idx, gains = plateau(rungs)
    last, prev = rungs[-1], rungs[-2]
    d_score, d_cost = last["score"] - prev["score"], last["cost"] - prev["cost"]
    last_txt = (f"Last step ({prev['turns']} to {last['turns']} turns, x{last['turns'] / prev['turns']:g}): "
                f"{d_score:+.3f} score for {d_cost:+.2f} $/task"
                + (f" = {d_score / d_cost:+.3f} score per extra dollar." if abs(d_cost) > 1e-9 else "."))

    fig, ax = plt.subplots(figsize=(8, 5.2))
    fig.subplots_adjust(left=0.09, right=0.96, top=0.84, bottom=0.2)
    _style(ax)
    xs, ys = [r["cost"] for r in rungs], [r["score"] for r in rungs]
    for r in rungs:
        if r["lo"] is not None:
            ax.plot([r["cost"], r["cost"]], [r["lo"], r["hi"]], color=AXIS, linewidth=1.2, zorder=2,
                    solid_capstyle="round")
    ax.plot(xs, ys, color=BLUE, linewidth=2, zorder=3, solid_joinstyle="round", solid_capstyle="round")
    ax.scatter(xs, ys, s=72, color=BLUE, edgecolors=SURFACE, linewidths=1.6, zorder=4)
    for i, r in enumerate(rungs):                         # beside the point, clear of its whisker
        last_one = i == len(rungs) - 1
        rising = not last_one and rungs[i + 1]["score"] > r["score"] + 0.02     # keep off a rising segment
        ax.annotate(f"{r['turns']} turns", (r["cost"], r["score"]), xytext=(-9 if last_one else 9, -6 if rising else 8),
                    textcoords="offset points", ha="right" if last_one else "left", va="top" if rising else "baseline",
                    fontsize=8, color=INK, zorder=5)
    if idx is not None:
        p = rungs[idx]
        ax.axvline(p["cost"], color=INK2, linewidth=1, linestyle=(0, (4, 3)), zorder=1)
        ax.annotate(f"plateau at {p['turns']} turns\n({gains[idx]:+.3f} per doubling, rule: < {PLATEAU_GAIN})",
                    (p["cost"], 0), xycoords=("data", "axes fraction"), xytext=(6, 8), textcoords="offset points",
                    fontsize=8, color=INK2, va="bottom")
        plateau_txt = (f"Plateau: {p['turns']} turns, the first rung whose gain over the previous rung is below "
                       f"{PLATEAU_GAIN} per doubling of max_turns ({gains[idx]:+.3f}).")
    else:
        plateau_txt = (f"No plateau within the tested range: every rung added at least {PLATEAU_GAIN} "
                       "score per doubling of max_turns.")
    lows = [r["lo"] for r in rungs if r["lo"] is not None] + ys
    highs = [r["hi"] for r in rungs if r["hi"] is not None] + ys
    pad = max(0.03, (max(highs) - min(lows)) * 0.18)
    ax.set_ylim(max(0, min(lows) - pad), min(1, max(highs) + pad))
    span = max(xs) - min(xs)
    ax.set_xlim(max(0, min(xs) - span * 0.12 - 0.01), max(xs) + span * 0.12 + 0.01)
    ax.xaxis.set_major_formatter(FuncFormatter(lambda v, _p: f"${v:,.2f}"))
    ax.set_xlabel("cost per task, USD at list prices incl. cached reads")
    ax.set_ylabel("mean score on dev tasks (0 to 1)")
    mk = sorted({r.get("model_key") for r in rows if r.get("stage") == "C" or str(r.get("cell_id", "")).startswith("C-")})
    who = model or (mk[0] if len(mk) == 1 else "")
    ns = sorted({r["n"] for r in rungs})
    runs = sorted({r["runs"] for r in rungs})
    _titles(fig, f"Dev score against budget: max_turns rungs{' on ' + who if who else ''}",
            f"{len(rungs)} rungs, {ns[0] if len(ns) == 1 else f'{ns[0]}-{ns[-1]}'} tasks each, "
            f"{'1 run' if runs == [1] else (str(runs[0]) if len(runs) == 1 else f'{runs[0]}-{runs[-1]}') + ' runs'} per rung. "
            "Whiskers: 95% bootstrap interval over tasks.")
    fig.text(0.02, 0.02, plateau_txt + "\n" + last_txt + "\nThe axis does not start at 0: read differences "
             "against the whiskers, which are wide when few tasks were run.",
             fontsize=7.5, color=INK2, va="bottom", ha="left")
    caption = (f"Mean dev score against cost per task for the stage C max_turns rungs"
               f"{' on ' + who if who else ''} ({', '.join(str(r['turns']) for r in rungs)} turns). "
               f"{plateau_txt} {last_txt} Whiskers are 95% bootstrap intervals over tasks; the y axis is truncated.")
    table = [(r["cell"], r["turns"], f"{r['cost']:.4f}", f"{r['score']:.4f}",
              "" if r["lo"] is None else f"{r['lo']:.4f}", "" if r["hi"] is None else f"{r['hi']:.4f}", r["n"], r["runs"],
              "" if g is None else f"{g:.4f}", "yes" if i == idx else "")
             for i, (r, g) in enumerate(zip(rungs, gains))]
    _save(fig, out_dir, "budget_curve", caption,
          ["cell", "max_turns", "cost_usd_per_task", "mean_score", "ci95_lo", "ci95_hi", "n_tasks", "n_runs",
           "gain_per_doubling", "plateau"], table)
    plt.close(fig)
    print(plateau_txt)
    print(last_txt)
    return idx, gains


# ---------------------------------------------------------------- main

def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("figure", choices=["score-cost", "failures", "budget", "all"])
    ap.add_argument("--attempts", default="devlog/attempts.jsonl")
    ap.add_argument("--out-dir", default=str(DEVKIT / "writeup" / "figures"))
    ap.add_argument("--by", default="cell", choices=["cell", "model"], help="score-cost: one point per cell or per model")
    ap.add_argument("--stage", default="A", help="score-cost --by model: the stage whose cells stand for each model")
    ap.add_argument("--cells", help="score-cost --by model: glob on cell_id, instead of --stage")
    ap.add_argument("--ref-set", default="dev", choices=["dev", "test"], help="score-cost: which leaderboard table is overlaid")
    ap.add_argument("--ref-models", default="submittable", choices=["submittable", "all"])
    ap.add_argument("--ref-dir", default=None)
    ap.add_argument("--model", help="budget: model_key, when stage C was run on more than one model")
    ap.add_argument("--threshold", type=float, default=0.5, help="failures: an attempt below this failed")
    args = ap.parse_args(argv)

    rows = harness_rows(load_jsonl(args.attempts))
    if not rows:
        print(f"no attempt rows in {args.attempts}: nothing to draw. Run devlog/collect.py on a real run first.",
              file=sys.stderr)
        return 2
    jobs = {
        "score-cost": lambda: fig_score_cost(rows, args.out_dir, args.by, args.ref_set, args.ref_models, args.ref_dir,
                                             args.stage, args.cells),
        "failures": lambda: fig_failures(rows, args.out_dir, args.threshold),
        "budget": lambda: fig_budget(rows, args.out_dir, args.model),
    }
    status = 0
    for name in (jobs if args.figure == "all" else [args.figure]):
        try:
            jobs[name]()
        except NoData as e:
            print(f"not drawn: {e}", file=sys.stderr)
            status = 2
    return status


if __name__ == "__main__":
    raise SystemExit(main())
