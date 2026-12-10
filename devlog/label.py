#!/usr/bin/env python3
"""Failure-code labelling for the fixed F1-F10 taxonomy (build spec, section 7).

    python devlog/label.py propose            # rule proposals for attempts scoring < 0.5
    python devlog/label.py sample --n 30      # CSV of N failed attempts for the human re-read
    python devlog/label.py import devlog/label_sample.csv     # take the human's codes back
    python devlog/label.py set --run RUN --task TASK --code F3 --note "kN read as kip"
    python devlog/label.py summary            # counts per model and per discipline

Rules use mechanical evidence only (status text, captured deliverables, runtime against the
limit, failed-check text, the harness's own FAILURE_SUMMARY line, the final message). They
never propose F1, F2 or F9: those need someone to read the work. A row a human labelled
(`failure_proposed_by` other than "rule") is never changed by `propose`.

Writes `failure_code`, `failure_note`, `failure_proposed_by`, `failure_evidence` and, when the
harness logged it, `harness_failures` / `harness_last_phase` back into attempts.jsonl.
Stdlib only.
"""
from __future__ import annotations

import argparse
import csv
import json
import random
import re
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from devlib import FAILURE_CODES, disc_key, load_jsonl, write_jsonl  # noqa: E402

THRESHOLD = 0.5        # an attempt below this is a failed attempt (the spec's "solved" line)
NEAR_LIMIT = 0.98      # ran for at least this share of the task's time limit
TOOL_ERRORS_MIN = 5    # "repeated failure" for F7, from the harness's own count

# Failed-check text -> code. Applied to the name and note of checks whose `passed` is false.
CHECK_PATTERNS = [
    ("F4", re.compile(
        r"(could not|cannot|can't|unable to|failed to) (be )?(open|read|pars|load|decod|extract)"
        r"|not a valid|invalid (file|format|zip|json|xml|ifc|dxf|docx|xlsx|pdf)|corrupt|bad ?zip"
        r"|wrong (path|format|file ?type|extension)|file not found|no such file"
        r"|missing (file|deliverable|output|submission)|deliverable (is |was )?(missing|not found)"
        r"|unparse?able|schema (error|violation|invalid)", re.I)),
    ("F8", re.compile(
        r"clash|collision|intersect|clearance|overlap|penetrat|geometr"
        r"|out of bounds|outside the (envelope|boundary|site)", re.I)),
    ("F3", re.compile(
        r"\bunits?\b|unit conversion|arithmetic|order of magnitude|rounding|decimal (place|point)"
        r"|\b(kN|kip|kips|psf|psi|kPa|MPa|lbf|lb|kg|mm|cm|inch|inches|ft|feet|kVA|kW|MW|amps?|volts?)\b"
        r"\s*(vs\.?|versus|instead of)\s", re.I)),
    ("F5", re.compile(
        r"incomplete|omitted|omits|not (included|provided|addressed|covered|present)"
        r"|missing (section|item|row|sheet|table|field|column|requirement|calculation|drawing|page)"
        r"|\babsent\b", re.I)),
]
PRIORITY = ("F4", "F8", "F3", "F5")
# The harness's own failure categories (harness/state.py FAILURE_CATEGORIES) that are
# mechanical enough to support a code.
HARNESS_F6 = ("time_exhausted", "context_overflow")
HARNESS_F7 = ("tool_call_error", "missing_tool", "mcp_schema_misread")
STOP_WORDS = re.compile(
    r"\b(unable to (complete|proceed|finish)|cannot (complete|proceed|be completed)|not possible to"
    r"|impossible to|could you (please )?(provide|clarify|confirm)|please (provide|clarify|confirm))\b", re.I)


# ---------------------------------------------------------------- harness log evidence

def category_counts(obj):
    """Category -> count out of a FAILURE_SUMMARY payload, whatever its exact shape."""
    if isinstance(obj, dict):
        # "counts_by_category" is what the harness prints (harness/phases/failure_log.py summarise());
        # the other names are kept as fallbacks in case the payload is renamed
        for key in ("counts_by_category", "categories", "by_category", "counts", "category_counts"):
            sub = obj.get(key)
            if isinstance(sub, dict) and all(isinstance(v, int) and not isinstance(v, bool) for v in sub.values()):
                return dict(sub)
        for key in ("failures", "rows", "items"):
            if isinstance(obj.get(key), list):
                return category_counts(obj[key])
        if obj and all(isinstance(v, int) and not isinstance(v, bool) for v in obj.values()):
            return dict(obj)
    if isinstance(obj, list):
        c = Counter(r.get("category") for r in obj if isinstance(r, dict) and isinstance(r.get("category"), str))
        return dict(c)
    return {}


