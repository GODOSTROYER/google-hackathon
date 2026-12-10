"""collect.py against run directories in the real shapes (synthetic content)."""
import json
import shutil
from pathlib import Path

import pytest

import collect
import synth
from conftest import PRICES, ROOT, rows_of, run_collect

PRE = "pre-application-capacity-response"
OPUS = {"input": 4.00, "output": 20.00, "cache_read": 0.20, "cache_write": 5.00}


def test_rows_and_run_row(full):
    work, out, rows = full
    assert len(rows) == 10
    r = rows["data-center-site-model"]
    # spec section 4 field names are all there
    for field in ("schema_version", "run_id", "cell_id", "model_api", "model_key", "harness", "harness_tree",
                  "harness_commit", "knobs", "task_id", "discipline", "grader", "replicate", "measured", "status",
                  "kind", "score", "reward", "seconds", "tokens", "tokens_raw", "cost_usd", "cost_rule",
                  "prices_version", "n_steps", "n_step_errors", "n_usage_lines", "deliverables", "checks",
                  "trial_dir", "failure_code", "failure_note"):
        assert field in r, field
    assert r["run_id"] == "full-20261210-201500" and r["cell_id"] == "A-claude-opus-5-5"
    assert r["model_api"] == "google-cloud/claude-opus-5-5" and r["model_key"] == "claude-opus-5-5"
    assert r["harness"] == "my-harness" and r["harness_tree"] == synth.HARNESS_TREE
    assert r["harness_commit"] == synth.HARNESS_COMMIT
    assert r["discipline"] == "Civil engineering" and r["grader"] == "checks"
    assert r["knobs"]["max_turns"] == 160 and "replicate" not in r["knobs"] and "cell_id" not in r["knobs"]
    assert r["replicate"] == 1 and r["stage"] == "A"
    assert r["tokens"] == {"input": 1834211.0, "cache_read": 1502200.0, "output": 41877.0}
    assert r["tokens_raw"] == {"input": 1834211, "cache": 1502200, "output": 41877}
    assert r["seconds"] == 1432 and r["time_limit_min"] == 360 and r["final_message"] is False
    assert r["tasks_revision"] == synth.TASKS_REVISION and r["judge_model"] == "claude-opus-5-5"
    assert r["date"] == "2026-12-10T21:14:03Z" and r["prices_version"] == "2026-12-11"
    assert r["n_steps"] == 5 and r["n_usage_lines"] == 4      # the "token USAGE is ..." note line is not counted
    assert [c["passed"] for c in r["checks"]] == [True, False]

    run_rows = rows_of(out.parent / "runs.jsonl")
    assert len(run_rows) == 1
    rr = run_rows[0]
    for field in ("run_id", "cell_id", "model_api", "knobs", "started", "n_tasks", "n_measured", "n_unmeasured",
                  "mean_score", "sd_score", "mean_cost_usd", "total_cost_usd", "n_solved_05", "n_solved_08"):
        assert field in rr, field
    assert rr["n_tasks"] == 10 and rr["n_measured"] == 8 and rr["n_unmeasured"] == 2
    assert rr["n_solved_05"] == 3 and rr["n_solved_08"] == 2
    results = json.loads((work / "runs" / "full-20261210-201500" / "results.json").read_text())
    assert rr["mean_score"] == pytest.approx(results["score"], abs=1e-4) == pytest.approx(0.313, abs=1e-4)
    assert rr["run_score"] == results["score"] and rr["complete"] is False
    assert rr["tasks_revision"] == synth.TASKS_REVISION and rr["judge_model"] == "claude-opus-5-5"
    assert rr["started"] == "2026-12-10T20:15:00Z" and rr["n_costed"] == 9


