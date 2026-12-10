"""Synthetic eval/run.py run directories for the tests. NOT measurements.

Everything here is invented at test time and written into a pytest temp dir. The shapes
follow notes/eval_output_shapes.md key for key (results.json, export.json,
artifacts/manifest.json, the trial dir layout, capture.json, result.json, the ATIF trajectory,
serve.log). The harness's stdout lines follow its code key for key: `USAGE {json}`
(harness/model.py _finish / _bill_failed rows; see `usage_lines()`), `PHASE {json}`
(harness/orchestrator.py run_phase / drive; see `phase_lines()`) and `FAILURE_SUMMARY {json}`
(harness/phases/failure_log.py summarise; see `failure_summary()`). tests/test_harness_shapes.py
builds the same lines with the harness's own code and checks the parsers against them. One thing has no
verified real shape and is a plausible stand-in only: verifier/grade.json (each task's own grader
writes it; the graders are gated).
The scores, token counts and timings are arbitrary numbers chosen so the tests can check
arithmetic by hand. They must never be copied anywhere as results.
"""
from __future__ import annotations

import json
import zipfile
from pathlib import Path

TASKS_REVISION = "b3857a3fea39a695e18f845d4a88f29442e96e75"
DEV_SET_SHA = "0" * 64
HARNESS_TREE = "ab" * 32
HARNESS_COMMIT = "cd" * 20


def _z(name):
    return [f"/filesystem/{name}/output/submission.zip"]


def _z2(name):
    return _z(name) + [f"/filesystem/filesystem/{name}/output/submission.zip"]


# a run that finished normally: every phase, then the failure log, then "done"
COMPLETED = ("probe", "contract", "plan", "build", "verify", "close", "failure_log", "done")

W3 = ["/filesystem/", "/app/output/", "/app/tools/.apps_data/"]

# id -> (domain, grading, deliverables, final_message). Same facts as the kit's eval/dev_set.yaml
# for these ten tasks (core-8 plus two more).
DEV_TASKS = {
    "data-hall-mep-routing": ("Mechanical engineering", "checks",
                              ["/app/files/dc_model__hall_seed000_d000__mep_routing/output/solution.py"], False),
    "fire-test-validation-memo": ("Mechanical engineering", "rubric", ["/app/files/"], True),
    "foundation-strategy": ("Civil engineering", "checks-judge", _z2("dc_structural__foundation_strategy__blind"), False),
    "data-center-site-model": ("Civil engineering", "checks",
                               ["/app/files/frontier__DCBim__p6_002/submission/model.ifc"], False),
    "mv-conveyance-study": ("Electrical engineering", "checks",
                            _z("final_batch4__electrical_task12_conveyance_study__blind"), False),
    "heat-rejection-life-cycle-cost": ("Mechanical engineering", "checks",
                                       _z("final_batch4__mechanical_task3_ct_heat_lcc__blind"), False),
    "wind-diaphragm-shear": ("Structural engineering", "checks",
                             _z("final_batch4__structural_task5_wind_diaphragm_shear__blind"), False),
    "seismic-diaphragm-shear": ("Structural engineering", "checks",
                                _z("final_batch4__structural_task6_seismic_diaphragm_shear__blind"), False),
    "pre-application-capacity-response": ("Electrical engineering", "rubric", W3, True),
    "lv-cable-sizing": ("Electrical engineering", "checks-judge", _z2("electrical__lv_cable_sizing__blind"), False),
}
CORE8 = ["seismic-diaphragm-shear", "foundation-strategy", "lv-cable-sizing", "mv-conveyance-study",
         "pre-application-capacity-response", "data-hall-mep-routing", "heat-rejection-life-cycle-cost",
         "fire-test-validation-memo"]


