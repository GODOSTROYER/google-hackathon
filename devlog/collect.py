#!/usr/bin/env python3
"""Turn PLE eval/run.py output into one JSONL row per task attempt.

Usage (from the ple-devkit root; the kit is found through PLE_DIR, default ../ple):
    python devlog/collect.py --discover                 # print the real shapes of the first run
    python devlog/collect.py --run runs/<name>-<time> [--cell devlog/cells/<cell>.toml]
    python devlog/collect.py --all                      # every dir under runs/ (cell from <run>/cell.json)
    python devlog/collect.py --recost --price-date 2027-01-01   # re-price stored tokens, no run dirs needed

Writes devlog/attempts.jsonl (one row per task attempt) and appends to
devlog/runs.jsonl (one row per eval/run.py invocation).

Everything it cannot read is recorded as null, never guessed. Re-running over
the same run dir replaces that run's rows instead of duplicating them (failure
labels already written by label.py are carried over).

Started from the build spec's source (devlog/spec/orig/collect.py); every
deviation is marked `# fix:` here and listed in devlog/CHANGES.md.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import statistics
import sys
import zipfile
from pathlib import Path

# fix: the devkit is a separate repo, so the kit's files are found through PLE_DIR (CHANGES #1)
DEVKIT = Path(__file__).resolve().parent.parent
PLE_DIR = Path(os.environ.get("PLE_DIR") or DEVKIT.parent / "ple")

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
            section = line[1:-1].strip().strip('"')   # fix: quoted table names (CHANGES #3)
            data.setdefault(section, {})
            continue
        if "=" not in line:
            continue
        k, v = (x.strip() for x in line.split("=", 1))
        quoted = v.startswith('"')
        v = v.strip('"')
        if not quoted and v in ("true", "false"):   # fix: booleans (cell knobs) stay booleans (CHANGES #3)
            v = v == "true"
        else:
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
    # fix: results.json uses `cache` (cache READS); the protocol, Harbor and ATIF names are added
    # so the same map reads USAGE lines, result.json and trajectory final_metrics (CHANGES #4)
    ("cache_read", ("cache_read_input_tokens", "cache_read", "cached_tokens", "cache_hit_tokens", "cached",
                    "cache", "cache_read_tokens", "n_cache_tokens", "total_cached_tokens")),
    ("thinking", ("reasoning_tokens", "thinking_tokens", "thoughts_tokens", "thinking")),
    ("output", ("completion_tokens", "output_tokens", "output", "completion",
                "n_output_tokens", "total_completion_tokens")),
    ("input", ("prompt_tokens", "input_tokens", "input", "prompt",
               "n_input_tokens", "total_prompt_tokens")),
]

# fix: the cost rule is explicit and configurable (CHANGES #5). The kit's usage convention is
# that `input` ALREADY includes cache reads (and cache writes) for every model, because the
# number is whatever the harness sends in its `usage` frames and this harness reports it that
# way for all families. The spec's table treated Claude as "excludes", which would bill the
# cached tokens twice (once at the input price, once at the cache price).
#   input_includes_cache_read: uncached = input - cache_read - cache_write
#   input_excludes_cache_read: uncached = input            (Anthropic-native usage numbers)
COST_RULES = ("input_includes_cache_read", "input_excludes_cache_read")
DEFAULT_COST_RULE = "input_includes_cache_read"
# Per-family override table: substring of the model key -> rule. All inclusive today; change a
# line only if a harness is known to report that family's input without cache reads.
COST_RULE_BY_FAMILY = {
    "claude": "input_includes_cache_read",
    "gemini": "input_includes_cache_read",
    "gpt-oss": "input_includes_cache_read",
    "glm": "input_includes_cache_read",
    "gemma": "input_includes_cache_read",
    "llama": "input_includes_cache_read",
}


def resolve_cost_rule(model_key, price=None, meta=None, override=None):
    """Pick the cost rule. Precedence: --cost-rule, prices.toml [model].cost_rule,
    prices.toml [_meta].cost_rule, COST_RULE_BY_FAMILY, DEFAULT_COST_RULE."""
    for cand in (override, (price or {}).get("cost_rule"), (meta or {}).get("cost_rule")):
        if cand:
            if cand not in COST_RULES:
                raise SystemExit(f"unknown cost_rule {cand!r}: use one of {COST_RULES}")
            return cand
    for family, rule in COST_RULE_BY_FAMILY.items():
        if family in model_key:
            return rule
    return DEFAULT_COST_RULE


def price_for(prices, model_key, price_date=None):
    """The price entry for a model, or None when the table has none (never priced at zero).

    fix: an unquoted TOML table name with a dot (`[gemini-3.8-flash]`) parses as nested tables,
    so a plain prices[model_key] silently finds nothing; walk the dotted path as well. Entries
    named "<model>@<YYYY-MM-DD>" override fields from that date on when --price-date reaches
    it (CHANGES #6, #7).
    """
    def usable(node):
        return isinstance(node, dict) and isinstance(node.get("input"), (int, float))

    base = prices.get(model_key)
    if not usable(base):
        node = prices
        for part in model_key.split("."):
            node = node.get(part) if isinstance(node, dict) else None
        base = node if usable(node) else None
    if base is None:
        return None
    price = {k: v for k, v in base.items() if not isinstance(v, dict)}
    if price_date:
        for key in sorted(k for k in prices if isinstance(k, str) and k.startswith(model_key + "@")):
            if key.split("@", 1)[1] <= price_date and isinstance(prices[key], dict):
                price.update(prices[key])
    return price


def stale_cache_read(prices, model_key, price_date=None):
    """Name of a dated entry in force that changed the input price without giving a cache-read
    price (the old cache-read price is then still used), else None."""
    base = price_for(prices, model_key)
    if not price_date or base is None or "cache_read" not in base:
        return None
    stale, pin = None, base.get("input")
    for key in sorted(k for k in prices if isinstance(k, str) and k.startswith(model_key + "@")):
        entry = prices[key]
        if key.split("@", 1)[1] <= price_date and isinstance(entry, dict):
            if "cache_read" in entry:
                stale = None
            elif "input" in entry and entry["input"] != pin:
                stale = key
            pin = entry.get("input", pin)
    return stale


def cost_caveats(tok, price, rule, stale=None):
    """fix: flags for what the cost does NOT contain, so the caveat travels with the number
    (CHANGES #34). All three make cost_usd a lower bound:
      cache_write_unpriced    the model has a cache-write price but no cache-write count reached
                              us (the kit reports input, cache reads and output only, and the
                              harness folds cache writes into input), so writes are billed at the
                              plain input price;
      tier_unmodelled         the price entry is marked `tiered = true` (a long-prompt rate exists)
                              and every token is billed at the base rate;
      cache_read_price_stale  a dated price entry changed the input price and gave no new
                              cache-read price.
    """
    flags = []
    if not tok or not price:
        return flags
    if rule == "input_includes_cache_read" and tok.get("cache_read", 0.0) > tok.get("input", 0.0):
        flags.append("cache_gt_input")   # the harness is not reporting input inclusive of cache
    if isinstance(price.get("cache_write"), (int, float)) and not tok.get("cache_write") \
            and price["cache_write"] != price.get("input"):
        flags.append("cache_write_unpriced")
    if price.get("tiered") is True:
        flags.append("tier_unmodelled")
    if stale and tok.get("cache_read"):
        flags.append("cache_read_price_stale")
    return flags


def prices_version(prices, price_date=None):
    """Date stamp of the table used; "<table version>@<price date>" when dated overrides were asked for."""
    base = (prices.get("_meta") or {}).get("version")
    return f"{base}@{price_date}" if price_date else base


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


def cost_usd(tok, price, model_key, rule=None):
    """Cost from token counts and a prices.toml entry.

    Returns (cost, rule). rule says how input was treated so the two variants
    never get silently mixed.
    """
    rule = rule or resolve_cost_rule(model_key, price)   # fix: explicit rule (CHANGES #5)
    pin = float(price.get("input", 0))
    pout = float(price.get("output", 0))
    pcr = float(price.get("cache_read", pin))
    pcw = float(price.get("cache_write", pin))
    inp = tok.get("input", 0.0)
    cr = tok.get("cache_read", 0.0)
    cw = tok.get("cache_write", 0.0)
    out = tok.get("output", 0.0)
    # fix: the rule no longer depends on the model name or on whether cache reads happen to be
    # non-zero (the spec labelled a no-cache Gemini task "excludes") (CHANGES #5)
    if rule == "input_includes_cache_read":
        uncached = max(inp - cr - cw, 0.0)
    else:
        uncached = inp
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


def find_trial(run_dir, task, rec=None, key="trial"):
    """Locate a task's trial dir from its results.json row.

    fix: never glob `{task}__*`. Harbor cuts the task name to 32 characters in the trial dir
    name (`pre-application-capacity-response` is 33), and the glob also matched
    attempt*-regrade* replays. Use the row's `trial` (or `graded_by`) path, relative to the
    run dir; fall back to what eval/run.py does itself: read each trial's config.json and
    compare the basename of config["task"]["path"] (CHANGES #8).
    """
    rel = (rec or {}).get(key)
    if isinstance(rel, str) and rel and (run_dir / rel).is_dir():
        return run_dir / rel
    if key != "trial":
        return None
    hits = []
    for cfg in sorted(run_dir.glob("*/jobs/dev/*/config.json")):
        c = read_json(cfg)
        try:
            name = Path(c["task"]["path"]).name
        except (TypeError, KeyError):
            continue
        if name == task and (cfg.parent / "result.json").exists():
            hits.append(cfg.parent)
    # the harness's own trials (attempt<N>/) before grader replays (attempt<N>-regrade<n>/, <time>-regrade<n>/)
    own = [h for h in hits if re.fullmatch(r"attempt\d+", h.parents[2].name)]
    hits = own or hits
    return hits[-1] if hits else None


def read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return None


def trajectory_usage(trial):
    """Token totals and step counts out of an ATIF trajectory.

    fix: real trajectories (ATIF-v1.7 written by the kit) carry no per-step metrics; totals
    are in `final_metrics`. The file is absent for trials with fewer than 2 steps, which is
    reported as None counts, not as 0 steps (CHANGES #9).
    """
    if trial is None:
        return {}, None, None
    traj = read_json(trial / "agent" / "trajectory.json")
    if not isinstance(traj, dict):
        return {}, None, None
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
    final = traj.get("final_metrics")
    if isinstance(final, dict) and norm_tokens(final):
        return norm_tokens(final), steps, errors
    return norm_tokens(total), steps, errors


def result_json_usage(trial):
    """fix: last fallback for tokens, Harbor's own trial record (result.json agent_result) (CHANGES #9)."""
    if trial is None:
        return {}
    res = read_json(trial / "result.json")
    agent = res.get("agent_result") if isinstance(res, dict) else None
    return norm_tokens(agent) if isinstance(agent, dict) else {}


# fix: only lines of the form `USAGE {json}` count; a bare substring test also counted any
# other log line that mentions the word (CHANGES #10)
USAGE_RE = re.compile(r"(?:^|\s)USAGE\s+(\{.*\})\s*$")


def serve_log_lines(trial):
    """Lines of agent/serve.log ([] when the file is missing: --url runs, early deaths)."""
    if trial is None:
        return []
    log = trial / "agent" / "serve.log"
    if not log.exists():
        return []
    try:
        return log.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []


def serve_log_usage(trial):
    """Count the model calls a harness logged as USAGE lines in serve.log, for a turn count.

    fix: harness/model.py also prints a USAGE line for a failed attempt whose tokens were billed
    (`_bill_failed`: the row carries "failed": <kind>). That attempt is no turn, so it is left
    out of the count; its tokens still count in serve_log_tokens (CHANGES #40)."""
    n = 0
    for line in serve_log_lines(trial):
        m = USAGE_RE.search(line)
        if not m:
            continue
        try:
            d = json.loads(m.group(1))
        except ValueError:
            d = None
        if isinstance(d, dict) and d.get("failed"):
            continue
        n += 1
    return n


def serve_log_tokens(trial):
    """Sum the per-call `USAGE {json}` lines into normalized token counts (a cross-check on
    results.json). Failed-but-billed attempts are summed too: the kit was sent their usage. A line
    with "cumulative": true replaces the running sum. serve.log is capped at 4 MiB by the
    kit, so a long task's sum can be short: compare, do not substitute (CHANGES #10)."""
    total = {}
    for line in serve_log_lines(trial):
        m = USAGE_RE.search(line)
        if not m:
            continue
        try:
            d = json.loads(m.group(1))
        except ValueError:
            continue
        tok = norm_tokens(d)
        if isinstance(d, dict) and d.get("cumulative") is True:
            total = dict(tok)
            continue
        for k, v in tok.items():
            total[k] = total.get(k, 0.0) + v
    return total


# grade.json is written by each task's own grader and never read by the kit, so its schema is
# NOT defined anywhere we could read (the graders are in the gated dataset). The reader below
# is a tolerant guess; `--discover` prints the real top-level keys per task. (CHANGES #11)
GRADE_LIST_KEYS = ("checks", "results", "items", "criteria", "rubric", "constraints", "tests", "details")
GRADE_KNOWN_KEYS = GRADE_LIST_KEYS + ("score", "reward", "total", "max", "max_score", "passed", "summary")
PASS_WORDS = ("pass", "passed", "met", "yes", "true", "ok", "satisfied")
FAIL_WORDS = ("fail", "failed", "unmet", "not met", "no", "false", "error", "violated")


def _check_passed(c):
    """True / False, or None when the check row does not say (never guessed as a failure)."""
    for k in ("passed", "pass", "ok", "met", "satisfied", "success"):
        if isinstance(c.get(k), bool):
            return c[k]
    for k in ("verdict", "status", "result", "outcome"):
        v = c.get(k)
        if isinstance(v, str):
            if v.strip().lower() in PASS_WORDS:
                return True
            if v.strip().lower() in FAIL_WORDS:
                return False
    return None


def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def grade_checks(trial):
    """Pull per-check pass/fail from a verifier grade.json, if the shape allows.

    fix: read from the trial that graded the task (`graded_by` when set); a check whose
    pass state cannot be read is null, not failed; a non-string note cannot crash the run;
    a dict of name -> check is accepted as well as a list (CHANGES #11).
    """
    if trial is None:
        return []
    g = read_json(trial / "verifier" / "grade.json")
    if not isinstance(g, dict):
        return []
    rows = []
    for key in GRADE_LIST_KEYS:
        block = g.get(key)
        if isinstance(block, dict) and block and all(isinstance(v, dict) for v in block.values()):
            block = [{"name": k, **v} for k, v in block.items()]
        if isinstance(block, list):
            for c in block:
                if isinstance(c, dict):
                    note = c.get("note") or c.get("message") or c.get("reason") or c.get("comment") or ""
                    if not isinstance(note, str):
                        note = json.dumps(note, default=str)
                    points = _num(c.get("points"))
                    if points is None:
                        points = _num(c.get("score"))
                    max_points = _num(c.get("max_points"))
                    if max_points is None:
                        max_points = _num(c.get("max_score"))
                    if max_points is None:
                        max_points = _num(c.get("weight"))
                    passed = _check_passed(c)
                    if passed is None and points is not None and max_points:
                        passed = points >= max_points
                    name = c.get("name") or c.get("id") or c.get("check") or c.get("criterion")
                    rows.append({
                        "name": name if isinstance(name, str) or name is None else str(name),
                        "passed": passed,
                        "points": points,
                        "max_points": max_points,
                        "note": note[:300],
                    })
            break
    return rows


def grade_info(trial):
    """Top-level keys of grade.json (so an unknown schema is visible in the row) and the last
    line of GRADER_FAILED.txt, the kit's own failure text."""
    info = {"grade_keys": None, "grader_failed": None}
    if trial is None:
        return info
    g = read_json(trial / "verifier" / "grade.json")
    if isinstance(g, dict):
        info["grade_keys"] = sorted(g.keys())
    elif g is not None:
        info["grade_keys"] = [f"<{type(g).__name__}>"]
    failed = trial / "verifier" / "GRADER_FAILED.txt"
    if failed.exists():
        try:
            lines = [l.strip() for l in failed.read_text(errors="replace").splitlines() if l.strip()]
            info["grader_failed"] = (lines[-1] if lines else "")[:160]
        except OSError:
            info["grader_failed"] = ""
    return info


def read_capture(trial):
    """The kit's capture record, <trial>/deliverables/capture.json, or None."""
    if trial is None:
        return None
    cap = read_json(trial / "deliverables" / "capture.json")
    return cap if isinstance(cap, dict) else None


def _zip_ok(path):
    try:
        with zipfile.ZipFile(path) as z:
            z.namelist()
        return True
    except Exception:
        return False


def deliverable_state(trial, deliverables):
    """Per declared deliverable: was it captured?

    fix: <trial>/artifacts/ is Harbor's own collection (it may hold untouched baseline
    files). The kit's capture is <trial>/deliverables/files/<path without the leading slash>
    plus capture.json["files"], which lists only files the harness created or changed. A
    deliverable ending in "/" is a directory: present = any captured file under that prefix.
    Without a deliverables/ folder (grader replays, a trial that died before capture) the
    state is unknown (None), not "absent" (CHANGES #12).
    """
    if trial is None or not deliverables:
        return None
    ddir = trial / "deliverables"
    if not ddir.is_dir():
        return None
    cap = read_capture(trial) or {}
    captured = cap.get("files") if isinstance(cap.get("files"), dict) else {}
    got = []
    for d in deliverables:
        rel = d.lstrip("/")
        cand = ddir / "files" / rel
        if d.endswith("/"):
            n = sum(1 for f in captured if f.startswith(rel))
            if not n and cand.is_dir():
                n = sum(1 for p in cand.rglob("*") if p.is_file())
            got.append({"path": d, "present": n > 0, "kind": "dir", "n_files": n})
        else:
            ok = rel in captured or cand.is_file()
            item = {"path": d, "present": bool(ok), "kind": "file"}
            if cand.is_file() and cand.suffix.lower() == ".zip":
                item["valid_zip"] = _zip_ok(cand)   # mechanical evidence for failure code F4
            got.append(item)
    return got


def deliverable_ok(states):
    """One verdict for the declared list: True, False, or None when unknown.

    File deliverables: /x/rest and /x/x/rest are alternates of one deliverable (four dev
    tasks list their zip under /filesystem/ and /filesystem/filesystem/), so any one of an
    alternate group is enough; a zip that cannot be opened does not count. Directory
    deliverables: at least one of the declared directories holds a captured file (the world
    tasks list three directories and a harness need not write to all of them).
    """
    if not states:
        return None
    groups = {}
    for s in states:
        if s.get("kind") != "file":
            continue
        parts = s["path"].lstrip("/").split("/")
        canon = "/".join(parts[1:] if len(parts) > 1 and parts[0] == parts[1] else parts)
        groups.setdefault(canon, []).append(s)
    for group in groups.values():
        if not any(s.get("present") and s.get("valid_zip") is not False for s in group):
            return False
    dirs = [s for s in states if s.get("kind") == "dir"]
    if dirs and not any(s.get("present") for s in dirs):
        return False
    return True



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
    top = {}
    for line in text.splitlines():
        m = re.match(r"^(tasks_repo|tasks_revision):\s*(\S+)", line)   # fix: top-level keys (CHANGES #13)
        if m:
            top[m.group(1)] = m.group(2)
            continue
        if re.match(r"^\s*-\s+id:\s*", line):
            if cur and cur.get("id"):
                tasks[cur["id"]] = cur
            cur = {"id": line.split("id:", 1)[1].strip()}
            in_list = True
            continue
        if not cur:
            continue
        m = re.match(r"^\s+(domain|grading|title|time_limit_min|final_message):\s*(.+)$", line)
        if m:
            val = m.group(2).strip()
            if m.group(1) == "final_message":      # fix: also read final_message / time_limit_min (CHANGES #13)
                val = val.lower() == "true"
            elif m.group(1) == "time_limit_min":
                val = int(val) if val.isdigit() else None
            cur[m.group(1)] = val
            continue
        m = re.match(r"^\s+deliverables:\s*\[(.*)\]\s*$", line)
        if m:
            cur["deliverables"] = [d.strip() for d in m.group(1).split(",") if d.strip()]
    if cur and cur.get("id"):
        tasks[cur["id"]] = cur
    return {"tasks": tasks, **top} if tasks else {}

# ---------------------------------------------------------------- main

# Cell keys that describe the run, not the harness: everything else in a cell is a knob.
CELL_BOOKKEEPING = ("cell_id", "model_api", "replicate", "stage", "task_set", "note")
# Row fields owned by label.py; collect carries them over when it replaces a run's rows.
LABEL_FIELDS = ("failure_code", "failure_note", "failure_proposed_by", "failure_evidence",
                "failure_rule_code", "failure_labelled_at", "harness_failures", "harness_last_phase")


def read_jsonl(path):
    p = Path(path)
    if not p.exists():
        return []
    return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]


def write_jsonl(path, rows):
    """Write through a temp file: attempts.jsonl holds human labels and must not be half-written."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, sort_keys=True) + "\n")
    os.replace(tmp, p)


def cell_for_run(run_dir, cli_cell):
    """(cell, cell_meta) for a run. Order: --cell, <run>/cell.json, the <run>.cell.json sidecar
    that run_cell.sh leaves next to a run dir it could not move the file into."""
    if cli_cell:
        return dict(cli_cell), {}
    for p in (run_dir / "cell.json", run_dir.parent / (run_dir.name + ".cell.json")):
        meta = read_json(p)
        if isinstance(meta, dict):
            cell = meta.get("cell")
            if not isinstance(cell, dict):
                cf = meta.get("cell_file")
                cell = load_toml(cf) if cf and Path(cf).exists() else {}
            return cell, meta
    return {}, {}


def run_summary(run_id, rows, base):
    """The runs.jsonl row for one run, from its attempt rows."""
    mine = [r for r in rows if r["run_id"] == run_id]
    scores = [r["score"] for r in mine if r["score"] is not None]
    costs = [r["cost_usd"] for r in mine if r["cost_usd"] is not None]
    return {
        **base,
        "n_tasks": len(scores),
        "n_measured": sum(1 for r in mine if r["measured"]),
        "mean_score": round(statistics.fmean(scores), 4) if scores else None,
        "sd_score": round(statistics.pstdev(scores), 4) if len(scores) > 1 else None,
        "mean_cost_usd": round(statistics.fmean(costs), 3) if costs else None,
        "total_cost_usd": round(sum(costs), 3) if costs else None,
        "n_costed": len(costs),
        "n_solved_05": sum(1 for s in scores if s >= 0.5),
        "n_solved_08": sum(1 for s in scores if s >= 0.8),
        "n_unmeasured": sum(1 for r in mine if not r["measured"]),
    }


def price_row(tok, prices, model_key, price_date, rule_override):
    """(cost, rule) for one row. No tokens or no price entry gives a null cost, never $0."""
    if not tok:
        return None, "no_tokens"
    price = price_for(prices, model_key, price_date)
    if price is None:
        return None, "no_price"       # fix: a model missing from prices.toml used to cost $0.00 (CHANGES #6)
    rule = resolve_cost_rule(model_key, price, prices.get("_meta"), rule_override)
    return cost_usd(tok, price, model_key, rule)


def discover(run_dirs):
    """Print the real shapes of the first run so key names are confirmed before any number is trusted."""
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
    # fix: the trial list comes from results.json rows, and the shapes this script depends on
    # are printed next to what it expects (CHANGES #14)
    recs = list(task_records(results)) if results is not None else []
    token_keys, kinds = set(), {}
    for rec in recs:
        if isinstance(rec.get("tokens"), dict):
            token_keys |= set(rec["tokens"])
        kinds[str(rec.get("kind"))] = kinds.get(str(rec.get("kind")), 0) + 1
    print("token keys seen:", sorted(token_keys), "(expected: input, cache, output; zero ones omitted)")
    unmapped = sorted(k for k in token_keys if not norm_tokens({k: 1}))
    if unmapped:
        print("  UNMAPPED token keys (add them to TOKEN_RULES):", unmapped)
    print("kinds seen:", kinds)
    for name in ("export.json", "artifacts/manifest.json", "cell.json"):
        j = read_json(d / name)
        print(f"{name}:", sorted(j.keys()) if isinstance(j, dict) else "absent")
    shown_usage = shown_summary = False
    for rec in recs:
        tid = task_id_of(rec)
        trial = find_trial(d, tid, rec)
        if trial is None:
            print(f"trial: {tid}: none ({rec.get('status')})")
            continue
        vtrial = find_trial(d, tid, rec, "graded_by") or trial
        print("trial:", trial.name, "files:", sorted(p.name for p in trial.iterdir())[:8])
        info = grade_info(vtrial)
        if info["grade_keys"] is not None:
            unknown = [k for k in info["grade_keys"] if k not in GRADE_KNOWN_KEYS]
            print(f"  grade.json keys: {info['grade_keys']}; checks read: {len(grade_checks(vtrial))}"
                  + (f"; UNKNOWN top-level keys: {unknown}" if unknown else ""))
        else:
            print("  grade.json: absent or unreadable")
        cap = read_capture(trial)
        if cap is not None:
            print("  capture.json keys:", sorted(cap.keys()), "files:", len(cap.get("files") or {}))
        traj = read_json(trial / "agent" / "trajectory.json")
        if isinstance(traj, dict) and isinstance(traj.get("final_metrics"), dict):
            print("  trajectory final_metrics keys:", sorted(traj["final_metrics"].keys()))
        for line in serve_log_lines(trial):
            m = USAGE_RE.search(line)
            if m and not shown_usage:
                print("  first USAGE line:", m.group(1)[:300])
                shown_usage = True
            if "FAILURE_SUMMARY" in line and not shown_summary:
                print("  FAILURE_SUMMARY line:", line.strip()[:300])
                shown_summary = True
    return 0


def recost(args, prices):
    """Re-price every stored row from its token counts (prices change; the tokens do not)."""
    out = Path(args.out)
    rows = read_jsonl(out)
    if not rows:
        print(f"no rows in {out}", file=sys.stderr)
        return 2
    for r in rows:
        date = (r.get("date") or "")[:10] if args.price_date == "run" else args.price_date
        r["cost_usd"], r["cost_rule"] = price_row(r.get("tokens"), prices, r.get("model_key") or "",
                                                  date or None, args.cost_rule)
        r["cost_flags"] = cost_caveats(r.get("tokens"), price_for(prices, r.get("model_key") or "", date or None),
                                       r["cost_rule"], stale_cache_read(prices, r.get("model_key") or "", date or None))
        if r.get("serve_usage"):
            r["cost_usd_serve"] = price_row(r["serve_usage"], prices, r.get("model_key") or "",
                                            date or None, args.cost_rule)[0]
        r["prices_version"] = prices_version(prices, date or None)
    write_jsonl(out, rows)
    runs_out = out.parent / "runs.jsonl"
    run_rows = read_jsonl(runs_out)
    keep = ("n_tasks", "n_measured", "mean_score", "sd_score", "mean_cost_usd", "total_cost_usd",
            "n_costed", "n_solved_05", "n_solved_08", "n_unmeasured")
    run_rows = [run_summary(rr["run_id"], rows, {k: v for k, v in rr.items() if k not in keep})
                for rr in run_rows]
    write_jsonl(runs_out, run_rows)
    print(f"re-priced {len(rows)} attempt rows with prices {prices_version(prices, None)}"
          f" (price date: {args.price_date or 'table as written'}) -> {out}")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", help="one runs/<name>-<time> dir")
    ap.add_argument("--all", action="store_true", help="every dir under runs/")
    ap.add_argument("--runs-dir", default="runs")
    # fix: dev_set.yaml lives in the kit repo, not next to this script (CHANGES #1)
    ap.add_argument("--dev-set", default=str(PLE_DIR / "eval" / "dev_set.yaml"))
    ap.add_argument("--prices", default="devlog/prices.toml")
    ap.add_argument("--cell", help="cell .toml with model_api + knobs (default: <run>/cell.json written by run_cell.sh)")
    ap.add_argument("--out", default="devlog/attempts.jsonl")
    ap.add_argument("--discover", action="store_true", help="print the real shapes of the first run and exit")
    ap.add_argument("--price-date", help="YYYY-MM-DD: apply prices.toml \"<model>@<date>\" entries in force on that "
                                         "date; 'run' uses each run's own date (default: the table as written)")
    ap.add_argument("--cost-rule", choices=COST_RULES, help="force one cost rule for every model")
    ap.add_argument("--recost", action="store_true", help="re-price the rows already in --out, reading no run dir")
    args = ap.parse_args(argv)

    if args.price_date and args.price_date != "run" and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", args.price_date):
        print("--price-date must be YYYY-MM-DD or 'run'", file=sys.stderr)
        return 2

    # fix: a missing price table used to price every run at $0.00 without a word (CHANGES #6)
    pp = Path(args.prices)
    if not pp.exists():
        if not args.discover:
            print(f"price table {pp} not found: run from the devkit root or pass --prices", file=sys.stderr)
            return 2
        prices = {}
    else:
        prices = load_toml(pp)

    if args.recost:
        return recost(args, prices)

    cli_cell = {}
    if args.cell:
        if args.all:   # fix: one cell file cannot describe every run (CHANGES #15)
            print("--cell goes with --run; --all reads each run's own cell.json", file=sys.stderr)
            return 2
        if not Path(args.cell).exists():
            print(f"cell file {args.cell} not found", file=sys.stderr)
            return 2
        cli_cell = load_toml(args.cell)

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
    if not meta and not args.discover:
        print(f"warning: no tasks read from {args.dev_set}: discipline, grader and deliverables will be null "
              "(set PLE_DIR or pass --dev-set)", file=sys.stderr)

    run_dirs = []
    if args.run:
        run_dirs = [Path(args.run)]
    elif args.all or args.discover:   # fix: `--discover` alone is the documented call (CHANGES #14)
        run_dirs = sorted(p for p in Path(args.runs_dir).glob("*") if p.is_dir() and not p.name.startswith("."))
    if not run_dirs:
        print("no run dirs", file=sys.stderr)
        return 2

    if args.discover:
        return discover(run_dirs)

    out = Path(args.out)
    old_rows = read_jsonl(out)
    labels = {(r.get("run_id"), r.get("task_id")): {k: r[k] for k in LABEL_FIELDS if r.get(k) is not None}
              for r in old_rows}

    rows, run_rows = [], []
    for d in run_dirs:
        results = read_json(d / "results.json")
        if results is None:
            print(f"skip {d}: no readable results.json", file=sys.stderr)
            continue
        recs = list(task_records(results))
        # fix: manifest.json exists only after a run finished; export.json["harness"] is the same
        # dict from the first checkpoint on (CHANGES #16)
        manifest = read_json(d / "artifacts" / "manifest.json") or {}
        mharness = manifest.get("harness") or {}
        if not mharness:
            export = read_json(d / "export.json")
            mharness = (export.get("harness") if isinstance(export, dict) else None) or {}
        cell, cell_meta = cell_for_run(d, cli_cell)
        cell_id = cell.get("cell_id") or d.name
        warnings = []
        # fix: results.json `model` is what actually ran (it used to rank below the cell file);
        # a cell that says otherwise is reported, not trusted (CHANGES #17)
        model_api = (first(results, "model") or mharness.get("model_api")
                     or cell.get("model_api") or "unknown")
        if cell.get("model_api") and cell["model_api"] != model_api:
            warnings.append(f"cell says {cell['model_api']} but the run used {model_api}")
        model_key = str(model_api).split("/")[-1]
        knobs = {k: v for k, v in cell.items() if k not in CELL_BOOKKEEPING}
        harness = first(results, "submission") or mharness.get("name") or ""
        harness_tree = mharness.get("tree")
        harness_commit = mharness.get("commit") or cell_meta.get("entry_commit")
        replicate = cell.get("replicate")
        # fix: results.json has `date` (when it was last written), `judge_model`, `tasks_revision`,
        # and no start time; the start comes from run_cell.sh's cell.json (CHANGES #18)
        date = first(results, "date")
        started = cell_meta.get("started")
        judge_model = first(results, "judge_model")
        tasks_revision = first(results, "tasks_revision") or first(results, "tasks_dir")
        if tasks_revision and dev.get("tasks_revision") and first(results, "tasks_revision") \
                and tasks_revision != dev["tasks_revision"]:
            warnings.append(f"run used dataset {tasks_revision[:12]}, dev_set.yaml names {dev['tasks_revision'][:12]}")
        run_kind = ("artifacts" if results.get("artifacts") else "harness") if isinstance(results, dict) else None
        price_date = (str(date or "")[:10] or None) if args.price_date == "run" else args.price_date
        pversion = prices_version(prices, price_date)
        if price_for(prices, model_key, price_date) is None and run_kind == "harness":
            warnings.append(f"no price entry for {model_key}: cost_usd is null")
        n_not_run = 0
        for rec in recs:
            tid = task_id_of(rec)
            if not tid:
                continue
            kind = first(rec, "kind")
            if kind == "not run":     # fix: a checkpoint placeholder is not an attempt (CHANGES #19)
                n_not_run += 1
                continue
            trial = find_trial(d, tid, rec)
            # fix: the verifier output that produced the score is in the replay trial when one graded it
            vtrial = find_trial(d, tid, rec, "graded_by") or trial
            raw = first(rec, "tokens", "usage", "token_usage")
            # fix: `tokens` is null when the harness reported nothing, and a zero counter is left out
            # of the dict: null stays "no tokens" (cost null, never $0), an absent counter is 0 (CHANGES #2)
            tok = norm_tokens(raw or {})
            tokens_source = "results.json" if tok else None
            # fix: step counts are read for every trial, not only when tokens are missing (CHANGES #9)
            traj_tok, steps, errs = trajectory_usage(trial)
            if not tok and traj_tok:
                tok, tokens_source = traj_tok, "trajectory.json"
            if not tok:
                tok = result_json_usage(trial)
                tokens_source = "result.json" if tok else None
            c, rule = price_row(tok, prices, model_key, price_date, args.cost_rule)
            cost_flags = cost_caveats(tok, price_for(prices, model_key, price_date), rule,
                                      stale_cache_read(prices, model_key, price_date))
            serve_tok = serve_log_tokens(trial)
            c_serve = price_row(serve_tok, prices, model_key, price_date, args.cost_rule)[0] if serve_tok else None
            m = meta.get(tid, {})
            score = first(rec, "score", "normalized_score")
            status = first(rec, "status")
            # fix: a harness exception is read from the status text; a replay-graded task has
            # kind "ok" even when the harness ended on a timeout (CHANGES #19)
            hexc = re.match(r"harness:\s*([A-Za-z_]\w*)", status or "")
            att = re.match(r"attempt(\d+)", str(rec.get("trial") or ""))
            states = deliverable_state(trial, m.get("deliverables"))
            cap = read_capture(trial)
            ginfo = grade_info(vtrial)
            row = {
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
                "status": status,
                "kind": kind,
                "score": float(score) if isinstance(score, (int, float)) else None,
                "reward": first(rec, "reward"),
                "seconds": first(rec, "seconds", "runtime_s"),
                "tokens": tok,
                "tokens_raw": raw,
                "cost_usd": c,
                "cost_rule": rule,
                "prices_version": pversion,
                "n_steps": steps,
                "n_step_errors": errs,
                "n_usage_lines": serve_log_usage(trial),
                "deliverables": states,
                "checks": grade_checks(vtrial),
                "trial_dir": str(trial) if trial else None,
                "failure_code": None,
                "failure_note": None,
                # ---- added fields (not in the spec's schema; CHANGES #20) ----
                "stage": cell.get("stage"),
                "task_set": cell.get("task_set"),
                # set by run_cell.sh CELL_SUFFIX (smoke runs, runs on other tasks): report.py and
                # figures.py keep such runs out of the per-model rows (CHANGES #35)
                "cell_suffix": cell_meta.get("cell_suffix"),
                "run_kind": run_kind,
                "attempt": int(att.group(1)) if att else None,
                "graded_by": first(rec, "graded_by") or None,
                "verifier_dir": str(vtrial) if vtrial else None,
                "harness_error": bool(hexc),
                "harness_exception": hexc.group(1) if hexc else None,
                "tokens_source": tokens_source,
                "cost_flags": cost_flags,
                "serve_usage": serve_tok or None,
                "cost_usd_serve": c_serve,
                "deliverable_ok": deliverable_ok(states),
                "capture_error": cap.get("error") if cap else None,
                "grade_keys": ginfo["grade_keys"],
                "grader_failed": ginfo["grader_failed"],
                "final_message": m.get("final_message"),
                "time_limit_min": m.get("time_limit_min"),
                "tasks_revision": tasks_revision,
                "judge_model": judge_model,
                "date": date,
                "claimed": first(rec, "claimed"),
            }
            row.update(labels.get((d.name, tid), {}))   # fix: re-collecting keeps the failure labels (CHANGES #21)
            rows.append(row)
        for w in warnings:
            print(f"warning: {d.name}: {w}", file=sys.stderr)
        run_rows.append(run_summary(d.name, rows, {
            "schema_version": 1,
            "run_id": d.name,
            "cell_id": cell_id,
            "model_api": model_api,
            "harness": harness,
            "harness_tree": harness_tree,
            "knobs": knobs,
            "started": started,
            # ---- added fields (CHANGES #20) ----
            "harness_commit": harness_commit,
            "replicate": replicate,
            "stage": cell.get("stage"),
            "task_set": cell.get("task_set"),
            "cell_suffix": cell_meta.get("cell_suffix"),
            "run_kind": run_kind,
            "date": date,
            "judge_model": judge_model,
            "tasks_revision": tasks_revision,
            "complete": first(results, "complete"),
            "run_score": first(results, "score"),
            "no_export": first(results, "no_export"),
            "n_not_run": n_not_run,
            "prices_version": pversion,
            "cell_file": cell_meta.get("cell_file") or (args.cell if cli_cell else None),
            "entry_dirty": cell_meta.get("entry_dirty"),
            "warnings": warnings,
        }))

    done = {r["run_id"] for r in run_rows}
    keep = [r for r in old_rows if r["run_id"] not in done]
    write_jsonl(out, keep + rows)

    runs_out = out.parent / "runs.jsonl"
    runs_keep = [r for r in read_jsonl(runs_out) if r["run_id"] not in done]
    write_jsonl(runs_out, runs_keep + run_rows)

    print(f"wrote {len(rows)} attempt rows, {len(run_rows)} run rows -> {out}")
    for r in run_rows:
        print(f"  {r['cell_id']:28s} score={r['mean_score']} cost/task=${r['mean_cost_usd']} total=${r['total_cost_usd']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
