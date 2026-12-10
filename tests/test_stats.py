"""stats.py: paired deltas, bootstrap, replicate spread, hidden-mix projection (synthetic data)."""
import statistics

import pytest

import devlib
import stats
import synth
from conftest import rows_of, run_collect

A, B = "A-claude-opus-5-5", "B-claude-opus-5-5-cache-off"


def cell_rows(out, cell):
    return [r for r in rows_of(out) if r["cell_id"] == cell]


def test_percentile_and_bootstrap_basics():
    assert stats.percentile([1.0, 2.0, 3.0, 4.0], 0.5) == 2.5
    assert stats.percentile([1.0, 2.0, 3.0, 4.0], 0.0) == 1.0 and stats.percentile([1.0, 2.0, 3.0, 4.0], 1.0) == 4.0
    assert stats.bootstrap_mean_ci([]) == (None, None, None)
    assert stats.bootstrap_mean_ci([0.4]) == (0.4, None, None)          # one task: no interval is claimed
    assert stats.bootstrap_mean_ci([0.5] * 6, 200) == (0.5, 0.5, 0.5)
    a = stats.bootstrap_mean_ci([0.0, 0.2, 0.9, 0.4, 0.6], 2000, seed=3)
    assert a == stats.bootstrap_mean_ci([0.0, 0.2, 0.9, 0.4, 0.6], 2000, seed=3)        # seeded: reproducible
    assert a[0] == pytest.approx(0.42) and 0.0 <= a[1] < a[0] < a[2] <= 0.9


def test_paired_delta_hand_computed(matrix):
    _, out, _ = matrix
    p = stats.paired(cell_rows(out, A), cell_rows(out, B), "score", 2000, 0)
    # B differs from A on two tasks, by -0.1 each: mean delta = -0.2 / 8
    assert len(p["tasks"]) == 8 and p["mean"] == pytest.approx(-0.025)
    assert (p["wins"], p["losses"], p["ties"]) == (0, 2, 6)
    assert p["deltas"]["foundation-strategy"] == pytest.approx(-0.1)
    assert p["mean_a"] == pytest.approx(0.55) and p["mean_b"] == pytest.approx(0.525)
    assert p["ci_lo"] <= p["mean"] <= p["ci_hi"] and p["ci_hi"] == pytest.approx(0.0) and p["ci_lo"] >= -0.1
    c = stats.paired(cell_rows(out, A), cell_rows(out, B), "cost_usd", 500, 0)
    assert c["mean"] == pytest.approx(9.6 - 3.9) and c["ci_lo"] == pytest.approx(5.7)   # same delta on every task


def test_pair_command_says_when_it_cannot_tell(matrix, capsys):
    _, out, _ = matrix
    assert stats.main(["--attempts", str(out), "--boot", "500", "pair", A, B, "--tasks"]) == 0
    text = capsys.readouterr().out
    assert "mean delta  -0.025" in text and "B better on 0, worse on 2, equal on 6" in text
    assert "the interval includes 0" in text and "not measured (one run per cell)" in text
    assert "| foundation-strategy | 0.800 | 0.700 | -0.100 |" in text
    assert stats.main(["--attempts", str(out), "pair", A, "no-such-cell"]) == 2


def test_replicate_spread(work):
    t = synth.CORE8[:4]
    for rep, scores in ((1, [0.6, 0.6, 0.4, 0.6]), (2, [0.4, 0.6, 0.4, 0.4])):      # run means 0.55 and 0.45
        # the ids the shipped stage D cell files have: <cell>-r1, <cell>-r2
        synth.make_run(work / "runs", f"D-x-r{rep}-20261210-20150{rep}", synth.simple_specs(dict(zip(t, scores))),
                       cell=synth.make_cell(f"D-x-r{rep}", stage="D", replicate=rep))
    _, out = run_collect(work, "--all")
    assert {r["cell_id"] for r in rows_of(out)} == {"D-x-r1", "D-x-r2"}
    cells = devlib.by_cell(rows_of(out))
    assert list(cells) == ["D-x"] and len(cells["D-x"]) == 8             # one cell, two runs
    assert devlib.cell_key("B-m-effort-high") == "B-m-effort-high" and devlib.cell_key("D-m-r12") == "D-m"
    s = stats.cell_stats(cells["D-x"], 500, 0)
    assert s["n_runs"] == 2 and s["n_tasks"] == 4 and s["mean"] == pytest.approx(0.5)
    assert s["run_sd"] == pytest.approx(statistics.stdev([0.55, 0.45])) and (s["run_min"], s["run_max"]) == pytest.approx((0.45, 0.55))
    # per-task means are taken across the two runs before the task mean
    assert devlib.task_means(rows_of(out))[t[0]] == pytest.approx(0.5)
    one = stats.cell_stats([r for r in rows_of(out) if r["replicate"] == 1], 200, 0)
    assert one["run_sd"] is None          # one run: spread is not reported as zero