def test_33_character_task_and_regrade(full):
    work, _, rows = full
    r = rows[PRE]
    assert len(PRE) == 33
    # the trial dir name is cut to 32 characters: a `{task}__*` glob finds nothing
    run = work / "runs" / "full-20261210-201500"
    assert not list(run.glob(f"attempt*/jobs/dev/{PRE}__*"))
    assert Path(r["trial_dir"]).name == "pre-application-capacity-respons__Zk3mQ9x"
    assert Path(r["trial_dir"]).is_dir()
    assert r["graded_by"] == "attempt1-regrade1/jobs/dev/pre-application-capacity-respons__p0Lm2Rt"
    assert r["verifier_dir"].endswith("attempt1-regrade1/jobs/dev/pre-application-capacity-respons__p0Lm2Rt")
    # checks come from the replay trial's grade.json; score-derived pass state, never a guess
    assert [(c["name"], c["passed"]) for c in r["checks"]] == [("R1", True), ("R2", False)]
    assert r["grade_keys"] == ["criteria", "max", "total"] and r["grader_failed"] is None
    # kind is "ok" although the harness timed out: the status text carries it
    assert r["kind"] == "ok" and r["harness_error"] is True and r["harness_exception"] == "AgentTimeoutError"
    assert r["score"] == 0.5 and r["reward"] == 50.0 and r["measured"] is True
    # zero cache reads are omitted by the kit, not reported as 0
    assert r["tokens"] == {"input": 9120044.0, "output": 150332.0}
    assert r["cost_usd"] == pytest.approx(9.120044 * 4 + 0.150332 * 20) and r["cost_rule"] == "input_includes_cache_read"
    # directory deliverables: any captured file under the prefix; deliverables come from the ORIGINAL trial
    d = {s["path"]: s for s in r["deliverables"]}
    assert d["/filesystem/"]["present"] and d["/filesystem/"]["n_files"] == 1 and d["/app/output/"]["present"]
    assert d["/app/tools/.apps_data/"]["present"] is False
    assert r["deliverable_ok"] is True and r["final_message"] is True


def test_null_tokens_unmeasured_and_harness_status(full):
    _, _, rows = full
    w = rows["wind-diaphragm-shear"]
    assert w["tokens"] == {} and w["tokens_raw"] is None and w["cost_usd"] is None and w["cost_rule"] == "no_tokens"
    assert w["measured"] is False and w["kind"] == "not started" and w["score"] == 0.0 and w["reward"] is None
    assert w["attempt"] == 3 and w["n_steps"] is None and w["n_usage_lines"] == 0
    assert w["deliverable_ok"] is False and w["harness_error"] is False
    lv = rows["lv-cable-sizing"]
    assert lv["measured"] is False and lv["kind"] == "grader failed" and lv["cost_usd"] is not None
    assert lv["grader_failed"] == "judge call failed after 3 tries"
    s = rows["seismic-diaphragm-shear"]
    assert s["kind"] == "harness" and s["harness_error"] and s["harness_exception"] == "NonZeroAgentExitCodeError"
    assert s["measured"] is True


def test_deliverables_alternate_zip_missing_and_unknown_grade(full):
    _, _, rows = full
    f = rows["foundation-strategy"]            # zip under /filesystem/filesystem/...: the alternate path
    assert [s["present"] for s in f["deliverables"]] == [False, True]
    assert f["deliverables"][1]["valid_zip"] is True and f["deliverable_ok"] is True
    h = rows["heat-rejection-life-cycle-cost"]  # captured a zip, but not where the task declares it
    assert h["deliverables"] == [{"path": synth.DEV_TASKS["heat-rejection-life-cycle-cost"][2][0],
                                  "present": False, "kind": "file"}]
    assert h["deliverable_ok"] is False
    assert h["checks"] == [] and h["grade_keys"] == ["evaluation"]      # unknown grade.json shape: no crash, no guess
    m = rows["fire-test-validation-memo"]       # dict-of-items grade.json, verdict strings
    assert [(c["name"], c["passed"]) for c in m["checks"]] == [("M1", True), ("M2", False)]
    assert m["deliverables"][0]["kind"] == "dir" and m["deliverable_ok"] is True


def test_bad_zip_is_not_a_deliverable(work):
    path = synth.DEV_TASKS["mv-conveyance-study"][2][0]
    synth.make_run(work / "runs", "badzip-20261210-201500",
                   [synth.spec("mv-conveyance-study", 0.0, files={path: "badzip"})])
    _, out = run_collect(work, "--all")
    r = rows_of(out)[0]
    assert r["deliverables"][0]["present"] is True and r["deliverables"][0]["valid_zip"] is False
    assert r["deliverable_ok"] is False