def write_dev_set(path, tasks=None):
    """dev_set.yaml in the kit's exact layout (`- id:` at column 0, other keys indented two)."""
    lines = ["# synthetic copy for tests", "tasks_repo: google/physical-engineerings-last-exam",
             f"tasks_revision: {TASKS_REVISION}", "tasks:"]
    for tid in tasks or DEV_TASKS:
        domain, grading, deliverables, fm = DEV_TASKS[tid]
        lines += [f"- id: {tid}", f"  title: Synthetic title for {tid}", f"  domain: {domain}",
                  f"  grading: {grading}", "  time_limit_min: 360",
                  f"  deliverables: [{', '.join(deliverables)}]", f"  final_message: {'true' if fm else 'false'}",
                  f"  sha256: {'1' * 64}"]
    Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")
    return Path(path)


def failure_summary(categories, stages=None, stopped_by="done", recovered=0, knobs=None):
    """A FAILURE_SUMMARY payload with exactly the keys harness/phases/failure_log.py summarise() returns."""
    n = sum(categories.values())
    return {
        "summary": True, "failures": n, "counts_by_category": dict(categories),
        "counts_by_stage": dict(stages or {"protocol": n}), "recovered": recovered,
        "recovered_rate": round(recovered / n, 3) if n else None, "total_minutes": 24.0,
        "costliest_category": max(categories, key=categories.get) if categories else None,
        "cost_minutes_by_category": {k: 1.0 for k in categories}, "minutes_by_phase": {"build": 10.0},
        "counters": {"model_calls": 4, "tool_calls": 12, "tool_errors": categories.get("tool_call_error", 0),
                     "input_tokens": 1, "output_tokens": 1, "cache_read_tokens": 0, "compactions": 0,
                     "repair_rounds": 0},
        "deliverables": {"contracted": 1, "present": 1}, "red_rows": 0, "open_issues": 0,
        "stopped_by": stopped_by, "knobs": dict(knobs or {}),
    }


def trial_name(task_id, suffix):
    """Harbor's trial dir name: the task id cut to 32 characters, then two underscores and 7 characters."""
    return f"{task_id[:32].rstrip('_-')}__{suffix}"


def spec(task, score, *, reward=None, measured=True, status="ok", kind="ok", seconds=1432,
         tokens=(1_000_000, 700_000, 40_000), attempt=1, suffix=None, graded_by_suffix=None,
         files=None, checks=None, grade=None, usage_calls=4, failure_summary=None, phases=COMPLETED,
         final_message="Wrote the deliverables listed in the task.", trajectory=True, capture=True,
         capture_error=None):
    """One task of a synthetic run.

    tokens: (input, cache, output) as results.json reports them (input INCLUDES cache reads),
    or None for a task with no token record. files: {container path: bytes or "zip" or "badzip"}
    captured as deliverables. checks: list of grade.json check dicts. grade: a whole grade.json
    (overrides checks). graded_by_suffix: the task was graded again in attempt<N>-regrade1.
    """
    return dict(task=task, score=score, reward=score if reward is None and measured else reward,
                measured=measured, status=status, kind=kind, seconds=seconds, tokens=tokens, attempt=attempt,
                suffix=suffix or "".join(c for c in (task.title().replace("-", "") + "Xx0Yy1Z")[:7]),
                graded_by_suffix=graded_by_suffix, files=files or {}, checks=checks, grade=grade,
                usage_calls=usage_calls, failure_summary=failure_summary, phases=phases,
                final_message=final_message, trajectory=trajectory, capture=capture, capture_error=capture_error)


def _tokens_dict(tokens):
    """results.json `tokens`: only the truthy ones of input, cache, output; null when none."""
    if tokens is None:
        return None
    d = {k: v for k, v in zip(("input", "cache", "output"), tokens) if v}
    return d or None


def _split(total, n):
    base = total // n
    return [base + (total - base * n if i == n - 1 else 0) for i in range(n)]


def _write_zip(path, ok=True):
    path.parent.mkdir(parents=True, exist_ok=True)
    if ok:
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("calc.json", json.dumps({"synthetic": True}))
    else:
        path.write_bytes(b"this is not a zip archive")