def harness_log(trial_dir):
    """(category counts or None, last phase or None) from <trial>/agent/serve.log.

    The harness prints one `FAILURE_SUMMARY {json}` line per task (keys include
    `counts_by_category`, `counts_by_stage`, `stopped_by`, `counters`) and one `PHASE {json}` line
    per phase transition (`{"phase": <name>, "t": .., "min_left": .., "until": .., "prev": {..}}`).
    A run that finished prints "failure_log" then "done" last; a run the watchdog stopped ends on
    the phase it was in; "abort" means the harness could not start. Missing file or lines ->
    (None, None).
    """
    if not trial_dir:
        return None, None
    log = Path(trial_dir) / "agent" / "serve.log"
    try:
        lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None, None
    counts, phase = None, None
    for line in lines:
        m = re.search(r"(?:^|\s)(FAILURE_SUMMARY|PHASE)\s+(\{.*\}|\[.*\])\s*$", line)
        if not m:
            continue
        try:
            obj = json.loads(m.group(2))
        except ValueError:
            continue
        if m.group(1) == "FAILURE_SUMMARY":
            # fix: when summarise() itself failed, failure_log.emit() prints only
            # {"summary": true, "failures": <n>, "error": <type>}: the counts are unknown, not
            # zero, so nothing is attached (CHANGES #40)
            if isinstance(obj, dict) and "error" in obj and "counts_by_category" not in obj:
                continue
            counts = category_counts(obj)
        elif isinstance(obj, dict):
            p = obj.get("phase") or obj.get("name") or obj.get("to")
            phase = p if isinstance(p, str) else phase
    return counts, phase


def final_message(trial_dir):
    if not trial_dir:
        return None
    try:
        return (Path(trial_dir) / "deliverables" / "final_message.md").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


# ---------------------------------------------------------------- the rules

def propose(row):
    """(code or None, note, evidence list) for one attempt row. Conservative by design."""
    if not row.get("measured"):
        return None, "unmeasured (evaluator fault or never started): outside the F1-F10 codes", []
    status = row.get("status") or ""
    m = re.match(r"harness:\s*([A-Za-z_]\w*)", status)
    exc = row.get("harness_exception") or (m.group(1) if m else None)
    states = row.get("deliverables") or []
    missing = [s["path"] for s in states if not s.get("present")]
    bad_zip = [s["path"] for s in states if s.get("valid_zip") is False]

    # R1: the kit says how the harness ended
    if exc:
        tail = f"; deliverable check: {'ok' if row.get('deliverable_ok') else 'missing or unknown'}"
        if "Refusal" in exc:
            return "F10", f"harness ended on {exc}", [f"status: {status}"]
        return "F6", f"harness ended on {exc}{tail}", [f"status: {status}"]

    # R2: nothing gradable was captured
    if row.get("deliverable_ok") is False:
        ev = [f"not captured: {p}" for p in missing[:3]] + [f"zip cannot be opened: {p}" for p in bad_zip[:3]]
        if row.get("capture_error"):
            ev.append(f"capture error: {str(row['capture_error'])[:120]}")
        return "F4", "declared deliverable missing or unreadable in the kit's capture", ev

    # R3: ran into the task's time limit without the kit reporting a timeout
    secs, limit = row.get("seconds"), row.get("time_limit_min")
    if isinstance(secs, (int, float)) and isinstance(limit, (int, float)) and limit > 0 \
            and secs >= NEAR_LIMIT * limit * 60:
        return "F6", f"ran {secs / 60:.0f} of {limit:.0f} min", [f"seconds={secs}"]

    # R4: what the grader's failed checks say
    hits = defaultdict(list)
    for c in row.get("checks") or []:
        if c.get("passed") is not False:
            continue
        text = f"{c.get('name') or ''} {c.get('note') or ''}"
        for code, pat in CHECK_PATTERNS:
            if pat.search(text):
                hits[code].append(str(c.get("name") or "")[:60] or text[:60])
                break
    if hits:
        code = max(PRIORITY, key=lambda k: (len(hits.get(k, [])), -PRIORITY.index(k)))
        n_failed = sum(1 for c in row.get("checks") or [] if c.get("passed") is False)
        return code, f"{len(hits[code])} of {n_failed} failed checks match the {code} patterns", \
            [f"check: {n}" for n in hits[code][:3]]

    # R5: the harness's own failure log
    hf = row.get("harness_failures") or {}
    if any(hf.get(k) for k in HARNESS_F6):
        return "F6", "harness logged " + ", ".join(f"{k}={hf[k]}" for k in HARNESS_F6 if hf.get(k)), ["FAILURE_SUMMARY"]
    if hf.get("model_refusal"):
        return "F10", f"harness logged model_refusal={hf['model_refusal']}", ["FAILURE_SUMMARY"]
    n_tool = sum(hf.get(k) or 0 for k in HARNESS_F7)
    if n_tool >= TOOL_ERRORS_MIN:
        return "F7", f"harness logged {n_tool} tool failures", ["FAILURE_SUMMARY"]

    # R6: the closing message asks a question or declares the task impossible
    msg = final_message(row.get("trial_dir"))
    if msg is not None:
        text = msg.strip()
        if text.endswith("?") or STOP_WORDS.search(text):
            return "F10", "final message ends on a question or says it could not finish", ["final_message.md"]

    return None, "no mechanical evidence: needs a human read", []