def test_idempotent_rerun_replaces_rows_and_keeps_labels(full):
    work, out, _ = full
    first = out.read_text()
    runs_first = (out.parent / "runs.jsonl").read_text()
    assert run_collect(work, "--all")[0] == 0
    assert out.read_text() == first and (out.parent / "runs.jsonl").read_text() == runs_first
    # a label written by label.py survives a re-collect
    rows = rows_of(out)
    rows[0]["failure_code"], rows[0]["failure_note"], rows[0]["failure_proposed_by"] = "F3", "kN read as kip", "human"
    out.write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in rows))
    assert run_collect(work, "--all")[0] == 0
    again = rows_of(out)
    assert len(again) == 10 and len(rows_of(out.parent / "runs.jsonl")) == 1
    kept = [r for r in again if r["task_id"] == rows[0]["task_id"]][0]
    assert (kept["failure_code"], kept["failure_note"], kept["failure_proposed_by"]) == ("F3", "kN read as kip", "human")
    # a second run is added next to the first, and re-collecting only it leaves the first alone
    synth.make_run(work / "runs", "second-20261211-080000", synth.simple_specs({"lv-cable-sizing": 0.6}))
    code = collect.main(["--run", str(work / "runs" / "second-20261211-080000"), "--dev-set", str(work / "dev_set.yaml"),
                         "--prices", str(PRICES), "--out", str(out)])
    assert code == 0 and len(rows_of(out)) == 11 and len(rows_of(out.parent / "runs.jsonl")) == 2


def test_cost_rules_hand_computed():
    tok = {"input": 1_834_211.0, "cache_read": 1_502_200.0, "output": 41_877.0}
    # includes: (1,834,211 - 1,502,200) * 4 + 1,502,200 * 0.2 + 41,877 * 20 = 1.328044 + 0.30044 + 0.83754
    cost, rule = collect.cost_usd(tok, OPUS, "claude-opus-5-5")
    assert rule == "input_includes_cache_read" and cost == pytest.approx(2.466024, abs=1e-9)
    # excludes: 1,834,211 * 4 + 1,502,200 * 0.2 + 41,877 * 20 = 7.336844 + 0.30044 + 0.83754
    cost, rule = collect.cost_usd(tok, OPUS, "claude-opus-5-5", "input_excludes_cache_read")
    assert rule == "input_excludes_cache_read" and cost == pytest.approx(8.474824, abs=1e-9)
    # the spec's own worked example: 1.8M input, 70% from cache, 96k output on Opus 5.5 -> $4.33; no cache -> $9.12
    assert collect.cost_usd({"input": 1.8e6, "cache_read": 1.26e6, "output": 96e3}, OPUS, "claude-opus-5-5")[0] == pytest.approx(4.332)
    assert collect.cost_usd({"input": 1.8e6, "output": 96e3}, OPUS, "claude-opus-5-5")[0] == pytest.approx(9.12)
    # the spec's example row (Argon): 1.84M input, 1.21M cache reads, 96k output -> 4.682
    argon = {"input": 4.00, "output": 20.00, "cache_read": 0.20}
    assert collect.cost_usd({"input": 1.84e6, "cache_read": 1.21e6, "output": 96e3}, argon, "gemini-4-argon")[0] == pytest.approx(4.682)
    # cache writes (only ever seen in serve.log USAGE lines) are part of input under "includes"
    tokw = {"input": 1000.0, "cache_read": 600.0, "cache_write": 300.0, "output": 0.0}
    assert collect.cost_usd(tokw, OPUS, "claude-opus-5-5")[0] == pytest.approx((100 * 4 + 600 * 0.2 + 300 * 5) / 1e6)
    # the rule does not depend on cache reads being non-zero, nor on the model family
    for key in ("gemini-3.8-flash", "claude-opus-5-5", "gpt-oss-120b", "something-new"):
        assert collect.cost_usd({"input": 10.0, "output": 1.0}, OPUS, key)[1] == "input_includes_cache_read"
    assert collect.resolve_cost_rule("claude-opus-5-5", {"cost_rule": "input_excludes_cache_read"}) == "input_excludes_cache_read"
    assert collect.resolve_cost_rule("x", {}, {"cost_rule": "input_excludes_cache_read"}) == "input_excludes_cache_read"
    assert collect.resolve_cost_rule("x", {"cost_rule": "input_excludes_cache_read"}, None,
                                     "input_includes_cache_read") == "input_includes_cache_read"
    with pytest.raises(SystemExit):
        collect.resolve_cost_rule("x", {"cost_rule": "typo"})


def test_cost_in_rows_both_rules(full):
    work, out, rows = full
    assert rows["data-center-site-model"]["cost_usd"] == pytest.approx(2.466024, abs=1e-9)
    assert rows["data-center-site-model"]["cost_rule"] == "input_includes_cache_read"
    # the USAGE lines of serve.log sum to the same tokens, so the cross-check cost agrees
    assert rows["data-center-site-model"]["serve_usage"] == rows["data-center-site-model"]["tokens"]
    assert rows["data-center-site-model"]["cost_usd_serve"] == pytest.approx(2.466024, abs=1e-9)
    assert run_collect(work, "--all", "--cost-rule", "input_excludes_cache_read")[0] == 0
    r = {x["task_id"]: x for x in rows_of(out)}["data-center-site-model"]
    assert r["cost_usd"] == pytest.approx(8.474824, abs=1e-9) and r["cost_rule"] == "input_excludes_cache_read"