def phase_lines(phases, summary=None):
    """`PHASE {json}` lines as harness/orchestrator.py prints them (sort_keys, one per transition).

    run_phase: {"phase", "t", "min_left", "until", "prev": {"phase", "ok", "stop", "note", "sec"}}
    (prev is {"phase", "skipped": why} after a skip_phase, and the transition also carries
    "skipped": {name: why}); drive() ends a completed run with {"phase": "done", "t", "min_left",
    "prev": {...close...}} after the failure_log phase, and the FAILURE_SUMMARY line comes out of
    that failure_log phase. A run stopped by the watchdog (hard stop, cancel) has no "done" line:
    its FAILURE_SUMMARY is printed by the wind-down after the last PHASE line.
    """
    out, prev = [], None
    for i, p in enumerate(phases):
        if p == "done":
            line = {"phase": "done", "t": 60.0 * i, "min_left": round(360.0 - i, 1)}
        else:
            line = {"phase": p, "t": 60.0 * i, "min_left": round(360.0 - i, 1), "until": 600 * (i + 1)}
        if prev:
            line["prev"] = {"phase": prev, "ok": True, "stop": "done", "note": "", "sec": 60.0}
        out.append("PHASE " + json.dumps(line, sort_keys=True))
        if p == "failure_log" and summary is not None:
            out.append("FAILURE_SUMMARY " + json.dumps(summary, sort_keys=True))
            summary = None
        prev = p
    if summary is not None:
        out.append("FAILURE_SUMMARY " + json.dumps(summary, sort_keys=True))
    return out


def usage_lines(tokens, n, model_key):
    """`USAGE {json}` lines as harness/model.py prints them (json.dumps(row), keys unsorted).

    n successful calls (_finish rows) plus one billed failed attempt (_bill_failed row: no
    wall_s / effort / finish_reason / tool_calls, and "failed": <kind>). input_tokens INCLUDES
    cache reads (read_usage). The token totals of all n + 1 lines add up to `tokens`, because the
    failed attempt's usage frame was billed by the kit too.
    """
    inp, cache, out = tokens
    lines = []
    for i, (a, b, c) in enumerate(zip(_split(inp, n + 1), _split(cache, n + 1), _split(out, n + 1))):
        if i < n:
            row = {"role": "worker", "model": model_key, "input_tokens": a, "output_tokens": c,
                   "cache_read_tokens": b, "latency_s": 3.2, "wall_s": 3.4, "effort": "medium",
                   "finish_reason": "tool_calls", "attempts": 1, "stream": True, "tool_calls": 1}
        else:
            row = {"role": "worker", "model": model_key, "input_tokens": a, "output_tokens": c,
                   "cache_read_tokens": b, "latency_s": 30.0, "attempts": 1, "stream": True, "failed": "no_finish"}
        lines.append("USAGE " + json.dumps(row))
    return lines


def harness_lines(s, model_key):
    """The harness's stdout part of serve.log for one synthetic task."""
    lines = phase_lines(s["phases"], s["failure_summary"])
    if s["tokens"]:
        lines[1:1] = usage_lines(s["tokens"], s["usage_calls"], model_key)
        lines.append("note: token USAGE is reported per call")       # must NOT count as a USAGE line
    return lines


