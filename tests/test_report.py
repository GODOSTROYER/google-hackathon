"""report.py tables, frontier and points.csv against hand-computed values (synthetic data)."""
import json

import pytest

import report
import synth
from conftest import rows_of, run_collect


def test_table_frontier_and_csv(matrix, capsys):
    work, out, _ = matrix
    csv_path = work / "devlog" / "points.csv"
    assert report.main(["--attempts", str(out), "--csv", str(csv_path)]) == 0
    text = capsys.readouterr().out
    first_table = text.split("### Pareto frontier")[0]
    lines = {l.split("|")[1].strip(): [c.strip() for c in l.split("|")[2:-1]] for l in first_table.splitlines()
             if l.startswith("| ") and "---" not in l}
    # opus: mean 4.4/8 = 0.550; $/task = 0.5M*4 + 1.5M*0.2 + 80k*20 = 3.90; 5 solved, 2 strong of 8; 20 min
    #       cell | n | unmeas | score | sd | $/task | $/solved | $/strong | solve@0.5 | min
    assert lines["A-claude-opus-5-5"] == ["8", "0", "0.550", "0.229", "$3.90", "$6.24", "$15.60", "5/8", "20"]
    # flash: 2.0/8 = 0.250; 1M*0.75 + 2M*0.075 + 100k*3.75 = 1.275; one task at 0.5
    assert lines["A-gemini-3.8-flash"][:3] == ["8", "0", "0.250"] and lines["A-gemini-3.8-flash"][4] == "$1.27"
    assert lines["A-gemini-3.8-flash"][5] == "$10.20" and lines["A-gemini-3.8-flash"][6] == "-"
    # gpt-oss: 0.4/8 = 0.050; 1M*0.09 + 50k*0.36 = 0.108; nothing solved
    assert lines["A-gpt-oss-120b"][2] == "0.050" and lines["A-gpt-oss-120b"][4] == "$0.11"
    assert lines["A-gpt-oss-120b"][5] == "-" and lines["A-gpt-oss-120b"][7] == "0/8"
    # cache off: 2M*4 + 80k*20 = 9.60 for 0.525
    assert lines["B-claude-opus-5-5-cache-off"][2] == "0.525" and lines["B-claude-opus-5-5-cache-off"][4] == "$9.60"
    # rows are sorted by score, best first
    order = [l.split("|")[1].strip() for l in first_table.splitlines() if l.startswith("| A-") or l.startswith("| B-")]
    assert order[:4] == ["A-claude-opus-5-5", "B-claude-opus-5-5-cache-off", "A-gemini-3.8-flash", "A-gpt-oss-120b"]

    frontier_block = text.split("### Pareto frontier")[1]
    names = [l.split("|")[1].strip() for l in frontier_block.splitlines() if l.startswith("| A-") or l.startswith("| B-")]
    assert names == ["A-gpt-oss-120b", "A-gemini-3.8-flash", "A-claude-opus-5-5"]       # cache-off is dominated
    assert "A-gpt-oss-120b BELOW" in text and "A-claude-opus-5-5 PASS" in text
    assert "unconfirmed (third-party)" in text
    assert "WARNING" not in text

    got = csv_path.read_text().splitlines()
    assert got[0] == "cell,cost_usd_per_task,mean_score,n"
    assert "A-claude-opus-5-5,3.9000,0.5500,8" in got and "B-claude-opus-5-5-cache-off,9.6000,0.5250,8" in got


def test_frontier_function():
    pts = [(3.0, 0.5, "a"), (1.0, 0.2, "b"), (2.0, 0.2, "c"), (5.0, 0.4, "d"), (None, 0.9, "e"), (1.0, 0.1, "f")]
    assert report.frontier(pts) == [(1.0, 0.2, "b"), (3.0, 0.5, "a")]


def _row(text, name):
    line = [l for l in text.splitlines() if l.startswith(f"| {name} |")][0]
    return [c.strip() for c in line.split("|")[2:-1]]