def test_price_table_lookup_and_dates():
    prices = collect.load_toml(PRICES)
    for key in ("gemini-4-argon", "gemini-3.8-flash", "gemini-3.1-pro-preview", "claude-opus-5-5", "glm-5.2",
                "gpt-oss-120b", "gemma-4-26b", "llama-4-maverick"):
        assert collect.price_for(prices, key)["input"] > 0, key
    assert collect.price_for(prices, "gemini-4-neon") is None          # no invented price
    assert collect.price_for(prices, "gemini-3.8-flash") == {"input": 0.75, "output": 3.75, "cache_read": 0.075}
    assert collect.price_for(prices, "gemini-3.8-flash", "2026-12-31")["input"] == 0.75
    assert collect.price_for(prices, "gemini-3.8-flash", "2027-01-01") == {"input": 1.50, "output": 7.50, "cache_read": 0.075}
    assert collect.prices_version(prices) == "2026-12-11"
    assert collect.prices_version(prices, "2027-01-01") == "2026-12-11@2027-01-01"
    # the spec's original file: dotted table names parse as nested tables, and are still found
    orig = collect.load_toml(ROOT / "devlog" / "spec" / "orig" / "prices.toml")
    assert "gemini-3.8-flash" not in orig and collect.price_for(orig, "gemini-3.8-flash")["output"] == 3.75
    assert collect.price_for(orig, "glm-5.2")["input"] == 1.40


def test_missing_price_gives_null_cost_not_zero(work):
    synth.make_run(work / "runs", "neon-20261210-201500", synth.simple_specs({"lv-cable-sizing": 0.6}),
                   model="google-cloud/gemini-4-neon")
    _, out = run_collect(work, "--all")
    r = rows_of(out)[0]
    assert r["cost_usd"] is None and r["cost_rule"] == "no_price" and r["tokens"]["input"] == 1_000_000.0
    assert rows_of(out.parent / "runs.jsonl")[0]["mean_cost_usd"] is None
    assert collect.main(["--all", "--runs-dir", str(work / "runs"), "--prices", str(work / "nope.toml"),
                         "--dev-set", str(work / "dev_set.yaml"), "--out", str(out)]) == 2


def test_price_date_and_recost(work):
    synth.make_run(work / "runs", "flash-20261210-201500",
                   synth.simple_specs({"lv-cable-sizing": 0.6}, tokens=(1_000_000, 400_000, 100_000)),
                   model="google-cloud/gemini-3.8-flash")
    _, out = run_collect(work, "--all")
    base = 0.6 * 0.75 + 0.4 * 0.075 + 0.1 * 3.75            # 0.855
    assert rows_of(out)[0]["cost_usd"] == pytest.approx(base)
    assert collect.main(["--recost", "--price-date", "2027-01-01", "--prices", str(PRICES), "--out", str(out)]) == 0
    r = rows_of(out)[0]
    assert r["cost_usd"] == pytest.approx(0.6 * 1.50 + 0.4 * 0.075 + 0.1 * 7.50)      # 1.68
    assert r["prices_version"] == "2026-12-11@2027-01-01"
    assert rows_of(out.parent / "runs.jsonl")[0]["mean_cost_usd"] == pytest.approx(1.68)
    assert collect.main(["--recost", "--prices", str(PRICES), "--out", str(out)]) == 0
    assert rows_of(out)[0]["cost_usd"] == pytest.approx(base)
    assert collect.main(["--recost", "--price-date", "next year", "--prices", str(PRICES), "--out", str(out)]) == 2


def test_trial_found_through_config_json_when_row_has_no_path(work):
    run = synth.make_run(work / "runs", "full-20261210-201500", synth.full_specs())
    results = json.loads((run / "results.json").read_text())
    for t in results["tasks"]:
        t["trial"], t["graded_by"] = "", ""
    (run / "results.json").write_text(json.dumps(results))
    _, out = run_collect(work, "--all")
    rows = {r["task_id"]: r for r in rows_of(out)}
    # the harness's own trial, not the attempt1-regrade1 replay of the same task
    assert rows[PRE]["trial_dir"].endswith("attempt1/jobs/dev/pre-application-capacity-respons__Zk3mQ9x")
    assert rows["wind-diaphragm-shear"]["trial_dir"].endswith("attempt3/jobs/dev/wind-diaphragm-shear__Hh2Jk8L")
    assert all(r["trial_dir"] for r in rows.values())