def _write_trial(run, s, harness_name, model_key):
    trial = run / f"attempt{s['attempt']}" / "jobs" / "dev" / trial_name(s["task"], s["suffix"])
    (trial / "agent").mkdir(parents=True)
    (trial / "verifier").mkdir()
    (trial / "config.json").write_text(json.dumps({"task": {"path": str(run / "tasks" / s["task"])},
                                                   "trial_name": trial.name}))
    inp, cache, out = s["tokens"] or (0, 0, 0)
    result = {
        "task_name": s["task"], "trial_name": trial.name,
        "started_at": "2026-12-10T20:15:00Z", "finished_at": "2026-12-10T20:45:00Z",
        "agent_result": {"n_input_tokens": inp or None, "n_cache_tokens": cache or None,
                         "n_output_tokens": out or None, "cost_usd": None,
                         "metadata": {"serve_status": "done", "serve_requests": 3 * s["usage_calls"],
                                      "serve_models": [model_key] if s["tokens"] else []}},
        "agent_execution": {"started_at": "2026-12-10T20:16:00Z", "finished_at": "2026-12-10T20:40:00Z"},
        "verifier_result": {"rewards": {"reward": s["reward"]}} if s["reward"] is not None else None,
        "exception_info": None,
    }
    if s["status"].startswith("harness:"):
        exc = s["status"].split(":", 1)[1].split(";")[0].strip()
        result["exception_info"] = {"exception_type": exc, "exception_message": "synthetic",
                                    "exception_traceback": "", "occurred_at": "2026-12-10T20:40:00Z"}
    (trial / "result.json").write_text(json.dumps(result))
    (trial / "trial.log").write_text("synthetic\n")

    # agent/: protocol transcript, serve.log, egress.log, trajectory.json (only with >= 2 steps)
    (trial / "agent" / f"{harness_name}.txt").write_text(
        "serve status=done\nserve stop condition: done\n" + json.dumps({"type": "result", "result": s["final_message"]}) + "\n")
    (trial / "agent" / "egress.log").write_text("")
    log = ["serve listening on 0.0.0.0:8000"] + harness_lines(s, model_key)
    (trial / "agent" / "serve.log").write_text("\n".join(log) + "\n")
    if s["trajectory"]:
        steps = [{"step_id": 1, "source": "user", "message": "<instruction>"}]
        for i in range(2, 5):
            steps.append({"step_id": i, "source": "agent", "message": "",
                          "tool_calls": [{"tool_call_id": f"c{i}", "function_name": "exec", "arguments": {"command": "ls"}}],
                          "observation": {"results": [{"source_call_id": f"c{i}", "content": "ok"}]}})
        steps.append({"step_id": 5, "source": "agent", "message": s["final_message"]})
        final = {"total_steps": len(steps)}
        if inp:
            final["total_prompt_tokens"] = inp
        if out:
            final["total_completion_tokens"] = out
        if cache:
            final["total_cached_tokens"] = cache
        (trial / "agent" / "trajectory.json").write_text(json.dumps({
            "schema_version": "ATIF-v1.7", "session_id": trial.name,
            "agent": {"name": harness_name, "version": f"{harness_name} (image)", "model_name": model_key},
            "steps": steps, "notes": "serve stop condition: done", "final_metrics": final}))

    # deliverables/: the kit's capture (only files the harness created or changed)
    if s["capture"]:
        ddir = trial / "deliverables"
        ddir.mkdir()
        captured = {}
        for cpath, content in s["files"].items():
            rel = cpath.lstrip("/")
            f = ddir / "files" / rel
            if content in ("zip", "badzip"):
                _write_zip(f, content == "zip")
            else:
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_bytes(content if isinstance(content, bytes) else str(content).encode())
            captured[rel] = {"bytes": f.stat().st_size, "mode": "644"}
        (ddir / "capture.json").write_text(json.dumps({
            "files": captured, "deleted": [], "skipped": [], "baseline": True, "note": None,
            "error": s["capture_error"]}))
        (ddir / "final_message.md").write_text(s["final_message"])

    _write_verifier(trial, s)
    rel = trial.relative_to(run).as_posix()
    graded_by = ""
    if s["graded_by_suffix"]:
        # a grader replay: same inner layout, verifier output only, NO deliverables/
        replay = run / f"attempt{s['attempt']}-regrade1" / "jobs" / "dev" / trial_name(s["task"], s["graded_by_suffix"])
        (replay / "verifier").mkdir(parents=True)
        (replay / "config.json").write_text(json.dumps({"task": {"path": str(run / f"attempt{s['attempt']}-replay-tasks" / s["task"])}}))
        (replay / "result.json").write_text(json.dumps({"verifier_result": {"rewards": {"reward": s["reward"]}}}))
        _write_verifier(replay, s)
        # the first grading failed: the original trial keeps the failure marker, not a grade
        (trial / "verifier" / "grade.json").unlink(missing_ok=True)
        (trial / "verifier" / "GRADER_FAILED.txt").write_text("judge call failed after 3 tries\n")
        graded_by = replay.relative_to(run).as_posix()
    return rel, graded_by