def test_by_model_is_the_stage_a_cell_not_every_cell(matrix, capsys):
    """opus has a stage A cell and a stage B cache-off cell: the model row is the stage A cell."""
    work, out, _ = matrix
    assert report.main(["--attempts", str(out), "--by", "model", "--csv", str(work / "p.csv")]) == 0
    text = capsys.readouterr().out
    row = _row(text, "claude-opus-5-5")
    assert row[0] == "8" and row[2] == "0.550" and row[4] == "$3.90"          # not 16 rows, 0.537, $6.75
    assert "- claude-opus-5-5: A-claude-opus-5-5 (1 run(s))" in text and "MORE THAN ONE CELL" not in text
    assert "claude-opus-5-5,3.9000,0.5500,8" in (work / "p.csv").read_text()
    # another stage on request; a stage nobody ran is an error, not an empty table
    assert report.main(["--attempts", str(out), "--by", "model", "--stage", "B", "--csv", str(work / "p.csv")]) == 0
    text = capsys.readouterr().out
    assert _row(text, "claude-opus-5-5")[4] == "$9.60" and "| gpt-oss-120b |" not in text
    assert report.main(["--attempts", str(out), "--by", "model", "--stage", "D", "--csv", str(work / "q.csv")]) == 2
    assert "Pass --stage or --cells" in capsys.readouterr().err and not (work / "q.csv").exists()


def test_by_model_cells_glob_pools_per_task_and_says_so(matrix, capsys):
    work, out, _ = matrix
    assert report.main(["--attempts", str(out), "--by", "model", "--cells", "*claude-opus*",
                        "--csv", str(work / "p.csv")]) == 0
    text = capsys.readouterr().out
    row = _row(text, "claude-opus-5-5")
    # 8 tasks (per-task means over the two cells), cost (3.9 + 9.6) / 2
    assert row[0] == "8" and row[2].startswith("0.53") and row[4] == "$6.75" and row[7] == "5/8"
    assert "A-claude-opus-5-5, B-claude-opus-5-5-cache-off (2 run(s))  <- MORE THAN ONE CELL" in text
    assert "| gemini-3.8-flash |" not in text


def test_smoke_run_with_cell_suffix_stays_out_of_the_model_row(work, capsys):
    """README steps 8, 11, 12: a 2-task smoke run, then stage A, then `report.py --by model`."""
    t, m = synth.CORE8, "google-cloud/gemini-3.8-flash"
    synth.make_run(work / "runs", "A-gemini-3.8-flash-smoke-20261210-100000", synth.simple_specs({t[0]: 0.0, t[7]: 0.0}),
                   model=m, cell=synth.make_cell("A-gemini-3.8-flash-smoke", m), cell_suffix="smoke")
    synth.make_run(work / "runs", "A-gemini-3.8-flash-20261210-200000",
                   synth.simple_specs(dict(zip(t, [0.0, 0.8, 0.8, 0.8, 0.8, 0.8, 0.8, 0.0]))),
                   model=m, cell=synth.make_cell("A-gemini-3.8-flash", m))
    _, out = run_collect(work, "--all")
    assert {r["cell_suffix"] for r in rows_of(out)} == {"smoke", None}
    assert report.main(["--attempts", str(out), "--by", "model", "--csv", str(work / "p.csv")]) == 0
    text = capsys.readouterr().out
    row = _row(text, "gemini-3.8-flash")
    assert row[0] == "8" and row[2] == "0.600"                   # was n=10, 0.480 with the smoke rows pooled
    assert "- gemini-3.8-flash: A-gemini-3.8-flash (1 run(s))" in text


def test_replicate_cells_are_one_row_with_per_task_means(work, capsys):
    """The shipped stage D files are <cell>-r1 / -r2: one cell, two runs."""
    t = synth.CORE8[:4]
    for rep, scores in ((1, [0.6, 0.6, 0.4, 0.6]), (2, [0.4, 0.6, 0.4, 0.4])):
        synth.make_run(work / "runs", f"D-x-r{rep}-20261210-20150{rep}", synth.simple_specs(dict(zip(t, scores))),
                       cell=synth.make_cell(f"D-x-r{rep}", stage="D", replicate=rep))
    _, out = run_collect(work, "--all")
    assert report.main(["--attempts", str(out), "--csv", str(work / "p.csv")]) == 0
    text = capsys.readouterr().out
    assert "| D-x-r1 |" not in text and "| D-x-r2 |" not in text
    row = _row(text, "D-x")
    # per-task means 0.5, 0.6, 0.4, 0.5: n = 4 tasks, mean 0.5, three tasks at >= 0.5;
    # $/task 0.3M*4 + 0.7M*0.2 + 40k*20 = 2.14; $/solved = 4 * 2.14 / 3 (one pass, not both runs)
    assert row[0] == "4" and row[2] == "0.500" and row[4] == "$2.14" and row[5] == "$2.85" and row[7] == "3/4"
    assert "takes each task's mean over its runs first" in text
    assert "D-x,2.1400,0.5000,4" in (work / "p.csv").read_text()