def test_manifest_fallback_to_export_json(work):
    synth.make_run(work / "runs", "running-20261210-201500", synth.simple_specs({"lv-cable-sizing": 0.6}),
                   finished=False, not_run=["mv-conveyance-study"])
    assert not (work / "runs" / "running-20261210-201500" / "artifacts").exists()
    _, out = run_collect(work, "--all")
    rows = rows_of(out)
    assert len(rows) == 1                                   # the "not run" placeholder is not an attempt
    assert rows[0]["harness_tree"] == synth.HARNESS_TREE and rows[0]["harness_commit"] == synth.HARNESS_COMMIT
    rr = rows_of(out.parent / "runs.jsonl")[0]
    assert rr["n_not_run"] == 1 and rr["n_tasks"] == 1


def test_cell_from_cell_json_sidecar_and_cli(work, capsys):
    cell = synth.make_cell("B-gemini-3.8-flash-effort-high", "google-cloud/gemini-3.8-flash", "B", effort="high")
    synth.make_run(work / "runs", "in-dir-20261210-201500", synth.simple_specs({"lv-cable-sizing": 0.6}),
                   model="google-cloud/gemini-3.8-flash", cell=cell)
    synth.make_run(work / "runs", "sidecar-20261210-201500", synth.simple_specs({"lv-cable-sizing": 0.6}),
                   model="google-cloud/gemini-3.8-flash", cell=dict(cell, cell_id="B-side"), cell_sidecar=True)
    synth.make_run(work / "runs", "bare-20261210-201500", synth.simple_specs({"lv-cable-sizing": 0.6}))
    _, out = run_collect(work, "--all")
    by_run = {r["run_id"]: r for r in rows_of(out)}
    assert by_run["in-dir-20261210-201500"]["cell_id"] == "B-gemini-3.8-flash-effort-high"
    assert by_run["in-dir-20261210-201500"]["knobs"]["effort"] == "high"
    assert by_run["sidecar-20261210-201500"]["cell_id"] == "B-side"
    assert by_run["bare-20261210-201500"]["cell_id"] == "bare-20261210-201500" and by_run["bare-20261210-201500"]["knobs"] == {}
    # --cell names a real cell file; a model that differs from what ran is reported, and the run's model wins
    code = collect.main(["--run", str(work / "runs" / "bare-20261210-201500"), "--cell",
                         str(ROOT / "devlog" / "cells" / "A-gemini-4-argon.toml"), "--dev-set", str(work / "dev_set.yaml"),
                         "--prices", str(PRICES), "--out", str(out)])
    assert code == 0
    r = {x["run_id"]: x for x in rows_of(out)}["bare-20261210-201500"]
    assert r["cell_id"] == "A-gemini-4-argon" and r["model_api"] == "google-cloud/claude-opus-5-5"
    assert r["knobs"]["deliverable_first"] is True and r["knobs"]["max_turns"] == 160
    assert "cell says google-cloud/gemini-4-argon but the run used google-cloud/claude-opus-5-5" in capsys.readouterr().err
    assert collect.main(["--all", "--cell", "x.toml", "--runs-dir", str(work / "runs"), "--prices", str(PRICES)]) == 2


def test_discover_prints_real_shapes(work, capsys):
    synth.make_run(work / "runs", "full-20261210-201500", synth.full_specs())
    assert collect.main(["--discover", "--runs-dir", str(work / "runs"), "--prices", str(PRICES)]) == 0
    out = capsys.readouterr().out
    assert "'tasks_revision'" in out and "token keys seen: ['cache', 'input', 'output']" in out
    assert "UNMAPPED" not in out
    assert "UNKNOWN top-level keys: ['evaluation']" in out
    assert "pre-application-capacity-respons__Zk3mQ9x" in out
    assert 'first USAGE line: {"role": "worker"' in out and "FAILURE_SUMMARY line:" in out
    assert "final_metrics keys: ['total_cached_tokens', 'total_completion_tokens', 'total_prompt_tokens', 'total_steps']" in out