def _write_verifier(trial, s):
    v = trial / "verifier"
    if s["reward"] is not None:
        (v / "reward.json").write_text(json.dumps({"reward": s["reward"]}))
    (v / "test-stdout.txt").write_text("synthetic verifier output\n")
    if s["grade"] is not None:
        (v / "grade.json").write_text(json.dumps(s["grade"]))
    elif s["checks"] is not None:
        (v / "grade.json").write_text(json.dumps({"score": s["score"], "max_score": 1.0, "checks": s["checks"]}))
    if not s["measured"] and s["kind"] == "grader failed":
        (v / "GRADER_FAILED.txt").write_text("Traceback (synthetic)\njudge call failed after 3 tries\n")


def make_run(runs_dir, run_name, specs, *, model="google-cloud/claude-opus-5-5", harness_name="my-harness",
             cell=None, cell_sidecar=False, finished=True, judge_model="claude-opus-5-5",
             date="2026-12-10T21:14:03Z", not_run=(), tasks_revision=TASKS_REVISION, cell_suffix=None):
    """Write one run directory; returns its Path.

    finished=False leaves out artifacts/manifest.json (a run that is still going or crashed).
    not_run: task ids that appear as checkpoint placeholders (kind "not run").
    cell: dict written as <run>/cell.json the way run_cell.sh does (or as the sidecar).
    """
    run = Path(runs_dir) / run_name
    run.mkdir(parents=True)
    model_key = model.split("/")[-1]
    rows, export_rows, manifest_tasks = [], [], {}
    for s in specs:
        (run / "tasks" / s["task"]).mkdir(parents=True, exist_ok=True)
        rel, graded_by = _write_trial(run, s, harness_name, model_key)
        rows.append({
            "id": s["task"], "score": float(s["score"]), "reward": s["reward"], "measured": s["measured"],
            "status": s["status"], "kind": s["kind"], "seconds": s["seconds"], "trial": rel,
            "tokens": _tokens_dict(s["tokens"]), "graded_by": graded_by, "artifact": "", "claimed": None})
        export_rows.append({"task": s["task"], "trial": rel, "measured": s["measured"],
                            "reward": float(s["score"]) if s["measured"] else None, "ended": s["status"],
                            "run": run_name})
        if s["measured"] and s["capture"]:
            manifest_tasks[s["task"]] = {
                "run": run_name, "trial": Path(rel).name, "ended": s["status"], "reward": float(s["score"]),
                "tree": HARNESS_TREE, "dev_set": DEV_SET_SHA,
                "files": {p.lstrip("/"): "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391" for p in s["files"]},
                "final_message": "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391", "deleted": [], "skipped": []}
    for tid in not_run:
        rows.append({"id": tid, "score": 0.0, "reward": None, "measured": False, "status": "not run",
                     "kind": "not run", "seconds": None, "trial": "", "tokens": None, "graded_by": "",
                     "artifact": "", "claimed": None})
    unmeasured = [r["id"] for r in rows if not r["measured"]]
    harness = {"name": harness_name, "model_api": model, "tree": HARNESS_TREE,
               "files": {"serve.py": "100644 e69de29bb2d1d6434b8b29ae775ad8c2e48c5391",
                         "submission.yaml": "100644 e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"},
               "commit": HARNESS_COMMIT, "dirty": False}
    results = {
        "submission": harness_name, "model": model,
        "score": round(sum(r["score"] for r in rows) / len(rows), 6), "complete": not unmeasured,
        "unmeasured": unmeasured, "judge_model": judge_model, "date": date,
        "submission_dir": "/home/user/work/ple-harness", "model_base_url": None, "no_export": True,
        "tasks_repo": "google/physical-engineerings-last-exam", "tasks_revision": tasks_revision,
        "tasks": rows,
    }
    (run / "results.json").write_text(json.dumps(results, indent=1))
    (run / "export.json").write_text(json.dumps({"rows": export_rows, "harness": harness, "dev_set": DEV_SET_SHA}) + "\n")
    for n in sorted({s["attempt"] for s in specs}):
        (run / f"attempt{n}" / "harbor.log").write_text("synthetic\n")
        (run / f"attempt{n}" / "job.yaml").write_text("jobs_dir: jobs\n")
        (run / f"attempt{n}" / "jobs" / "dev" / "config.json").write_text("{}")   # Harbor's job-level file
    if finished:
        art = run / "artifacts"
        art.mkdir()
        (art / "manifest.json").write_text(json.dumps({
            "format": 1, "dev_set": DEV_SET_SHA, "created": date, "harness": harness, "tasks": manifest_tasks}))
        for tid in manifest_tasks:
            (art / tid).mkdir()
            (art / tid / "final_message.md").write_text("synthetic")
    if cell is not None:
        meta = {"cell_file": "devlog/cells/synthetic.toml", "cell": cell, "entry": "/home/user/work/ple-harness",
                "cell_suffix": cell_suffix,
                "entry_commit": HARNESS_COMMIT, "entry_dirty": False, "tasks": [s["task"] for s in specs],
                "concurrency": None, "export": False, "extra_args": [], "started": "2026-12-10T20:15:00Z"}
        target = run.parent / (run.name + ".cell.json") if cell_sidecar else run / "cell.json"
        target.write_text(json.dumps(meta, indent=2))
    return run


