#!/usr/bin/env python3
"""Turn PLE eval/run.py output into one JSONL row per task attempt.

Usage (from the ple repo root):
    python devlog/collect.py --discover                 # print the shape of results.json
    python devlog/collect.py --run runs/<name>-<time> --cell devlog/cells/<cell>.toml
    python devlog/collect.py --all                      # every dir under runs/

Writes devlog/attempts.jsonl (one row per task attempt) and appends to
devlog/runs.jsonl (one row per eval/run.py invocation).

Everything it cannot read is recorded as null, never guessed. Re-running over
the same run dir replaces that run's rows instead of duplicating them.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import statistics
import sys
from pathlib import Path

try:                      # Python 3.11+
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - older interpreter
    try:
        import tomli as tomllib  # type: ignore
    except ModuleNotFoundError:
        tomllib = None

def load_toml(path):
    """TOML loader with a fallback for flat files on Python < 3.11."""
    text = Path(path).read_text(encoding="utf-8")
    if tomllib is not None:
        return tomllib.loads(text)
    data, section = {}, None
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            data.setdefault(section, {})
            continue
        if "=" not in line:
            continue
        k, v = (x.strip() for x in line.split("=", 1))
        v = v.strip('"')
        try:
            v = int(v)
        except ValueError:
            try:
                v = float(v)
            except ValueError:
                pass
        (data[section] if section else data)[k] = v
    return data


# ---------------------------------------------------------------- token mapping

# Ordered: more specific keys win, and a key is used once.
TOKEN_RULES = [
    ("cache_write", ("cache_creation_input_tokens", "cache_write", "cache_creation", "cache_write_tokens")),
    ("cache_read", ("cache_read_input_tokens", "cache_read", "cached_tokens", "cache_hit_tokens", "cached")),
    ("thinking", ("reasoning_tokens", "thinking_tokens", "thoughts_tokens", "thinking")),
    ("output", ("completion_tokens", "output_tokens", "output", "completion")),
    ("input", ("prompt_tokens", "input_tokens", "input", "prompt")),
]

# Providers whose reported input token count already includes cache reads.
INCLUSIVE_INPUT = ("gemini", "gpt-oss", "glm", "gemma", "llama")


def norm_tokens(raw):
    """Map an arbitrary usage dict onto {input, cache_read, cache_write, output, thinking}."""
    out = {}
    if not isinstance(raw, dict):
        return out
    used = set()
    for name, keys in TOKEN_RULES:
        for k in keys:
            if k in used:
                continue
            v = raw.get(k)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                out[name] = float(v)
                used.add(k)
                break
    return out


def cost_usd(tok, price, model_key):
    """Cost from token counts and a prices.toml entry.

    Returns (cost, rule). rule says how input was treated so the two variants
    never get silently mixed.
    """
    pin = float(price.get("input", 0))
    pout = float(price.get("output", 0))
    pcr = float(price.get("cache_read", pin))
    pcw = float(price.get("cache_write", pin))
    inp = tok.get("input", 0.0)
    cr = tok.get("cache_read", 0.0)
    cw = tok.get("cache_write", 0.0)
    out = tok.get("output", 0.0)
    inclusive = any(m in model_key for m in INCLUSIVE_INPUT)
    if inclusive and cr:
        uncached = max(inp - cr, 0.0)
        rule = "input_includes_cache_read"
    else:
        uncached = inp
        rule = "input_excludes_cache_read"
    cost = (uncached * pin + cr * pcr + cw * pcw + out * pout) / 1_000_000.0
    return cost, rule


# ---------------------------------------------------------------- results.json

def task_records(results):
    """Yield per-task dicts from results.json without assuming its exact shape."""
    if isinstance(results, list):
        for r in results:
            if isinstance(r, dict):
                yield r
        return
    if not isinstance(results, dict):
        return
    for key in ("tasks", "results", "task_results", "trials"):
        block = results.get(key)
        if isinstance(block, list):
            for r in block:
                if isinstance(r, dict):
                    yield r
            return
        if isinstance(block, dict):
            for k, v in block.items():
                if isinstance(v, dict):
                    yield {"id": k, **v}
            return


def task_id_of(rec):
    for k in ("id", "task", "task_id", "name"):
        v = rec.get(k)
        if isinstance(v, str) and v:
            return v
    return None


def first(rec, *keys):
    for k in keys:
        if k in rec and rec[k] is not None:
            return rec[k]
    return None


def find_trial(run_dir, task):
    """Locate the newest Harbor trial dir for a task: attempt*/jobs/dev/<task>__<id>/."""
    hits = sorted(run_dir.glob(f"attempt*/jobs/dev/{task}__*"))
    return hits[-1] if hits else None


def read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return None


def trajectory_usage(trial):
    """Sum token metrics out of an ATIF trajectory when results.json has none."""
    if trial is None:
        return {}, 0, 0
    traj = read_json(trial / "agent" / "trajectory.json")
    if not isinstance(traj, dict):
        return {}, 0, 0
    total, steps, errors = {}, 0, 0
    for step in traj.get("steps") or []:
        if not isinstance(step, dict):
            continue
        steps += 1
        if step.get("error"):
            errors += 1
        for k, v in (step.get("metrics") or {}).items():
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                total[k] = total.get(k, 0.0) + float(v)
    return norm_tokens(total), steps, errors


def serve_log_usage(trial):
    """Count USAGE lines a harness wrote to serve.log, for a turn count."""
    if trial is None:
        return 0
    log = trial / "agent" / "serve.log"
    if not log.exists():
        return 0
    try:
        return sum(1 for line in log.read_text(errors="replace").splitlines() if "USAGE" in line)
    except OSError:
        return 0


def grade_checks(trial):
    """Pull per-check pass/fail from a verifier grade.json, if the shape allows."""
    if trial is None:
        return []
    g = read_json(trial / "verifier" / "grade.json")
    if not isinstance(g, dict):
        return []
    rows = []
    for key in ("checks", "results", "items", "criteria"):
        block = g.get(key)
        if isinstance(block, list):
            for c in block:
                if isinstance(c, dict):
                    rows.append({
                        "name": c.get("name") or c.get("id") or c.get("check"),
                        "passed": bool(c.get("passed", c.get("pass", c.get("ok")))),
                        "points": c.get("points") or c.get("score"),
                        "note": (c.get("note") or c.get("message") or "")[:300],
                    })
            break
    return rows


def deliverable_state(trial, deliverables):
    if trial is None or not deliverables:
        return None
    got = []
    for d in deliverables:
        rel = d.lstrip("/")
        base = trial / "artifacts"
        cand = base / rel
        if d.endswith("/"):
            ok = cand.is_dir() and any(cand.rglob("*"))
        else:
            ok = cand.exists()
        got.append({"path": d, "present": bool(ok)})
    return got



def load_dev_set(path):
    """Read eval/dev_set.yaml's task list without a YAML dependency.

    dev_set.yaml is a flat list of task dicts, so a line-based read is enough.
    Falls back to TOML if the file was converted.
    """
    p = Path(path)
    if not p.exists():
        return {}
    text = p.read_text(encoding="utf-8")
    if tomllib is not None:
        try:
            return tomllib.loads(text)
        except Exception:
            pass
    tasks, cur, in_list = {}, None, False
    for line in text.splitlines():
        if re.match(r"^\s*-\s+id:\s*", line):
            if cur and cur.get("id"):
                tasks[cur["id"]] = cur
            cur = {"id": line.split("id:", 1)[1].strip()}
            in_list = True
            continue
        if not cur:
            continue
        m = re.match(r"^\s+(domain|grading|title):\s*(.+)$", line)
        if m:
            cur[m.group(1)] = m.group(2).strip()
            continue
        m = re.match(r"^\s+deliverables:\s*\[(.*)\]\s*$", line)
        if m:
            cur["deliverables"] = [d.strip() for d in m.group(1).split(",") if d.strip()]
    if cur and cur.get("id"):
        tasks[cur["id"]] = cur
    return {"tasks": tasks} if tasks else {}

# ---------------------------------------------------------------- main

def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", help="one runs/<name>-<time> dir")
    ap.add_argument("--all", action="store_true", help="every dir under runs/")
    ap.add_argument("--runs-dir", default="runs")
    ap.add_argument("--dev-set", default="eval/dev_set.yaml")
    ap.add_argument("--prices", default="devlog/prices.toml")
    ap.add_argument("--cell", help="cell .toml with model_api + knobs")
    ap.add_argument("--out", default="devlog/attempts.jsonl")
    ap.add_argument("--discover", action="store_true", help="print results.json shape and exit")
    args = ap.parse_args(argv)

    prices = {}
    pp = Path(args.prices)
    if pp.exists():
        prices = load_toml(pp)

    cell = {}
    if args.cell and Path(args.cell).exists():
        cell = load_toml(args.cell)

    dev = load_dev_set(args.dev_set)
    tasks = dev.get("tasks") or {}
    meta = {}
    if isinstance(tasks, dict):
        for k, v in tasks.items():
            if isinstance(v, dict):
                meta[v.get("id") or k] = v
    else:
        for t in tasks:
            if isinstance(t, dict) and t.get("id"):
                meta[t["id"]] = t

    run_dirs = []
    if args.run:
        run_dirs = [Path(args.run)]
    elif args.all:
        run_dirs = sorted(p for p in Path(args.runs_dir).glob("*") if p.is_dir())
    if not run_dirs:
        print("no run dirs", file=sys.stderr)
        return 2

    if args.discover:
        d = run_dirs[0]
        results = read_json(d / "results.json")
        print(f"run: {d}")
        if isinstance(results, dict):
            print("top-level keys:", sorted(results.keys()))
            for k, v in results.items():
                if isinstance(v, (list, dict)):
                    print(f"  {k}: {type(v).__name__} len={len(v)}")
                    sample = v[0] if isinstance(v, list) and v else next(iter(v.values()), None) if isinstance(v, dict) else None
                    if isinstance(sample, dict):
                        print("   sample keys:", sorted(sample.keys()))
        else:
            print("results.json is", type(results).__name__)
        trials = sorted(d.glob("attempt*/jobs/dev/*"))[:3]
        for t in trials:
            print("trial:", t.name, "files:", sorted(p.name for p in t.iterdir())[:8])
        return 0

    rows, run_rows = [], []
    for d in run_dirs:
        results = read_json(d / "results.json")
        if results is None:
            print(f"skip {d}: no readable results.json", file=sys.stderr)
            continue
        recs = list(task_records(results))
        manifest = read_json(d / "artifacts" / "manifest.json") or {}
        mharness = manifest.get("harness") or {}
        cell_id = cell.get("cell_id") or d.name
        model_api = (cell.get("model_api") or mharness.get("model_api")
                     or first(results, "model_api", "model") or "unknown")
        model_key = str(model_api).split("/")[-1]
        price = prices.get(model_key, {})
        knobs = {k: v for k, v in cell.items() if k not in ("cell_id", "model_api")}
        harness = mharness.get("name") or first(results, "harness", "name") or ""
        harness_tree = mharness.get("tree")
        harness_commit = mharness.get("commit")
        replicate = cell.get("replicate")
        started = first(results, "started", "start", "created", "timestamp")
        scores, costs = [], []
        for rec in recs:
            tid = task_id_of(rec)
            if not tid:
                continue
            trial = find_trial(d, tid)
            tok = norm_tokens(first(rec, "tokens", "usage", "token_usage") or {})
            steps = errs = 0
            if not tok:
                tok, steps, errs = trajectory_usage(trial)
            c, rule = cost_usd(tok, price, model_key) if tok else (None, "no_tokens")
            m = meta.get(tid, {})
            score = first(rec, "score", "normalized_score")
            rows.append({
                "schema_version": 1,
                "run_id": d.name,
                "cell_id": cell_id,
                "model_api": model_api,
                "model_key": model_key,
                "harness": harness,
                "harness_tree": harness_tree,
                "harness_commit": harness_commit,
                "knobs": knobs,
                "task_id": tid,
                "discipline": m.get("domain"),
                "grader": m.get("grading"),
                "replicate": replicate,
                "measured": first(rec, "measured"),
                "status": first(rec, "status"),
                "kind": first(rec, "kind"),
                "score": float(score) if isinstance(score, (int, float)) else None,
                "reward": first(rec, "reward"),
                "seconds": first(rec, "seconds", "runtime_s"),
                "tokens": tok,
                "tokens_raw": first(rec, "tokens", "usage", "token_usage"),
                "cost_usd": c,
                "cost_rule": rule,
                "prices_version": prices.get("_meta", {}).get("version"),
                "n_steps": steps or None,
                "n_step_errors": errs or None,
                "n_usage_lines": serve_log_usage(trial),
                "deliverables": deliverable_state(trial, m.get("deliverables")),
                "checks": grade_checks(trial),
                "trial_dir": str(trial) if trial else None,
                "failure_code": None,
                "failure_note": None,
            })
            if rows[-1]["score"] is not None:
                scores.append(rows[-1]["score"])
            if c is not None:
                costs.append(c)
        run_rows.append({
            "schema_version": 1,
            "run_id": d.name,
            "cell_id": cell_id,
            "model_api": model_api,
            "harness": harness,
            "harness_tree": harness_tree,
            "knobs": knobs,
            "started": started,
            "n_tasks": len(scores),
            "n_measured": sum(1 for r in rows if r["run_id"] == d.name and r["measured"]),
            "mean_score": round(statistics.fmean(scores), 4) if scores else None,
            "sd_score": round(statistics.pstdev(scores), 4) if len(scores) > 1 else None,
            "mean_cost_usd": round(statistics.fmean(costs), 3) if costs else None,
            "total_cost_usd": round(sum(costs), 3) if costs else None,
            "n_solved_05": sum(1 for s in scores if s >= 0.5),
            "n_solved_08": sum(1 for s in scores if s >= 0.8),
            "n_unmeasured": sum(1 for r in rows if r["run_id"] == d.name and not r["measured"]),
        })

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    keep = []
    if out.exists():
        done = {r["run_id"] for r in run_rows}
        keep = [json.loads(l) for l in out.read_text().splitlines() if l.strip() and json.loads(l)["run_id"] not in done]
    with out.open("w") as f:
        for r in keep + rows:
            f.write(json.dumps(r, sort_keys=True) + "\n")

    runs_out = out.parent / "runs.jsonl"
    runs_keep = []
    if runs_out.exists():
        done = {r["run_id"] for r in run_rows}
        runs_keep = [json.loads(l) for l in runs_out.read_text().splitlines() if l.strip() and json.loads(l)["run_id"] not in done]
    with runs_out.open("w") as f:
        for r in runs_keep + run_rows:
            f.write(json.dumps(r, sort_keys=True) + "\n")

    print(f"wrote {len(rows)} attempt rows, {len(run_rows)} run rows -> {out}")
    for r in run_rows:
        print(f"  {r['cell_id']:28s} score={r['mean_score']} cost/task=${r['mean_cost_usd']} total=${r['total_cost_usd']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