def test_tokens_fall_back_to_trajectory_then_result_json(work):
    run = synth.make_run(work / "runs", "fb-20261210-201500",
                         synth.simple_specs({"lv-cable-sizing": 0.6, "mv-conveyance-study": 0.7},
                                            tokens=(500_000, 100_000, 20_000)))
    results = json.loads((run / "results.json").read_text())
    for t in results["tasks"]:
        t["tokens"] = None
    (run / "results.json").write_text(json.dumps(results))
    (run / results["tasks"][1]["trial"] / "agent" / "trajectory.json").unlink()
    _, out = run_collect(work, "--all")
    rows = {r["task_id"]: r for r in rows_of(out)}
    want = {"input": 500000.0, "cache_read": 100000.0, "output": 20000.0}
    assert rows["lv-cable-sizing"]["tokens"] == want and rows["lv-cable-sizing"]["tokens_source"] == "trajectory.json"
    assert rows["mv-conveyance-study"]["tokens"] == want and rows["mv-conveyance-study"]["tokens_source"] == "result.json"


def test_load_toml_fallback_parser(monkeypatch, tmp_path):
    monkeypatch.setattr(collect, "tomllib", None)       # Python < 3.11 without tomli
    cell = collect.load_toml(ROOT / "devlog" / "cells" / "B-cache-off.toml")
    assert cell["cache"] is False and cell["deliverable_first"] is True and cell["max_turns"] == 160
    assert cell["time_budget_min"] == 0.0 and cell["effort"] == "auto"
    prices = collect.load_toml(PRICES)
    assert collect.price_for(prices, "gemini-3.8-flash", "2027-01-01")["input"] == 1.5


def test_dev_set_reader_matches_yaml_on_the_real_kit():
    yaml = pytest.importorskip("yaml")
    real = collect.PLE_DIR / "eval" / "dev_set.yaml"
    if not real.exists():
        pytest.skip("kit not present")
    want = yaml.safe_load(real.read_text())
    got = collect.load_dev_set(real)
    assert got["tasks_revision"] == want["tasks_revision"] and len(got["tasks"]) == len(want["tasks"]) == 29
    for t in want["tasks"]:
        g = got["tasks"][t["id"]]
        for key in ("domain", "grading", "time_limit_min", "deliverables", "final_message"):
            assert g[key] == t[key], (t["id"], key)


def test_cost_flags_say_what_the_cost_leaves_out(work):
    """cache-write surcharge (Claude), long-prompt tier (3.1 Pro), dated price without a cache-read price (Flash)."""
    for m in ("claude-opus-5-5", "gemini-3.1-pro-preview", "gemini-3.8-flash", "gpt-oss-120b"):
        synth.make_run(work / "runs", f"{m}-20261210-201500", synth.simple_specs({"lv-cable-sizing": 0.6}),
                       model=f"google-cloud/{m}")
    _, out = run_collect(work, "--all")
    flags = {r["model_key"]: r["cost_flags"] for r in rows_of(out)}
    assert flags == {"claude-opus-5-5": ["cache_write_unpriced"], "gemini-3.1-pro-preview": ["tier_unmodelled"],
                     "gemini-3.8-flash": [], "gpt-oss-120b": []}
    assert collect.main(["--recost", "--price-date", "2027-01-01", "--prices", str(PRICES), "--out", str(out)]) == 0
    flags = {r["model_key"]: r["cost_flags"] for r in rows_of(out)}
    assert flags["gemini-3.8-flash"] == ["cache_read_price_stale"] and flags["claude-opus-5-5"] == ["cache_write_unpriced"]
    assert collect.main(["--recost", "--prices", str(PRICES), "--out", str(out)]) == 0
    assert {r["model_key"]: r["cost_flags"] for r in rows_of(out)}["gemini-3.8-flash"] == []
    # unit level: a reported cache-write count is priced, so no flag; a dated entry WITH a cache-read price is not stale
    assert collect.cost_caveats({"input": 10.0, "cache_write": 4.0}, OPUS, "input_includes_cache_read") == []
    assert collect.cost_caveats({"input": 1.0, "cache_read": 2.0}, {"input": 1.0}, "input_includes_cache_read") == ["cache_gt_input"]
    prices = {"m": {"input": 1.0, "cache_read": 0.1}, "m@2027-01-01": {"input": 2.0}, "m@2027-06-01": {"input": 3.0, "cache_read": 0.3}}
    assert collect.stale_cache_read(prices, "m") is None and collect.stale_cache_read(prices, "m", "2026-12-31") is None
    assert collect.stale_cache_read(prices, "m", "2027-01-01") == "m@2027-01-01"
    assert collect.stale_cache_read(prices, "m", "2027-06-01") is None