def make_cell(cell_id, model="google-cloud/claude-opus-5-5", stage="A", replicate=1, task_set="core8", **knobs):
    base = {"effort": "auto", "max_turns": 160, "context_policy": "digest", "verify_loop": "plan-then-verify",
            "deliverable_first": True, "cache": True, "tool_surface": "full", "prompt_variant": "router",
            "max_total_tokens": 30_000_000, "time_budget_min": 0.0}
    base.update(knobs)
    return {"cell_id": cell_id, "model_api": model, "stage": stage, "task_set": task_set,
            "replicate": replicate, **base}


def zip_for(task, alternate=False):
    paths = DEV_TASKS[task][2]
    return {paths[1 if alternate else 0]: "zip"}


def full_specs():
    """Ten tasks that cover every special case in the notes. Scores are arbitrary test values."""
    pre = "pre-application-capacity-response"          # 33 characters: its trial dir name is cut to 32
    return [
        spec("data-center-site-model", 0.83, seconds=1432, tokens=(1_834_211, 1_502_200, 41_877), suffix="a1B2c3D",
             files={DEV_TASKS["data-center-site-model"][2][0]: b"ISO-10303-21;\n"},
             checks=[{"name": "storeys", "passed": True, "points": 1.0, "note": ""},
                     {"name": "site_boundary", "passed": False, "points": 0.0, "note": "area differs by 17%"}]),
        # regraded after a judge failure; harness ended on a timeout; no cache reads reported
        spec(pre, 0.5, reward=50.0, status="harness: AgentTimeoutError; graded again from its deliverables",
             kind="ok", seconds=21600, tokens=(9_120_044, 0, 150_332), suffix="Zk3mQ9x", graded_by_suffix="p0Lm2Rt",
             files={"/filesystem/reply/response.docx": b"docx", "/app/output/summary.md": b"summary"},
             grade={"total": 50.0, "max": 100.0, "criteria": [
                 {"id": "R1", "score": 10, "max_score": 10, "comment": "capacity table present"},
                 {"id": "R2", "score": 0, "max_score": 10, "comment": "protection study not addressed"}]}),
        # unmeasured: the judge failed three times
        spec("lv-cable-sizing", 0.0, measured=False, reward=None,
             status="grader failed: judge call failed after 3 tries (3 gradings of its deliverables)",
             kind="grader failed", seconds=2210, tokens=(2_400_100, 2_100_000, 60_210), suffix="Qw7Er5T",
             files=zip_for("lv-cable-sizing")),
        # unmeasured, no token record, third attempt, fewer than 2 steps so no trajectory.json
        spec("wind-diaphragm-shear", 0.0, measured=False, reward=None,
             status="not started: your harness exited before its model produced any output", kind="not started",
             seconds=4, tokens=None, attempt=3, suffix="Hh2Jk8L", trajectory=False, phases=()),
        # harness exception, measured, graded as it stands
        spec("seismic-diaphragm-shear", 0.0, status="harness: NonZeroAgentExitCodeError", kind="harness",
             seconds=310, tokens=(400_000, 0, 9_000), suffix="Se1sm1C",
             files=zip_for("seismic-diaphragm-shear"),
             checks=[{"name": "diaphragm_shear", "passed": False, "points": 0.0, "note": "value missing"}]),
        # unit error named by the grader
        spec("mv-conveyance-study", 0.2, tokens=(3_000_000, 2_400_000, 80_000), suffix="Mv0Conv",
             files=zip_for("mv-conveyance-study"),
             checks=[{"name": "voltage_drop", "passed": True, "points": 1.0, "note": ""},
                     {"name": "units", "passed": False, "points": 0.0, "note": "kN vs kip"},
                     {"name": "conduit_fill_units", "passed": False, "points": 0.0, "note": "unit conversion mm2 to in2"}]),
        # nothing captured at the declared path
        spec("heat-rejection-life-cycle-cost", 0.0, tokens=(900_000, 500_000, 20_000), suffix="He4tRej",
             files={"/filesystem/wrong_place/submission.zip": "zip"},
             grade={"evaluation": {"status": "no submission"}}),
        # geometry failure named by the grader
        spec("data-hall-mep-routing", 0.4, tokens=(2_000_000, 1_500_000, 70_000), suffix="MepR0ut",
             files={DEV_TASKS["data-hall-mep-routing"][2][0]: b"print('route')\n"},
             checks=[{"name": "duct_clash_free", "passed": False, "points": 0.0, "note": "3 clashes with cable tray"},
                     {"name": "objective", "passed": True, "points": 0.4, "note": ""}]),
        # rubric task with a directory deliverable; the harness logged that it ran out of time
        spec("fire-test-validation-memo", 0.3, reward=30.0, tokens=(5_000_000, 4_200_000, 120_000), suffix="F1reTst",
             files={"/app/files/memo/validation_memo.docx": b"docx"},
             grade={"items": {"M1": {"verdict": "pass", "points": 3}, "M2": {"verdict": "fail", "points": 0}}},
             failure_summary=failure_summary({"time_exhausted": 1, "tool_call_error": 2},
                                             {"protocol": 1, "calculation": 2}, stopped_by="hard_stop"),
             phases=("probe", "contract", "plan", "build", "verify")),
        # alternate zip path (/filesystem/filesystem/...), high score
        spec("foundation-strategy", 0.9, tokens=(2_500_000, 2_000_000, 90_000), suffix="F0undSt",
             files=zip_for("foundation-strategy", alternate=True),
             checks=[{"name": "bearing", "passed": True, "points": 1.0, "note": ""}]),
    ]


def simple_specs(scores, tokens=(1_000_000, 700_000, 40_000), seconds=1200):
    """One plain measured task per entry of {task_id: score}, with its declared deliverable captured."""
    out = []
    for tid, score in scores.items():
        paths = DEV_TASKS[tid][2]
        first = paths[0]
        files = {first + "out.md": b"x"} if first.endswith("/") else ({first: "zip"} if first.endswith(".zip") else {first: b"x"})
        out.append(spec(tid, score, tokens=tokens, seconds=seconds, files=files,
                        checks=[{"name": "c1", "passed": score >= 0.5, "points": score, "note": ""}]))
    return out