def is_failed(row, threshold=THRESHOLD):
    return isinstance(row.get("score"), (int, float)) and row["score"] < threshold and row.get("run_kind") != "artifacts"


def human_labelled(row):
    """A code that the rules did not write is a human's and is never overwritten."""
    return bool(row.get("failure_code")) and row.get("failure_proposed_by") != "rule"


def apply_rules(rows, threshold=THRESHOLD):
    """Label rows in place. Returns counters."""
    stats = Counter()
    for row in rows:
        counts, phase = harness_log(row.get("trial_dir"))
        if counts is not None:
            row["harness_failures"] = counts
        if phase is not None:
            row["harness_last_phase"] = phase
        if human_labelled(row):
            stats["kept_human"] += 1
            continue
        if not is_failed(row, threshold):
            if row.get("failure_proposed_by") == "rule":      # the score moved (regrade): drop the stale proposal
                for k in ("failure_code", "failure_note", "failure_proposed_by", "failure_evidence"):
                    row[k] = None
            continue
        code, note, evidence = propose(row)
        row["failure_code"] = code
        row["failure_note"] = note
        row["failure_proposed_by"] = "rule" if code else None
        row["failure_evidence"] = evidence
        stats["proposed" if code else "unlabelled"] += 1
        if code:
            stats[code] += 1
    return stats


# ---------------------------------------------------------------- commands

SAMPLE_COLUMNS = ["run_id", "task_id", "cell_id", "model_key", "discipline", "grader", "score", "status",
                  "rule_code", "rule_note", "rule_evidence", "trial_dir", "verifier_dir",
                  "human_code", "human_note"]


def cmd_propose(args):
    rows = load_jsonl(args.attempts)
    if not rows:
        print(f"no rows in {args.attempts}", file=sys.stderr)
        return 2
    stats = apply_rules(rows, args.threshold)
    if not args.dry_run:
        write_jsonl(args.attempts, rows)
    failed = sum(1 for r in rows if is_failed(r, args.threshold))
    print(f"{failed} attempts below {args.threshold}: {stats['proposed']} rule proposals, "
          f"{stats['unlabelled']} need a human read, {stats['kept_human']} human labels kept"
          + (" (dry run, nothing written)" if args.dry_run else ""))
    for code in FAILURE_CODES:
        if stats[code]:
            print(f"  {code}: {stats[code]}  {FAILURE_CODES[code]}")
    return 0


def cmd_sample(args):
    rows = [r for r in load_jsonl(args.attempts) if is_failed(r, args.threshold) and r.get("measured")]
    if not rows:
        print("no failed, measured attempts to sample", file=sys.stderr)
        return 2
    rng = random.Random(args.seed)
    picked = rows if len(rows) <= args.n else rng.sample(rows, args.n)
    picked.sort(key=lambda r: (r["run_id"], r["task_id"]))
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=SAMPLE_COLUMNS)
        w.writeheader()
        for r in picked:
            by_rule = r.get("failure_proposed_by") == "rule"
            w.writerow({
                "run_id": r["run_id"], "task_id": r["task_id"], "cell_id": r.get("cell_id"),
                "model_key": r.get("model_key"), "discipline": r.get("discipline"), "grader": r.get("grader"),
                "score": r.get("score"), "status": r.get("status"),
                "rule_code": (r.get("failure_code") if by_rule else r.get("failure_rule_code")) or "",
                "rule_note": r.get("failure_note") if by_rule else "",
                "rule_evidence": "; ".join(r.get("failure_evidence") or []) if by_rule else "",
                "trial_dir": r.get("trial_dir"), "verifier_dir": r.get("verifier_dir"),
                "human_code": r.get("failure_code") if human_labelled(r) else "",
                "human_note": r.get("failure_note") if human_labelled(r) else "",
            })
    print(f"wrote {len(picked)} of {len(rows)} failed attempts -> {out} (seed {args.seed}). "
          "Fill human_code (F1..F10) and human_note, then: python devlog/label.py import " + str(out))
    return 0