def test_interrupted_run_is_marked_incomplete(work, capsys):
    synth.make_run(work / "runs", "A-x-20261210-201500", synth.simple_specs({"lv-cable-sizing": 0.6}),
                   cell=synth.make_cell("A-x"), not_run=("mv-conveyance-study", "foundation-strategy"), finished=False)
    _, out = run_collect(work, "--all")
    assert report.main(["--attempts", str(out), "--csv", str(work / "p.csv")]) == 0
    text = capsys.readouterr().out
    assert _row(text, "A-x")[0] == "1†"
    assert "† A-x: INCOMPLETE, 2 task(s) never ran" in text


def test_unmeasured_and_uncosted_are_shown(full, capsys):
    work, out, _ = full
    assert report.main(["--attempts", str(out), "--csv", str(work / "p.csv")]) == 0
    text = capsys.readouterr().out
    row = [c.strip() for c in [l for l in text.splitlines() if l.startswith("| A-claude-opus-5-5 |")][0].split("|")[2:-1]]
    assert row[0] == "10" and row[1] == "2" and row[2] == "0.313"
    assert row[4].endswith("*") and "only the tasks that have a token record" in text
    # a task without a cost makes $/solved and $/strong too low: they carry the same mark
    assert row[5].startswith("$") and row[5].endswith("*") and row[6].endswith("*")


def test_mixed_judges_are_flagged_and_no_data_is_an_error(matrix, capsys, tmp_path):
    work, out, _ = matrix
    rows = rows_of(out)
    rows[0]["judge_model"] = "some-other-judge"
    out.write_text("".join(json.dumps(r) + "\n" for r in rows))
    assert report.main(["--attempts", str(out), "--csv", str(work / "p.csv")]) == 0
    assert "WARNING: rows mix 2 judges" in capsys.readouterr().out
    assert report.main(["--attempts", str(tmp_path / "missing.jsonl"), "--csv", str(tmp_path / "none.csv")]) == 2
    (tmp_path / "empty.jsonl").write_text("")
    assert report.main(["--attempts", str(tmp_path / "empty.jsonl"), "--csv", str(tmp_path / "none.csv")]) == 2
    assert not (tmp_path / "none.csv").exists()


def test_harness_versions_are_flagged(matrix, capsys, tmp_path):
    work, out, _ = matrix
    rows = rows_of(out)
    cell = rows[0]["cell_id"]
    first_run = rows[0]["run_id"]
    # the same cell collected from two harness versions, and a second commit somewhere in the table
    extra = [dict(r, run_id=first_run + "-again", harness_tree="f" * 64, harness_commit="e" * 40)
             for r in rows if r["cell_id"] == cell]
    mixed = tmp_path / "mixed.jsonl"
    mixed.write_text("".join(json.dumps(r) + "\n" for r in rows + extra))
    assert report.main(["--attempts", str(mixed), "--csv", str(tmp_path / "m.csv")]) == 0
    text = capsys.readouterr().out
    assert f"WARNING: 1 cell(s) pool runs of more than one harness version ({cell})" in text
    assert "NOTE: rows come from 2 harness commits" in text


def test_offline_regrade_rows_stay_out_of_the_tables(matrix, capsys, tmp_path):
    work, out, _ = matrix
    rows = rows_of(out)
    model = rows[0]["model_key"]
    regrade = [dict(r, run_id="F-artifacts", cell_id="F-artifacts", run_kind="artifacts", score=0.0,
                    cost_usd=None, tokens={}) for r in rows if r["model_key"] == model][:8]
    both = tmp_path / "both.jsonl"
    both.write_text("".join(json.dumps(r) + "\n" for r in rows + regrade))
    assert report.main(["--attempts", str(out), "--by", "model", "--csv", str(tmp_path / "a.csv")]) == 0
    before = capsys.readouterr().out.split("### Pareto frontier")[0]
    assert report.main(["--attempts", str(both), "--by", "model", "--csv", str(tmp_path / "b.csv")]) == 0
    after = capsys.readouterr().out
    table_before = [l for l in before.splitlines() if l.startswith("| ")]
    table_after = [l for l in after.split("### Offline regrades")[0].splitlines() if l.startswith("| ")]
    assert table_after == table_before                  # the model's mean is not pulled down by the regrade
    assert "- F-artifacts: score 0.000 over 8 tasks" in after
    only = tmp_path / "only.jsonl"
    only.write_text("".join(json.dumps(r) + "\n" for r in regrade))
    assert report.main(["--attempts", str(only), "--csv", str(tmp_path / "c.csv")]) == 2