def test_projection_weights_hand_computed(matrix, capsys):
    _, out, _ = matrix
    p = stats.project(cell_rows(out, A), 2000, 0)
    # core-8 on cell A: structural 0.9 (1 task), civil 0.8 (1), electrical (0.6+0.4+0.5)/3 = 0.5, mechanical (0.3+0.7+0.2)/3 = 0.4
    assert p["n"] == {"structural": 1, "civil": 1, "electrical": 3, "mechanical": 3}
    assert p["means"]["electrical"] == pytest.approx(0.5) and p["means"]["mechanical"] == pytest.approx(0.4)
    assert p["hidden_weighted"] == pytest.approx((0.9 * 6 + 0.8 * 9 + 0.5 * 18 + 0.4 * 23) / 56) == pytest.approx(0.55)
    assert p["dev_weighted"] == pytest.approx((0.9 * 4 + 0.8 * 9 + 0.5 * 9 + 0.4 * 7) / 29)
    assert p["task_mean"] == pytest.approx(0.55) and p["ci_lo"] <= p["hidden_weighted"] <= p["ci_hi"]
    assert stats.main(["--attempts", str(out), "--boot", "300", "project", A]) == 0
    text = capsys.readouterr().out
    assert "PROJECTION" in text and "not a hidden-set result" in text and "NOT applied above" in text
    assert "CAUTION: fewer than 3 tasks in structural, civil" in text
    assert "same model (Claude Opus 5.5), 7 (model, harness) pairs" in text
    assert "ILLUSTRATION" not in text                        # the discount is never applied silently
    assert stats.main(["--attempts", str(out), "--boot", "300", "project", A, "--apply-discount"]) == 0
    assert "ILLUSTRATION" in capsys.readouterr().out


def test_projection_refuses_a_missing_discipline(work, capsys):
    synth.make_run(work / "runs", "one-20261210-201500", synth.simple_specs({"lv-cable-sizing": 0.6}),
                   cell=synth.make_cell("only-electrical"))
    _, out = run_collect(work, "--all")
    assert stats.main(["--attempts", str(out), "project", "only-electrical"]) == 2
    assert "cannot project" in capsys.readouterr().err


def test_reference_discount_from_the_official_tables():
    ref = stats.reference_discount("Gemini 4 Argon")
    assert ref["n"] == 7
    i = ref["pairs"].index(("Gemini 4 Argon", "claude-code"))
    # leaderboard rows: dev overall 0.473, hidden overall 0.411; dev by discipline 0.314 / 0.573 / 0.540 / 0.349
    assert ref["raw"][i] == pytest.approx(0.473 - 0.411)
    assert ref["residual"][i] == pytest.approx((0.314 * 6 + 0.573 * 9 + 0.540 * 18 + 0.349 * 23) / 56 - 0.411)
    assert stats.reference_discount(None)["n"] > 100
    assert stats.reference_discount("Gemini 4 Argon", ref_dir="/nonexistent") is None
    sd = stats.reference_run_sd()
    assert 0 <= sd["min"] <= sd["median"] <= sd["max"] < 0.2


def test_cells_command_and_empty_input(matrix, capsys, tmp_path):
    _, out, _ = matrix
    assert stats.main(["--attempts", str(out), "--boot", "300", "cells"]) == 0
    text = capsys.readouterr().out
    assert "| A-claude-opus-5-5 | 8 | 1 | 0.550 | [" in text and "$3.90" in text
    assert stats.main(["--attempts", str(tmp_path / "none.jsonl"), "cells"]) == 2


def test_cells_command_reports_the_spread_of_shipped_style_replicates(work, capsys):
    t = synth.CORE8[:4]
    for rep, scores in ((1, [0.6, 0.6, 0.4, 0.6]), (2, [0.4, 0.6, 0.4, 0.4])):
        synth.make_run(work / "runs", f"D-x-r{rep}-20261210-20150{rep}", synth.simple_specs(dict(zip(t, scores))),
                       cell=synth.make_cell(f"D-x-r{rep}", stage="D", replicate=rep))
    _, out = run_collect(work, "--all")
    assert stats.main(["--attempts", str(out), "--boot", "200", "cells"]) == 0
    text = capsys.readouterr().out
    row = [c.strip() for c in [l for l in text.splitlines() if l.startswith("| D-x |")][0].split("|")[1:-1]]
    assert row[1:4] == ["4", "2", "0.500"] and row[5] == "0.071" and row[6] == "0.450 to 0.550"
    assert "| D-x-r1 |" not in text
    # a replicate's file name is accepted for the pooled cell; pairing a cell with itself is refused
    assert stats.main(["--attempts", str(out), "--boot", "200", "pair", "D-x-r1", "D-x-r2"]) == 2
    assert "runs of one cell" in capsys.readouterr().err