def set_human(row, code, note):
    if row.get("failure_proposed_by") == "rule" and row.get("failure_code"):
        row["failure_rule_code"] = row["failure_code"]      # kept, to measure rule/human agreement
    row["failure_code"] = code
    row["failure_note"] = note or row.get("failure_note")
    row["failure_proposed_by"] = "human"
    row["failure_labelled_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def cmd_import(args):
    rows = load_jsonl(args.attempts)
    index = {(r["run_id"], r["task_id"]): r for r in rows}
    n = bad = 0
    with open(args.csv, encoding="utf-8", newline="") as f:
        for line in csv.DictReader(f):
            code = (line.get("human_code") or "").strip().upper()
            if not code:
                continue
            row = index.get((line.get("run_id"), line.get("task_id")))
            if code not in FAILURE_CODES or row is None:
                print(f"skipped {line.get('run_id')} {line.get('task_id')}: "
                      + ("no such attempt" if row is None else f"{code!r} is not F1..F10"), file=sys.stderr)
                bad += 1
                continue
            set_human(row, code, (line.get("human_note") or "").strip())
            n += 1
    write_jsonl(args.attempts, rows)
    print(f"imported {n} human labels ({bad} skipped) -> {args.attempts}")
    return 1 if bad else 0


def cmd_set(args):
    rows = load_jsonl(args.attempts)
    hit = [r for r in rows if r["run_id"] == args.run and r["task_id"] == args.task]
    if not hit:
        print(f"no attempt {args.run} / {args.task}", file=sys.stderr)
        return 2
    code = args.code.upper()
    if code not in FAILURE_CODES:
        print(f"{args.code!r} is not one of F1..F10", file=sys.stderr)
        return 2
    for r in hit:
        set_human(r, code, args.note)
    write_jsonl(args.attempts, rows)
    print(f"labelled {args.run} / {args.task} as {code} (human)")
    return 0


def count_table(rows, key, title):
    groups = defaultdict(Counter)
    for r in rows:
        groups[key(r) or "unknown"][r.get("failure_code") or "unlabelled"] += 1
    cols = [c for c in list(FAILURE_CODES) + ["unlabelled"] if any(g[c] for g in groups.values())]
    lines = [f"### Failure codes by {title}", "", "| " + " | ".join([title, "failed"] + cols) + " |",
             "|" + "---|" * (len(cols) + 2)]
    for name in sorted(groups):
        g = groups[name]
        lines.append("| " + " | ".join([str(name), str(sum(g.values()))] + [str(g[c]) for c in cols]) + " |")
    return "\n".join(lines)


def cmd_summary(args):
    rows = load_jsonl(args.attempts)
    failed = [r for r in rows if is_failed(r, args.threshold) and r.get("measured")]
    if not failed:
        print("no failed, measured attempts", file=sys.stderr)
        return 2
    print(count_table(failed, lambda r: r.get("model_key"), "model"))
    print()
    print(count_table(failed, lambda r: disc_key(r.get("discipline")), "discipline"))
    human = [r for r in failed if human_labelled(r)]
    both = [r for r in human if r.get("failure_rule_code")]
    agree = sum(1 for r in both if r["failure_rule_code"] == r["failure_code"])
    unmeasured = sum(1 for r in rows if not r.get("measured") and r.get("run_kind") != "artifacts")
    print(f"\n{len(failed)} failed attempts (score < {args.threshold}, measured); "
          f"{sum(1 for r in failed if r.get('failure_proposed_by') == 'rule')} labelled by rule, "
          f"{len(human)} by a human, {sum(1 for r in failed if not r.get('failure_code'))} unlabelled. "
          f"{unmeasured} unmeasured attempts are not in these tables.")
    if both:
        print(f"Rule vs human on the re-read sample: {agree}/{len(both)} agree.")
    else:
        print("No human re-read yet: the counts above are rule proposals, not findings.")
    print("Codes: " + "; ".join(f"{k} {v}" for k, v in FAILURE_CODES.items()))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--attempts", default="devlog/attempts.jsonl")
    ap.add_argument("--threshold", type=float, default=THRESHOLD)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("propose", help="apply the rules to failed attempts")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(fn=cmd_propose)
    p = sub.add_parser("sample", help="export a CSV sample for the human re-read")
    p.add_argument("--n", type=int, default=30)
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--out", default="devlog/label_sample.csv")
    p.set_defaults(fn=cmd_sample)
    p = sub.add_parser("import", help="read human_code / human_note back from the sample CSV")
    p.add_argument("csv")
    p.set_defaults(fn=cmd_import)
    p = sub.add_parser("set", help="label one attempt by hand")
    p.add_argument("--run", required=True)
    p.add_argument("--task", required=True)
    p.add_argument("--code", required=True)
    p.add_argument("--note", default="")
    p.set_defaults(fn=cmd_set)
    p = sub.add_parser("summary", help="counts per model and per discipline")
    p.set_defaults(fn=cmd_summary)
    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
